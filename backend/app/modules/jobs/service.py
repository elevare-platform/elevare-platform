"""Business logic for the jobs module."""

import logging
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.exceptions import (
    JobNotFoundError,
    KYCRequiredException,
    PermissionDeniedException,
    ProfileIncompleteException,
    ValidationException,
)
from app.core.ownership import can_manage_job
from app.modules.employer.enums import KYCStatus
from app.modules.jobs.enums import JobStatus, ModerationStatus
from app.modules.jobs.repository import JobRepository
from app.modules.jobs.schemas import (
    JobCreateRequest,
    JobFilterParams,
    JobListResponse,
    JobResponse,
    JobUpdateRequest,
)
from app.modules.users.models import User
from app.modules.users.repository import UserRepository

logger = logging.getLogger(__name__)

# Valid status transitions — enforced in the service layer
_VALID_TRANSITIONS: dict[JobStatus, list[JobStatus]] = {
    JobStatus.DRAFT: [JobStatus.ACTIVE],
    # The platform switches a job off (DISABLED) when a plan rule is hit; the employer closes it.
    JobStatus.ACTIVE: [JobStatus.CLOSED, JobStatus.DISABLED],
    # A disabled job can come back (re-published once the plan allows it) or be closed.
    JobStatus.DISABLED: [JobStatus.ACTIVE, JobStatus.CLOSED],
    JobStatus.CLOSED: [],  # closed jobs cannot be re-opened without admin action
}


def _changed_fields(job, update_data: dict) -> set[str]:
    """Names of the sent fields whose value really differs from the job's current one.

    The Edit Job page sends every field on every save, so "which fields were
    sent" says nothing about what the employer actually changed. A value that
    cannot be compared reliably counts as changed: the worst outcome of a
    wrong "changed" is an extra review, never an unreviewed edit.
    """
    changed: set[str] = set()
    for key, new_value in update_data.items():
        try:
            if getattr(job, key) != new_value:
                changed.add(key)
        except Exception:
            changed.add(key)
    return changed


