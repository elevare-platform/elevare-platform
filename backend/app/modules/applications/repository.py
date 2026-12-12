"""Data-access layer for job applications."""

import uuid
from datetime import datetime

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.pagination import paginate_cursor
from app.modules.applications.enums import ApplicationStatus
from app.modules.applications.models import Application
from app.modules.applications.schema import ApplicationFilters
from app.modules.candidates.models import CandidateCvs
from app.modules.jobs.models import Job
from app.modules.users.models import User


class ApplicationRepository:
    """Data-access layer for :class:`Application` records."""

    def __init__(self, db: AsyncSession) -> None:
        """Initialise the repository with an async database session."""
        self._db = db

    def _base_options(self):
        """Eager-load relationships needed to build ApplicationResponse."""
        return [
            # job → employer (User) → organization (company name, logo)
            selectinload(Application.job)
            .selectinload(Job.employer)
            .selectinload(User.organization),
            # candidate (User) → candidate_profile (location, experience)
            selectinload(Application.candidate).selectinload(User.candidate_profile),
        ]

    async def get_by_id(
        self, application_id: uuid.UUID, *, reload: bool = False
    ) -> Application | None:
        """Fetch an application by its primary key with all relationships eager-loaded.

        reload=True loads it again even if this session already holds a copy (for example one
        a refresh left without its relationships)."""
        stmt = (
            select(Application)
            .where(Application.id == application_id)
            .options(*self._base_options())
        )
        if reload:
            stmt = stmt.execution_options(populate_existing=True)
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    async def create(
        self,
        candidate_id: uuid.UUID,
        job_id: uuid.UUID,
        cv_id: uuid.UUID | None,
        cover_letter: str | None,
    ) -> Application:
        """Persist a new application record and return it."""
        application = Application(
            candidate_id=candidate_id,
            job_id=job_id,
            cv_id=cv_id,
            cover_letter=cover_letter,
            status=ApplicationStatus.SUBMITTED.value,
        )
        self._db.add(application)
        await self._db.flush()
        await self._db.refresh(application)
        return application

    async def count_for_job(self, job_id: uuid.UUID) -> int:
        """How many applications the job has received, withdrawn ones included (each one
        was a place taken, and may have cost an AI score)."""
        stmt = select(func.count(Application.id)).where(Application.job_id == job_id)
        return (await self._db.execute(stmt)).scalar_one()

    async def has_applied(
        self, candidate_id: uuid.UUID, job_id: uuid.UUID
    ) -> Application | None:
        """Return the existing application row or None — used as a bool check."""
        stmt = select(Application).where(
            and_(
                Application.candidate_id == candidate_id,
                Application.job_id == job_id,
            )
        )
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    async def has_applied_batch(
        self, candidate_id: uuid.UUID, job_ids: list[uuid.UUID]
    ) -> set[uuid.UUID]:
        """Return the set of job_ids from the given list that the candidate has applied to."""
        if not job_ids:
            return set()
        stmt = select(Application.job_id).where(
            and_(
                Application.candidate_id == candidate_id,
                Application.job_id.in_(job_ids),
            )
        )
        result = await self._db.execute(stmt)
        return {row[0] for row in result.fetchall()}

    async def update(self, application_id: uuid.UUID, data: dict) -> Application:
        """Apply a partial update dict to an application and return the updated record."""
        application = await self.get_by_id(application_id)
        for key, value in data.items():
            setattr(application, key, value)
        await self._db.flush()
        await self._db.refresh(application)
        return application

    async def get_all_applications_by_candidate(
        self,
        candidate_id: uuid.UUID,
        filters: ApplicationFilters,
        cursor: str | None = None,
        limit: int = 20,
    ):
        """Return a paginated cursor result of all applications for a candidate."""
        stmt = (
            select(Application)
            .where(Application.candidate_id == candidate_id)
            .options(*self._base_options())
            .order_by(Application.created_at.desc())
        )

        if filters and filters.status:
            stmt = stmt.where(Application.status == filters.status.value)

        return await paginate_cursor(stmt, self._db, cursor, limit)

    async def get_application_ids_for_job(self, job_id: uuid.UUID) -> list[uuid.UUID]:
        """Return all application IDs for a given job. Used to re-fire scoring tasks."""
        stmt = select(Application.id).where(Application.job_id == job_id)
        result = await self._db.execute(stmt)
        return [row[0] for row in result.fetchall()]

    async def get_user_ids_for_job(self, job_id: uuid.UUID) -> list[uuid.UUID]:
        """Return all candidate IDs for a given job."""
        stmt = select(Application.candidate_id).where(Application.job_id == job_id)
        result = await self._db.execute(stmt)
        return [row[0] for row in result.fetchall()]

    async def get_job_applicants(
        self,
        job_id: uuid.UUID,
        filters: ApplicationFilters,
        cursor: str | None = None,
        limit: int = 20,
        unseen_for: uuid.UUID | None = None,
        unseen_since: datetime | None = None,
    ):
        """Return a paginated cursor result of applicants for a specific job.

        ``unseen_for`` and ``unseen_since`` (an employer and the moment they first used the "new"
        markers) keep only the applications made after that moment that the employer has not
        opened."""
        sort_by_ai_score = bool(filters and filters.sort == "ai_score")

        stmt = (
            select(Application)
            .where(Application.job_id == job_id)
            .options(
                selectinload(Application.job)
                .selectinload(Job.employer)
                .selectinload(User.organization),
                selectinload(Application.candidate).selectinload(
                    User.candidate_profile
                ),
                selectinload(Application.cv).selectinload(CandidateCvs.submission),
            )
        )

        if filters and filters.status:
            stmt = stmt.where(Application.status == filters.status.value)
        if unseen_for is not None and unseen_since is not None:
            stmt = self._only_unseen(stmt, unseen_for, unseen_since)

        return await paginate_cursor(
            stmt,
            self._db,
            cursor,
            limit,
            sort_column="ai_score" if sort_by_ai_score else None,
        )

    @staticmethod
    def _only_unseen(stmt, employer_id: uuid.UUID, baseline: datetime):
        """Keep the applications made after ``baseline`` that ``employer_id`` has not opened."""
        from sqlalchemy import exists

        from app.modules.seen.models import ApplicationView

        opened = exists().where(
            ApplicationView.application_id == Application.id,
            ApplicationView.employer_id == employer_id,
        )
        return stmt.where(Application.created_at > baseline).where(~opened)

    async def count_unseen_for_job(
        self, job_id: uuid.UUID, employer_id: uuid.UUID, baseline: datetime
    ) -> int:
        """How many of a job's applications the employer has not opened, made after ``baseline``."""
        stmt = self._only_unseen(
            select(func.count()).select_from(Application).where(Application.job_id == job_id),
            employer_id,
            baseline,
        )
        return (await self._db.execute(stmt)).scalar_one()
