"""The merge script after plan 5B and 16.1/16.2 (decisions of 2026-12-13/14): it still merges
only copies of the SAME CV file, and now moves per-job scores and statuses, shortlist results and
"seen" marks with them. Different CVs of the same person are never merged: the screens show
their newest instead."""

import uuid
from collections import Counter
from datetime import UTC, datetime

from sqlalchemy import select

from app.modules.ai.models import ParsedCVSubmission
from app.modules.seen.models import TalentPoolProfileView
from app.modules.talent_pool.models import (
    JobShortlistResult,
    JobShortlistRun,
    TalentPoolJobEntry,
)
from scripts import dedup_talent_pool as script
from tests.conftest import make_employer, make_job
from tests.interviews.conftest import make_talent_pool_profile
from tests.talent_pool.test_dedup_script import EMPTY, profile

MARCH = datetime(2026, 3, 1, tzinfo=UTC)
JULY = datetime(2026, 7, 1, tzinfo=UTC)
FRESH = {"populate_existing": True}  # the script changes rows with plain SQL


def test_different_cvs_of_the_same_person_are_never_merged():
    """Ada's March and July CVs for the same job: both stay; the pipeline shows the newest."""
    march = profile(cv_text_hash="cv-a", contact_email="ada@gmail.com", sourced_for_job_id="job-1")
    july = profile(cv_text_hash="cv-b", contact_email="ada@gmail.com", sourced_for_job_id="job-1")

    assert script.plan_merges([march, july], Counter(), EMPTY) == []


async def two_copies_on_a_job(db_session):
    """Two copies of the same CV file in one employer's pool, both on one job."""
    owner = make_employer()
    db_session.add(owner)
    await db_session.flush()
    job = make_job(owner.id)
    db_session.add(job)
    await db_session.flush()
    rows = []
    for when in (MARCH, JULY):
        submission = ParsedCVSubmission(
            filename="ada.pdf", parse_status="COMPLETED", cv_text_hash=uuid.uuid4().hex
        )
        db_session.add(submission)
        await db_session.flush()
        rows.append(
            await make_talent_pool_profile(
                db_session,
                owner.id,
                parsed_submission_id=submission.id,
                sourced_for_job_id=job.id,
                created_at=when,
                with_entry=False,
            )
        )
    return owner, job, rows[0], rows[1]


def as_row(p) -> dict:
    return {
        "id": p.id, "added_by": p.added_by, "sourced_for_job_id": p.sourced_for_job_id,
        "candidate_profile_id": None, "promoted_application_id": None, "ai_score": None,
        "created_at": p.created_at, "status": p.status, "cv_text_hash": "same",
    }


async def entry(db_session, profile_row, job_id, **fields):
    row = TalentPoolJobEntry(job_id=job_id, talent_pool_profile_id=profile_row.id, **fields)
    db_session.add(row)
    await db_session.flush()
    return row


async def entries_of(db_session, profile_id):
    found = await db_session.execute(
        select(TalentPoolJobEntry)
        .where(TalentPoolJobEntry.talent_pool_profile_id == profile_id)
        .execution_options(**FRESH)
    )
    return {e.job_id: e for e in found.scalars()}


async def test_on_a_job_both_were_on_a_shortlist_and_a_missing_score_are_kept(db_session):
    _, job, copy, kept = await two_copies_on_a_job(db_session)
    await entry(db_session, copy, job.id, ai_score=75, ai_fit_summary="Strong costing", status="shortlisted")
    await entry(db_session, kept, job.id, status="new")

    await script.merge_one(db_session, script.Merge(as_row(kept), [as_row(copy)], "test"))

    row = (await entries_of(db_session, kept.id))[job.id]
    assert (row.ai_score, row.ai_fit_summary) == (75, "Strong costing")  # the same CV's score
    assert row.status == "shortlisted"  # the employer's shortlist is not undone
    assert await entries_of(db_session, copy.id) == {}


async def test_the_kept_profiles_own_score_is_not_overwritten(db_session):
    _, job, copy, kept = await two_copies_on_a_job(db_session)
    await entry(db_session, copy, job.id, ai_score=75)
    await entry(db_session, kept, job.id, ai_score=80)

    await script.merge_one(db_session, script.Merge(as_row(kept), [as_row(copy)], "test"))

    assert (await entries_of(db_session, kept.id))[job.id].ai_score == 80


async def test_a_score_for_a_job_only_the_copy_had_moves_over(db_session):
    owner, job, copy, kept = await two_copies_on_a_job(db_session)
    other_job = make_job(owner.id)
    db_session.add(other_job)
    await db_session.flush()
    await entry(db_session, copy, other_job.id, ai_score=88, in_pipeline=False)

    await script.merge_one(db_session, script.Merge(as_row(kept), [as_row(copy)], "test"))

    assert (await entries_of(db_session, kept.id))[other_job.id].ai_score == 88


async def test_shortlist_results_and_seen_marks_move_to_the_kept_profile(db_session):
    owner, job, copy, kept = await two_copies_on_a_job(db_session)
    run = JobShortlistRun(job_id=job.id, scope="own", requested=50)
    db_session.add(run)
    await db_session.flush()
    db_session.add_all([
        JobShortlistResult(run_id=run.id, job_id=job.id, talent_pool_profile_id=copy.id, outcome="below_cutoff"),
        TalentPoolProfileView(employer_id=owner.id, talent_pool_profile_id=copy.id, viewed_at=MARCH),
        TalentPoolProfileView(employer_id=owner.id, talent_pool_profile_id=kept.id, viewed_at=JULY),
    ])
    await db_session.flush()

    await script.merge_one(db_session, script.Merge(as_row(kept), [as_row(copy)], "test"))

    results = (await db_session.execute(select(JobShortlistResult).where(JobShortlistResult.job_id == job.id), execution_options=FRESH)).scalars().all()
    assert [r.talent_pool_profile_id for r in results] == [kept.id]  # never paid for twice
    views = (await db_session.execute(select(TalentPoolProfileView).where(TalentPoolProfileView.employer_id == owner.id), execution_options=FRESH)).scalars().all()
    assert [v.talent_pool_profile_id for v in views] == [kept.id]  # one mark, not two


async def test_a_cv_linked_to_a_candidates_account_is_not_loaded(db_session):
    from tests.interviews.conftest import make_candidate_profile, make_candidate_user

    _, _, copy, _ = await two_copies_on_a_job(db_session)
    user = make_candidate_user()
    db_session.add(user)
    await db_session.flush()
    candidate = await make_candidate_profile(db_session, user)
    copy.linked_candidate_profile_id = candidate.id
    await db_session.flush()

    profiles, _ = await script.load(db_session)

    assert copy.id not in {p["id"] for p in profiles}