class JobService:
    """Business logic for job listing lifecycle management."""

    def __init__(self, db: AsyncSession):
        """Initialise the service with an async database session."""
        self._db = db
        self._repo = JobRepository(db)
        self._user_repo = UserRepository(db)

    async def create_job(self, data: JobCreateRequest, employer: User) -> JobResponse:
        """Create a job owned by the authenticated employer or admin.

        Admins bypass the profile-completeness/KYC gate — those checks exist
        to verify a real employer's legitimacy before they can post, which
        doesn't apply to internal admin accounts posting jobs for everyone.
        The KYC half of this can also be switched off entirely for everyone
        via `settings.kyc_enforcement_enabled` (HR-requested toggle) — the
        profile-completeness check is unaffected by that flag.

        Admin-posted jobs also skip the moderation queue entirely and go
        straight to ACTIVE — today every admin is inherently a reviewer, so
        there's no one else to review it. This is a placeholder until admin
        roles are tiered (a future "superadmin" reviewing lower-privilege
        admins' posts); at that point this bypass should be scoped down.
        """
        employer = await self._user_repo.get_user_by_id(employer.id)
        is_admin = employer.role == "ADMIN"

        if not is_admin:
            if not employer.organization or not employer.organization.is_profile_complete:
                raise ProfileIncompleteException()
            if (
                settings.kyc_enforcement_enabled
                and employer.organization.kyc_status != KYCStatus.APPROVED.value
            ):
                raise KYCRequiredException()

        job = await self._repo.create(data, employer_id=employer.id)

        if is_admin:
            job.status = JobStatus.ACTIVE.value
            job.published_at = datetime.now(UTC)
            job.moderation_status = ModerationStatus.APPROVED.value

        await self._db.commit()

        if not is_admin:
            # A new employer job waits for an admin's review: tell the admins.
            await self._notify_admins_job_waiting(job, "posted a job")

        from app.modules.ai.tasks import generate_job_embedding_task

        generate_job_embedding_task.delay(str(job.id))

        # Publishing no longer scores the pool's 20 closest CVs against the job: a CV holds one
        # job's score, so it overwrote the score CVs had on their own jobs, and spent up to 20
        # paid scores a job nobody asked for. Pool CVs come in through "Shortlist from pool".
        # It may come back once scores are kept per job (docs/08_DECISIONS.md, 2026-12-10).

        return JobResponse.from_job(job, include_interview_brief=True, include_contact_info=True)

    async def get_or_create_general_interest_job(
        self, employer_id: UUID
    ) -> JobResponse:
        """Return (creating if needed) this employer's "General Interest" placeholder job.

        Deliberately bypasses the profile-completeness/KYC gate in
        ``create_job`` — a brand-new employer with no completed onboarding
        yet should still be able to reach out to a candidate found via
        Candidate Search, same as ``request_introduction`` itself doesn't
        require KYC. This job is never published and stays invisible to
        candidates and the public job board.
        """
        job = await self._repo.get_general_interest_job(employer_id)
        if job is None:
            job = await self._repo.create_general_interest_job(employer_id)
            await self._db.commit()
        return JobResponse.from_job(job, include_interview_brief=True, include_contact_info=True)

    async def publish_job(self, job_id: UUID, current_user: User) -> JobResponse:
        """Transition a job from DRAFT to ACTIVE.

        Raises
        ------
            JobNotFoundError: If the job does not exist.
            PermissionDeniedException: If the caller does not own the job.
            ValidationException: If the transition is not valid.

        """
        job = await self._repo.get_by_id(job_id)

        # Admins can publish any job; employers only their own
        if current_user.role != "ADMIN":
            self._check_ownership(job, current_user)

        self._check_transition(job, JobStatus.ACTIVE)

        # A job the platform switched off (its applicant limit, its 30 days, a lapsed plan) can
        # come back, but only on a plan that allows it: on Starter it would just be switched
        # off again, so the employer is asked to upgrade instead.
        if job.status == JobStatus.DISABLED.value and current_user.role != "ADMIN":
            from app.core.exceptions import PlanUpgradeRequiredException
            from app.modules.billing.service import BillingService

            plan = await BillingService(self._db).get_effective_plan(
                current_user.organization_id
            )
            if plan.code == "starter":
                raise PlanUpgradeRequiredException(
                    "Upgrade your plan to re-publish this job. Its applicants are kept."
                )

        if job.moderation_status == ModerationStatus.APPROVED.value:
            # Quota check comes last, right before the state change it
            # gates — a job that isn't approved yet, or is already ACTIVE
            # (invalid transition), should fail on that first, not on
            # quota. Quota is a plan/billing concern, not a jobs concern —
            # ask billing rather than re-implementing "how many active
            # jobs does this org have" here. Admins bypass it, same as the
            # KYC/profile checks in create_job — an admin publishing isn't
            # spending any organization's billing allowance.
            if current_user.role != "ADMIN":
                from app.modules.billing.service import BillingService

                billing_service = BillingService(self._db)
                await billing_service.assert_can_post_job(
                    current_user.organization_id, job_id=job.id
                )

            # The date the Starter rules count from; and a re-published job is no longer disabled.
            from app.modules.billing.starter_rules import claim_taste_if_first

            # The job owner's company, not the caller's: an admin may publish for a client.
            owner = await self._db.get(User, job.employer_id) if job.employer_id else None
            await claim_taste_if_first(
                self._db, owner.organization_id if owner else None, job.id
            )
            job.published_at = datetime.now(UTC)
            job.disabled_reason = None
            job.disabled_at = None
            job = await self._repo.set_status(job, JobStatus.ACTIVE)
            await self._db.commit()
            # No pool scoring on publish any more (see create_job).
            return JobResponse.from_job(job, include_interview_brief=True, include_contact_info=True)
        raise ValidationException("Job listing isn't approved yet")

    async def resubmit_job(self, job_id: UUID, current_user: User) -> JobResponse:
        """Explicitly resubmit a REJECTED job for another admin review.

        The only way out of REJECTED — a plain edit no longer does this
        implicitly, so the employer must deliberately choose to put the
        listing back in the queue.

        Raises
        ------
            JobNotFoundError: If the job does not exist.
            PermissionDeniedException: If the caller does not own the job and is not admin.
            ValidationException: If the job isn't currently REJECTED.

        """
        job = await self._repo.get_by_id(job_id)

        if current_user.role != "ADMIN":
            self._check_ownership(job, current_user)

        if job.moderation_status != ModerationStatus.REJECTED.value:
            raise ValidationException(
                "Only a rejected job can be resubmitted for review"
            )

        job.moderation_status = ModerationStatus.PENDING.value
        job.moderation_reason = None
        await self._db.commit()
        await self._notify_admins_job_waiting(job, "sent a job back for review")
        return JobResponse.from_job(job, include_interview_brief=True, include_contact_info=True)

    async def close_job(self, job_id: UUID, current_user: User) -> JobResponse:
        """Transition a job from ACTIVE to CLOSED.

        Admins can close any job. Employers can only close their own.

        Raises
        ------
            JobNotFoundError: If the job does not exist.
            PermissionDeniedException: If the caller does not own the job and is not admin.
            ValidationException: If the transition is not valid.

        """
        job = await self._repo.get_by_id(job_id)

        # Admins can close any job; employers only their own
        if current_user.role != "ADMIN":
            self._check_ownership(job, current_user)

        self._check_transition(job, JobStatus.CLOSED)
        job = await self._repo.set_status(job, JobStatus.CLOSED)
        await self._db.commit()
        return JobResponse.from_job(job, include_interview_brief=True, include_contact_info=True)

    async def update_job(
        self, job_id: UUID, data: JobUpdateRequest, current_user: User
    ) -> JobResponse:
        """Update a job partially. Only the owning employer can modify it.

        If description, required_skills, or seniority_level change, re-fires
        score_application_task for every active application on this job so
        ai_score stays consistent with the updated job inputs.

        Raises
        ------
            JobNotFoundError: If the job does not exist.
            PermissionDeniedException: If the caller does not own the job.

        """
        job = await self._repo.get_by_id(job_id)

        # Admins can update any job; employers only their own
        if current_user.role != "ADMIN":
            self._check_ownership(job, current_user)

        update_data = data.model_dump(exclude_unset=True)

        # Worked out now, while the job still holds its old values. The private
        # AI interview brief is not public listing content, so changing it alone
        # does not send a live job back for review; admins are told instead (below).
        changed = _changed_fields(job, update_data)
        # Neither the brief nor "publish when approved" is part of the public listing.
        needs_review = bool(changed - {"interview_brief", "publish_when_approved"})
        brief_changed = "interview_brief" in changed

        # REJECTED is a terminal state the employer must explicitly resubmit
        # from (see resubmit_job) — editing no longer silently clears it, so
        # the rejection and its reason stay visible until the employer
        # deliberately asks for another review.
        if (
            current_user.role != "ADMIN"
            and needs_review
            and job.status == JobStatus.ACTIVE.value
            and job.moderation_status == ModerationStatus.APPROVED.value
        ):
            # The admin approved the OLD content, not this edit — pull the
            # job offline and re-queue it for review. The employer must
            # publish again once an admin re-approves. Admin edits skip this
            # since the admin is the one who'd be reviewing it anyway.
            job.status = JobStatus.DRAFT.value
            job.moderation_status = ModerationStatus.PENDING.value
            was_sent_for_review = True
        else:
            was_sent_for_review = False

        # Detect whether any scoring-relevant fields are changing
        scoring_fields = {
            "about_the_role",
            "key_responsibilities",
            "requirements",
            "preferred_certifications",
            "technical_competencies",
            "what_we_offer",
            "required_skills",
            "seniority_level",
        }
        scoring_changed = bool(scoring_fields & update_data.keys())

        job = await self._repo.update(job, data)
        await self._db.commit()

        if was_sent_for_review:
            # A live job was pulled offline by this edit and needs the admins' review again.
            await self._notify_admins_job_waiting(job, "edited a live job, which needs review again")

        if (
            brief_changed
            and not was_sent_for_review
            and current_user.role != "ADMIN"
            and job.status == JobStatus.ACTIVE.value
        ):
            await self._notify_admins_brief_changed(job)

        # Re-generate embedding if embedding-relevant fields changed
        embedding_fields = {
            "about_the_role",
            "key_responsibilities",
            "requirements",
            "preferred_certifications",
            "technical_competencies",
            "what_we_offer",
            "required_skills",
        }
        if bool(embedding_fields & update_data.keys()):
            from app.modules.ai.tasks import generate_job_embedding_task

            generate_job_embedding_task.delay(str(job.id))

        # Re-fire scoring for all applications on this job if inputs changed
        if scoring_changed:
            from app.modules.ai.tasks import score_application_task
            from app.modules.applications.repository import ApplicationRepository

            app_repo = ApplicationRepository(self._db)
            application_ids = await app_repo.get_application_ids_for_job(job_id)
            for app_id in application_ids:
                score_application_task.delay(str(app_id))
            if application_ids:
                logger.info(
                    "update_job: re-queued scoring for %d applications on job %s",
                    len(application_ids),
                    job_id,
                )

        return JobResponse.from_job(job, include_interview_brief=True, include_contact_info=True)

    async def _notify_admins_job_waiting(self, job, what_happened: str) -> None:
        """Tell every admin that a job is waiting for their review.

        Until now nobody was told: a new job just sat as a draft until an admin happened to open
        the Jobs page. In-app only (no email, to protect the daily email quota). Runs after the
        job is committed and never raises, so a notification problem cannot undo a job.
        ``what_happened`` finishes the sentence: "posted a job", "sent a job back for review".
        """
        from app.modules.employer.repository import EmployerRepository
        from app.modules.notifications.repository import NotificationRepository

        try:
            organization = job.employer.organization if job.employer else None
            company = (
                organization.company_name
                if organization and organization.company_name
                else "An employer"
            )
            notification_repo = NotificationRepository(self._db)
            for admin in await EmployerRepository(self._db).list_admin_users():
                await notification_repo.create(
                    recipient_id=admin.id,
                    type="JOB_AWAITING_REVIEW",
                    title=f"{company} {what_happened}: {job.title}",
                    body="It is waiting for review. Open Jobs to approve it or ask for changes.",
                    entity_type="JOB",
                    entity_id=job.id,
                )
            await self._db.commit()
        except Exception:
            logger.warning(
                "Could not tell the admins that job %s is waiting for review",
                job.id,
                exc_info=True,
            )

    async def _notify_admins_brief_changed(self, job) -> None:
        """Tell every admin that a live job's private interview brief changed.

        The brief steers what the AI asks real candidates but does not need a
        review round, so this is the safeguard: admins can look at it. In-app
        only (no email, to protect the daily email quota), and the brief text
        is not copied into the notification. Runs after the edit is committed
        and never raises, so a notification problem cannot undo an edit.
        """
        from app.modules.employer.repository import EmployerRepository
        from app.modules.notifications.repository import NotificationRepository

        try:
            organization = job.employer.organization if job.employer else None
            company = (
                organization.company_name
                if organization and organization.company_name
                else "An employer"
            )
            notification_repo = NotificationRepository(self._db)
            for admin in await EmployerRepository(self._db).list_admin_users():
                await notification_repo.create(
                    recipient_id=admin.id,
                    type="JOB_BRIEF_CHANGED",
                    title=f"{company} changed the interview brief for {job.title}",
                    body="The job stays live. Open it to check the new brief.",
                    entity_type="JOB",
                    entity_id=job.id,
                )
            await self._db.commit()
        except Exception:
            await self._db.rollback()
            logger.exception(
                "update_job: could not notify admins of the brief change on job %s",
                job.id,
            )

    async def get_job_by_id(
        self, job_id: UUID, requesting_user: User | None
    ) -> JobResponse:
        """Return a single job by ID.

        Public for ACTIVE/CLOSED jobs. A DRAFT job (unpublished — including
        one pulled offline for re-review) is only visible to its owning
        employer or an admin; anyone else gets a 404, same as a nonexistent
        job, so a leaked draft URL doesn't even confirm the job exists.
        """
        job = await self._repo.get_by_id(job_id)
        # The owner is the job's creator or anyone in the creator's company (decision D2): a
        # teammate must see the brief and the draft, or the interview screens treat the job as unset.
        is_owner = requesting_user is not None and can_manage_job(requesting_user, job)
        is_admin = requesting_user is not None and requesting_user.role == "ADMIN"
        if job.status == JobStatus.DRAFT.value and not is_owner and not is_admin:
            raise JobNotFoundError()
        response = JobResponse.from_job(job, include_interview_brief=is_owner or is_admin, include_contact_info=is_owner or is_admin)
        if is_owner or is_admin:
            from app.modules.interviews.models import JobInterviewQuestion

            found = await self._db.execute(
                select(JobInterviewQuestion.id).where(JobInterviewQuestion.job_id == job.id).limit(1)
            )
            response.has_interview_questions = found.first() is not None
        return response

    async def delete_job(self, job_id: UUID, current_user: User) -> None:
        """Delete a DRAFT job. Owning employer or admin only.

        Restricted to DRAFT — a job that has ever been published may have
        applications, talent matches, or public visibility tied to it, so it
        must be closed instead of deleted once it leaves DRAFT.

        Raises
        ------
            JobNotFoundError: If the job does not exist.
            PermissionDeniedException: If the caller does not own the job and is not admin.
            ValidationException: If the job is not in DRAFT status.

        """
        job = await self._repo.get_by_id(job_id)

        if current_user.role != "ADMIN":
            self._check_ownership(job, current_user)

        if job.status != JobStatus.DRAFT.value:
            raise ValidationException(
                "Only draft jobs can be deleted — close published jobs instead"
            )

        await self._repo.delete(job)
        await self._db.commit()

    async def list_jobs(
        self,
        filters: JobFilterParams,
        cursor: str | None = None,
        limit: int = 20,
    ) -> JobListResponse:
        """Return paginated active jobs with optional filters. Public endpoint."""
        result = await self._repo.list_active(filters, cursor, limit)
        return JobListResponse(
            items=[JobResponse.from_job(j, include_interview_brief=False, include_contact_info=False) for j in result["items"]],
            next_cursor=result["next_cursor"],
            count=result["count"],
            total=result["total"],
        )

    async def list_employer_jobs(
        self,
        employer: User,
        cursor: str | None = None,
        limit: int = 20,
        search: str | None = None,
        status_filter: str = "active",
    ) -> JobListResponse:
        """Return paginated jobs owned by the authenticated employer."""
        result = await self._repo.list_by_employer(
            employer.id, cursor, limit, search, status_filter
        )
        return JobListResponse(
            items=[JobResponse.from_job(j, include_interview_brief=True, include_contact_info=True) for j in result["items"]],
            next_cursor=result["next_cursor"],
            count=result["count"],
            total=result["total"],
        )

    async def admin_list_jobs(
        self,
        cursor: str | None = None,
        limit: int = 20,
    ) -> JobListResponse:
        """Return all jobs regardless of status. Admin only."""
        result = await self._repo.list_all(cursor, limit)
        return JobListResponse(
            items=[JobResponse.from_job(j, include_interview_brief=True, include_contact_info=True) for j in result["items"]],
            next_cursor=result["next_cursor"],
            count=result["count"],
            total=result["total"],
        )

    # ---------------------------------------------------------------------------
    # Private helpers
    # ---------------------------------------------------------------------------

    @staticmethod
    def _check_ownership(job, current_user: User) -> None:
        """Raise PermissionDeniedException if the user does not own the job."""
        if job.employer_id != current_user.id:
            raise PermissionDeniedException(
                message="You do not have permission to modify this job"
            )

    @staticmethod
    def _check_transition(job, target: JobStatus) -> None:
        """Raise ValidationException if the status transition is not allowed."""
        current = JobStatus(job.status)
        if target not in _VALID_TRANSITIONS.get(current, []):
            raise ValidationException(
                message=f"Cannot transition job from {current.value} to {target.value}"
            )
