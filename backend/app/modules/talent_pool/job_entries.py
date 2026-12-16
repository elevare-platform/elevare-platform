"""Plan 5B: a pool CV's score and pipeline status for each job, in ``talent_pool_job_entries``.

The entries are the only place a pool CV's score is kept (step 3): a score always belongs to one
job, so a CV seen outside a job shows none. A CV's per-job status (new / shortlisted / archived)
lives only on its entry too; the CV's own ``status`` column is the CV-wide "in the pool" /
"removed from the pool" (archived) switch, plus promoted_pending / promoted. A score for a job
the CV is not on (Talent Matches "score this profile") is an entry with ``in_pipeline`` false, so
the CV does not appear in that job's pipeline.

A CV is in a job's pipeline when its entry there has ``in_pipeline`` true (``on_job``, plan 16.5),
and it can be in several jobs' pipelines at once: ``put_on_job`` is the one way in. Every reader
asks the entries. ``sourced_for_job_id`` on the CV is only the job it was first added for.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select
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


def on_job(job_id: uuid.UUID, cv=TalentPoolProfiles):
    """SQL: the CV is in this job's pipeline. ``cv``: the CV table, or an alias of it, in the
    query this goes in."""
    return (
        select(TalentPoolJobEntry.id)
        .where(
            TalentPoolJobEntry.talent_pool_profile_id == cv.id,
            TalentPoolJobEntry.job_id == job_id,
            TalentPoolJobEntry.in_pipeline.is_(True),
        )
        .correlate(cv)
        .exists()
    )


async def job_ids(db: AsyncSession, profile_id: uuid.UUID) -> list[uuid.UUID]:
    """The jobs whose pipeline the CV is in, the first one it joined first."""
    result = await db.execute(
        select(TalentPoolJobEntry.job_id)
        .where(
            TalentPoolJobEntry.talent_pool_profile_id == profile_id,
            TalentPoolJobEntry.in_pipeline.is_(True),
        )
        .order_by(TalentPoolJobEntry.created_at, TalentPoolJobEntry.id)
    )
    return list(result.scalars().all())


async def jobs_by_cv(
    db: AsyncSession, profile_ids: list[uuid.UUID]
) -> dict[uuid.UUID, set[uuid.UUID]]:
    """The jobs whose pipeline each of these CVs is in (one query). A CV on no job is left out."""
    found: dict[uuid.UUID, set[uuid.UUID]] = {}
    if not profile_ids:
        return found
    result = await db.execute(
        select(TalentPoolJobEntry.talent_pool_profile_id, TalentPoolJobEntry.job_id).where(
            TalentPoolJobEntry.talent_pool_profile_id.in_(profile_ids),
            TalentPoolJobEntry.in_pipeline.is_(True),
        )
    )
    for profile_id, job_id in result.all():
        found.setdefault(profile_id, set()).add(job_id)
    return found


async def put_on_job(
    db: AsyncSession,
    profile: TalentPoolProfiles,
    job_id: uuid.UUID | None,
    *,
    added_by: uuid.UUID | None = None,
) -> None:
    """Put the CV in this job's pipeline; the other jobs it is on are left as they are. Does
    nothing without a job (a CV added to the pool only). Does not commit: call it before the
    commit of the write it follows.

    A new entry starts as "new" and unscored; an existing one keeps its status and score (a
    score from Talent Matches is kept when the CV joins the job).
    ``added_by``: who put the CV on the job, kept only when the entry is made.
    """
    if job_id is None:
        return
    if profile.sourced_for_job_id is None:
        profile.sourced_for_job_id = job_id
        await db.flush()
    stmt = insert(TalentPoolJobEntry).values(
        id=uuid.uuid4(),
        job_id=job_id,
        talent_pool_profile_id=profile.id,
        added_by=added_by,
        in_pipeline=True,
    )
    stmt = stmt.on_conflict_do_update(
        constraint=_CONSTRAINT, set_={"in_pipeline": True, "updated_at": func.now()}
    )
    await db.execute(stmt)


async def get(
    db: AsyncSession, profile_id: uuid.UUID, job_id: uuid.UUID
) -> TalentPoolJobEntry | None:
    """The CV's entry for the job, read fresh from the database; None when it has none."""
    result = await db.execute(
        select(TalentPoolJobEntry)
        .where(
            TalentPoolJobEntry.talent_pool_profile_id == profile_id,
            TalentPoolJobEntry.job_id == job_id,
        )
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def for_job(
    db: AsyncSession, profile_ids: list[uuid.UUID], job_id: uuid.UUID
) -> dict[uuid.UUID, TalentPoolJobEntry]:
    """The entries of these CVs for the job, by CV id (one query, for a page of a list)."""
    if not profile_ids:
        return {}
    result = await db.execute(
        select(TalentPoolJobEntry).where(
            TalentPoolJobEntry.job_id == job_id,
            TalentPoolJobEntry.talent_pool_profile_id.in_(profile_ids),
        )
    )
    return {entry.talent_pool_profile_id: entry for entry in result.scalars().all()}


# Shown as the CV's status everywhere, over any per-job status: the CV became an application.
_CV_WIDE_STATUSES = frozenset(
    {TalentPoolStatus.PROMOTED_PENDING.value, TalentPoolStatus.PROMOTED.value}
)
# The response fields that hold a score; ``ai_score_job_hash``/``cv_hash`` are not shown.
SHOWN_SCORE_FIELDS = (
    "ai_score",
    "ai_strengths",
    "ai_weaknesses",
    "ai_fit_summary",
    "ai_score_failure",
    "ai_score_computed_at",
)


def status_for_job(profile: TalentPoolProfiles, entry: TalentPoolJobEntry | None) -> str:
    """The CV's status as a job's pipeline shows it: promoted when it became an application,
    otherwise its status for that job ("new" when it has no entry yet)."""
    if profile.status in _CV_WIDE_STATUSES:
        return profile.status
    return entry.status if entry is not None else TalentPoolStatus.NEW.value


def show_for_job(response, profile: TalentPoolProfiles, entry: TalentPoolJobEntry | None):
    """Put the job's status and score on a profile response (a CV has no score of its own)."""
    response.status = status_for_job(profile, entry)
    for field in SHOWN_SCORE_FIELDS:
        setattr(response, field, getattr(entry, field) if entry is not None else None)
    return response


async def get_or_make(
    db: AsyncSession, profile: TalentPoolProfiles, job_id: uuid.UUID
) -> TalentPoolJobEntry:
    """The CV's entry for the job, made when there is none. A made entry is outside the job's
    pipeline and only holds the CV's status and score for it: a CV on the job already has its
    entry, from ``put_on_job``.
    Two callers at once both get the one row (the insert skips on the unique constraint)."""
    await db.execute(
        insert(TalentPoolJobEntry)
        .values(
            id=uuid.uuid4(),
            job_id=job_id,
            talent_pool_profile_id=profile.id,
            in_pipeline=False,
        )
        .on_conflict_do_nothing(constraint=_CONSTRAINT)
    )
    entry = await get(db, profile.id, job_id)
    assert entry is not None  # just made, or already there
    return entry


async def record_score(
    db: AsyncSession, profile: TalentPoolProfiles, job_id: uuid.UUID, fields: dict
) -> None:
    """Store a scoring result (a score, a failure from ``failure_fields``, or ``reset_fields``)
    for the job on the CV's entry for it. An empty ``fields`` (a failure that keeps a real
    score) changes nothing. Does not commit."""
    if not fields:
        return
    entry = await get_or_make(db, profile, job_id)
    for field, value in fields.items():
        setattr(entry, field, value)
    # Always, even when no value changes: a rescore finds forgotten CVs by this date, so one
    # just put back in the queue must not be picked (and paid for) a second time.
    entry.updated_at = datetime.now(UTC)
    await db.flush()
