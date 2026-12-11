"""Business logic for the interview list."""

from __future__ import annotations

import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    JobNotFoundError,
    NotFoundException,
    PermissionDeniedException,
)
from app.core.ownership import owns_pool_cv
from app.modules.interview_list.repository import InterviewListRepository
from app.modules.interview_list.schemas import (
    InterviewListEntryResponse,
    InterviewListIdsResponse,
    InterviewListResponse,
)
from app.modules.talent_pool.enums import SourceType


class InterviewListService:
    """Orchestrates adding/removing candidates from a job's interview list."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db
        self._repo = InterviewListRepository(db)

    async def _verify_job_ownership(self, employer_id: uuid.UUID, job_id: uuid.UUID):
        from app.modules.jobs.repository import JobRepository

        job = await JobRepository(self._db).get_by_id(job_id)
        if not job:
            raise JobNotFoundError()
        if job.employer_id != employer_id:
            raise PermissionDeniedException("You do not own this job")
        return job

    async def _resolve_talent_pool_profile_id(
        self,
        talent_pool_profile_id: uuid.UUID | None,
        candidate_profile_id: uuid.UUID | None,
    ) -> uuid.UUID:
        if talent_pool_profile_id:
            return talent_pool_profile_id

        from app.modules.talent_pool.repository import TalentPoolRepository

        profile = await TalentPoolRepository(self._db).get_by_candidate_profile_id(
            candidate_profile_id
        )
        if not profile:
            raise NotFoundException("Candidate profile not found")
        return profile.id

    async def add(
        self,
        employer_id: uuid.UUID,
        job_id: uuid.UUID,
        talent_pool_profile_id: uuid.UUID | None,
        candidate_profile_id: uuid.UUID | None,
        note: str | None,
    ) -> uuid.UUID:
        """Add a candidate to a job's interview list. Commits.

        If the job has an AI video interview configured, this is also the
        invite trigger — being added here is what grants interview access
        (see Interview model docstring), regardless of whether the
        candidate has an Elevare account or ever submitted an Application.

        Returns the resolved ``talent_pool_profile_id`` — callers that only
        had a ``candidate_profile_id`` on hand need this to then call the
        send-invite endpoint, which is keyed on talent_pool_profile_id.
        """
        await self._verify_job_ownership(employer_id, job_id)
        resolved_id = await self._resolve_talent_pool_profile_id(
            talent_pool_profile_id, candidate_profile_id
        )
        await self._repo.add(employer_id, resolved_id, job_id, note)
        await self._db.commit()

        return resolved_id

    async def remove(
        self,
        employer_id: uuid.UUID,
        job_id: uuid.UUID,
        talent_pool_profile_id: uuid.UUID | None,
        candidate_profile_id: uuid.UUID | None = None,
    ) -> None:
        """Remove a candidate from a job's interview list. Commits."""
        resolved_id = await self._resolve_talent_pool_profile_id(
            talent_pool_profile_id, candidate_profile_id
        )
        removed = await self._repo.remove(employer_id, resolved_id, job_id)
        await self._db.commit()
        if not removed:
            raise NotFoundException("This candidate isn't on this job's interview list")

    async def list_ids(
        self, employer_id: uuid.UUID, job_id: uuid.UUID
    ) -> InterviewListIdsResponse:
        ids = await self._repo.list_ids(employer_id, job_id)
        candidate_profile_ids = await self._repo.list_candidate_profile_ids(
            employer_id, job_id
        )
        return InterviewListIdsResponse(
            talent_pool_profile_ids=ids,
            candidate_profile_ids=candidate_profile_ids,
        )

    async def list_for_job(
        self, employer_id: uuid.UUID, job_id: uuid.UUID, *, admin: bool = False
    ) -> InterviewListResponse:
        """Return the interview list for one job, enriched for display.

        ``admin`` is an Elevare administrator looking at a job of any account: every entry on the
        job is listed whoever added it, ``employer_id`` is the job's owner (so names and CV access
        read as they do for the owner), and each scored interview carries the score shown for it
        (the reviewed one, if an admin reviewed it) so the right candidate can be opened."""
        from app.modules.interviews.repository import InterviewRepository
        from app.modules.talent_pool.service import resolve_match_display_fields

        entries = await self._repo.list_for_job(None if admin else employer_id, job_id)

        from app.modules.introductions.repository import IntroductionRepository

        intro_repo = IntroductionRepository(self._db)
        interview_repo = InterviewRepository(self._db)
        profile_ids = [entry.talent_pool_profile_id for entry in entries]
        interview_statuses = await interview_repo.list_statuses_for_job(job_id, profile_ids)
        unfinished = await interview_repo.list_unfinished_failures_for_job(job_id, profile_ids)
        shown_scores = await interview_repo.shown_scores_for_job(job_id, profile_ids) if admin else {}
        # Whose company a CV belongs to, and a colleague's accepted introduction, count (D2).
        from app.modules.users.models import User

        viewer = await self._db.get(User, employer_id)

        items = []
        for entry in entries:
            profile = entry.talent_pool_profile
            fields = await resolve_match_display_fields(self._db, profile, employer_id)

            email_only = (
                profile.source == SourceType.INTERVIEW_INVITE.value
                and profile.candidate_profile_id is None
                and profile.parsed_submission_id is None
            )
            if profile.candidate_profile_id:
                ownership = "self_registered"
                has_cv_access = True
            elif viewer is not None and owns_pool_cv(viewer, profile):
                ownership = "own_sourced"
                has_cv_access = True
            else:
                ownership = "admin_sourced"
                has_cv_access = await intro_repo.has_accepted_introduction(
                    employer_id=employer_id,
                    talent_pool_profile_id=profile.id,
                    organization_id=viewer.organization_id if viewer is not None else None,
                )

            items.append(
                InterviewListEntryResponse(
                    id=entry.id,
                    job_id=entry.job_id,
                    talent_pool_profile_id=profile.id,
                    candidate_profile_id=profile.candidate_profile_id,
                    ownership=ownership,
                    has_cv_access=has_cv_access,
                    email_only=email_only,
                    candidate_name=profile.override_email if email_only else fields["name"],
                    name_overridden=fields["name_overridden"] and not email_only,
                    current_title=fields["current_title"],
                    location=fields["location"],
                    years_of_experience=fields["years_of_experience"],
                    skills=fields["skills"] or [],
                    note=entry.note,
                    added_at=entry.created_at,
                    interview_status=interview_statuses.get(profile.id),
                    interview_score=shown_scores.get(profile.id, (None, False))[0],
                    interview_reviewed=shown_scores.get(profile.id, (None, False))[1],
                    interview_failure=(
                        "NEVER_FINISHED"
                        if profile.id in unfinished
                        else "SCORING_FAILED"
                        if interview_statuses.get(profile.id) == "FAILED"
                        else None
                    ),
                )
            )

        return InterviewListResponse(items=items, total=len(items))
