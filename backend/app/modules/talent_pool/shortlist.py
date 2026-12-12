"""Shortlist from pool: rank the CVs already in the talent pool against one job, score the top
ones, and put those at the cut-off or above into the job's pipeline.

The rules are in docs/08_DECISIONS.md, "Mailbox fills the pool; jobs are shortlisted from the
pool":

* Only sourced CVs (mail imports and uploads), never a self-registered candidate.
* An employer's run ranks only its own company's uploads; an admin's run ranks those and
  Elevare's pool (what admins added). Another company's private uploads are never ranked.
* Nobody already in the job's pipeline, who applied for it, or who an earlier run already looked
  at is ranked again, so nobody is paid for twice. Only "could not be scored" is tried again.
* At most one run per job at a time (a partial unique index); a run that has not moved for
  ``STALE_AFTER`` is taken as dead and no longer blocks a new one.

The work runs in a Celery task that processes CVs one at a time, each in its own transaction with
its result row locked, and hands over to a new task before the worker's time limit. So a worker
restart or a duplicate task costs at most the CV in progress, never a second payment for one.
"""

from __future__ import annotations

import logging
import time
import uuid
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy import func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, defer, selectinload

from app.core.exceptions import JobNotFoundError, PlatformError
from app.modules.ai.enums import CVParsingStatus
from app.modules.ai.models import ParsedCVSubmission
from app.modules.talent_pool import dedupe, job_entries
from app.modules.talent_pool.enums import SourceType, TalentPoolStatus
from app.modules.talent_pool.models import (
    JobShortlistResult,
    JobShortlistRun,
    TalentPoolProfiles,
)
from app.modules.talent_pool.repository import owned_by
from app.modules.users.enums import UserRole
from app.modules.users.models import User

logger = logging.getLogger(__name__)

SHORTLIST_SIZE = 50  # decided 2026-12-04
CUTOFF = 65  # decided 2026-12-10: only 65 and above join the pipeline
STALE_AFTER = timedelta(minutes=15)
# A task hands over to a fresh one well before the worker's 240 s soft limit (one scoring
# call can take a while, and is started only while there is budget left).
TASK_BUDGET_SECONDS = 120

ACTIVE = ("queued", "running")
SCOPE_OWN = "own"
SCOPE_ALL = "all"

RUNNING_MESSAGE = (
    "A shortlist is already running for this job. Its progress is shown on the page."
)
NO_EMBEDDING_MESSAGE = "This job is still being prepared for matching. Try again in a minute."
PLAN_LIMIT_MESSAGE = (
    "This month's scoring allowance is used up, so the rest could not be scored. "
    "They can be scored after the allowance renews or the plan is upgraded."
)

# Outcomes of one CV. ``could_not_score`` is the only one a later run looks at again.
PENDING = "pending"
ADDED = "added"
BELOW_CUTOFF = "below_cutoff"
ALREADY_APPLIED = "already_applied"
REGISTERED = "registered"
IN_PIPELINE = "in_pipeline"
UNREADABLE = "unreadable"
COULD_NOT_SCORE = "could_not_score"
_SKIPPED = (ALREADY_APPLIED, REGISTERED, IN_PIPELINE, UNREADABLE)


def _now() -> datetime:
    return datetime.now(UTC)


def is_stale(run: JobShortlistRun, now: datetime | None = None) -> bool:
    """A queued or running run that has not moved for ``STALE_AFTER``: its worker is gone."""
    moved = run.last_progress_at or run.created_at
    return run.status in ACTIVE and moved is not None and moved < (now or _now()) - STALE_AFTER


# --- Starting a run and reading it (the API side) ----------------------------------------------


