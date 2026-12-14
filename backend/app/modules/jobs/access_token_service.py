"""Service layer for job access tokens and public applicant views."""

import logging
import secrets
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    JobNotFoundError,
    PermissionDeniedException,
    TokenNotFoundError,
)
from app.core.storage import get_storage_service
from app.modules.applications.repository import ApplicationRepository
from app.modules.applications.schema import ApplicationFilters
from app.modules.candidates.visibility import is_findable_by_employers
from app.modules.jobs.access_token_repository import AccessTokenRepository
from app.modules.jobs.access_token_schema import (
    AccessTokenResponse,
    CreateAccessTokenRequest,
    PublicApplicantsItem,
    PublicApplicantsResponse,
)
from app.modules.jobs.repository import JobRepository
from app.modules.seen.service import SeenService, item_key
from app.modules.users.enums import UserRole
from app.modules.users.models import User

logger = logging.getLogger(__name__)


class AccessTokenService:
    """Manages creation, retrieval, revocation, and public applicant views for job access tokens."""

    def __init__(self, db: AsyncSession):
        """Initialise with an async database session."""
        self._db = db
        self._repo = AccessTokenRepository(db)
        self._job_repo = JobRepository(db)
        self._app_repo = ApplicationRepository(db)

    async def create_access_token(
        self,
        job_id: uuid.UUID,
        data: CreateAccessTokenRequest,
        current_user: User,
    ) -> AccessTokenResponse:
        """Create a shareable access token for a job's applicant list.

        Raises:
            JobNotFoundError: If the job does not exist.
            PermissionDeniedException: If the caller does not own the job.

        """
        job = await self._job_repo.get_by_id(job_id)
        if not job:
            raise JobNotFoundError()

        # Only the job's employer or an admin can generate a token
        if (
            current_user.role != UserRole.ADMIN.value
            and current_user.id != job.employer_id
        ):
            raise PermissionDeniedException("You do not own this job")

        token = await self._repo.create(
            {
                "token": secrets.token_urlsafe(32),
                "job_id": job_id,
                "created_by_id": current_user.id,
                "disclose_names": data.disclose_names,
                "show_cv": data.show_cv,
                "expires_at": datetime.now(UTC) + timedelta(days=data.expires_in_days),
            }
        )

        await self._db.commit()
        return AccessTokenResponse.model_validate(token)

    async def get_all_access_tokens(
        self,
        job_id: uuid.UUID,
        current_user: User,
    ) -> list[AccessTokenResponse]:
        """Return all access tokens for a job.

        Raises:
            JobNotFoundError: If the job does not exist.
            PermissionDeniedException: If the caller does not own the job.

        """
        job = await self._job_repo.get_by_id(job_id)
        if not job:
            raise JobNotFoundError()

        # Only the job's employer or an admin can view tokens
        if (
            current_user.role != UserRole.ADMIN.value
            and current_user.id != job.employer_id
        ):
            raise PermissionDeniedException("You do not own this job")

        tokens = await self._repo.get_all_by_job(job_id)
        return [AccessTokenResponse.model_validate(token) for token in tokens]

    async def delete_access_token(
        self,
        job_id: uuid.UUID,
        token_id: uuid.UUID,
        current_user: User,
    ):
        """Delete an access token.

        Raises:
            JobNotFoundError: If the job does not exist.
            PermissionDeniedException: If the caller does not own the job.
            TokenNotFoundError: If the token does not exist.

        """
        job = await self._job_repo.get_by_id(job_id)
        if not job:
            raise JobNotFoundError()

        # Only the job's employer or an admin can delete a token
        if (
            current_user.role != UserRole.ADMIN.value
            and current_user.id != job.employer_id
        ):
            raise PermissionDeniedException("You do not own this job")

        token = await self._repo.get_by_id(token_id)
        if not token:
            raise TokenNotFoundError()

        await self._repo.delete(token)

    async def revoke_token(
        self,
        token_id: uuid.UUID,
        current_user: User,
    ) -> AccessTokenResponse:
        """Revoke an access token immediately.

        Raises:
            TokenNotFoundError: If the token does not exist.
            PermissionDeniedException: If the caller does not own the job.

        """
        token = await self._repo.get_by_id(token_id)
        if not token:
            raise TokenNotFoundError()

        job = await self._job_repo.get_by_id(token.job_id)

        if (
            current_user.role != UserRole.ADMIN.value
            and job.employer_id != current_user.id
        ):
            raise PermissionDeniedException("You do not own this job")

        token = await self._repo.revoke(token_id, current_user.id)
        await self._db.commit()
        return AccessTokenResponse.model_validate(token)

    async def get_public_applicants(
        self,
        token_str: str,
    ) -> PublicApplicantsResponse:
        """Return ranked applicants for a public shared link.

        Combines platform applicants and externally uploaded CV profiles,
        sorted by AI score descending. Returns 404 for invalid/expired tokens.
        """
        token = await self._repo.get_valid_by_token(token_str)

        if not token:
            raise JobNotFoundError()

        job = await self._job_repo.get_by_id(token.job_id)

        # ── 1. Platform applicants ──────────────────────────────────────────
        paginated = await self._app_repo.get_job_applicants(
            job_id=token.job_id,
            filters=ApplicationFilters(sort="ai_score"),
            limit=200,
            cursor=None,
        )

        combined: list[PublicApplicantsItem] = []

        for application in paginated["items"]:
            candidate = application.candidate
            candidate_profile = getattr(candidate, "candidate_profile", None)

            first = candidate.first_name or ""
            last = candidate.last_name or ""
            initials = f"{first[:1]}{last[:1]}".upper()

            # Name gate: token-level AND the candidate's own choice: only a Public profile
            # may be shown to Elevare's clients (Privacy Policy; decision of 2026-12-13).
            full_name = None
            if token.disclose_names and is_findable_by_employers(candidate_profile):
                full_name = f"{first} {last}".strip()

            cv_snippet = None
            cv = getattr(application, "cv", None)
            if cv and cv.submission and cv.submission.parsed_data:
                summary = cv.submission.parsed_data.get("summary") or ""
                cv_snippet = summary[:200] if summary else None

            # CV file gate: token-level show_cv AND a Public profile. Visibility is the
            # candidate's own choice about their data; show_cv alone (an employer-side flag)
            # must not override it.
            cv_download_url = None
            if token.show_cv and cv and is_findable_by_employers(candidate_profile):
                storage_service = get_storage_service()
                cv_download_url = await storage_service.generate_presigned_url(
                    cv.key, expires_seconds=900
                )

            combined.append(
                PublicApplicantsItem(
                    initials=initials,
                    full_name=full_name,
                    ai_score=application.ai_score,
                    ai_fit_summary=application.ai_fit_summary,
                    ai_strengths=application.ai_strengths,
                    ai_weaknesses=application.ai_weaknesses,
                    cv_snippet=cv_snippet,
                    cv_download_url=cv_download_url,
                    source="applicant",
                    item_key=item_key(token.id, "applicant", application.id),
                    created_at=application.created_at,
                    ai_score_computed_at=application.ai_score_computed_at,
                )
            )

        # ── 2. External talent pool profiles scored against this job ────────
        from sqlalchemy import select

        from app.modules.ai.repository import AIRepository
        from app.modules.talent_pool.models import (
            TalentPoolJobEntry,
            TalentPoolProfiles,
        )
        from app.modules.talent_pool.repository import newest_copy_on_job

        ai_repo = AIRepository(self._db)
        # Plan 5B: each CV's score for this job is on its entry for the job.
        tp_result = await self._db.execute(
            select(TalentPoolProfiles, TalentPoolJobEntry)
            .join(
                TalentPoolJobEntry,
                (TalentPoolJobEntry.talent_pool_profile_id == TalentPoolProfiles.id)
                & (TalentPoolJobEntry.job_id == token.job_id),
            )
            .where(TalentPoolProfiles.sourced_for_job_id == token.job_id)
            .where(TalentPoolJobEntry.ai_score.is_not(None))
            # One person once, with their newest CV, as the job's pipeline shows them.
            .where(newest_copy_on_job(token.job_id))
        )
        pool_profiles = list(tp_result.all())

        for profile, score in pool_profiles:
            parsed_data = {}
            submission = None
            if profile.parsed_submission_id:
                submission = await ai_repo.get_submission_by_id(
                    profile.parsed_submission_id
                )
                if submission and submission.parsed_data:
                    parsed_data = submission.parsed_data

            full_name_raw = profile.override_name or parsed_data.get("full_name") or (
                f"{parsed_data.get('first_name', '')} {parsed_data.get('last_name', '')}".strip()
                or None
            )
            # Initials from parsed name, fall back to "EX" (external)
            initials = (
                "".join(w[0].upper() for w in (full_name_raw or "").split()[:2]) or "EX"
            )
            # External CVs: always initials-only on shared links.
            # These candidates have no relationship with Elevare and gave no consent.
            # Token-level disclosure does not override this — only platform candidates
            # with a Public profile can have their name disclosed.
            full_name = None

            summary = parsed_data.get("summary") or ""
            cv_snippet = summary[:200] if summary else None

            # External profiles have no consent relationship with Elevare, so
            # unlike platform applicants there is no per-candidate gate here —
            # only the employer's token-level show_cv flag applies.
            cv_download_url = None
            if token.show_cv and submission and submission.r2_key:
                storage_service = get_storage_service()
                cv_download_url = await storage_service.generate_presigned_url(
                    submission.r2_key, expires_seconds=900
                )

            combined.append(
                PublicApplicantsItem(
                    initials=initials,
                    full_name=full_name,
                    ai_score=score.ai_score,
                    ai_fit_summary=score.ai_fit_summary,
                    ai_strengths=score.ai_strengths,
                    ai_weaknesses=score.ai_weaknesses,
                    cv_snippet=cv_snippet,
                    cv_download_url=cv_download_url,
                    source="external",
                    item_key=item_key(token.id, "external", profile.id),
                    created_at=profile.created_at,
                    ai_score_computed_at=score.ai_score_computed_at,
                )
            )

        # ── 3. Merge and rank by ai_score descending, nulls last ────────────
        combined.sort(key=lambda x: (x.ai_score is None, -(x.ai_score or 0)))

        # ── 4. What this link's reader has and has not opened ───────────────
        seen = SeenService(self._db)
        previous_visit = await seen.record_visit(token.id)
        opened = await seen.opened_keys(token.id)
        for item in combined:
            item.is_unseen = item.item_key not in opened
            arrived = item.ai_score_computed_at or item.created_at
            item.is_new_since_last_visit = (
                previous_visit is not None and arrived is not None and arrived > previous_visit
            )
        await self._db.commit()

        return PublicApplicantsResponse(
            job_title=job.title,
            expires_at=token.expires_at,
            applicants=combined,
            unseen_count=sum(1 for item in combined if item.is_unseen),
            new_since_last_visit_count=sum(1 for item in combined if item.is_new_since_last_visit),
            previous_visit_at=previous_visit,
        )

    async def mark_item_seen(self, token_str: str, item_key: str) -> None:
        """The reader of a shared link opened one candidate. 404 for a link that is not valid,
        so the answer says nothing about links that do not exist. Safe to repeat."""
        token = await self._repo.get_valid_by_token(token_str)
        if not token:
            raise JobNotFoundError()
        await SeenService(self._db).mark_item_opened(token.id, item_key)
        await self._db.commit()
