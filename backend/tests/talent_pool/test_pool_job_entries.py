"""Plan 5B: a pool CV's score and status per job (``talent_pool_job_entries``).

Step 2: the job screens read the entries; a CV's status for a job is set only on its entry
(by someone who may manage that job); a score for a job the CV is not on goes only to that
job's entry, outside its pipeline; "Remove from pool" is the CV-wide archive. The scoring task
runs for real with the model faked."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.core.exceptions import (
    JobNotFoundError,
    PermissionDeniedException,
    SubmissionNotFound,
    ValidationException,
)
from app.modules.ai.enums import CVParsingStatus
from app.modules.ai.scoring_outcome import SCORING_FAILED, ScoringFailed
from app.modules.ai.tasks import job_scoring_hash
from app.modules.rescore.repository import RescoreRepository
from app.modules.talent_pool import job_entries
from app.modules.talent_pool.models import TalentPoolJobEntry
from app.modules.talent_pool.repository import TalentPoolRepository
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
from tests.conftest import make_admin, make_employer, make_job
from tests.interviews.conftest import make_talent_pool_profile

# A job whose score means something else (make_job's defaults are one role).
OTHER_ROLE = {"title": "Site Engineer", "required_skills": ["AutoCAD", "Site supervision"]}


async def entries(db_session, profile):
    return (
        (
            await db_session.execute(
                select(TalentPoolJobEntry)
                .where(TalentPoolJobEntry.talent_pool_profile_id == profile.id)
                .execution_options(populate_existing=True)
            )
        )
        .scalars()
        .all()
    )


async def an_employer(db_session):
    employer = make_employer()
    db_session.add(employer)
    await db_session.flush()
    return employer


async def an_admin(db_session):
    admin = make_admin()
    db_session.add(admin)
    await db_session.flush()
    return admin


async def a_job(db_session, employer=None, **fields):
    if employer is None:
        employer = await an_employer(db_session)
    job = make_job(employer.id, **fields)
    db_session.add(job)
    await db_session.flush()
    return employer, job


async def on_job(db_session, employer, job, **row):
    """A CV of ``employer``'s on ``job``, with its entry, as every upload path makes it."""
    profile = await make_talent_pool_profile(
        db_session,
        employer.id,
        with_entry=False,
        sourced_for_job_id=job.id,
        status="new",
        **row,
    )
    await job_entries.mirror(db_session, profile, added_by=employer.id)
    return profile


def service(db_session):
    return TalentPoolService(db_session, cv_service=None)


def status(value, job=None):
    return TalentPoolStatusUpdateRequest(status=value, job_id=job.id if job else None)


# The scoring task


@pytest.mark.asyncio
async def test_a_score_for_the_cvs_own_job_goes_to_its_entry(db_session, monkeypatch):
    profile, run, _ = await talent_pool_case(db_session, READABLE)
    use_ai(monkeypatch, FakeAI(GOOD))

    await run()

    [entry] = await entries(db_session, profile)
    assert entry.job_id == profile.sourced_for_job_id and entry.in_pipeline
    assert (entry.ai_score, entry.ai_fit_summary) == (72, "A strong fit for the role.")
    assert entry.ai_score_job_hash == profile.ai_score_job_hash and entry.status == "new"
    assert profile.ai_score == 72  # the CV's own columns still follow its own job


@pytest.mark.asyncio
async def test_a_failed_scoring_for_its_own_job_goes_to_its_entry(db_session, monkeypatch):
    profile, run, _ = await talent_pool_case(db_session, READABLE)
    use_ai(monkeypatch, FakeAI(FAILED, FAILED))

    with pytest.raises(ScoringFailed):
        await run()

    [entry] = await entries(db_session, profile)
    assert entry.ai_score is None and entry.ai_score_failure == SCORING_FAILED


