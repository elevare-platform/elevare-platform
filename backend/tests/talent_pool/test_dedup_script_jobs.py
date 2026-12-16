"""The merge script for plan 16.5: copies of one CV on different jobs become one CV on all of them,
each job keeping its own score and status, and nothing anyone wrote or typed in is lost."""

import uuid

import pytest
from sqlalchemy import select

from app.modules.ai.models import ParsedCVSubmission
from app.modules.saved_candidates.models import SavedCandidate
from app.modules.talent_pool import job_entries
from app.modules.talent_pool.models import JobShortlistRun
from scripts import dedup_talent_pool as script
from tests.conftest import make_admin, make_employer, make_job
from tests.interviews.conftest import make_interview, make_talent_pool_profile
from tests.talent_pool.test_dedup_script_person import FRESH, JULY, MARCH, entries_of


async def person(db_session, build=make_employer):
    user = build()
    db_session.add(user)
    await db_session.flush()
    return user


async def job_of(db_session, owner):
    job = make_job(owner.id)
    db_session.add(job)
    await db_session.flush()
    return job


async def copy_of(db_session, cv_hash, added_by, job=None, **row):
    submission = ParsedCVSubmission(
        filename="ada.pdf", parse_status="completed", cv_text_hash=cv_hash
    )
    db_session.add(submission)
    await db_session.flush()
    return await make_talent_pool_profile(
        db_session,
        added_by.id,
        parsed_submission_id=submission.id,
        sourced_for_job_id=job.id if job else None,
        **row,
    )


async def planned(db_session, cv_hash) -> list[script.Merge]:
    """The merges the script plans for this CV, from what it reads in the database."""
    profiles, children = await script.load(db_session)
    return script.plan_merges(
        [p for p in profiles if p["cv_text_hash"] == cv_hash], children, script.empty_text_hash()
    )


async def status_of(db_session, profile):
    await db_session.refresh(profile)
    return profile.status


async def test_copies_on_two_jobs_become_one_cv_on_both_with_each_jobs_score(db_session):
    cv = uuid.uuid4().hex
    owner = await person(db_session)
    accountant, auditor = await job_of(db_session, owner), await job_of(db_session, owner)
    first = await copy_of(db_session, cv, owner, accountant, ai_score=82)
    second = await copy_of(db_session, cv, owner, auditor, ai_score=61)
    (await job_entries.get(db_session, second.id, auditor.id)).status = "shortlisted"
    await db_session.flush()

    [merge] = await planned(db_session, cv)
    assert await script.merge_set(db_session, merge) is None

    entries = await entries_of(db_session, merge.keeper["id"])
    assert {job: (e.ai_score, e.status, e.in_pipeline) for job, e in entries.items()} == {
        accountant.id: (82, "new", True),
        auditor.id: (61, "shortlisted", True),
    }
    assert sorted([await status_of(db_session, first), await status_of(db_session, second)]) == [
        "archived",
        "new",
    ]
    assert await planned(db_session, cv) == []  # running it again finds nothing


async def test_copies_two_admins_added_are_one_pool_and_a_companys_copy_is_left_alone(db_session):
    from tests.conftest import make_organization_for

    cv = uuid.uuid4().hex
    one, two = await person(db_session, make_admin), await person(db_session, make_admin)
    owner = await person(db_session)
    await make_organization_for(db_session, owner)
    job = await job_of(db_session, owner)
    elevares = [await copy_of(db_session, cv, one), await copy_of(db_session, cv, two, job)]
    private = await copy_of(db_session, cv, owner, job)

    [merge] = await planned(db_session, cv)

    assert set(merge.ids) == {p.id for p in elevares}
    assert await script.merge_set(db_session, merge) is None
    assert await status_of(db_session, private) == "new"
    assert set(await entries_of(db_session, private.id)) == {job.id}


