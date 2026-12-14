"""One person shows once in Talent Matches and Candidate Search, with their newest CV
(``repository.newest_copy_of_person``; decision of 2026-12-13, plan 16.2).

Ada sent one CV for a software job and another for a technical assistant job. Each job keeps the
CV sent for it; searching the pool shows her once."""

import random
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.modules.talent_pool.models import TalentPoolJobEntry
from app.modules.talent_pool.repository import TalentPoolRepository
from tests.conftest import make_admin
from tests.talent_pool.test_job_shortlist import (
    DIMS,
    colleague_of,
    company,
    cv,
    job_of,
    user,
)
from tests.talent_pool.test_talent_matches_ranking import matches


@pytest.fixture
def axis():
    """Each test ranks around its own axis, so rows other tests left behind never come close."""
    return random.randrange(DIMS)


MARCH = datetime(2026, 3, 1, tzinfo=UTC)
JULY = datetime(2026, 7, 1, tzinfo=UTC)


def an_email() -> str:
    return f"ada.{uuid.uuid4().hex[:10]}@gmail.com"


async def offered(db_session, job, viewer, ours):
    """Which of ``ours`` Talent Matches and Candidate Search show ``viewer``."""
    matched = {p.id for p, _, _ in await matches(db_session, job, viewer, limit=1000)}
    searched = await TalentPoolRepository(db_session).find_candidates_for_search(
        viewer.id, limit=1000, organization_id=viewer.organization_id
    )
    return matched & ours, {p.id for p, _ in searched} & ours


async def test_a_person_with_two_cvs_for_two_jobs_shows_once_with_the_newest(db_session, axis):
    owner, _ = await company(db_session)
    software = await job_of(db_session, owner, axis)
    assistant = await job_of(db_session, owner, axis)
    email = an_email()
    march = await cv(db_session, owner, axis, 95, email=email, job=software, created_at=MARCH)
    july = await cv(db_session, owner, axis, 80, email=email, job=assistant, created_at=JULY)

    shown = await offered(db_session, software, owner, {march.id, july.id})

    # The newest is shown, even where the older one matches the job better.
    assert shown == ({july.id}, {july.id})
    # Each job keeps the CV sent for it.
    assert march.sourced_for_job_id == software.id
    assert july.sourced_for_job_id == assistant.id


async def test_the_older_cv_comes_back_when_the_newest_is_removed_from_the_pool(db_session, axis):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    email = an_email()
    march = await cv(db_session, owner, axis, email=email, created_at=MARCH)
    july = await cv(db_session, owner, axis, email=email, created_at=JULY)
    july.status = "archived"
    await db_session.flush()

    assert await offered(db_session, job, owner, {march.id, july.id}) == ({march.id}, {march.id})


async def test_a_colleagues_newer_upload_hides_the_older_copy_in_the_same_company(
    db_session, axis
):
    owner, org = await company(db_session)
    colleague = await colleague_of(db_session, org)
    job = await job_of(db_session, owner, axis)
    email = an_email()
    mine = await cv(db_session, owner, axis, email=email, created_at=MARCH)
    theirs = await cv(db_session, colleague, axis, email=email, created_at=JULY)

    assert await offered(db_session, job, owner, {mine.id, theirs.id}) == ({theirs.id}, {theirs.id})


async def test_elevares_pool_is_one_pool_whichever_admin_added_the_cv(db_session, axis):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    first_admin = await user(db_session, make_admin)
    second_admin = await user(db_session, make_admin)
    email = an_email()
    old = await cv(db_session, first_admin, axis, email=email, created_at=MARCH)
    new = await cv(db_session, second_admin, axis, email=email, created_at=JULY)

    assert await offered(db_session, job, owner, {old.id, new.id}) == ({new.id}, {new.id})


async def test_a_copy_in_another_pool_never_hides_one(db_session, axis):
    """A company's own upload and Elevare's copy are two pools: neither hides the other, or one
    pool would learn about the other's CV."""
    owner, _ = await company(db_session)
    other, _ = await company(db_session)
    admin = await user(db_session, make_admin)
    job = await job_of(db_session, owner, axis)
    email = an_email()
    elevares = await cv(db_session, admin, axis, email=email, created_at=MARCH)
    own = await cv(db_session, owner, axis, email=email, created_at=JULY)
    others = await cv(db_session, other, axis, email=email, created_at=JULY + timedelta(days=1))

    assert await offered(db_session, job, owner, {elevares.id, own.id, others.id}) == (
        {elevares.id, own.id},
        {elevares.id, own.id},
    )


