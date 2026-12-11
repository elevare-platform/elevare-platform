"""Data-access layer for the interview list."""

from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.modules.candidates.models import CandidateProfile
from app.modules.interview_list.models import InterviewListEntry
from app.modules.talent_pool.models import TalentPoolProfiles


def _first_per_profile(entries: list[InterviewListEntry]) -> list[InterviewListEntry]:
    """One entry per candidate, keeping the first in the given order. Before the list belonged
    to the company (D2, 2026-12-11), two colleagues could each add the same candidate, so a job
    can hold the same person twice under different ``employer_id``s."""
    seen: set[uuid.UUID] = set()
    kept = []
    for entry in entries:
        if entry.talent_pool_profile_id not in seen:
            seen.add(entry.talent_pool_profile_id)
            kept.append(entry)
    return kept


class InterviewListRepository:
    """Handles database operations for :class:`InterviewListEntry`.

    A job's interview list belongs to the job, so to the company that owns it (D2): every
    method here is keyed on the job, and ``employer_id`` on an entry only records who added
    it. Callers check that the user may manage the job (``can_manage_job``) first.
    """

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def get(
        self,
        talent_pool_profile_id: uuid.UUID,
        job_id: uuid.UUID,
    ) -> InterviewListEntry | None:
        """The candidate's entry on this job's list (the earliest, if two colleagues added
        them before the list was shared)."""
        result = await self._db.execute(
            select(InterviewListEntry)
            .where(
                InterviewListEntry.talent_pool_profile_id == talent_pool_profile_id,
                InterviewListEntry.job_id == job_id,
            )
            .order_by(InterviewListEntry.created_at.asc(), InterviewListEntry.id)
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def add(
        self,
        employer_id: uuid.UUID,
        talent_pool_profile_id: uuid.UUID,
        job_id: uuid.UUID,
        note: str | None,
    ) -> InterviewListEntry:
        """Add a candidate to a job's interview list, or update the note if already added (by
        anyone in the company). ``employer_id`` is who adds them."""
        # Hold the candidate's pool row until the commit, so two colleagues adding the same
        # person at the same moment cannot both make an entry.
        await self._db.execute(
            select(TalentPoolProfiles.id)
            .where(TalentPoolProfiles.id == talent_pool_profile_id)
            .with_for_update()
        )
        existing = await self.get(talent_pool_profile_id, job_id)
        if existing:
            if note is not None:
                existing.note = note
                await self._db.flush()
            return existing

        entry = InterviewListEntry(
            employer_id=employer_id,
            talent_pool_profile_id=talent_pool_profile_id,
            job_id=job_id,
            note=note,
        )
        self._db.add(entry)
        await self._db.flush()
        return entry

    async def remove(
        self,
        talent_pool_profile_id: uuid.UUID,
        job_id: uuid.UUID,
    ) -> bool:
        """Take the candidate off the job's list, whoever added them (every copy, if two
        colleagues added them before the list was shared)."""
        result = await self._db.execute(
            select(InterviewListEntry).where(
                InterviewListEntry.talent_pool_profile_id == talent_pool_profile_id,
                InterviewListEntry.job_id == job_id,
            )
        )
        entries = list(result.scalars().all())
        for entry in entries:
            await self._db.delete(entry)
        await self._db.flush()
        return bool(entries)

    async def list_ids(self, job_id: uuid.UUID) -> list[uuid.UUID]:
        result = await self._db.execute(
            select(InterviewListEntry.talent_pool_profile_id)
            .where(InterviewListEntry.job_id == job_id)
            .distinct()
        )
        return [row[0] for row in result.all()]

    async def list_candidate_profile_ids(self, job_id: uuid.UUID) -> list[uuid.UUID]:
        result = await self._db.execute(
            select(TalentPoolProfiles.candidate_profile_id)
            .join(
                InterviewListEntry,
                InterviewListEntry.talent_pool_profile_id == TalentPoolProfiles.id,
            )
            .where(
                InterviewListEntry.job_id == job_id,
                TalentPoolProfiles.candidate_profile_id.is_not(None),
            )
            .distinct()
        )
        return [row[0] for row in result.all()]

    async def is_profile_invited(
        self, job_id: uuid.UUID, talent_pool_profile_id: uuid.UUID
    ) -> bool:
        """Return True if this talent pool profile is currently on this
        job's interview list — unlike is_candidate_invited, needs no
        candidate_profile_id, so it also works for sourced/parsed-only
        profiles with no Elevare account. No employer_id filter needed —
        an entry can only exist under the job's real owner, since add()
        verifies job ownership before insert."""
        result = await self._db.execute(
            select(InterviewListEntry.id).where(
                InterviewListEntry.job_id == job_id,
                InterviewListEntry.talent_pool_profile_id == talent_pool_profile_id,
            )
        )
        return result.scalar_one_or_none() is not None

    async def is_candidate_invited(
        self, job_id: uuid.UUID, candidate_profile_id: uuid.UUID
    ) -> bool:
        """Return True if this candidate has been added to this job's interview list.

        No employer_id filter needed — an entry can only exist for the
        job's actual owner, since ``add()`` verifies job ownership before
        insert.
        """
        result = await self._db.execute(
            select(InterviewListEntry.id)
            .join(
                TalentPoolProfiles,
                InterviewListEntry.talent_pool_profile_id == TalentPoolProfiles.id,
            )
            .where(
                InterviewListEntry.job_id == job_id,
                TalentPoolProfiles.candidate_profile_id == candidate_profile_id,
            )
        )
        return result.scalar_one_or_none() is not None

    async def list_invited_job_ids(
        self, candidate_profile_id: uuid.UUID
    ) -> set[uuid.UUID]:
        """Return every job_id this candidate has been added to the interview list for."""
        result = await self._db.execute(
            select(InterviewListEntry.job_id)
            .join(
                TalentPoolProfiles,
                InterviewListEntry.talent_pool_profile_id == TalentPoolProfiles.id,
            )
            .where(TalentPoolProfiles.candidate_profile_id == candidate_profile_id)
        )
        return {row[0] for row in result.all()}

    async def list_all_for_job(self, job_id: uuid.UUID) -> list[InterviewListEntry]:
        """Every entry on a job's interview list, whoever added it.

        For callers that have already established the caller may manage the
        job. One entry per candidate (the earliest), so a bulk send never
        invites the same person twice.
        """
        result = await self._db.execute(
            select(InterviewListEntry)
            .where(InterviewListEntry.job_id == job_id)
            .options(
                selectinload(InterviewListEntry.talent_pool_profile)
                .selectinload(TalentPoolProfiles.candidate_profile)
                .selectinload(CandidateProfile.user),
                selectinload(InterviewListEntry.talent_pool_profile).selectinload(
                    TalentPoolProfiles.parsed_submission
                ),
            )
            # Oldest first, so a bulk send that hits a daily cap invites the
            # candidates who were added first.
            .order_by(InterviewListEntry.created_at.asc(), InterviewListEntry.id)
        )
        return _first_per_profile(list(result.scalars().all()))

    async def list_for_job(self, job_id: uuid.UUID) -> list[InterviewListEntry]:
        """One job's interview list, whoever in the company (or an admin) added each candidate,
        newest first, one entry per candidate."""
        return list(reversed(await self.list_all_for_job(job_id)))