async def start_run(db: AsyncSession, job, user: User) -> JobShortlistRun:
    """Start a shortlist on ``job`` for ``user`` (access and plan already checked by the caller).

    409 ``SHORTLIST_RUNNING`` when one is going. A dead one (not moved for ``STALE_AFTER``) is
    closed as ``abandoned`` and its unfinished CVs freed, so they can be ranked again."""
    active = (
        await db.execute(
            select(JobShortlistRun)
            .where(JobShortlistRun.job_id == job.id, JobShortlistRun.status.in_(ACTIVE))
            .with_for_update()
        )
    ).scalar_one_or_none()
    if active is not None:
        if not is_stale(active):
            raise PlatformError(RUNNING_MESSAGE, "SHORTLIST_RUNNING", 409)
        active.status = "abandoned"
        active.finished_at = _now()
        await db.execute(
            sa.delete(JobShortlistResult).where(
                JobShortlistResult.run_id == active.id, JobShortlistResult.outcome == PENDING
            )
        )
        await db.flush()

    run = JobShortlistRun(
        job_id=job.id,
        started_by=user.id,
        scope=SCOPE_ALL if user.role == UserRole.ADMIN.value else SCOPE_OWN,
        status="queued",
        requested=SHORTLIST_SIZE,
        last_progress_at=_now(),
    )
    db.add(run)
    try:
        await db.flush()
    except IntegrityError:
        # Another click got there first (the partial unique index).
        await db.rollback()
        raise PlatformError(RUNNING_MESSAGE, "SHORTLIST_RUNNING", 409) from None
    await db.commit()
    return run


async def latest_run(db: AsyncSession, job_id: uuid.UUID) -> JobShortlistRun | None:
    """The job's most recent shortlist, or None."""
    return (
        await db.execute(
            select(JobShortlistRun)
            .where(JobShortlistRun.job_id == job_id)
            .order_by(JobShortlistRun.created_at.desc(), JobShortlistRun.id)
            .limit(1)
        )
    ).scalar_one_or_none()


def run_view(run: JobShortlistRun) -> dict:
    """What the page shows about a run."""
    done = run.added + run.below_cutoff + run.skipped + run.could_not_score
    return {
        "id": str(run.id),
        "job_id": str(run.job_id),
        "status": run.status,
        # Not moved for a while: the page offers to start again (which closes this one).
        "stalled": is_stale(run),
        "scope": run.scope,
        "cutoff": CUTOFF,
        "requested": run.requested,
        "total": run.total,
        "done": done,
        "added": run.added,
        "below_cutoff": run.below_cutoff,
        "skipped": run.skipped,
        "could_not_score": run.could_not_score,
        "error": run.error,
        "created_at": run.created_at.isoformat() if run.created_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
    }


# --- Ranking ------------------------------------------------------------------------------------


async def _taken_keys(db: AsyncSession, job_id: uuid.UUID) -> set[str]:
    """The people already in this job's pipeline, or already looked at for it by a shortlist
    (except those that could not be scored, which are tried again)."""
    in_pipeline = select(TalentPoolProfiles.parsed_submission_id).where(
        TalentPoolProfiles.sourced_for_job_id == job_id
    )
    looked_at = (
        select(TalentPoolProfiles.parsed_submission_id)
        .join(JobShortlistResult, JobShortlistResult.talent_pool_profile_id == TalentPoolProfiles.id)
        .where(
            JobShortlistResult.job_id == job_id,
            JobShortlistResult.outcome != COULD_NOT_SCORE,
        )
    )
    rows = await db.execute(
        select(ParsedCVSubmission.contact_email, ParsedCVSubmission.cv_text_hash).where(
            or_(ParsedCVSubmission.id.in_(in_pipeline), ParsedCVSubmission.id.in_(looked_at))
        )
    )
    keys: set[str] = set()
    for email, cv_hash in rows.all():
        if email:
            keys.add(f"e:{email}")
        if cv_hash:
            keys.add(f"h:{cv_hash}")
    return keys