# --- a job's pipeline (decision of 2026-12-14) ---------------------------------------------------


async def pipeline(db_session, job, viewer, ours, status=None):
    """Which of ``ours`` the job's pipeline lists for ``viewer``."""
    page = await TalentPoolRepository(db_session).list(
        job_id=job.id,
        status=status,
        limit=100,
        viewer_id=viewer.id,
        viewer_org_id=viewer.organization_id,
    )
    return {p.id for p in page["items"]} & ours


async def two_cvs_on_one_job(db_session, axis):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    email = an_email()
    march = await cv(db_session, owner, axis, email=email, job=job, created_at=MARCH)
    july = await cv(db_session, owner, axis, email=email, job=job, created_at=JULY)
    return owner, job, march, july


async def test_a_jobs_pipeline_shows_only_the_newest_cv_and_changes_nothing(db_session, axis):
    owner, job, march, july = await two_cvs_on_one_job(db_session, axis)

    assert await pipeline(db_session, job, owner, {march.id, july.id}) == {july.id}
    assert march.status != "archived"  # nothing changed: it is only not shown

    # July removed from the pool: March shows again (July stays listed on the job, marked removed,
    # as every CV removed from the pool does).
    july.status = "archived"
    await db_session.flush()
    assert march.id in await pipeline(db_session, job, owner, {march.id, july.id})


async def test_an_older_cv_the_employer_shortlisted_stays_in_the_pipeline(db_session, axis):
    from tests.interviews.conftest import give_job_entries

    owner, job, march, july = await two_cvs_on_one_job(db_session, axis)
    await give_job_entries(db_session, march)
    entry = (
        await db_session.execute(
            select(TalentPoolJobEntry).where(TalentPoolJobEntry.talent_pool_profile_id == march.id)
        )
    ).scalar_one()
    entry.status = "shortlisted"
    await db_session.flush()

    assert await pipeline(db_session, job, owner, {march.id, july.id}) == {march.id, july.id}


async def test_an_older_cv_with_an_interview_for_the_job_stays_in_the_pipeline(db_session, axis):
    from tests.interviews.conftest import make_interview

    owner, job, march, july = await two_cvs_on_one_job(db_session, axis)
    await make_interview(db_session, job.id, march.id)

    assert await pipeline(db_session, job, owner, {march.id, july.id}) == {march.id, july.id}


async def test_cvs_for_two_jobs_each_stay_in_their_own_pipeline(db_session, axis):
    owner, _ = await company(db_session)
    software = await job_of(db_session, owner, axis)
    assistant = await job_of(db_session, owner, axis)
    email = an_email()
    march = await cv(db_session, owner, axis, email=email, job=software, created_at=MARCH)
    july = await cv(db_session, owner, axis, email=email, job=assistant, created_at=JULY)

    assert await pipeline(db_session, software, owner, {march.id, july.id}) == {march.id}
    assert await pipeline(db_session, assistant, owner, {march.id, july.id}) == {july.id}


async def test_the_rescore_does_not_pay_for_the_hidden_older_cv(db_session, axis):
    from app.modules.rescore.repository import RescoreRepository

    _, job, march, july = await two_cvs_on_one_job(db_session, axis)
    entries = (
        await db_session.execute(
            select(TalentPoolJobEntry).where(
                TalentPoolJobEntry.talent_pool_profile_id.in_([march.id, july.id])
            )
        )
    ).scalars().all()
    for entry in entries:
        entry.ai_score_failure = "provider_error"  # both would need a rescore
    await db_session.flush()

    needing = await RescoreRepository(db_session).pipeline_needing(
        job.id, datetime.now(UTC), limit=100
    )

    assert {p.id for p in needing} & {march.id, july.id} == {july.id}


@pytest.mark.parametrize("email", [None, "other"])
async def test_cvs_without_the_same_email_are_different_people(db_session, axis, email):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    first = await cv(db_session, owner, axis, email=an_email() if email else None, created_at=MARCH)
    second = await cv(db_session, owner, axis, email=an_email() if email else None, created_at=JULY)

    assert await offered(db_session, job, owner, {first.id, second.id}) == (
        {first.id, second.id},
        {first.id, second.id},
    )
