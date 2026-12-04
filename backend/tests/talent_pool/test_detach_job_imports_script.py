"""The script that takes wrongly imported CVs back off a job (the Zoho run of 2026-12-03).

It must keep every profile scored at or above the cut-off and every profile someone acted on,
never delete anything, never touch another source or another job, clear the job's score from the
ones it takes off, and be undoable from its undo file."""

import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from app.modules.interview_list.models import InterviewListEntry
from app.modules.saved_candidates.models import SavedCandidate
from app.modules.talent_pool.models import TalentPoolProfiles
from scripts import detach_job_imports as script
from tests.conftest import make_employer, make_job
from tests.interviews.conftest import make_interview, make_talent_pool_profile


def row(**overrides) -> dict:
    """A profile row as the script reads it."""
    data = {"id": uuid.uuid4(), "status": "new", "promoted_application_id": None, "ai_score": None}
    data.update(overrides)
    return data


# --- the rule (no database) -----------------------------------------------------------------


def test_a_score_at_the_cut_off_is_kept_and_one_below_is_taken_off():
    assert script.decide(row(ai_score=70), set(), 70).action == "keep_score"
    assert script.decide(row(ai_score=69), set(), 70).action == "detach"


def test_an_unscored_or_failed_profile_nobody_touched_is_taken_off():
    assert script.decide(row(ai_score=None), set(), 70).action == "detach"


def test_a_profile_someone_acted_on_is_kept_whatever_its_score():
    moved = row(status="shortlisted", ai_score=10)
    promoted = row(promoted_application_id=uuid.uuid4())
    touched = row(ai_score=5)

    assert script.decide(moved, set(), 70).action == "keep_acted"
    assert script.decide(promoted, set(), 70).action == "keep_acted"
    assert script.decide(touched, {touched["id"]}, 70).action == "keep_acted"


def test_an_archived_profile_counts_as_acted_on():
    """Someone archived it by hand: that is a decision about this job, leave it."""
    assert script.decide(row(status="archived"), set(), 70).action == "keep_acted"


# --- against a real database ----------------------------------------------------------------


async def setup(db_session):
    owner = make_employer()
    db_session.add(owner)
    await db_session.flush()
    job = make_job(owner.id, title="Junior Quantity Surveyor")
    other_job = make_job(owner.id, title="Site Engineer")
    db_session.add_all([job, other_job])
    await db_session.flush()
    return owner, job, other_job


async def imported(db_session, owner, job, **overrides):
    defaults = {"source": "zoho_import", "status": "new", "sourced_for_job_id": job.id}
    defaults.update(overrides)
    return await make_talent_pool_profile(db_session, owner.id, **defaults)


@pytest.mark.asyncio
async def test_a_real_run_keeps_the_right_ones_and_takes_the_rest_off(db_session):
    owner, job, _ = await setup(db_session)
    good = await imported(db_session, owner, job, ai_score=82)
    weak = await imported(
        db_session, owner, job, ai_score=41, ai_fit_summary="Not a surveyor",
        ai_strengths=["Customer service"], ai_score_job_hash="j", ai_score_cv_hash="c",
    )
    failed = await imported(db_session, owner, job, ai_score_failure="CV_UNREADABLE")
    saved = await imported(db_session, owner, job, ai_score=20)
    listed = await imported(db_session, owner, job, ai_score=20)
    interviewed = await imported(db_session, owner, job, ai_score=20)
    db_session.add_all([
        SavedCandidate(employer_id=owner.id, talent_pool_profile_id=saved.id),
        InterviewListEntry(employer_id=owner.id, talent_pool_profile_id=listed.id, job_id=job.id),
    ])
    await make_interview(db_session, job.id, interviewed.id)
    await db_session.flush()

    counts, detached, changed = await script.plan_and_detach(db_session, job.id, "zoho_import", 70)
    await db_session.flush()

    assert counts == {"keep_score": 1, "keep_acted": 3, "detach": 2}
    assert {r["id"] for r in detached} == {weak.id, failed.id} and changed == 2
    for profile in (good, saved, listed, interviewed):
        await db_session.refresh(profile)
        assert profile.sourced_for_job_id == job.id
    await db_session.refresh(good)
    assert good.ai_score == 82
    for profile in (weak, failed):
        await db_session.refresh(profile)
        assert profile.sourced_for_job_id is None
        assert profile.ai_score is None and profile.ai_fit_summary is None and profile.ai_strengths is None
        assert profile.ai_score_job_hash is None and profile.ai_score_cv_hash is None
        assert profile.ai_score_failure is None and profile.status == "new"
    # nothing was deleted, and the saved row and list entry are still there
    assert await db_session.get(TalentPoolProfiles, weak.id) is not None
    assert (await db_session.execute(select(SavedCandidate))).scalars().one().talent_pool_profile_id == saved.id


