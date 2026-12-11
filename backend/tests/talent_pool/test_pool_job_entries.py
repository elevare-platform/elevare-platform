"""Plan 5B step 1b: every write that changes a pool CV's status or score for the job it is on, or
puts it on a job, also writes its entry for that job (``talent_pool_job_entries``); a score for
another job never lands there. The scoring task runs for real with the model faked."""

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.modules.ai.scoring_outcome import SCORING_FAILED, ScoringFailed
from app.modules.ai.tasks import job_scoring_hash
from app.modules.talent_pool import job_entries
from app.modules.talent_pool.models import TalentPoolJobEntry
from app.modules.talent_pool.schema import TalentPoolStatusUpdateRequest
from app.modules.talent_pool.service import TalentPoolService
from scripts.backfill_pool_job_entries import backfill
from tests.ai.test_scoring_failure import (  # noqa: F401  (task_environment is an autouse fixture)
    FAILED,
    GOOD,
    READABLE,
    FakeAI,
    talent_pool_case,
    task_environment,
    use_ai,
)
from tests.conftest import make_employer, make_job
from tests.interviews.conftest import make_talent_pool_profile

# A job whose score means something else (make_job's defaults are one role).
OTHER_ROLE = {"title": "Site Engineer", "required_skills": ["AutoCAD", "Site supervision"]}


async def entries(db_session, profile):
    return (
        (
            await db_session.execute(
                select(TalentPoolJobEntry).where(
                    TalentPoolJobEntry.talent_pool_profile_id == profile.id
                )
            )
        )
        .scalars()
        .all()
    )


async def a_job(db_session, employer=None, **fields):
    if employer is None:
        employer = make_employer()
        db_session.add(employer)
        await db_session.flush()
    job = make_job(employer.id, **fields)
    db_session.add(job)
    await db_session.flush()
    return employer, job


# The scoring task


@pytest.mark.asyncio
async def test_a_score_for_the_cvs_own_job_goes_to_its_entry(db_session, monkeypatch):
    profile, run, _ = await talent_pool_case(db_session, READABLE)
    use_ai(monkeypatch, FakeAI(GOOD))

    await run()

    [entry] = await entries(db_session, profile)
    assert entry.job_id == profile.sourced_for_job_id
    assert (entry.ai_score, entry.ai_fit_summary) == (72, "A strong fit for the role.")
    assert entry.ai_score_job_hash == profile.ai_score_job_hash and entry.status == "new"


@pytest.mark.asyncio
async def test_a_failed_scoring_for_its_own_job_goes_to_its_entry(db_session, monkeypatch):
    profile, run, _ = await talent_pool_case(db_session, READABLE)
    use_ai(monkeypatch, FakeAI(FAILED, FAILED))

    with pytest.raises(ScoringFailed):
        await run()

    [entry] = await entries(db_session, profile)
    assert entry.ai_score is None and entry.ai_score_failure == SCORING_FAILED


@pytest.mark.asyncio
async def test_a_score_against_another_job_never_lands_on_its_own_jobs_entry(
    db_session, monkeypatch
):
    from app.modules.ai import tasks as ai_tasks

    profile, _, _ = await talent_pool_case(db_session, READABLE)
    _, other_job = await a_job(db_session, **OTHER_ROLE)
    use_ai(monkeypatch, FakeAI(GOOD))

    # Talent Matches "score this profile" against a job the CV is not on.
    await ai_tasks._score_talent_pool_profile_async(str(profile.id), str(other_job.id))

    assert profile.ai_score == 72  # the old single slot, as before
    # Its own job's entry carries its status, never the other job's score.
    [entry] = await entries(db_session, profile)
    assert entry.job_id == profile.sourced_for_job_id != other_job.id
    assert entry.ai_score is None and entry.ai_fit_summary is None


# The helper's rule


@pytest.mark.asyncio
async def test_a_cv_on_no_job_has_no_entry(db_session):
    employer, _ = await a_job(db_session)
    profile = await make_talent_pool_profile(db_session, employer.id)

    await job_entries.mirror(db_session, profile)

    assert await entries(db_session, profile) == []


