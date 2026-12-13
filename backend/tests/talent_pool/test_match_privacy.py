"""What an employer is told about matches, and who they can reach, follows the same rule as the
Talent Matches list: their company's own CVs, Elevare's, and registered candidates who agreed to
share their CV."""

import random

import pytest
from sqlalchemy import select

from app.core.exceptions import JobNotFoundError, SubmissionNotFound
from app.modules.ai import tasks as ai_tasks
from app.modules.notifications.models import MatchNotification, Notification
from app.modules.talent_pool.schema import TalentPoolStatusUpdateRequest
from app.modules.talent_pool.service import TalentPoolService
from tests.conftest import make_admin
from tests.interviews.conftest import make_application
from tests.talent_pool.test_job_shortlist import (
    DIMS,
    colleague_of,
    company,
    cv,
    direction,
    job_of,
    user,
)
from tests.talent_pool.test_talent_matches_ranking import registered


@pytest.fixture
def axis():
    return random.randrange(DIMS)


async def marked(db_session, job):
    """The pool rows recorded as new matches of the job."""
    rows = await db_session.execute(
        select(MatchNotification.talent_pool_profile_id).where(MatchNotification.job_id == job.id)
    )
    return set(rows.scalars())


async def titles(db_session, person):
    rows = await db_session.execute(
        select(Notification.title).where(Notification.recipient_id == person.id)
    )
    return list(rows.scalars())


# The "N new candidates match your job" notification


@pytest.mark.asyncio
async def test_the_notification_counts_only_candidates_the_employer_may_see(db_session, axis):
    owner, org = await company(db_session)
    stranger, _ = await company(db_session)
    colleague = await colleague_of(db_session, org)
    admin = await user(db_session, make_admin)
    job = await job_of(db_session, owner, axis)

    own = await cv(db_session, owner, axis)
    colleagues = await cv(db_session, colleague, axis)
    elevares = await cv(db_session, admin, axis)
    _, sharing = await registered(db_session, axis)
    # None of these may be shown, so none may be counted.
    another_companys = await cv(db_session, stranger, axis, 99)
    _, not_sharing = await registered(db_session, axis, 99, visibility="APPLIED_ONLY", consent=True)
    removed = await cv(db_session, owner, axis, 99, status="archived")
    applicant, applied = await registered(db_session, axis, 99)
    await make_application(db_session, applicant.id, job.id)

    await ai_tasks._notify_employer_new_matches(
        db_session, owner.id, job.id, direction(axis), job.title
    )

    found = await marked(db_session, job)
    assert found.isdisjoint({another_companys.id, not_sharing.id, removed.id, applied.id})
    assert {own.id, colleagues.id, elevares.id, sharing.id} <= found
    assert await titles(db_session, owner) == [
        f"{len(found)} new candidates match '{job.title}'"
    ]


@pytest.mark.asyncio
async def test_no_notification_when_the_only_matches_are_another_companys(db_session, axis):
    owner, _ = await company(db_session)
    stranger, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    await cv(db_session, stranger, axis, 99)

    await ai_tasks._notify_employer_new_matches(
        db_session, owner.id, job.id, direction(axis), job.title
    )

    assert await marked(db_session, job) == set()
    assert await titles(db_session, owner) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("visibility", "consent", "counted"),
    [("PUBLIC", False, True), ("APPLIED_ONLY", True, False), ("PRIVATE", True, False)],
)
async def test_a_candidate_is_a_new_match_for_a_job_only_if_their_profile_is_public(
    db_session, axis, visibility, consent, counted
):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    person, row = await registered(db_session, axis, visibility=visibility, consent=consent)

    await ai_tasks._notify_candidate_new_matches(db_session, person.id, direction(axis))

    assert (row.id in await marked(db_session, job)) is counted
    assert await titles(db_session, person)  # the candidate still hears about the job


@pytest.mark.asyncio
async def test_the_count_of_new_matches_is_only_for_the_jobs_own_company(db_session, axis):
    owner, org = await company(db_session)
    stranger, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    own = await cv(db_session, owner, axis)
    db_session.add(MatchNotification(job_id=job.id, talent_pool_profile_id=own.id))
    await db_session.flush()
    service = TalentPoolService(db_session, cv_service=None)

    assert await service.new_matches_count(job.id, await colleague_of(db_session, org)) == 1
    with pytest.raises(JobNotFoundError):
        await service.new_matches_count(job.id, stranger)


# Shortlisting a registered candidate


@pytest.mark.asyncio
async def test_a_candidate_whose_profile_is_not_public_cannot_be_shortlisted_or_emailed(
    db_session, axis, monkeypatch
):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    _, sharing = await registered(db_session, axis)  # Public, signup box unticked
    _, hidden = await registered(db_session, axis, visibility="APPLIED_ONLY", consent=True)
    emailed = []

    async def record(self, profile):
        emailed.append(profile.id)

    monkeypatch.setattr(TalentPoolService, "_send_shortlisted_email", record)
    service = TalentPoolService(db_session, cv_service=None)
    shortlist = TalentPoolStatusUpdateRequest(status="shortlisted", job_id=job.id)

    with pytest.raises(SubmissionNotFound):
        await service.update_status(hidden.id, shortlist, owner)
    response = await service.update_status(sharing.id, shortlist, owner)

    assert response.status == "shortlisted"
    assert emailed == [sharing.id]