async def rank(db: AsyncSession, job, scope: str, limit: int) -> list[tuple[TalentPoolProfiles, int]]:
    """The ``limit`` CVs in scope closest to the job, as (profile, match score), best first.

    The Talent Match measure (embedding closeness times the skill overlap), over sourced CVs
    only: read cleanly, not archived, not someone's own account. Two differences from Talent
    Matches, both found on production (2026-12-10, `09_PROGRESS.md`):

    * EXACT: every CV in scope is measured. The vector index (ivfflat) looks at only part of
      the table, and with the filters after it a 7,000-CV pool gave a handful of rows.
    * NO FLOOR: skills only ORDER the list. A CV whose skills share none of the job's words is
      halved, which with a floor of 40 threw out nearly the whole pool for a job with unusual
      required skills. Who joins the job is decided by the paid score (``CUTOFF``), not here.
    """
    from app.modules.ai.scoring_service import compute_skill_overlap_modulator

    taken = await _taken_keys(db, job.id)

    uploader = aliased(User)
    employer = job.employer
    own = owned_by(job.employer_id, employer.organization_id if employer is not None else None)
    in_scope = or_(own, uploader.role == UserRole.ADMIN.value) if scope == SCOPE_ALL else own

    # No ORDER BY distance LIMIT, so the planner cannot use the approximate index: every row
    # is measured. Only small columns are read (a few thousand rows, well under a second).
    distance = TalentPoolProfiles.profile_embedding.cosine_distance(job.job_embedding)
    rows = (
        await db.execute(
            select(
                TalentPoolProfiles.id,
                distance.label("distance"),
                ParsedCVSubmission.contact_email,
                ParsedCVSubmission.cv_text_hash,
                ParsedCVSubmission.parsed_data["skills"].label("skills"),
            )
            .join(uploader, uploader.id == TalentPoolProfiles.added_by)
            .join(
                ParsedCVSubmission,
                ParsedCVSubmission.id == TalentPoolProfiles.parsed_submission_id,
            )
            .where(
                TalentPoolProfiles.candidate_profile_id.is_(None),
                TalentPoolProfiles.profile_embedding.is_not(None),
                TalentPoolProfiles.status != TalentPoolStatus.ARCHIVED.value,
                # Not an imported copy of someone who now has their own account (2026-12-11).
                TalentPoolProfiles.linked_candidate_profile_id.is_(None),
                TalentPoolProfiles.source != SourceType.INTERVIEW_INVITE.value,
                ParsedCVSubmission.parse_status == CVParsingStatus.COMPLETED.value,
                in_scope,
            )
        )
    ).all()

    scored: list[tuple[int, float, uuid.UUID, set[str]]] = []
    for profile_id, dist, email, cv_hash, skills in rows:
        keys = {f"e:{email}"} if email else set()
        if cv_hash:
            keys.add(f"h:{cv_hash}")
        if keys & taken:
            continue  # already on the job, or already looked at for it
        closeness = max(0, min(100, round((1 - dist) * 100)))
        skills = skills if isinstance(skills, list) else []
        match = max(
            0, min(100, round(closeness * compute_skill_overlap_modulator(skills, job.required_skills)))
        )
        scored.append((match, dist, profile_id, keys))
    # Best match first; between equals the closer CV, then a fixed order.
    scored.sort(key=lambda row: (-row[0], row[1], str(row[2])))

    picked: list[tuple[uuid.UUID, int]] = []
    seen: set[str] = set()
    for match, _dist, profile_id, keys in scored:
        if keys & seen:
            continue  # a second CV of someone already picked
        seen |= keys
        picked.append((profile_id, match))
        if len(picked) == limit:
            break
    if not picked:
        return []

    profiles = {
        p.id: p
        for p in (
            await db.execute(
                select(TalentPoolProfiles)
                .where(TalentPoolProfiles.id.in_([pid for pid, _ in picked]))
                .options(
                    defer(TalentPoolProfiles.profile_embedding),
                    selectinload(TalentPoolProfiles.parsed_submission),
                )
            )
        ).scalars()
    }
    return [(profiles[pid], match) for pid, match in picked if pid in profiles]