@pytest.mark.asyncio
async def test_a_failure_that_keeps_another_jobs_real_score_does_not_copy_it(db_session):
    employer, own_job = await a_job(db_session)
    _, other_job = await a_job(db_session, employer, **OTHER_ROLE)
    profile = await make_talent_pool_profile(
        db_session,
        employer.id,
        sourced_for_job_id=own_job.id,
        ai_score=88,
        ai_fit_summary="For the other job",
        ai_score_job_hash=job_scoring_hash(other_job),
        ai_score_failure=SCORING_FAILED,
    )

    # Scoring it for its own job failed; the failure kept the other job's real score.
    await job_entries.mirror(db_session, profile, result_for_job_id=own_job.id)

    [entry] = await entries(db_session, profile)
    assert entry.ai_score is None and entry.ai_fit_summary is None


@pytest.mark.asyncio
async def test_the_entry_is_updated_not_duplicated_and_keeps_who_added_it(db_session):
    employer, job = await a_job(db_session)
    profile = await make_talent_pool_profile(
        db_session, employer.id, sourced_for_job_id=job.id, status="new"
    )
    await job_entries.mirror(db_session, profile, added_by=employer.id)
    profile.status = "shortlisted"

    await job_entries.mirror(db_session, profile, added_by=None)

    [entry] = await entries(db_session, profile)
    await db_session.refresh(entry)
    assert entry.status == "shortlisted" and entry.added_by == employer.id


@pytest.mark.asyncio
async def test_promoted_stays_on_the_cv_and_leaves_the_entrys_status(db_session):
    employer, job = await a_job(db_session)
    profile = await make_talent_pool_profile(
        db_session, employer.id, sourced_for_job_id=job.id, status="shortlisted"
    )
    await job_entries.mirror(db_session, profile)
    profile.status = "promoted"

    await job_entries.mirror(db_session, profile)

    [entry] = await entries(db_session, profile)
    await db_session.refresh(entry)
    assert entry.status == "shortlisted"


# Status changes on the Talent Pool page


@pytest.mark.asyncio
async def test_archiving_a_cv_archives_its_entry_for_its_job(db_session):
    employer, job = await a_job(db_session)
    profile = await make_talent_pool_profile(
        db_session, employer.id, sourced_for_job_id=job.id, status="new"
    )

    await TalentPoolService(db_session, cv_service=None).update_status(
        profile.id, TalentPoolStatusUpdateRequest(status="archived")
    )

    [entry] = await entries(db_session, profile)
    assert entry.status == "archived"


# The copy script


@pytest.mark.asyncio
async def test_the_copy_script_copies_only_scores_for_the_cvs_own_job(db_session):
    employer, job = await a_job(db_session)
    _, other_job = await a_job(db_session, employer, **OTHER_ROLE)
    own = await make_talent_pool_profile(
        db_session,
        employer.id,
        sourced_for_job_id=job.id,
        status="shortlisted",
        ai_score=80,
        ai_score_job_hash=job_scoring_hash(job),
    )
    stale = await make_talent_pool_profile(
        db_session,
        employer.id,
        sourced_for_job_id=job.id,
        ai_score=41,
        ai_score_job_hash=job_scoring_hash(other_job),
    )
    no_job = await make_talent_pool_profile(db_session, employer.id, ai_score=50)
    # The script detaches what it loads, so keep plain ids.
    own, stale, no_job = (SimpleNamespace(id=p.id) for p in (own, stale, no_job))
    await db_session.commit()

    dry = await backfill(db_session, apply=False)
    assert await entries(db_session, own) == []  # the dry run changes nothing
    counts = await backfill(db_session, apply=True)
    again = await backfill(db_session, apply=True)

    [own_entry] = await entries(db_session, own)
    [stale_entry] = await entries(db_session, stale)
    assert (own_entry.ai_score, own_entry.status) == (80, "shortlisted")
    assert (stale_entry.ai_score, stale_entry.status) == (None, "new")
    assert await entries(db_session, no_job) == []
    assert dry["made"] == counts["made"] >= 2
    assert counts["with_score"] >= 1 and counts["score_for_another_job"] >= 1
    assert again["made"] == 0  # safe to run again
