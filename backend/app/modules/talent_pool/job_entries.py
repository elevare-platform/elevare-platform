"""Plan 5B step 1b: keep ``talent_pool_job_entries`` in step with the old per-CV columns.

A pool CV still has one score slot and one status slot on ``talent_pool_profiles``; those stay
the source every screen reads until step 2. Here every write that changes them, or puts the CV
on a job, also writes the entry for the job the CV is on (``sourced_for_job_id``), in the same
transaction, so the entries are complete when the readers switch:

* status: new / shortlisted / archived are copied; promoted_pending / promoted stay on the CV
  (decision of 2026-12-10) and leave the entry's status as it was.
* score: copied only when it is the score for THIS job: the stored hash equals this job's
  current inputs, or (a failure, which stores no hash) the caller says it just stored that
  result for this job (``result_for_job_id``). A score a CV got against another job (Talent
  Matches "score this profile") is never copied onto its own job's entry.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.talent_pool.enums import TalentPoolStatus
from app.modules.talent_pool.models import TalentPoolJobEntry, TalentPoolProfiles

PER_JOB_STATUSES = frozenset(
    {
        TalentPoolStatus.NEW.value,
        TalentPoolStatus.SHORTLISTED.value,
        TalentPoolStatus.ARCHIVED.value,
    }
)
SCORE_FIELDS = (
    "ai_score",
    "ai_strengths",
    "ai_weaknesses",
    "ai_fit_summary",
    "ai_score_job_hash",
    "ai_score_cv_hash",
    "ai_score_failure",
    "ai_score_computed_at",
)
_CONSTRAINT = "uq_talent_pool_job_entries_job_profile"


async def _score_is_for(
    db: AsyncSession,
    profile: TalentPoolProfiles,
    job_id: uuid.UUID,
    result_for_job_id: uuid.UUID | None,
) -> bool:
    """Whether the score columns on ``profile`` are its score for ``job_id``.

    A stored hash always decides: a failed scoring leaves an earlier real score in place,
    which may be another job's. With no hash, the columns hold a failure (or nothing) and are
    this job's only when the caller just stored that result for this job."""
    if result_for_job_id is not None and result_for_job_id != job_id:
        return False
    if profile.ai_score_job_hash is None:
        return result_for_job_id == job_id
    from app.modules.ai.tasks import job_scoring_hash
    from app.modules.jobs.models import Job

    job = await db.get(Job, job_id)
    return job is not None and job_scoring_hash(job) == profile.ai_score_job_hash


async def mirror(
    db: AsyncSession,
    profile: TalentPoolProfiles,
    *,
    result_for_job_id: uuid.UUID | None = None,
    added_by: uuid.UUID | None = None,
) -> None:
    """Write ``profile``'s status, and its score when it is for that job, to the entry for the
    job it is on, making the entry if there is none. Does nothing for a CV on no job. Does not
    commit: call it before the commit of the write it follows.

    ``result_for_job_id``: the job a score or a scoring failure was just stored for.
    ``added_by``: who put the CV on the job, kept only when the entry is made.
    """
    job_id = profile.sourced_for_job_id
    if job_id is None:
        return
    values: dict = {}
    if profile.status in PER_JOB_STATUSES:
        values["status"] = profile.status
    if await _score_is_for(db, profile, job_id, result_for_job_id):
        values.update({field: getattr(profile, field) for field in SCORE_FIELDS})

    stmt = insert(TalentPoolJobEntry).values(
        id=uuid.uuid4(),
        job_id=job_id,
        talent_pool_profile_id=profile.id,
        added_by=added_by,
        **values,
    )
    if values:
        stmt = stmt.on_conflict_do_update(
            constraint=_CONSTRAINT, set_={**values, "updated_at": func.now()}
        )
    else:
        stmt = stmt.on_conflict_do_nothing(constraint=_CONSTRAINT)
    await db.execute(stmt)