@pytest.mark.asyncio
async def test_other_sources_and_other_jobs_are_never_touched(db_session):
    owner, job, other_job = await setup(db_session)
    uploaded = await imported(db_session, owner, job, source="email", ai_score=10)
    elsewhere = await imported(db_session, owner, other_job, ai_score=10)

    counts, _, changed = await script.plan_and_detach(db_session, job.id, "zoho_import", 70)

    assert sum(counts.values()) == 0 and changed == 0
    for profile in (uploaded, elsewhere):
        await db_session.refresh(profile)
        assert profile.sourced_for_job_id is not None and profile.ai_score == 10


@pytest.mark.asyncio
async def test_running_it_twice_changes_nothing_the_second_time(db_session):
    owner, job, _ = await setup(db_session)
    await imported(db_session, owner, job, ai_score=30)

    await script.plan_and_detach(db_session, job.id, "zoho_import", 70)
    counts, _, changed = await script.plan_and_detach(db_session, job.id, "zoho_import", 70)

    assert sum(counts.values()) == 0 and changed == 0


@pytest.mark.asyncio
async def test_the_undo_file_puts_everything_back(db_session):
    owner, job, _ = await setup(db_session)
    computed_at = datetime(2026, 12, 3, 17, 5, tzinfo=UTC)
    weak = await imported(
        db_session, owner, job, ai_score=41, ai_fit_summary="Not a surveyor",
        ai_strengths=["Customer service"], ai_weaknesses=["No QS work"],
        ai_score_job_hash="j", ai_score_cv_hash="c", ai_score_computed_at=computed_at,
    )

    _, detached, _ = await script.plan_and_detach(db_session, job.id, "zoho_import", 70)
    backup = script.to_backup(detached)
    restored = await script.restore(db_session, backup)
    await db_session.flush()
    await db_session.refresh(weak)

    assert restored == 1
    assert weak.sourced_for_job_id == job.id and weak.ai_score == 41
    assert weak.ai_fit_summary == "Not a surveyor"
    assert weak.ai_strengths == ["Customer service"] and weak.ai_weaknesses == ["No QS work"]
    assert weak.ai_score_job_hash == "j" and weak.ai_score_cv_hash == "c"
    assert weak.ai_score_computed_at == computed_at


@pytest.mark.asyncio
async def test_undo_leaves_a_profile_that_is_on_a_job_again_alone(db_session):
    """Between the run and the undo, someone put the CV on another job: keep that."""
    owner, job, other_job = await setup(db_session)
    weak = await imported(db_session, owner, job, ai_score=41)
    _, detached, _ = await script.plan_and_detach(db_session, job.id, "zoho_import", 70)
    backup = script.to_backup(detached)
    weak.sourced_for_job_id = other_job.id
    weak.ai_score = 77
    await db_session.flush()

    restored = await script.restore(db_session, backup)
    await db_session.refresh(weak)

    assert restored == 0 and weak.sourced_for_job_id == other_job.id and weak.ai_score == 77


def test_apply_without_yes_is_refused():
    assert script.main(["--job-id", str(uuid.uuid4()), "--apply"]) == 2