@pytest.mark.asyncio
async def test_a_score_for_another_job_goes_only_to_that_jobs_entry(db_session, monkeypatch):
    from app.modules.ai import tasks as ai_tasks

    profile, _, _ = await talent_pool_case(db_session, READABLE)
    _, other_job = await a_job(db_session, **OTHER_ROLE)
    fake = FakeAI(GOOD)
    use_ai(monkeypatch, fake)

    # Talent Matches "score this profile" against a job the CV is not on.
    await ai_tasks._score_talent_pool_profile_async(str(profile.id), str(other_job.id))

    await db_session.refresh(profile)
    assert profile.ai_score is None  # no longer overwrites the CV's own job's slot
    by_job = {entry.job_id: entry for entry in await entries(db_session, profile)}
    assert by_job[profile.sourced_for_job_id].ai_score is None  # its own job got nothing
    other = by_job[other_job.id]
    assert other.ai_score == 72 and not other.in_pipeline  # outside that job's pipeline

    # Asked again with nothing changed: no second paid call.
    await ai_tasks._score_talent_pool_profile_async(str(profile.id), str(other_job.id))
    assert fake.calls == 1


@pytest.mark.asyncio
async def test_a_failure_for_another_job_leaves_the_cvs_own_columns(db_session, monkeypatch):
    from app.modules.ai import tasks as ai_tasks

    profile, _, _ = await talent_pool_case(db_session, READABLE, ai_score=60)
    profile.ai_fit_summary = "For its own job"
    _, other_job = await a_job(db_session, **OTHER_ROLE)
    use_ai(monkeypatch, FakeAI(FAILED, FAILED))

    with pytest.raises(ScoringFailed):
        await ai_tasks._score_talent_pool_profile_async(str(profile.id), str(other_job.id))

    await db_session.refresh(profile)
    assert profile.ai_score == 60 and profile.ai_score_failure is None
    [other] = [e for e in await entries(db_session, profile) if e.job_id == other_job.id]
    assert other.ai_score_failure == SCORING_FAILED and not other.in_pipeline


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
async def test_putting_a_cv_on_a_job_again_keeps_its_status_and_who_added_it(db_session):
    employer, job = await a_job(db_session)
    profile = await on_job(db_session, employer, job)
    [entry] = await entries(db_session, profile)
    entry.status, entry.in_pipeline = "shortlisted", False
    await db_session.flush()

    await job_entries.mirror(db_session, profile, added_by=None)

    [entry] = await entries(db_session, profile)
    assert (entry.status, entry.added_by, entry.in_pipeline) == (
        "shortlisted",
        employer.id,
        True,
    )


# Status for one job (the security fix of 2026-12-11)


@pytest.mark.asyncio
async def test_a_status_change_sets_the_jobs_entry_not_the_cv(db_session):
    employer, job = await a_job(db_session)
    profile = await on_job(db_session, employer, job)

    response = await service(db_session).update_status(
        profile.id, status("archived"), employer  # no job_id: the job it is on
    )

    [entry] = await entries(db_session, profile)
    assert entry.status == "archived" and response.status == "archived"
    await db_session.refresh(profile)
    assert profile.status == "new"  # still in the pool for every other job


@pytest.mark.asyncio
async def test_a_company_cannot_set_a_status_on_another_companys_job(db_session):
    employer, job = await a_job(db_session)
    profile = await on_job(db_session, employer, job)
    stranger = await an_employer(db_session)

    with pytest.raises(SubmissionNotFound):  # cannot even tell the CV exists
        await service(db_session).update_status(profile.id, status("archived"), stranger)

    # Nor on another company's job for a CV it can see (Elevare's).
    admin = await an_admin(db_session)
    elevare_cv = await on_job(db_session, admin, job)
    with pytest.raises(JobNotFoundError):
        await service(db_session).update_status(elevare_cv.id, status("archived"), stranger)
    [entry] = await entries(db_session, elevare_cv)
    assert entry.status == "new"


