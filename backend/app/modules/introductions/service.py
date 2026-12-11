"""Business logic for introduction requests."""

from __future__ import annotations

import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import quote

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import (
    JobNotFoundError,
    NotFoundException,
    PermissionDeniedException,
    ValidationException,
)
from app.core.ownership import can_manage_job, owns_pool_cv, pool_cv_company
from app.modules.credits.service import CreditsService
from app.modules.introductions.enums import IntroductionStatus
from app.modules.introductions.repository import IntroductionRepository
from app.modules.introductions.schemas import (
    AdminIntroductionResponse,
    CandidateIntroductionResponse,
    IntroductionRequestResponse,
    IntroductionSummaryResponse,
)
from app.modules.jobs.repository import JobRepository
from app.modules.talent_pool.repository import TalentPoolRepository
from app.modules.users.enums import UserRole
from app.modules.users.models import User

logger = logging.getLogger(__name__)

_TOKEN_EXPIRY_DAYS = 7


def _resolve_candidate_email(profile) -> str | None:
    """Resolve candidate email from either population.

    Self-registered → candidate_profile.user.email
    Sourced-only    → parsed_submission.parsed_data.email
    """
    if profile.candidate_profile and profile.candidate_profile.user:
        return profile.candidate_profile.user.email
    if profile.parsed_submission and profile.parsed_submission.parsed_data:
        return profile.parsed_submission.parsed_data.get("email")
    return None


def _resolve_display_name(profile, accepted: bool) -> str | None:
    """Return a display name only when the employer is allowed to see it."""
    if not accepted:
        return None
    if profile.candidate_profile and profile.candidate_profile.user:
        u = profile.candidate_profile.user
        return f"{u.first_name} {u.last_name}".strip() or None
    if profile.override_name:
        return profile.override_name
    if profile.parsed_submission and profile.parsed_submission.parsed_data:
        pd = profile.parsed_submission.parsed_data
        return pd.get("full_name") or (
            f"{pd.get('first_name', '')} {pd.get('last_name', '')}".strip() or None
        )
    return None


def _resolve_current_title(profile) -> str | None:
    """Return current_title from parsed data regardless of visibility."""
    if profile.parsed_submission and profile.parsed_submission.parsed_data:
        return profile.parsed_submission.parsed_data.get("current_title")
    return None


