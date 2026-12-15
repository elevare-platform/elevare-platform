"""Shortlist from pool (talent_pool/shortlist.py).

Decided 2026-12-04 and 2026-12-10 (docs/08_DECISIONS.md, "Mailbox fills the pool; jobs are
shortlisted from the pool"): rank the pool's sourced CVs against a job, score the closest 50, put
those scoring 65 or more into its pipeline; an employer ranks only their own company's uploads, an
admin also Elevare's pool; nobody is paid for twice; one run per job at a time."""

import math
import random
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.core.exceptions import (
    JobNotFoundError,
    PermissionDeniedException,
    PlatformError,
)
from app.modules.ai import tasks as ai_tasks
from app.modules.ai.enums import CVParsingStatus
from app.modules.ai.models import ParsedCVSubmission
from app.modules.talent_pool import service as pool_service
from app.modules.talent_pool import shortlist
from app.modules.talent_pool import tasks as pool_tasks
from app.modules.talent_pool.models import (
    JobShortlistResult,
    JobShortlistRun,
    TalentPoolProfiles,
)
from tests.conftest import (
    make_admin,
    make_employer,
    make_job,
    make_organization_for,
    make_subscription_for,
)
from tests.interviews.conftest import (
    make_application,
    make_candidate_profile,
    make_candidate_user,
    make_talent_pool_profile,
    pool_score,
)
from tests.talent_pool.test_cv_dedupe import pool

COMPLETED = CVParsingStatus.COMPLETED.value
DIMS = 1536
USABLE = {"full_name": "Ada Obi", "skills": ["Costing"], "work_history": [{"title": "QS"}]}


def direction(k: int, tilt: float = 0.0) -> list[float]:
    """A unit vector at angle ``tilt`` from axis ``k``: its closeness to the job is cos(tilt)."""
    vec = [0.0] * DIMS
    vec[k] = math.cos(tilt)
    vec[(k + 1) % DIMS] = math.sin(tilt)
    return vec


def close(match: int) -> float:
    """The tilt that gives this match score (no skills on the job, so no skill penalty)."""
    return math.acos(match / 100)


async def user(db_session, factory, **overrides):
    row = factory(**overrides)
    db_session.add(row)
    await db_session.flush()
    return row


async def company(db_session):
    """An employer with a company on Professional (scoring is a paid feature)."""
    owner = await user(db_session, make_employer)
    org = await make_organization_for(db_session, owner)
    await make_subscription_for(db_session, org)
    return owner, org


async def colleague_of(db_session, org):
    return await user(db_session, make_employer, organization_id=org.id)


async def job_of(db_session, owner, axis):
    job = make_job(owner.id, job_embedding=direction(axis))
    db_session.add(job)
    await db_session.flush()
    return job


async def cv(db_session, owner, axis, match=90, *, email=None, job=None, parsed=USABLE, **row):
    """A sourced CV in the pool, ``match`` close to the job on ``axis``."""
    submission = ParsedCVSubmission(
        filename="cv.pdf",
        uploaded_by=owner.id,
        parse_status=row.pop("parse_status", COMPLETED),
        parsed_data=parsed,
        cv_text_hash=uuid.uuid4().hex,
        contact_email=email,
    )
    db_session.add(submission)
    await db_session.flush()
    return await make_talent_pool_profile(
        db_session,
        owner.id,
        parsed_submission_id=submission.id,
        sourced_for_job_id=job.id if job else None,
        profile_embedding=direction(axis, close(match)),
        **row,
    )


@pytest.fixture
def axis():
    """Each test ranks around its own axis, so rows other tests left behind never come close."""
    return random.randrange(DIMS)


@pytest.fixture
def scores(monkeypatch):
    """The paid call, replaced: ``scores[profile_id] = 80`` (or ``None`` for a failed call).
    ``scores.calls`` lists who was scored."""

    class Scores(dict):
        calls: list

    table = Scores()
    table.calls = []

    async def fake(ai_repo, parsed, job, *, talent_pool_profile_id):
        table.calls.append(talent_pool_profile_id)
        score = table.get(talent_pool_profile_id, 50)
        return SimpleNamespace(
            failed=score is None,
            score=score,
            strengths={"items": ["costing"]},
            weaknesses={"items": []},
            fit_summary="Fits.",
        )

    monkeypatch.setattr(ai_tasks, "score_pool_cv_against_job", fake)
    return table