# --- The run (the Celery side) ------------------------------------------------------------------


async def _bump(db: AsyncSession, run_id: uuid.UUID, column: str) -> None:
    await db.execute(
        sa.update(JobShortlistRun)
        .where(JobShortlistRun.id == run_id)
        .values({column: getattr(JobShortlistRun, column) + 1, "last_progress_at": func.now()})
    )


async def _finish(db: AsyncSession, run: JobShortlistRun, status: str, error: str | None = None):
    run.status = status
    run.error = error
    run.finished_at = _now()
    run.last_progress_at = _now()
    await db.commit()


async def prepare(db: AsyncSession, run: JobShortlistRun, job) -> bool:
    """Choose the run's CVs (once). False when the run ended here (no embedding, nobody)."""
    if job.job_embedding is None or len(job.job_embedding) == 0:
        await _finish(db, run, "failed", NO_EMBEDDING_MESSAGE)
        return False
    chosen = await rank(db, job, run.scope, run.requested)
    for profile, match in chosen:
        # A CV that could not be scored before is taken over by this run; nothing else is
        # touched (the unique key is one row per job and CV).
        stmt = insert(JobShortlistResult).values(
            id=uuid.uuid4(),
            run_id=run.id,
            job_id=job.id,
            talent_pool_profile_id=profile.id,
            match_score=match,
            outcome=PENDING,
        )
        await db.execute(
            stmt.on_conflict_do_update(
                constraint="uq_job_shortlist_results_job_profile",
                set_={
                    "run_id": run.id,
                    "match_score": match,
                    "outcome": PENDING,
                    "reason": None,
                    "score": None,
                    "updated_at": func.now(),
                },
                where=JobShortlistResult.outcome == COULD_NOT_SCORE,
            )
        )
    run.total = len(chosen)
    run.status = "running"
    run.last_progress_at = _now()
    await db.commit()
    if not chosen:
        await _finish(db, run, "completed")
        return False
    return True


async def _person_in_pipeline(db: AsyncSession, job_id: uuid.UUID, submission) -> bool:
    """Someone with this CV's email or file joined the job's pipeline since the ranking."""
    match = [ParsedCVSubmission.cv_text_hash == submission.cv_text_hash]
    if submission.contact_email:
        match.append(ParsedCVSubmission.contact_email == submission.contact_email)
    found = await db.execute(
        select(TalentPoolProfiles.id)
        .join(ParsedCVSubmission, ParsedCVSubmission.id == TalentPoolProfiles.parsed_submission_id)
        .where(TalentPoolProfiles.sourced_for_job_id == job_id, or_(*match))
        .limit(1)
    )
    return found.scalar_one_or_none() is not None


async def _add_to_pipeline(
    db: AsyncSession, profile: TalentPoolProfiles, job, fields: dict
) -> TalentPoolProfiles:
    """Put a scored pool CV into the job's pipeline. A CV with no job joins it; a CV already
    on another job's pipeline keeps it, and a copy is made for this job: a pool row holds one
    job's score, so scoring it in place would overwrite the other job's. The copy re-uses what
    was read (no new read is paid for) and keeps the uploader, so who may open the CV does not
    change."""
    if profile.sourced_for_job_id is None:
        profile.sourced_for_job_id = job.id
        for key, value in fields.items():
            setattr(profile, key, value)
        await db.flush()
        return profile

    src = profile.parsed_submission
    copy_submission = ParsedCVSubmission(
        # No uploader: nobody uploaded it again. With one, the copy would count against the
        # company's monthly upload allowance and show twice on the uploader's CV list.
        uploaded_by=None,
        filename=src.filename,
        r2_key=src.r2_key,
        cv_text_hash=src.cv_text_hash,
        contact_email=src.contact_email,
        parse_status=src.parse_status,
        parsed_data=src.parsed_data,
        deterministic_data=src.deterministic_data,
        llm_data=src.llm_data,
        flag_reasons=src.flag_reasons,
    )
    db.add(copy_submission)
    await db.flush()
    copy = TalentPoolProfiles(
        parsed_submission_id=copy_submission.id,
        source=profile.source,
        source_note="Shortlisted from the talent pool",
        override_email=profile.override_email,
        override_name=profile.override_name,
        sourced_for_job_id=job.id,
        added_by=profile.added_by,
        organization_id=profile.organization_id,
        status=TalentPoolStatus.NEW.value,
        profile_embedding=profile.profile_embedding,
        embedding_source_hash=profile.embedding_source_hash,
        embedding_generated_at=profile.embedding_generated_at,
        embedding_source_updated_at=profile.embedding_source_updated_at,
        **fields,
    )
    db.add(copy)
    await db.flush()
    return copy