class IntroductionService:
    """Orchestrates introduction request creation and response handling."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db
        self._repo = IntroductionRepository(db)
        self._credits = CreditsService(db)

    async def _resolve_organization_id(self, user_id: uuid.UUID) -> uuid.UUID:
        """Resolve the Organization a member belongs to.

        Credits are a shared company wallet keyed to `organizations.id`
        (see credits/models.py), while `employer_id` throughout this
        service is a `User` id (job ownership, "who took this action").
        Every credits call needs the former, resolved from the latter.
        """
        result = await self._db.execute(
            select(User.organization_id).where(User.id == user_id)
        )
        return result.scalar_one()

    async def _job_for(self, employer: User | None, job_id: uuid.UUID):
        """The job, if ``employer`` may act on it (its owner or a colleague, D2)."""
        job = await JobRepository(self._db).get_by_id(job_id)
        if not job:
            raise JobNotFoundError()
        if employer is None or not can_manage_job(employer, job):
            raise PermissionDeniedException("You do not own this job")
        return job

    async def _lock_profile(self, talent_pool_profile_id: uuid.UUID) -> None:
        """Hold the CV's row until the commit, so two clicks (or two colleagues) checking for
        an earlier request at the same moment cannot both send one, and pay twice."""
        from app.modules.talent_pool.models import TalentPoolProfiles

        await self._db.execute(
            select(TalentPoolProfiles.id)
            .where(TalentPoolProfiles.id == talent_pool_profile_id)
            .with_for_update()
        )

    async def request_introduction(
        self,
        employer_id: uuid.UUID,
        job_id: uuid.UUID,
        talent_pool_profile_id: uuid.UUID,
    ) -> IntroductionRequestResponse:
        """Create an introduction request, deduct 1 credit, dispatch email task. Commits."""
        employer = await self._db.get(User, employer_id)
        job = await self._job_for(employer, job_id)

        tp_repo = TalentPoolRepository(self._db)
        profile = await tp_repo.get_by_id_joined_with_other_data(talent_pool_profile_id)
        if not profile:
            raise NotFoundException("Talent pool profile not found")

        await self._lock_profile(talent_pool_profile_id)
        existing = await self._repo.get_pending_for_profile(
            employer_id=employer_id,
            talent_pool_profile_id=talent_pool_profile_id,
            job_id=job_id,
            organization_id=employer.organization_id,
        )
        if existing:
            raise ValidationException(
                "An introduction request is already pending for this candidate"
            )
        if await self._repo.has_accepted_introduction(
            employer_id=employer_id,
            talent_pool_profile_id=talent_pool_profile_id,
            organization_id=employer.organization_id,
        ):
            # Accepted once, for any job and by anyone in the company: the candidate's details
            # are already open to every member, so another credit buys nothing.
            raise ValidationException(
                "This candidate already accepted an introduction to your company"
            )

        # Ownership determines who this request routes to. Mirrors the
        # `ownership` field computed in talent_pool/service.py:get_job_matches
        # and the isolation gate in measure_matches_for_job — self-registered
        # candidates are emailed directly (already consented); own-sourced
        # profiles don't belong in this credit-gated flow at all (use the
        # free notify_own_sourced action instead); admin-sourced profiles
        # route to the admin who sourced them, not the candidate.
        is_admin_sourced = False
        if profile.candidate_profile_id is not None:
            recipient_email = (
                profile.candidate_profile.user.email
                if profile.candidate_profile and profile.candidate_profile.user
                else None
            )
        elif owns_pool_cv(employer, profile):
            raise ValidationException(
                "This candidate is already in your Talent Pipeline — use "
                "'Notify for this role' instead of Request Introduction."
            )
        elif (
            profile.added_by_user and profile.added_by_user.role == UserRole.ADMIN.value
        ):
            is_admin_sourced = True
            recipient_email = profile.added_by_user.email
        else:
            # Not self-registered, not owned by this employer, not admin-sourced —
            # the isolation gate in measure_matches_for_job should never surface
            # this profile to this employer in the first place.
            raise PermissionDeniedException("You do not have access to this candidate")

        if not recipient_email:
            raise ValidationException(
                "No email address available for this candidate — cannot send introduction request"
            )

        token = secrets.token_urlsafe(32)
        expires_at = datetime.now(UTC) + timedelta(days=_TOKEN_EXPIRY_DAYS)

        # Deduct first — raises ValidationException if balance = 0
        organization_id = await self._resolve_organization_id(employer_id)
        # The request's id is chosen first so the credit is recorded against it:
        # a refund can then find which pot (plan or bought credits) it came from.
        intro_id = uuid.uuid4()
        await self._credits.deduct(employer_id=organization_id, reference_id=intro_id)

        intro = await self._repo.create(
            employer_id=employer_id,
            job_id=job_id,
            talent_pool_profile_id=talent_pool_profile_id,
            token=token,
            expires_at=expires_at,
            organization_id=pool_cv_company(employer),
            intro_id=intro_id,
        )

        from app.core.config import settings

        if is_admin_sourced:
            from app.modules.introductions.tasks import (
                send_introduction_request_admin_email,
            )

            send_introduction_request_admin_email.delay(
                admin_email=recipient_email,
                employer_name=(
                    f"{job.employer.first_name} {job.employer.last_name}".strip()
                    if job.employer
                    else "An employer"
                ),
                job_title=job.title,
                candidate_name=_resolve_display_name(profile, accepted=True)
                or "this candidate",
            )
        else:
            from app.modules.introductions.tasks import send_introduction_request_email

            send_introduction_request_email.delay(
                candidate_email=recipient_email,
                accept_url=f"{settings.app_url}/introduction-response?token={token}&action=accept",
                decline_url=f"{settings.app_url}/introduction-response?token={token}&action=decline",
                job_title=job.title,
            )

        await self._db.commit()
        return IntroductionRequestResponse.model_validate(intro)

    async def notify_own_sourced(
        self,
        employer_id: uuid.UUID,
        job_id: uuid.UUID,
        talent_pool_profile_id: uuid.UUID,
    ) -> dict:
        """Free, one-way notification for a candidate this employer already sourced.

        No credit, no token, no IntroductionRequest row — the employer
        already has full access to this profile via their Talent Pipeline,
        this just tells the candidate a specific role might interest them.
        """
        employer = await self._db.get(User, employer_id)
        job = await self._job_for(employer, job_id)

        tp_repo = TalentPoolRepository(self._db)
        profile = await tp_repo.get_by_id_joined_with_other_data(talent_pool_profile_id)
        if not profile:
            raise NotFoundException("Talent pool profile not found")

        if profile.candidate_profile_id is not None or not owns_pool_cv(employer, profile):
            raise ValidationException(
                "This action is only available for candidates your company sourced."
            )

        # Idempotent — a persisted row is the "notified" state so the button
        # doesn't reset to 'Notify for this role' on reload, and re-clicking
        # (e.g. stale UI, duplicate tab, a colleague) never re-sends the email.
        await self._lock_profile(talent_pool_profile_id)
        existing = await self._repo.get_role_notification(
            employer_id=employer_id,
            job_id=job_id,
            talent_pool_profile_id=talent_pool_profile_id,
            organization_id=employer.organization_id,
        )
        if existing:
            return {
                "status": "already_sent",
                "message": "Candidate already notified about this role",
                "notified_at": existing.created_at,
            }

        candidate_email = _resolve_candidate_email(profile)
        if not candidate_email:
            raise ValidationException("No email address available for this candidate")

        notification = await self._repo.create_role_notification(
            employer_id=employer_id,
            job_id=job_id,
            talent_pool_profile_id=talent_pool_profile_id,
            organization_id=pool_cv_company(employer),
        )

        from app.modules.introductions.tasks import send_role_notification_email

        send_role_notification_email.delay(
            candidate_email=candidate_email,
            employer_name=(
                f"{job.employer.first_name} {job.employer.last_name}".strip()
                if job.employer
                else "An employer"
            ),
            job_title=job.title,
            job_url=f"{settings.app_url}/jobs/{job.id}",
            register_url=(
                f"{settings.app_url}/register?role=candidate"
                f"&email={quote(candidate_email)}"
            ),
            employer_email=job.employer.email if job.employer else None,
        )

        await self._db.commit()
        return {
            "status": "sent",
            "message": "Candidate notified about this role",
            "notified_at": notification.created_at,
        }

    async def get_notification_status(
        self,
        employer_id: uuid.UUID,
        job_id: uuid.UUID,
        talent_pool_profile_id: uuid.UUID,
    ) -> dict:
        """Return whether this candidate has already been notified about this role, by this
        employer or a colleague."""
        existing = await self._repo.get_role_notification(
            employer_id=employer_id,
            job_id=job_id,
            talent_pool_profile_id=talent_pool_profile_id,
            organization_id=await self._resolve_organization_id(employer_id),
        )
        return {
            "notified": existing is not None,
            "notified_at": existing.created_at if existing else None,
        }

    async def accept(self, token: str) -> dict:
        """Process a candidate accept action via public magic link. Commits."""
        intro = await self._repo.get_by_token(token)
        if not intro:
            raise NotFoundException("Introduction request not found")
        return await self._process_accept(intro)

    async def accept_by_id(self, intro_id: uuid.UUID) -> dict:
        """Process an admin's accept action from the ops queue. Commits."""
        intro = await self._repo.get_by_id(intro_id)
        if not intro:
            raise NotFoundException("Introduction request not found")
        return await self._process_accept(intro)

    async def decline(self, token: str) -> dict:
        """Process a candidate decline action via public magic link. Commits."""
        intro = await self._repo.get_by_token(token)
        if not intro:
            raise NotFoundException("Introduction request not found")
        return await self._process_decline(intro)

    async def decline_by_id(self, intro_id: uuid.UUID) -> dict:
        """Process an admin's decline action from the ops queue. Commits."""
        intro = await self._repo.get_by_id(intro_id)
        if not intro:
            raise NotFoundException("Introduction request not found")
        return await self._process_decline(intro)

    async def _process_accept(self, intro) -> dict:
        """Shared accept logic for both the public token flow and admin-by-id flow."""
        if intro.status == IntroductionStatus.EXPIRED.value:
            organization_id = await self._resolve_organization_id(intro.employer_id)
            await self._credits.refund(
                employer_id=organization_id, reference_id=intro.id
            )
            await self._db.commit()
            return {
                "status": "EXPIRED",
                "message": "This introduction request has expired",
            }

        if intro.status != IntroductionStatus.PENDING.value:
            return {
                "status": intro.status,
                "message": "This link has already been used",
            }

        await self._repo.mark_accepted(intro)

        from app.core.config import settings
        from app.modules.introductions.tasks import send_introduction_accepted_email

        # A General Interest introduction has no real job for the employer
        # to view this on — /employer/jobs/{id}/applicants would land on a
        # hidden placeholder job with no real applicants/matches to show.
        # Route to the cross-job "My Introductions" list instead, which
        # shows this specific accepted candidate directly.
        is_general_interest = bool(intro.job and intro.job.is_general_interest)
        profile_url = (
            f"{settings.app_url}/employer/introductions"
            if is_general_interest
            else f"{settings.app_url}/employer/jobs/{intro.job_id}/applicants"
        )

        send_introduction_accepted_email.delay(
            employer_email=intro.employer.email,
            job_title=intro.job.title if intro.job else "a role",
            profile_url=profile_url,
        )

        await self._db.commit()
        return {"status": "ACCEPTED", "message": "Introduction accepted"}

    async def _process_decline(self, intro) -> dict:
        """Shared decline logic for both the public token flow and admin-by-id flow."""
        if intro.status == IntroductionStatus.EXPIRED.value:
            organization_id = await self._resolve_organization_id(intro.employer_id)
            await self._credits.refund(
                employer_id=organization_id, reference_id=intro.id
            )
            await self._db.commit()
            return {
                "status": "EXPIRED",
                "message": "This introduction request has expired",
            }

        if intro.status != IntroductionStatus.PENDING.value:
            return {
                "status": intro.status,
                "message": "This link has already been used",
            }

        await self._repo.mark_declined(intro)
        organization_id = await self._resolve_organization_id(intro.employer_id)
        await self._credits.refund(employer_id=organization_id, reference_id=intro.id)

        from app.modules.introductions.tasks import send_introduction_declined_email

        send_introduction_declined_email.delay(
            employer_email=intro.employer.email,
            job_title=intro.job.title if intro.job else "a role",
        )

        await self._db.commit()
        return {"status": "DECLINED", "message": "Introduction declined"}

    async def list_for_profile(
        self,
        employer_id: uuid.UUID,
        job_id: uuid.UUID,
        talent_pool_profile_id: uuid.UUID,
    ) -> list[IntroductionRequestResponse]:
        """Return all intro requests for a specific employer+job+profile combination."""
        rows, newly_expired = await self._repo.list_for_employer(employer_id)
        await self._refund_newly_expired(newly_expired)
        rows = [
            r
            for r in rows
            if r.job_id == job_id and r.talent_pool_profile_id == talent_pool_profile_id
        ]
        return [IntroductionRequestResponse.model_validate(r) for r in rows]

    async def list_for_job(
        self,
        employer_id: uuid.UUID,
        job_id: uuid.UUID,
    ) -> list[IntroductionRequestResponse]:
        """Return all intro requests this employer has made for a job."""
        rows, newly_expired = await self._repo.list_for_employer(employer_id)
        await self._refund_newly_expired(newly_expired)
        rows = [r for r in rows if r.job_id == job_id]
        return [IntroductionRequestResponse.model_validate(r) for r in rows]

    async def list_mine(
        self,
        employer_id: uuid.UUID,
    ) -> list[IntroductionSummaryResponse]:
        """Return all introduction requests this employer has ever made, across all jobs."""
        rows, newly_expired = await self._repo.list_for_employer(employer_id)
        await self._refund_newly_expired(newly_expired)
        employer = await self._db.get(User, employer_id)

        items = []
        for row in rows:
            accepted = row.status == IntroductionStatus.ACCEPTED.value
            tp = row.talent_pool_profile

            if tp.candidate_profile_id:
                ownership = "self_registered"
            elif employer is not None and owns_pool_cv(employer, tp):
                ownership = "own_sourced"
            else:
                ownership = "admin_sourced"

            items.append(
                IntroductionSummaryResponse(
                    id=row.id,
                    job_id=row.job_id,
                    job_title=row.job.title if row.job else "",
                    is_general_interest=bool(row.job and row.job.is_general_interest),
                    talent_pool_profile_id=row.talent_pool_profile_id,
                    candidate_profile_id=tp.candidate_profile_id,
                    ownership=ownership,
                    candidate_name=_resolve_display_name(
                        row.talent_pool_profile, accepted
                    ),
                    candidate_current_title=_resolve_current_title(
                        row.talent_pool_profile
                    ),
                    status=row.status,
                    created_at=row.created_at,
                    expires_at=row.expires_at,
                    responded_at=row.responded_at,
                )
            )
        return items

    async def list_assigned(
        self, admin_id: uuid.UUID, status: str | None = None
    ) -> list[AdminIntroductionResponse]:
        """Return introduction requests routed to this admin's ops queue.

        Unlike the employer-facing lists, candidate data is never masked
        here — the admin already owns this profile (they sourced it), so
        there's nothing to gate on acceptance.
        """
        rows = await self._repo.list_for_admin(admin_id)
        if status:
            rows = [r for r in rows if r.status == status]

        items = []
        for row in rows:
            employer = row.employer
            items.append(
                AdminIntroductionResponse(
                    id=row.id,
                    job_id=row.job_id,
                    job_title=row.job.title if row.job else "",
                    talent_pool_profile_id=row.talent_pool_profile_id,
                    candidate_name=_resolve_display_name(
                        row.talent_pool_profile, accepted=True
                    ),
                    candidate_current_title=_resolve_current_title(
                        row.talent_pool_profile
                    ),
                    employer_name=(
                        f"{employer.first_name} {employer.last_name}".strip()
                        if employer
                        else None
                    ),
                    employer_email=employer.email if employer else None,
                    status=row.status,
                    created_at=row.created_at,
                    expires_at=row.expires_at,
                    responded_at=row.responded_at,
                )
            )
        return items

    async def list_for_candidate(
        self, candidate_profile_id: uuid.UUID
    ) -> list[CandidateIntroductionResponse]:
        """Return introduction requests made about a self-registered candidate.

        Lets the candidate see requests in-app instead of only via email —
        includes the magic-link token so the dashboard can call the existing
        public accept/decline endpoints directly.
        """
        rows = await self._repo.list_for_candidate(candidate_profile_id)
        items = []
        for row in rows:
            employer = row.employer
            items.append(
                CandidateIntroductionResponse(
                    id=row.id,
                    job_id=row.job_id,
                    job_title=row.job.title if row.job else "",
                    employer_name=(
                        f"{employer.first_name} {employer.last_name}".strip()
                        if employer
                        else None
                    ),
                    status=row.status,
                    token=row.token,
                    created_at=row.created_at,
                    expires_at=row.expires_at,
                    responded_at=row.responded_at,
                )
            )
        return items

    async def _refund_newly_expired(self, newly_expired: list) -> None:
        """Refund credit for each request that just flipped PENDING→EXPIRED."""
        if not newly_expired:
            return
        for row in newly_expired:
            organization_id = await self._resolve_organization_id(row.employer_id)
            await self._credits.refund(employer_id=organization_id, reference_id=row.id)
        await self._db.commit()