@pytest.mark.asyncio
async def test_shortlisting_elevares_cv_marks_only_the_companys_job(db_session, monkeypatch):
    admin = await an_admin(db_session)
    elevare_cv = await make_talent_pool_profile(
        db_session, admin.id, status="new", override_email="ada@example.com"
    )
    employer, job = await a_job(db_session)
    sent = []

    async def record(self, p):
        sent.append(p.id)

    monkeypatch.setattr(TalentPoolService, "_send_shortlisted_email", record)

    await service(db_session).update_status(
        elevare_cv.id, status("shortlisted", job), employer
    )

    [entry] = await entries(db_session, elevare_cv)
    assert (entry.job_id, entry.status, entry.in_pipeline) == (job.id, "shortlisted", False)
    await db_session.refresh(elevare_cv)
    assert elevare_cv.status == "new"
    assert sent == []  # Elevare's candidate is reached through an introduction


@pytest.mark.asyncio
async def test_the_shortlisted_email_goes_once_for_the_companys_own_cv(db_session, monkeypatch):
    employer, job = await a_job(db_session)
    profile = await on_job(db_session, employer, job)
    sent = []

    async def record(self, p):
        sent.append(p.id)

    monkeypatch.setattr(TalentPoolService, "_send_shortlisted_email", record)

    for _ in range(2):  # a double click
        await service(db_session).update_status(profile.id, status("shortlisted"), employer)

    assert sent == [profile.id]


@pytest.mark.asyncio
async def test_a_cv_on_no_job_needs_a_job_for_its_status(db_session):
    employer = await an_employer(db_session)
    profile = await make_talent_pool_profile(db_session, employer.id, status="new")

    with pytest.raises(ValidationException):
        await service(db_session).update_status(profile.id, status("archived"), employer)
    with pytest.raises(ValidationException):
        await service(db_session).update_status(profile.id, status("promoted"), employer)


# Remove from pool / Return to pool


@pytest.mark.asyncio
async def test_the_cvs_company_removes_it_from_the_pool_and_returns_it(db_session):
    employer, job = await a_job(db_session)
    profile = await on_job(db_session, employer, job)

    removed = await service(db_session).set_in_pool(profile.id, employer, in_pool=False)
    assert removed.removed_from_pool and profile.status == "archived"
    [entry] = await entries(db_session, profile)
    assert entry.status == "new"  # its per-job status is left alone

    back = await service(db_session).set_in_pool(profile.id, employer, in_pool=True)
    assert not back.removed_from_pool and profile.status == "new"


@pytest.mark.asyncio
async def test_only_an_admin_removes_elevares_cv(db_session):
    admin = await an_admin(db_session)
    elevare_cv = await make_talent_pool_profile(db_session, admin.id, status="new")
    employer = await an_employer(db_session)

    with pytest.raises(PermissionDeniedException):
        await service(db_session).set_in_pool(elevare_cv.id, employer, in_pool=False)
    await service(db_session).set_in_pool(elevare_cv.id, admin, in_pool=False)
    assert elevare_cv.status == "archived"


@pytest.mark.asyncio
async def test_another_companys_cv_cannot_be_removed_or_even_found(db_session):
    employer = await an_employer(db_session)
    profile = await make_talent_pool_profile(db_session, employer.id, status="new")
    stranger = await an_employer(db_session)

    with pytest.raises(SubmissionNotFound):
        await service(db_session).set_in_pool(profile.id, stranger, in_pool=False)


@pytest.mark.asyncio
async def test_a_promoted_cv_stays_in_the_pool(db_session):
    employer = await an_employer(db_session)
    profile = await make_talent_pool_profile(db_session, employer.id, status="promoted")

    with pytest.raises(ValidationException):
        await service(db_session).set_in_pool(profile.id, employer, in_pool=False)


# The job's pipeline reads the entries