async def _next_pending(db: AsyncSession, run_id: uuid.UUID) -> JobShortlistResult | None:
    """The next CV of this run nobody is working on, locked until this transaction ends."""
    return (
        await db.execute(
            select(JobShortlistResult)
            .where(JobShortlistResult.run_id == run_id, JobShortlistResult.outcome == PENDING)
            .order_by(JobShortlistResult.match_score.desc().nulls_last(), JobShortlistResult.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
    ).scalar_one_or_none()


async def _set(db, result: JobShortlistResult, run_id, outcome: str, counter: str, **values):
    result.outcome = outcome
    for key, value in values.items():
        setattr(result, key, value)
    await _bump(db, run_id, counter)
    await db.commit()


async def process(db: AsyncSession, run_id: uuid.UUID, budget_seconds: float) -> str:
    """Work through the run's CVs until it is done or the time budget is spent.

    Returns ``"done"`` (finished or nothing to do) or ``"more"`` (hand over to a new task)."""
    from app.core.cv_pipeline.usability import parsed_data_is_usable
    from app.modules.ai.repository import AIRepository
    from app.modules.ai.scoring_outcome import PLAN_LIMIT, SCORING_FAILED
    from app.modules.ai.scoring_service import hash_cv_scoring_inputs
    from app.modules.ai.tasks import (
        _may_score,
        job_scoring_hash,
        score_pool_cv_against_job,
    )
    from app.modules.jobs.repository import JobRepository

    started = time.monotonic()
    # Locked while it is chosen, so a duplicate task cannot rank the same run twice.
    run = (
        await db.execute(
            select(JobShortlistRun).where(JobShortlistRun.id == run_id).with_for_update()
        )
    ).scalar_one_or_none()
    if run is None or run.status not in ACTIVE:
        await db.commit()
        return "done"
    try:
        job = await JobRepository(db).get_by_id(run.job_id)
    except JobNotFoundError:
        await db.commit()
        return "done"  # the job was deleted; the run went with it
    if run.status == "queued":
        if not await prepare(db, run, job):
            return "done"
    else:
        await db.commit()

    ai_repo = AIRepository(db)
    job_hash = job_scoring_hash(job)
    scope = run.scope
    started_by = run.started_by
    while time.monotonic() - started < budget_seconds:
        status = (
            await db.execute(select(JobShortlistRun.status).where(JobShortlistRun.id == run_id))
        ).scalar_one_or_none()
        if status not in ACTIVE:
            await db.commit()
            return "done"  # closed as abandoned by a new run: that one carries on
        result = await _next_pending(db, run_id)
        if result is None:
            break
        # Fresh and locked: an upload, or another job's shortlist, may have put this CV on a
        # job since the ranking, and two shortlists must not both claim a CV with no job.
        profile = (
            await db.execute(
                select(TalentPoolProfiles)
                .where(TalentPoolProfiles.id == result.talent_pool_profile_id)
                .options(selectinload(TalentPoolProfiles.parsed_submission))
                .with_for_update(of=TalentPoolProfiles)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        submission = profile.parsed_submission

        people = await dedupe.candidate_accounts(
            db, submission.contact_email, submission.cv_text_hash, active_only=False
        )
        if await dedupe.application_for(db, job.id, people):
            await _set(db, result, run_id, ALREADY_APPLIED, "skipped")
            continue
        if scope == SCOPE_ALL and await dedupe.candidate_accounts(
            db, submission.contact_email, submission.cv_text_hash, active_only=True
        ):
            # Elevare's pool never puts someone with their own account into a pipeline: they
            # are reached through their own profile (decision of 2026-12-09).
            await _set(db, result, run_id, REGISTERED, "skipped")
            continue
        if await _person_in_pipeline(db, job.id, submission):
            await _set(db, result, run_id, IN_PIPELINE, "skipped")
            continue
        if not parsed_data_is_usable(submission.parsed_data):
            await _set(db, result, run_id, UNREADABLE, "skipped")
            continue
        if not await _may_score(db, job, talent_pool_profile_id=profile.id):
            await _set(db, result, run_id, COULD_NOT_SCORE, "could_not_score", reason=PLAN_LIMIT)
            await _stop_for_plan_limit(db, run_id)
            return "done"

        try:
            reasoning = await score_pool_cv_against_job(
                ai_repo, submission.parsed_data, job, talent_pool_profile_id=profile.id
            )
        except Exception:
            logger.exception("shortlist %s: scoring failed for profile %s", run_id, profile.id)
            reasoning = None
        if reasoning is None or reasoning.failed:
            await _set(
                db, result, run_id, COULD_NOT_SCORE, "could_not_score", reason=SCORING_FAILED
            )
            continue

        if reasoning.score >= CUTOFF:
            added = await _add_to_pipeline(
                db,
                profile,
                job,
                {
                    "ai_score": reasoning.score,
                    "ai_strengths": reasoning.strengths,
                    "ai_weaknesses": reasoning.weaknesses,
                    "ai_fit_summary": reasoning.fit_summary,
                    "ai_score_job_hash": job_hash,
                    "ai_score_cv_hash": hash_cv_scoring_inputs(submission.parsed_data),
                    "ai_score_failure": None,
                    "ai_score_computed_at": _now(),
                },
            )
            # Plan 5B: the CV's entry for this job (the CV itself or its copy).
            await job_entries.mirror(db, added, result_for_job_id=job.id, added_by=started_by)
            await _set(
                db, result, run_id, ADDED, "added", score=reasoning.score, added_profile_id=added.id
            )
        else:
            await _set(db, result, run_id, BELOW_CUTOFF, "below_cutoff", score=reasoning.score)

    remaining = (
        await db.execute(
            select(func.count())
            .select_from(JobShortlistResult)
            .where(JobShortlistResult.run_id == run_id, JobShortlistResult.outcome == PENDING)
        )
    ).scalar_one()
    if remaining:
        return "more"
    run = await db.get(JobShortlistRun, run_id, populate_existing=True)
    if run is not None and run.status in ACTIVE:
        await _finish(db, run, "completed")
    return "done"


async def _stop_for_plan_limit(db: AsyncSession, run_id: uuid.UUID) -> None:
    """The allowance is spent: the rest of the run cannot be scored either. They are recorded
    as "could not be scored" (so a later run tries them again) and the run ends saying why."""
    from app.modules.ai.scoring_outcome import PLAN_LIMIT

    left = await db.execute(
        sa.update(JobShortlistResult)
        .where(JobShortlistResult.run_id == run_id, JobShortlistResult.outcome == PENDING)
        .values(outcome=COULD_NOT_SCORE, reason=PLAN_LIMIT, updated_at=func.now())
    )
    await db.execute(
        sa.update(JobShortlistRun)
        .where(JobShortlistRun.id == run_id)
        .values(could_not_score=JobShortlistRun.could_not_score + left.rowcount)
    )
    run = await db.get(JobShortlistRun, run_id, populate_existing=True)
    await _finish(db, run, "completed", PLAN_LIMIT_MESSAGE)