async def test_what_was_typed_in_and_noted_on_the_copy_is_kept(db_session):
    cv = uuid.uuid4().hex
    owner = await person(db_session)
    job = await job_of(db_session, owner)
    kept = await copy_of(db_session, cv, owner, job, ai_score=80)
    copy = await copy_of(
        db_session, cv, owner, override_name="Ada Obi", override_email="ada@gmail.com"
    )
    db_session.add_all([
        SavedCandidate(employer_id=owner.id, talent_pool_profile_id=kept.id, note="Call Monday"),
        SavedCandidate(employer_id=owner.id, talent_pool_profile_id=copy.id, note="Wants remote"),
    ])
    await db_session.flush()

    [merge] = await planned(db_session, cv)
    assert merge.keeper["id"] == kept.id
    assert await script.merge_set(db_session, merge) is None

    await db_session.refresh(kept)
    assert (kept.override_name, kept.override_email) == ("Ada Obi", "ada@gmail.com")
    saved = (await db_session.execute(
        select(SavedCandidate).where(SavedCandidate.employer_id == owner.id).execution_options(**FRESH)
    )).scalars().all()
    assert [(s.talent_pool_profile_id, s.note) for s in saved] == [(kept.id, "Call Monday\nWants remote")]


@pytest.mark.parametrize(
    ("kept_status", "copy_status", "after"),
    [
        ("archived", "shortlisted", "shortlisted"),
        ("shortlisted", "archived", "shortlisted"),
        ("archived", "new", "new"),
        ("new", "archived", "new"),
        ("archived", "archived", "archived"),
    ],
)
async def test_archiving_the_extra_copy_does_not_hide_the_person(
    db_session, kept_status, copy_status, after
):
    cv = uuid.uuid4().hex
    owner = await person(db_session)
    job = await job_of(db_session, owner)
    kept = await copy_of(db_session, cv, owner, job, ai_score=80)
    copy = await copy_of(db_session, cv, owner, job)
    (await job_entries.get(db_session, kept.id, job.id)).status = kept_status
    (await job_entries.get(db_session, copy.id, job.id)).status = copy_status
    await db_session.flush()

    [merge] = await planned(db_session, cv)
    assert merge.keeper["id"] == kept.id
    assert await script.merge_set(db_session, merge) is None

    assert (await entries_of(db_session, kept.id))[job.id].status == after


async def test_a_score_outside_the_pipeline_does_not_bring_an_archived_cv_back(db_session):
    """The copy only had a Talent Matches score for the job: its "new" means nothing."""
    cv = uuid.uuid4().hex
    owner = await person(db_session)
    job = await job_of(db_session, owner)
    kept = await copy_of(db_session, cv, owner, job, ai_score=80, created_at=MARCH)
    copy = await copy_of(db_session, cv, owner, created_at=JULY)
    (await job_entries.get(db_session, kept.id, job.id)).status = "archived"
    await job_entries.record_score(db_session, copy, job.id, {"ai_score": 70})

    [merge] = await planned(db_session, cv)
    assert await script.merge_set(db_session, merge) is None

    entry = (await entries_of(db_session, kept.id))[job.id]
    assert (entry.status, entry.ai_score, entry.in_pipeline) == ("archived", 80, True)


async def test_two_extra_copies_with_an_interview_for_one_job_are_left_for_a_person(db_session):
    """The kept one has none, but both copies do, and they would end up on the same CV."""
    cv = uuid.uuid4().hex
    owner = await person(db_session)
    job = await job_of(db_session, owner)
    other_job = await job_of(db_session, owner)
    await copy_of(db_session, cv, owner, other_job, ai_score=80)
    for _ in range(2):
        copy = await copy_of(db_session, cv, owner, job)
        await make_interview(db_session, job.id, copy.id)

    [merge] = await planned(db_session, cv)

    assert "interview" in await script.merge_set(db_session, merge)
    assert len(await planned(db_session, cv)) == 1  # nothing was changed


async def test_a_set_that_changed_after_it_was_planned_is_left_for_the_next_run(db_session):
    cv = uuid.uuid4().hex
    owner = await person(db_session)
    first, second = await copy_of(db_session, cv, owner), await copy_of(db_session, cv, owner)
    [merge] = await planned(db_session, cv)
    second.status = "promoted_pending"  # someone was invited meanwhile
    await db_session.flush()

    assert "run it again" in await script.merge_set(db_session, merge)
    assert await status_of(db_session, first) == "new"


async def test_a_running_shortlist_is_noticed_and_a_dead_one_is_not(db_session):
    from datetime import UTC, datetime, timedelta

    owner = await person(db_session)
    job = await job_of(db_session, owner)
    run = JobShortlistRun(
        job_id=job.id, scope="own", requested=50, status="running", last_progress_at=datetime.now(UTC)
    )
    db_session.add(run)
    await db_session.flush()
    assert await script.shortlist_running(db_session) is True

    run.last_progress_at = datetime.now(UTC) - timedelta(minutes=30)
    await db_session.flush()
    assert await script.shortlist_running(db_session) is False
