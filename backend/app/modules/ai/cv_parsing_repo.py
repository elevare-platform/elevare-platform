"""Data-access layer for CV parsing submissions."""

import uuid
from datetime import date, timedelta

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.exceptions import SubmissionNotFound
from app.core.pagination import paginate_cursor
from app.core.storage import StorageService
from app.modules.ai.enums import CVParsingStatus
from app.modules.ai.models import CVParsingCost, ParsedCVSubmission
from app.modules.ai.schema import SubmissionReviewInfo
from app.modules.users.models import User


class CVParsingRepo:
    """Repository for creating, updating, and querying ParsedCVSubmission records."""

    def __init__(
        self,
        db: AsyncSession,
        storage: StorageService,
    ) -> None:
        """Initialise with a database session and storage service."""
        self._db = db
        self._storage = storage

    async def submit_cv_for_parsing(
        self,
        filename: str,
        uploaded_by_id: uuid.UUID,
        cv_text_hash: str,
        parse_status: CVParsingStatus,
        parsed_data: dict | None = None,
        r2_key: str | None = None,
        contact_email: str | None = None,
        flag_reasons: list[str] | None = None,
    ) -> ParsedCVSubmission:
        """Create a new ParsedCVSubmission record and return it."""
        submission = ParsedCVSubmission(
            uploaded_by=uploaded_by_id,
            filename=filename,
            cv_text_hash=cv_text_hash,
            parse_status=parse_status,
            parsed_data=parsed_data,
            r2_key=r2_key,
            contact_email=contact_email,
            flag_reasons=flag_reasons,
        )
        self._db.add(submission)
        await self._db.flush()
        await self._db.refresh(submission)
        return submission

    async def get_by_id(
        self,
        submission_id: uuid.UUID,
    ) -> ParsedCVSubmission | None:
        """Fetch a submission by its primary key with the uploader relationship loaded."""
        stmt = (
            select(ParsedCVSubmission)
            .options(selectinload(ParsedCVSubmission.uploader))
            .where(ParsedCVSubmission.id == submission_id)
        )
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    async def get_for_review(self, submission_id: uuid.UUID) -> ParsedCVSubmission | None:
        """The submission, locked until the end of the transaction, so two admins reviewing
        the same CV (an edit and an approve, or two approves) take turns."""
        stmt = (
            select(ParsedCVSubmission)
            .options(selectinload(ParsedCVSubmission.uploader))
            .where(ParsedCVSubmission.id == submission_id)
            .with_for_update(of=ParsedCVSubmission)
            .execution_options(populate_existing=True)
        )
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    async def review_info_for(
        self, submission_ids: list[uuid.UUID]
    ) -> dict[uuid.UUID, SubmissionReviewInfo]:
        """For each submission: its talent pool CV (one still in the pool first), and whether
        it is a candidate's own CV. Two queries for a whole page, not two per row."""
        from app.modules.candidates.models import CandidateCvs
        from app.modules.talent_pool.enums import TalentPoolStatus
        from app.modules.talent_pool.models import TalentPoolProfiles

        info = {sid: SubmissionReviewInfo() for sid in submission_ids}
        if not submission_ids:
            return info

        pool_rows = await self._db.execute(
            select(
                TalentPoolProfiles.parsed_submission_id,
                TalentPoolProfiles.id,
                TalentPoolProfiles.status,
            )
            .where(TalentPoolProfiles.parsed_submission_id.in_(submission_ids))
            .order_by(TalentPoolProfiles.created_at, TalentPoolProfiles.id)
        )
        for submission_id, profile_id, status in pool_rows.all():
            entry = info[submission_id]
            archived = status == TalentPoolStatus.ARCHIVED.value
            # Keep the first one still in the pool; an archived one only when there is no other.
            if entry.talent_pool_profile_id is None or (entry.removed_from_pool and not archived):
                entry.talent_pool_profile_id = profile_id
                entry.removed_from_pool = archived

        owned = await self._db.execute(
            select(CandidateCvs.submission_id)
            .where(CandidateCvs.submission_id.in_(submission_ids))
            .distinct()
        )
        for (submission_id,) in owned.all():
            info[submission_id].candidate_owned = True
        return info

    async def get_with_r2_key_by_hash(
        self,
        cv_text_hash: str,
    ) -> ParsedCVSubmission | None:
        """Return the most recent successfully parsed submission for a given hash, or None.

        Only matches COMPLETED or FLAGGED submissions — failed or pending ones
        should not block a re-parse attempt.
        """
        stmt = (
            select(ParsedCVSubmission)
            .where(
                ParsedCVSubmission.cv_text_hash == cv_text_hash,
                ParsedCVSubmission.r2_key.is_not(None),
                ParsedCVSubmission.parse_status.in_(
                    [
                        CVParsingStatus.COMPLETED.value,
                        CVParsingStatus.FLAGGED.value,
                    ]
                ),
            )
            .order_by(ParsedCVSubmission.created_at.desc())
            .limit(1)
        )
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    async def update(
        self,
        submission_id: uuid.UUID,
        data: dict,
    ) -> ParsedCVSubmission:
        """Apply a partial update dict to a submission and return the updated record."""
        submission = await self.get_by_id(submission_id)
        if not submission:
            raise SubmissionNotFound()

        for key, value in data.items():
            setattr(submission, key, value)

        self._db.add(submission)
        await self._db.flush()
        await self._db.refresh(submission)
        return submission

    async def list_submission(
        self,
        requesting_user: User,
        status: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> dict:
        """Return paginated submissions — employers see only their own."""
        from app.modules.users.enums import UserRole

        stmt = select(ParsedCVSubmission).options(
            selectinload(ParsedCVSubmission.uploader)
        )

        # Employers only see their own submissions
        if requesting_user.role == UserRole.EMPLOYER.value:
            stmt = stmt.where(ParsedCVSubmission.uploaded_by == requesting_user.id)

        if status:
            stmt = stmt.where(ParsedCVSubmission.parse_status == status)

        return await paginate_cursor(stmt, self._db, cursor=cursor, limit=limit)

    async def get_monthly_cost_summary(self):
        """Return aggregated total cost and call count for the current calendar month."""
        result = await self._db.execute(
            select(
                func.sum(CVParsingCost.cost_usd).label("total_cost"),
                func.count(CVParsingCost.id).label("total_calls"),
            ).where(
                func.date_trunc("month", CVParsingCost.created_at)
                == func.date_trunc("month", func.now())
            )
        )
        return result.one()

    async def get_cost_trend(self, from_date: date | None, to_date: date | None):
        """Return per-month cost/call totals, optionally bounded by
        [from_date, to_date] (inclusive on both ends)."""
        month_col = func.date_trunc("month", CVParsingCost.created_at)
        stmt = (
            select(
                month_col.label("month"),
                func.sum(CVParsingCost.cost_usd).label("total_cost"),
                func.count(CVParsingCost.id).label("total_calls"),
            )
            .group_by(month_col)
            .order_by(month_col)
        )
        if from_date:
            stmt = stmt.where(CVParsingCost.created_at >= from_date)
        if to_date:
            stmt = stmt.where(CVParsingCost.created_at < to_date + timedelta(days=1))
        result = await self._db.execute(stmt)
        return result.all()
