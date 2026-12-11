"""Data-access layer for introduction requests."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.modules.introductions.enums import IntroductionStatus
from app.modules.introductions.models import IntroductionRequest, RoleNotification


def made_by_company(model, employer_id: uuid.UUID, organization_id: uuid.UUID | None):
    """SQL: the request or notification (``model`` is ``IntroductionRequest`` or
    ``RoleNotification``) is this employer's company's. Both belong to the company (D2,
    docs/08_DECISIONS.md 2026-12-10): a colleague's accepted introduction opens the CV for
    everyone, a colleague's request or notification is not sent and paid for twice, and they
    stay with the company when the member who made them leaves.

    The same rule as ``talent_pool.repository.owned_by``: a row stamped with a company belongs
    to that company only; an unstamped row (a member removed before p22_0051) to its maker."""
    mine = and_(model.organization_id.is_(None), model.employer_id == employer_id)
    if organization_id is None:
        return mine
    return or_(mine, model.organization_id == organization_id)


class IntroductionRepository:
    """Queries and mutations for introduction_requests."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def create(
        self,
        employer_id: uuid.UUID,
        job_id: uuid.UUID,
        talent_pool_profile_id: uuid.UUID,
        token: str,
        expires_at: datetime,
        organization_id: uuid.UUID | None,
        intro_id: uuid.UUID | None = None,
    ) -> IntroductionRequest:
        """Create a new PENDING introduction request. Does NOT commit.

        ``organization_id`` is the requester's company (``app.core.ownership.pool_cv_company``).
        ``intro_id`` lets the caller choose the request's id up front (so a credit
        charge can be recorded against it); left out, one is generated as usual.
        """
        row = IntroductionRequest(
            employer_id=employer_id,
            organization_id=organization_id,
            job_id=job_id,
            talent_pool_profile_id=talent_pool_profile_id,
            status=IntroductionStatus.PENDING.value,
            token=token,
            expires_at=expires_at,
            **({"id": intro_id} if intro_id is not None else {}),
        )
        self._db.add(row)
        await self._db.flush()
        return row

    async def has_accepted_introduction(
        self,
        *,
        employer_id: uuid.UUID,
        talent_pool_profile_id: uuid.UUID,
        organization_id: uuid.UUID | None,
    ) -> bool:
        """Has this employer, or anyone in their company, ever had an introduction to this
        candidate accepted, from any job — an acceptance is the candidate agreeing to be
        introduced to the company, not to one specific posting or one colleague.

        Shared by every surface that needs to decide "show View CV or show
        Request Introduction" for a sourced candidate: Candidate Search,
        Talent Pool, and a job's Interview List.
        """
        result = await self._db.execute(
            select(IntroductionRequest.id)
            .where(
                made_by_company(IntroductionRequest, employer_id, organization_id),
                IntroductionRequest.talent_pool_profile_id == talent_pool_profile_id,
                IntroductionRequest.status == IntroductionStatus.ACCEPTED.value,
            )
            .limit(1)
        )
        return result.scalar_one_or_none() is not None

    async def get_by_token(self, token: str) -> IntroductionRequest | None:
        """Fetch by token with lazy expiry — flips PENDING→EXPIRED if past expires_at.

        Does NOT commit. Caller must commit if status was changed.
        """
        stmt = (
            select(IntroductionRequest)
            .where(IntroductionRequest.token == token)
            .options(selectinload(IntroductionRequest.employer))
        )
        result = await self._db.execute(stmt)
        row = result.scalar_one_or_none()
        if row is None:
            return None

        if (
            row.status == IntroductionStatus.PENDING.value
            and row.expires_at < datetime.now(UTC)
        ):
            row.status = IntroductionStatus.EXPIRED.value
            await self._db.flush()

        return row

    async def get_by_id(self, intro_id: uuid.UUID) -> IntroductionRequest | None:
        """Fetch by primary key with lazy expiry, same rules as get_by_token.

        Used by admin accept/decline (authenticated action, not a magic-link
        click) — Does NOT commit. Caller must commit if status changed.
        """
        stmt = (
            select(IntroductionRequest)
            .where(IntroductionRequest.id == intro_id)
            .options(
                selectinload(IntroductionRequest.employer),
                selectinload(IntroductionRequest.job),
            )
        )
        result = await self._db.execute(stmt)
        row = result.scalar_one_or_none()
        if row is None:
            return None

        if (
            row.status == IntroductionStatus.PENDING.value
            and row.expires_at < datetime.now(UTC)
        ):
            row.status = IntroductionStatus.EXPIRED.value
            await self._db.flush()

        return row

    async def list_for_admin(self, admin_id: uuid.UUID) -> list[IntroductionRequest]:
        """Return introduction requests for profiles this admin sourced.

        These are the requests routed to this admin's ops queue. Eager-loads
        the same relationships as list_for_employer so the service can build
        an enriched response without extra queries.
        """
        from app.modules.candidates.models import CandidateProfile
        from app.modules.talent_pool.models import TalentPoolProfiles

        stmt = (
            select(IntroductionRequest)
            .join(
                TalentPoolProfiles,
                IntroductionRequest.talent_pool_profile_id == TalentPoolProfiles.id,
            )
            .where(TalentPoolProfiles.added_by == admin_id)
            .where(TalentPoolProfiles.candidate_profile_id.is_(None))
            .order_by(IntroductionRequest.created_at.desc())
            .options(
                selectinload(IntroductionRequest.job),
                selectinload(IntroductionRequest.employer),
                selectinload(IntroductionRequest.talent_pool_profile)
                .selectinload(TalentPoolProfiles.candidate_profile)
                .selectinload(CandidateProfile.user),
                selectinload(IntroductionRequest.talent_pool_profile).selectinload(
                    TalentPoolProfiles.parsed_submission
                ),
            )
        )
        result = await self._db.execute(stmt)
        return list(result.scalars().unique().all())

    async def list_for_candidate(
        self, candidate_profile_id: uuid.UUID
    ) -> list[IntroductionRequest]:
        """Return introduction requests made to a specific self-registered candidate."""
        from app.modules.talent_pool.models import TalentPoolProfiles

        stmt = (
            select(IntroductionRequest)
            .join(
                TalentPoolProfiles,
                IntroductionRequest.talent_pool_profile_id == TalentPoolProfiles.id,
            )
            .where(TalentPoolProfiles.candidate_profile_id == candidate_profile_id)
            .order_by(IntroductionRequest.created_at.desc())
            .options(
                selectinload(IntroductionRequest.job),
                selectinload(IntroductionRequest.employer),
            )
        )
        result = await self._db.execute(stmt)
        return list(result.scalars().unique().all())

    async def get_pending_for_profile(
        self,
        employer_id: uuid.UUID,
        talent_pool_profile_id: uuid.UUID,
        job_id: uuid.UUID,
        organization_id: uuid.UUID | None,
    ) -> IntroductionRequest | None:
        """Return an active PENDING request for this profile+job made by this employer or a
        colleague, if any."""
        stmt = (
            select(IntroductionRequest)
            .where(
                made_by_company(IntroductionRequest, employer_id, organization_id),
                IntroductionRequest.talent_pool_profile_id == talent_pool_profile_id,
                IntroductionRequest.job_id == job_id,
                IntroductionRequest.status == IntroductionStatus.PENDING.value,
            )
            .limit(1)
        )
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    async def list_for_employer(
        self, employer_id: uuid.UUID
    ) -> tuple[list[IntroductionRequest], list[IntroductionRequest]]:
        """Return (all requests, newly-expired requests) for an employer.

        Lazily flips stale PENDING rows to EXPIRED. The second element lets
        the caller refund credits exactly once per row — a row only appears
        there the one time its expiry is first detected, never on repeat
        calls once it's already EXPIRED.

        Eager-loads job + talent_pool_profile (+ its candidate_profile/user
        and parsed_submission) so callers can build enriched responses
        without extra queries.
        """
        from app.modules.candidates.models import CandidateProfile
        from app.modules.talent_pool.models import TalentPoolProfiles

        stmt = (
            select(IntroductionRequest)
            .where(IntroductionRequest.employer_id == employer_id)
            .order_by(IntroductionRequest.created_at.desc())
            .options(
                selectinload(IntroductionRequest.job),
                selectinload(IntroductionRequest.talent_pool_profile)
                .selectinload(TalentPoolProfiles.candidate_profile)
                .selectinload(CandidateProfile.user),
                selectinload(IntroductionRequest.talent_pool_profile).selectinload(
                    TalentPoolProfiles.parsed_submission
                ),
            )
        )
        result = await self._db.execute(stmt)
        rows = list(result.scalars().unique().all())

        now = datetime.now(UTC)
        newly_expired = []
        for row in rows:
            if row.status == IntroductionStatus.PENDING.value and row.expires_at < now:
                row.status = IntroductionStatus.EXPIRED.value
                newly_expired.append(row)
                await self._db.flush()

        return rows, newly_expired

    async def mark_accepted(self, row: IntroductionRequest) -> IntroductionRequest:
        """Mark a request ACCEPTED. Does NOT commit."""
        row.status = IntroductionStatus.ACCEPTED.value
        row.responded_at = datetime.now(UTC)
        await self._db.flush()
        return row

    async def mark_declined(self, row: IntroductionRequest) -> IntroductionRequest:
        """Mark a request DECLINED. Does NOT commit."""
        row.status = IntroductionStatus.DECLINED.value
        row.responded_at = datetime.now(UTC)
        await self._db.flush()
        return row

    async def get_role_notification(
        self,
        employer_id: uuid.UUID,
        job_id: uuid.UUID,
        talent_pool_profile_id: uuid.UUID,
        organization_id: uuid.UUID | None,
    ) -> RoleNotification | None:
        """Return the existing notification for this job+profile sent by this employer or a
        colleague, if any (the candidate is told about a role once, not once per colleague)."""
        stmt = (
            select(RoleNotification)
            .where(
                made_by_company(RoleNotification, employer_id, organization_id),
                RoleNotification.job_id == job_id,
                RoleNotification.talent_pool_profile_id == talent_pool_profile_id,
            )
            .order_by(RoleNotification.created_at)
            .limit(1)
        )
        result = await self._db.execute(stmt)
        return result.scalar_one_or_none()

    async def create_role_notification(
        self,
        employer_id: uuid.UUID,
        job_id: uuid.UUID,
        talent_pool_profile_id: uuid.UUID,
        organization_id: uuid.UUID | None,
    ) -> RoleNotification:
        """Record that this candidate was notified about this role. Does NOT commit."""
        row = RoleNotification(
            employer_id=employer_id,
            organization_id=organization_id,
            job_id=job_id,
            talent_pool_profile_id=talent_pool_profile_id,
        )
        self._db.add(row)
        await self._db.flush()
        return row