@pytest.mark.asyncio
async def test_the_pipeline_filters_and_sorts_by_the_jobs_entry(db_session):
    employer, job = await a_job(db_session)
    high = await on_job(db_session, employer, job, ai_score=10)
    low = await on_job(db_session, employer, job, ai_score=95)
    for profile, score, state in ((high, 90, "shortlisted"), (low, 50, "new")):
        [entry] = await entries(db_session, profile)
        entry.ai_score, entry.status = score, state
    await db_session.flush()
    repo = TalentPoolRepository(db_session)

    page = await repo.list(job_id=job.id, viewer_id=employer.id, limit=1)
    assert [p.id for p in page["items"]] == [high.id]
    rest = await repo.list(
        job_id=job.id, viewer_id=employer.id, limit=1, cursor=page["next_cursor"]
    )
    assert [p.id for p in rest["items"]] == [low.id]

    shortlisted = await repo.list(job_id=job.id, viewer_id=employer.id, status="shortlisted")
    assert [p.id for p in shortlisted["items"]] == [high.id]
    above = await repo.list(job_id=job.id, viewer_id=employer.id, min_score=60)
    assert [p.id for p in above["items"]] == [high.id]

    listed = await service(db_session).list_profiles(
        None, None, job.id, None, 20, employer
    )
    shown = {item.id: (item.status, item.ai_score) for item in listed["items"]}
    assert shown == {high.id: ("shortlisted", 90), low.id: ("new", 50)}


@pytest.mark.asyncio
async def test_one_profile_view_shows_the_score_for_the_job_it_is_opened_from(db_session):
    employer, job = await a_job(db_session)
    _, other_job = await a_job(db_session, employer, **OTHER_ROLE)
    profile = await on_job(db_session, employer, job)
    other = await job_entries.get_or_make(db_session, profile, other_job.id)
    other.ai_score, other.ai_fit_summary = 77, "For the other job"
    other.ai_score_job_hash = job_scoring_hash(other_job)
    await db_session.flush()

    from_other = await service(db_session).get_profile(profile.id, employer, other_job.id)
    from_own = await service(db_session).get_profile(profile.id, employer, job.id)

    assert (from_other.ai_score, from_other.ai_fit_summary) == (77, "For the other job")
    assert from_own.ai_score is None


@pytest.mark.asyncio
async def test_a_cv_whose_only_score_is_for_another_job_counts_as_unscored(db_session):
    """The 142 CVs the copy script left without a score for their own job."""
    employer, job = await a_job(db_session)
    _, other_job = await a_job(db_session, employer, **OTHER_ROLE)
    profile = await on_job(
        db_session,
        employer,
        job,
        parsed_submission_id=None,
        ai_score=70,
        ai_fit_summary="For the other job",
        ai_score_job_hash=job_scoring_hash(other_job),
    )
    # Needs a CV to be rescored.
    from tests.ai.test_scoring_failure import _submission

    submission = await _submission(db_session, READABLE, CVParsingStatus.COMPLETED.value)
    profile.parsed_submission_id = submission.id
    await db_session.flush()

    unscored = await TalentPoolRepository(db_session).list_unscored_for_job(job.id)
    assert profile.id in {p.id for p in unscored}
    later = datetime.now(UTC) + timedelta(hours=2)  # past the "stuck" wait
    assert await RescoreRepository(db_session).count_pipeline(job.id, later) == 1


# The copy script


@pytest.mark.asyncio
async def test_the_copy_script_copies_only_scores_for_the_cvs_own_job(db_session):
    employer, job = await a_job(db_session)
    _, other_job = await a_job(db_session, employer, **OTHER_ROLE)
    own = await make_talent_pool_profile(
        db_session,
        employer.id,
        with_entry=False,  # from before the table
        sourced_for_job_id=job.id,
        status="shortlisted",
        ai_score=80,
        ai_score_job_hash=job_scoring_hash(job),
    )
    stale = await make_talent_pool_profile(
        db_session,
        employer.id,
        with_entry=False,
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