async def new_run(db_session, job, by, scope=None) -> JobShortlistRun:
    run = JobShortlistRun(
        job_id=job.id,
        started_by=by.id,
        scope=scope or ("all" if by.role == "ADMIN" else "own"),
        status="queued",
        requested=shortlist.SHORTLIST_SIZE,
        last_progress_at=datetime.now(UTC),
    )
    db_session.add(run)
    await db_session.flush()
    return run


async def run_all(db_session, job, by, scope=None) -> JobShortlistRun:
    run = await new_run(db_session, job, by, scope)
    assert await shortlist.process(db_session, run.id, budget_seconds=60) == "done"
    await db_session.refresh(run)
    return run


async def outcome_of(db_session, job, profile) -> str | None:
    return (
        await db_session.execute(
            select(JobShortlistResult.outcome).where(
                JobShortlistResult.job_id == job.id,
                JobShortlistResult.talent_pool_profile_id == profile.id,
            )
        )
    ).scalar_one_or_none()


async def pipeline(db_session, job) -> list[TalentPoolProfiles]:
    return list(
        (
            await db_session.execute(
                select(TalentPoolProfiles)
                .where(TalentPoolProfiles.sourced_for_job_id == job.id)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )


# --- which CVs are ranked -----------------------------------------------------------------------


async def test_an_employer_ranks_only_their_own_companys_uploads(db_session, axis):
    owner, org = await company(db_session)
    colleague = await colleague_of(db_session, org)
    other_company, _ = await company(db_session)
    admin = await user(db_session, make_admin)
    job = await job_of(db_session, owner, axis)

    mine = await cv(db_session, owner, axis)
    colleagues = await cv(db_session, colleague, axis)
    elevares = await cv(db_session, admin, axis)
    strangers = await cv(db_session, other_company, axis)

    ranked = {p.id for p, _ in await shortlist.rank(db_session, job, "own", 50)}
    assert {mine.id, colleagues.id} <= ranked
    assert elevares.id not in ranked
    assert strangers.id not in ranked


async def test_an_admin_also_ranks_elevares_pool_but_never_another_companys_uploads(db_session, axis):
    owner, _ = await company(db_session)
    other_company, _ = await company(db_session)
    admin = await user(db_session, make_admin)
    job = await job_of(db_session, owner, axis)

    mine = await cv(db_session, owner, axis)
    elevares = await cv(db_session, admin, axis)
    strangers = await cv(db_session, other_company, axis)

    ranked = {p.id for p, _ in await shortlist.rank(db_session, job, "all", 50)}
    assert {mine.id, elevares.id} <= ranked
    assert strangers.id not in ranked


async def test_only_clean_sourced_cvs_are_ranked_best_first_with_no_floor(db_session, axis):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    best = await cv(db_session, owner, axis, 95)
    good = await cv(db_session, owner, axis, 70)
    far = await cv(db_session, owner, axis, 30)  # under Talent Matches' floor, still ranked
    archived = await cv(db_session, owner, axis, status="archived")
    failed = await cv(db_session, owner, axis, parse_status=CVParsingStatus.FAILED.value)
    candidate = await user(db_session, make_candidate_user)
    own_account = await make_talent_pool_profile(
        db_session,
        candidate.id,
        candidate_profile_id=(await make_candidate_profile(db_session, candidate)).id,
        profile_embedding=direction(axis),
    )

    ranked = [p.id for p, _ in await shortlist.rank(db_session, job, "own", 50)]
    assert ranked == [best.id, good.id, far.id]
    assert not {archived.id, failed.id, own_account.id} & set(ranked)


async def test_skills_only_order_the_list_and_never_throw_a_cv_out(db_session, axis):
    """Production, 2026-12-10: a job with unusual required skills halved nearly every CV under
    the floor of 40, and the shortlist found 5 CVs in a pool of 7,000."""
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    job.required_skills = ["FMCG", "Manufacturing Operations"]
    await db_session.flush()
    other_skills = {**USABLE, "skills": ["Bookkeeping", "Payroll"]}
    closer_but_other_skills = await cv(db_session, owner, axis, 70, parsed=other_skills)
    matching_skills = await cv(
        db_session, owner, axis, 60, parsed={**USABLE, "skills": ["FMCG", "Manufacturing Operations"]}
    )

    ranked = await shortlist.rank(db_session, job, "own", 50)

    assert [p.id for p, _ in ranked] == [matching_skills.id, closer_but_other_skills.id]
    assert [match for _, match in ranked] == [60, 35]  # 70 halved: ranked lower, not dropped


async def test_the_best_are_picked_from_the_whole_pool_not_only_the_closest_few(db_session, axis):
    """A CV far down by closeness but with the job's skills can beat closer ones that were halved:
    every CV in scope is measured before the top ones are taken."""
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    job.required_skills = ["Costing"]
    await db_session.flush()
    for _ in range(5):
        await cv(db_session, owner, axis, 80, parsed={**USABLE, "skills": ["Payroll"]})  # -> 40
    skilled = await cv(db_session, owner, axis, 50)  # USABLE lists "Costing": stays 50

    ranked = await shortlist.rank(db_session, job, "own", 1)

    assert [p.id for p, _ in ranked] == [skilled.id]


async def test_a_person_is_ranked_once_and_not_if_already_in_the_pipeline(db_session, axis):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    twice_a = await cv(db_session, owner, axis, 90, email="ada@gmail.com")
    twice_b = await cv(db_session, owner, axis, 85, email="ada@gmail.com")
    await cv(db_session, owner, axis, 60, email="bola@gmail.com", job=job)  # in the pipeline
    bola_again = await cv(db_session, owner, axis, 95, email="bola@gmail.com")

    ranked = [p.id for p, _ in await shortlist.rank(db_session, job, "own", 50)]
    assert twice_a.id in ranked and twice_b.id not in ranked
    assert bola_again.id not in ranked


# --- the run ------------------------------------------------------------------------------------


async def test_65_and_above_join_the_pipeline_and_the_rest_are_only_recorded(db_session, axis, scores):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    strong = await cv(db_session, owner, axis, 90)
    edge = await cv(db_session, owner, axis, 85)
    weak = await cv(db_session, owner, axis, 80)
    scores[strong.id], scores[edge.id], scores[weak.id] = 88, 65, 64

    run = await run_all(db_session, job, owner)

    assert (run.status, run.total, run.added, run.below_cutoff) == ("completed", 3, 2, 1)
    in_pipeline = {
        p.id: (await pool_score(db_session, p)).ai_score for p in await pipeline(db_session, job)
    }
    assert in_pipeline == {strong.id: 88, edge.id: 65}  # joined in place: they had no job
    assert await outcome_of(db_session, job, weak) == "below_cutoff"
    await db_session.refresh(weak)
    assert weak.sourced_for_job_id is None
    assert await pool_score(db_session, weak, job.id) is None


async def test_a_cv_on_another_jobs_pipeline_is_copied_and_that_job_keeps_its_score(
    db_session, axis, scores
):
    owner, _ = await company(db_session)
    other_job = await job_of(db_session, owner, (axis + 7) % DIMS)
    job = await job_of(db_session, owner, axis)
    there = await cv(db_session, owner, axis, 90, email="ada@gmail.com", job=other_job, ai_score=40)
    scores[there.id] = 81

    run = await run_all(db_session, job, owner)

    assert run.added == 1
    [copy] = await pipeline(db_session, job)
    assert copy.id != there.id and copy.added_by == owner.id
    copy_entry = await pool_score(db_session, copy)
    assert (copy_entry.ai_score, copy_entry.added_by, copy_entry.in_pipeline) == (
        81,
        owner.id,
        True,
    )
    copied = await db_session.get(ParsedCVSubmission, copy.parsed_submission_id)
    original = await db_session.get(ParsedCVSubmission, there.parsed_submission_id)
    assert copied.id != original.id
    assert (copied.parsed_data, copied.contact_email) == (original.parsed_data, "ada@gmail.com")
    # Not an upload: it must not use the company's monthly upload allowance.
    assert copied.uploaded_by is None
    await db_session.refresh(there)
    assert there.sourced_for_job_id == other_job.id
    assert (await pool_score(db_session, there)).ai_score == 40


async def test_someone_who_applied_is_skipped_without_paying(db_session, axis, scores):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    applicant = await user(db_session, make_candidate_user, email="ada.applied@gmail.com")
    await make_application(db_session, applicant.id, job.id)
    their_cv = await cv(db_session, owner, axis, email="ada.applied@gmail.com")

    run = await run_all(db_session, job, owner)

    assert (run.skipped, scores.calls) == (1, [])
    assert await outcome_of(db_session, job, their_cv) == "already_applied"


async def test_an_admin_run_skips_someone_with_their_own_account(db_session, axis, scores):
    owner, _ = await company(db_session)
    admin = await user(db_session, make_admin)
    job = await job_of(db_session, owner, axis)
    await user(db_session, make_candidate_user, email="ada.member@gmail.com")
    their_cv = await cv(db_session, admin, axis, email="ada.member@gmail.com")

    run = await run_all(db_session, job, admin)

    assert (run.skipped, scores.calls) == (1, [])
    assert await outcome_of(db_session, job, their_cv) == "registered"


async def test_a_failed_score_is_tried_again_by_the_next_run_and_nobody_else_is(
    db_session, axis, scores
):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    flaky = await cv(db_session, owner, axis, 90)
    weak = await cv(db_session, owner, axis, 85)
    scores[flaky.id], scores[weak.id] = None, 30

    first = await run_all(db_session, job, owner)
    assert (first.could_not_score, first.below_cutoff, first.added) == (1, 1, 0)

    scores[flaky.id] = 77
    scores.calls.clear()
    second = await run_all(db_session, job, owner)

    assert scores.calls == [flaky.id]  # the weak one is not paid for again
    assert (second.total, second.added) == (1, 1)
    assert await outcome_of(db_session, job, flaky) == "added"


async def test_when_the_allowance_runs_out_the_rest_are_recorded_and_the_run_says_why(
    db_session, axis, scores, monkeypatch
):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    for match in (90, 85, 80):
        await cv(db_session, owner, axis, match)

    async def spent(db, job, **ids):
        return False

    monkeypatch.setattr(ai_tasks, "_may_score", spent)
    run = await run_all(db_session, job, owner)

    assert (run.status, run.could_not_score, scores.calls) == ("completed", 3, [])
    assert run.error == shortlist.PLAN_LIMIT_MESSAGE


async def test_a_job_not_ready_for_matching_fails_with_a_plain_message(db_session, axis, scores):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    job.job_embedding = None
    await db_session.flush()

    run = await run_all(db_session, job, owner)

    assert (run.status, run.error) == ("failed", shortlist.NO_EMBEDDING_MESSAGE)


async def test_nothing_in_the_pool_close_enough_completes_with_nothing_added(db_session, axis):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)

    run = await run_all(db_session, job, owner)

    assert (run.status, run.total, run.added) == ("completed", 0, 0)


async def test_a_task_out_of_time_hands_over_and_the_next_one_finishes(db_session, axis, scores):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    await cv(db_session, owner, axis, 90)
    await cv(db_session, owner, axis, 85)
    run = await new_run(db_session, job, owner)

    assert await shortlist.process(db_session, run.id, budget_seconds=0) == "more"
    await db_session.refresh(run)
    assert (run.status, run.total, scores.calls) == ("running", 2, [])

    assert await shortlist.process(db_session, run.id, budget_seconds=60) == "done"
    await db_session.refresh(run)
    assert (run.status, run.below_cutoff, len(scores.calls)) == ("completed", 2, 2)


async def test_a_run_closed_meanwhile_stops_without_scoring(db_session, axis, scores):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    await cv(db_session, owner, axis, 90)
    run = await new_run(db_session, job, owner)
    await shortlist.process(db_session, run.id, budget_seconds=0)
    run.status = "abandoned"
    await db_session.flush()

    assert await shortlist.process(db_session, run.id, budget_seconds=60) == "done"
    assert scores.calls == []


# --- starting a run -----------------------------------------------------------------------------


async def test_a_second_start_while_one_runs_is_refused(db_session, axis):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    await shortlist.start_run(db_session, job, owner)

    with pytest.raises(PlatformError) as refused:
        await shortlist.start_run(db_session, job, owner)
    assert (refused.value.code, refused.value.status_code) == ("SHORTLIST_RUNNING", 409)


async def test_a_run_that_stopped_moving_no_longer_blocks_and_its_unfinished_cvs_are_freed(
    db_session, axis, scores
):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    left = await cv(db_session, owner, axis, 90)
    dead = await new_run(db_session, job, owner)
    await shortlist.process(db_session, dead.id, budget_seconds=0)  # chosen, then the worker died
    dead.last_progress_at = datetime.now(UTC) - shortlist.STALE_AFTER - timedelta(minutes=1)
    await db_session.flush()
    assert shortlist.run_view(dead)["stalled"] is True

    fresh = await shortlist.start_run(db_session, job, owner)
    await db_session.refresh(dead)
    assert dead.status == "abandoned"

    assert await shortlist.process(db_session, fresh.id, budget_seconds=60) == "done"
    assert scores.calls == [left.id]


async def test_the_page_gets_progress_and_counts(db_session, axis, scores):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    strong = await cv(db_session, owner, axis, 90)
    await cv(db_session, owner, axis, 85)
    scores[strong.id] = 90
    await run_all(db_session, job, owner)

    view = shortlist.run_view(await shortlist.latest_run(db_session, job.id))
    assert {k: view[k] for k in ("status", "total", "done", "added", "below_cutoff", "cutoff")} == {
        "status": "completed",
        "total": 2,
        "done": 2,
        "added": 1,
        "below_cutoff": 1,
        "cutoff": 65,
    }


# --- the endpoints' rules (service) -------------------------------------------------------------


@pytest.fixture
def no_worker(monkeypatch):
    queued = []
    monkeypatch.setattr(
        pool_tasks.run_job_shortlist_task, "delay", lambda run_id: queued.append(run_id)
    )
    return queued


async def test_a_colleague_can_start_one_and_the_worker_is_queued(db_session, axis, no_worker):
    owner, org = await company(db_session)
    colleague = await colleague_of(db_session, org)
    job = await job_of(db_session, owner, axis)
    service, _ = pool(db_session)

    view = await service.start_shortlist(job.id, colleague)

    assert view["status"] == "queued" and view["scope"] == "own"
    assert no_worker == [view["id"]]
    assert (await service.shortlist_status(job.id, colleague))["run"]["id"] == view["id"]


async def test_another_companys_job_is_not_found(db_session, axis, no_worker):
    owner, _ = await company(db_session)
    stranger, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    service, _ = pool(db_session)

    with pytest.raises(JobNotFoundError):
        await service.start_shortlist(job.id, stranger)
    with pytest.raises(JobNotFoundError):
        await service.shortlist_status(job.id, stranger)
    assert no_worker == []


async def test_starter_needs_an_upgrade_and_an_admin_never_does(
    db_session, axis, no_worker, monkeypatch
):
    from app.core.exceptions import PlanUpgradeRequiredException

    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    service, _ = pool(db_session)

    async def starter(self, user, job_id=None):
        return user.role == "ADMIN"

    monkeypatch.setattr(pool_service.TalentPoolService, "_can_auto_score", starter)
    with pytest.raises(PlanUpgradeRequiredException):
        await service.start_shortlist(job.id, owner)

    admin = await user(db_session, make_admin)
    view = await service.start_shortlist(job.id, admin)
    assert view["scope"] == "all"


async def test_score_against_job_no_longer_scores_the_shared_pool(db_session, axis, monkeypatch):
    owner, _ = await company(db_session)
    admin = await user(db_session, make_admin)
    job = await job_of(db_session, owner, axis)
    on_job = await cv(db_session, owner, axis, job=job)
    elevares = await cv(db_session, admin, axis)
    queued = []
    monkeypatch.setattr(
        ai_tasks.score_talent_pool_profile_task, "delay", lambda pid, jid: queued.append(pid)
    )
    service, _ = pool(db_session)

    result = await service.score_against_job(job.id, owner)

    assert str(on_job.id) in queued and str(elevares.id) not in queued
    assert result["queued"] == len(queued)


async def test_score_against_job_is_only_for_the_callers_company(db_session, axis):
    owner, _ = await company(db_session)
    stranger, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    service, _ = pool(db_session)

    with pytest.raises(JobNotFoundError):
        await service.score_against_job(job.id, stranger)


async def test_a_colleague_can_score_one_cv_against_their_companys_job(db_session, axis, monkeypatch):
    owner, org = await company(db_session)
    colleague = await colleague_of(db_session, org)
    stranger, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    one = await cv(db_session, owner, axis)
    monkeypatch.setattr(ai_tasks.score_talent_pool_profile_task, "delay", lambda *a: None)
    service, _ = pool(db_session)

    await service.score_profile_against_job(one.id, job.id, colleague)  # no error
    with pytest.raises(PermissionDeniedException):
        await service.score_profile_against_job(one.id, job.id, stranger)


def test_the_worker_task_hands_over_until_done(monkeypatch):
    calls = iter(["more", "done"])
    handed = []

    async def fake_run(run_id):
        return next(calls)

    monkeypatch.setattr(pool_tasks, "_run", fake_run)
    monkeypatch.setattr(pool_tasks.run_job_shortlist_task, "delay", handed.append)
    run_id = str(uuid.uuid4())

    pool_tasks.run_job_shortlist_task(run_id)
    assert handed == [run_id]
    pool_tasks.run_job_shortlist_task(run_id)
    assert handed == [run_id]


async def test_counts_are_one_row_per_job_and_cv(db_session, axis, scores):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    await cv(db_session, owner, axis, 90)
    await run_all(db_session, job, owner)
    await run_all(db_session, job, owner)

    rows = (
        await db_session.execute(
            select(func.count()).select_from(JobShortlistResult).where(JobShortlistResult.job_id == job.id)
        )
    ).scalar_one()
    assert rows == 1
