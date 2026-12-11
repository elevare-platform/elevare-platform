"""Talent pool CVs and introductions belong to the company, not to one member (decision of
2026-12-10, "D2 extended to talent pool CVs and introductions", option (a): a CV stays with the
company when the member who uploaded it is removed)."""

import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from sqlalchemy import select

from app.core.exceptions import PermissionDeniedException, ValidationException
from app.core.ownership import owns_pool_cv, pool_cv_company
from app.modules.ai.enums import CVParsingStatus
from app.modules.ai.models import ParsedCVSubmission
from app.modules.credits.service import CreditsService
from app.modules.introductions.enums import IntroductionStatus
from app.modules.introductions.models import IntroductionRequest
from app.modules.introductions.repository import IntroductionRepository
from app.modules.introductions.service import IntroductionService
from app.modules.talent_pool import dedupe
from app.modules.talent_pool.models import TalentPoolProfiles
from app.modules.talent_pool.repository import TalentPoolRepository
from app.modules.talent_pool.service import TalentPoolService
from tests.conftest import (
    make_admin,
    make_employer,
    make_job,
    make_organization_for,
    make_subscription_for,
)
from tests.interviews.conftest import make_talent_pool_profile


async def company(db_session):
    owner = make_employer()
    db_session.add(owner)
    await db_session.flush()
    organization = await make_organization_for(db_session, owner)
    await make_subscription_for(db_session, organization)
    return owner, organization


async def colleague_of(db_session, organization):
    colleague = make_employer(organization_id=organization.id)
    db_session.add(colleague)
    await db_session.flush()
    return colleague


async def an_admin(db_session):
    admin = make_admin()
    db_session.add(admin)
    await db_session.flush()
    return admin


async def cv(db_session, uploader, *, email="person@example.com", cv_hash=None, **row):
    submission = ParsedCVSubmission(
        uploaded_by=uploader.id,
        filename="cv.pdf",
        cv_text_hash=cv_hash or uuid.uuid4().hex,
        parse_status=CVParsingStatus.COMPLETED.value,
        parsed_data={"full_name": "Ada Obi", "email": email, "skills": ["sales"]},
    )
    db_session.add(submission)
    await db_session.flush()
    return await make_talent_pool_profile(
        db_session, uploader.id, parsed_submission_id=submission.id, status="new", **row
    )


def intro(employer, job, profile, status=IntroductionStatus.PENDING.value):
    from datetime import UTC, datetime, timedelta

    return IntroductionRequest(
        employer_id=employer.id,
        organization_id=pool_cv_company(employer),  # stamped like a real request
        job_id=job.id,
        talent_pool_profile_id=profile.id,
        status=status,
        token=uuid.uuid4().hex,
        expires_at=datetime.now(UTC) + timedelta(days=7),
    )


async def a_job(db_session, employer, **fields):
    job = make_job(employer.id, **fields)
    db_session.add(job)
    await db_session.flush()
    return job


# The rule


@pytest.mark.asyncio
async def test_an_employers_cv_is_stamped_with_their_company_and_an_admins_never_is(db_session):
    owner, organization = await company(db_session)
    admin = make_admin(organization_id=organization.id)  # a role corrected from employer

    assert pool_cv_company(owner) == organization.id
    assert pool_cv_company(admin) is None


@pytest.mark.asyncio
async def test_a_company_cv_belongs_to_every_member_and_leaves_with_nobody(db_session):
    owner, organization = await company(db_session)
    colleague = await colleague_of(db_session, organization)
    stranger, _ = await company(db_session)
    profile = await cv(db_session, owner)

    assert profile.organization_id == organization.id
    assert owns_pool_cv(owner, profile) and owns_pool_cv(colleague, profile)
    assert not owns_pool_cv(stranger, profile)

    owner.organization_id = None  # removed from the company
    assert not owns_pool_cv(owner, profile)
    assert owns_pool_cv(colleague, profile)


@pytest.mark.asyncio
async def test_an_unstamped_cv_still_belongs_to_whoever_uploaded_it(db_session):
    owner, organization = await company(db_session)
    colleague = await colleague_of(db_session, organization)
    profile = await cv(db_session, owner, organization_id=None)

    assert owns_pool_cv(owner, profile)
    assert not owns_pool_cv(colleague, profile)


# The Talent Pool page


@pytest.mark.asyncio
async def test_a_colleague_sees_the_cv_as_the_companys_own_with_the_cv_open(db_session):
    owner, organization = await company(db_session)
    colleague = await colleague_of(db_session, organization)
    stranger, _ = await company(db_session)
    profile = await cv(db_session, owner)
    service = TalentPoolService(db_session, cv_service=None)

    mine = await service.list_profiles(None, None, None, None, 50, colleague)
    theirs = await service.list_profiles(None, None, None, None, 50, stranger)

    row = next(item for item in mine["items"] if item.id == profile.id)
    assert row.ownership == "own_sourced" and row.has_cv_access
    assert profile.id not in {item.id for item in theirs["items"]}


@pytest.mark.asyncio
async def test_a_removed_member_loses_the_cvs_they_uploaded_and_the_company_keeps_them(db_session):
    owner, organization = await company(db_session)
    colleague = await colleague_of(db_session, organization)
    profile = await cv(db_session, owner)
    owner.organization_id = None
    await db_session.flush()
    repo = TalentPoolRepository(db_session)

    assert not await repo.visible_profile_exists(profile.id, owner.id, False, viewer_org_id=None)
    assert await repo.visible_profile_exists(
        profile.id, colleague.id, False, viewer_org_id=organization.id
    )


@pytest.mark.asyncio
async def test_a_colleague_may_open_the_full_cv_and_a_stranger_may_not(db_session):
    owner, organization = await company(db_session)
    colleague = await colleague_of(db_session, organization)
    stranger, _ = await company(db_session)
    profile = await cv(db_session, owner)
    service = TalentPoolService(db_session, cv_service=None)

    await service._check_sourced_cv_access(profile, colleague)
    with pytest.raises(PermissionDeniedException):
        await service._check_sourced_cv_access(profile, stranger)


# Introductions


@pytest.mark.asyncio
async def test_a_colleagues_accepted_introduction_opens_elevares_cv_for_the_company(db_session):
    owner, organization = await company(db_session)
    colleague = await colleague_of(db_session, organization)
    stranger, _ = await company(db_session)
    admin = await an_admin(db_session)
    profile = await cv(db_session, admin)
    job = await a_job(db_session, owner)
    db_session.add(intro(owner, job, profile, IntroductionStatus.ACCEPTED.value))
    await db_session.flush()
    repo = IntroductionRepository(db_session)

    assert await repo.has_accepted_introduction(
        employer_id=colleague.id, talent_pool_profile_id=profile.id, organization_id=organization.id
    )
    assert not await repo.has_accepted_introduction(
        employer_id=stranger.id,
        talent_pool_profile_id=profile.id,
        organization_id=stranger.organization_id,
    )
    await TalentPoolService(db_session, cv_service=None)._check_sourced_cv_access(profile, colleague)


@pytest.mark.asyncio
async def test_a_colleagues_pending_request_stops_a_second_paid_one(db_session):
    owner, organization = await company(db_session)
    colleague = await colleague_of(db_session, organization)
    admin = await an_admin(db_session)
    profile = await cv(db_session, admin)
    job = await a_job(db_session, owner)
    db_session.add(intro(owner, job, profile))
    await db_session.flush()
    credits = CreditsService(db_session)
    await credits.grant(organization.id, amount=3)
    before = await credits.get_balance(organization.id)

    with pytest.raises(ValidationException, match="already pending"):
        await IntroductionService(db_session).request_introduction(
            employer_id=colleague.id, job_id=job.id, talent_pool_profile_id=profile.id
        )

    assert await credits.get_balance(organization.id) == before


@pytest.mark.asyncio
async def test_no_second_paid_request_once_the_candidate_accepted_the_company(db_session):
    owner, organization = await company(db_session)
    colleague = await colleague_of(db_session, organization)
    admin = await an_admin(db_session)
    profile = await cv(db_session, admin)
    first_job = await a_job(db_session, owner)
    other_job = await a_job(db_session, colleague)
    db_session.add(intro(owner, first_job, profile, IntroductionStatus.ACCEPTED.value))
    await db_session.flush()
    credits = CreditsService(db_session)
    await credits.grant(organization.id, amount=3)
    before = await credits.get_balance(organization.id)

    with pytest.raises(ValidationException, match="already accepted"):
        await IntroductionService(db_session).request_introduction(
            employer_id=colleague.id, job_id=other_job.id, talent_pool_profile_id=profile.id
        )

    assert await credits.get_balance(organization.id) == before


@pytest.mark.asyncio
async def test_a_colleague_may_request_an_introduction_on_a_company_job(db_session):
    owner, organization = await company(db_session)
    colleague = await colleague_of(db_session, organization)
    admin = await an_admin(db_session)
    profile = await cv(db_session, admin)
    job = await a_job(db_session, owner)
    await CreditsService(db_session).grant(organization.id, amount=3)

    with patch("app.modules.introductions.tasks.send_introduction_request_admin_email", MagicMock()):
        result = await IntroductionService(db_session).request_introduction(
            employer_id=colleague.id, job_id=job.id, talent_pool_profile_id=profile.id
        )

    assert result.status == IntroductionStatus.PENDING.value


@pytest.mark.asyncio
async def test_no_paid_introduction_to_a_cv_the_company_already_owns(db_session):
    owner, organization = await company(db_session)
    colleague = await colleague_of(db_session, organization)
    profile = await cv(db_session, owner)
    job = await a_job(db_session, colleague)
    await CreditsService(db_session).grant(organization.id, amount=3)

    with pytest.raises(ValidationException, match="already in your Talent Pipeline"):
        await IntroductionService(db_session).request_introduction(
            employer_id=colleague.id, job_id=job.id, talent_pool_profile_id=profile.id
        )


@pytest.mark.asyncio
async def test_a_candidate_is_told_about_a_role_once_per_company(db_session):
    owner, organization = await company(db_session)
    colleague = await colleague_of(db_session, organization)
    profile = await cv(db_session, owner)
    job = await a_job(db_session, owner)
    service = IntroductionService(db_session)
    sent = MagicMock()

    with patch("app.modules.introductions.tasks.send_role_notification_email", sent):
        first = await service.notify_own_sourced(owner.id, job.id, profile.id)
        second = await service.notify_own_sourced(colleague.id, job.id, profile.id)
        status = await service.get_notification_status(colleague.id, job.id, profile.id)

    assert first["status"] == "sent" and second["status"] == "already_sent"
    assert sent.delay.call_count == 1
    assert status["notified"] is True


@pytest.mark.asyncio
async def test_a_request_is_stamped_with_the_requesters_company(db_session):
    owner, organization = await company(db_session)
    admin = await an_admin(db_session)
    profile = await cv(db_session, admin)
    job = await a_job(db_session, owner)
    await CreditsService(db_session).grant(organization.id, amount=3)

    with patch("app.modules.introductions.tasks.send_introduction_request_admin_email", MagicMock()):
        result = await IntroductionService(db_session).request_introduction(
            employer_id=owner.id, job_id=job.id, talent_pool_profile_id=profile.id
        )

    stored = await db_session.get(IntroductionRequest, result.id)
    assert stored.organization_id == organization.id


@pytest.mark.asyncio
async def test_an_accepted_introduction_stays_with_the_company_when_the_requester_leaves(db_session):
    owner, organization = await company(db_session)
    colleague = await colleague_of(db_session, organization)
    admin = await an_admin(db_session)
    profile = await cv(db_session, admin)
    job = await a_job(db_session, owner)
    db_session.add(intro(owner, job, profile, IntroductionStatus.ACCEPTED.value))
    owner.organization_id = None  # removed from the company
    await db_session.flush()
    repo = IntroductionRepository(db_session)

    assert await repo.has_accepted_introduction(
        employer_id=colleague.id, talent_pool_profile_id=profile.id, organization_id=organization.id
    )
    assert not await repo.has_accepted_introduction(
        employer_id=owner.id, talent_pool_profile_id=profile.id, organization_id=None
    )


@pytest.mark.asyncio
async def test_an_unstamped_introduction_counts_for_its_requester_alone(db_session):
    owner, organization = await company(db_session)
    colleague = await colleague_of(db_session, organization)
    admin = await an_admin(db_session)
    profile = await cv(db_session, admin)
    job = await a_job(db_session, owner)
    old = intro(owner, job, profile, IntroductionStatus.ACCEPTED.value)
    old.organization_id = None  # a member removed before p22_0051
    db_session.add(old)
    await db_session.flush()
    repo = IntroductionRepository(db_session)

    assert await repo.has_accepted_introduction(
        employer_id=owner.id, talent_pool_profile_id=profile.id, organization_id=organization.id
    )
    assert not await repo.has_accepted_introduction(
        employer_id=colleague.id, talent_pool_profile_id=profile.id, organization_id=organization.id
    )


@pytest.mark.asyncio
async def test_a_role_notification_stays_with_the_company_when_the_sender_leaves(db_session):
    owner, organization = await company(db_session)
    colleague = await colleague_of(db_session, organization)
    profile = await cv(db_session, owner)
    job = await a_job(db_session, colleague)
    service = IntroductionService(db_session)
    sent = MagicMock()

    with patch("app.modules.introductions.tasks.send_role_notification_email", sent):
        await service.notify_own_sourced(owner.id, job.id, profile.id)
        owner.organization_id = None  # removed from the company
        await db_session.flush()
        again = await service.notify_own_sourced(colleague.id, job.id, profile.id)

    assert again["status"] == "already_sent"
    assert sent.delay.call_count == 1


# Uploads


def test_a_colleagues_cv_with_no_job_joins_the_job_instead_of_a_second_copy():
    organization_id = uuid.uuid4()
    colleagues = SimpleNamespace(
        sourced_for_job_id=None, organization_id=organization_id, added_by=uuid.uuid4()
    )
    job_id = uuid.uuid4()

    decision = dedupe.decide([colleagues], job_id, uuid.uuid4(), organization_id)
    elsewhere = dedupe.decide([colleagues], job_id, uuid.uuid4(), uuid.uuid4())

    assert decision.action == "attach" and decision.existing is colleagues
    assert elsewhere.action == "create"


@pytest.mark.asyncio
async def test_a_colleagues_copy_of_the_same_cv_counts_as_already_in_the_pool(db_session):
    owner, organization = await company(db_session)
    colleague = await colleague_of(db_session, organization)
    stranger, _ = await company(db_session)
    profile = await cv(db_session, owner, cv_hash="same-cv")

    seen_by_colleague = await dedupe.find_in_scope(
        db_session, "same-cv", colleague.id, False, owner_org_id=organization.id
    )
    seen_by_stranger = await dedupe.find_in_scope(
        db_session, "same-cv", stranger.id, False, owner_org_id=stranger.organization_id
    )

    assert [p.id for p in seen_by_colleague] == [profile.id]
    assert seen_by_stranger == []


# Talent Matches


@pytest.mark.asyncio
async def test_a_colleague_and_an_admin_may_open_talent_matches_and_a_stranger_may_not(db_session):
    owner, organization = await company(db_session)
    colleague = await colleague_of(db_session, organization)
    stranger, _ = await company(db_session)
    admin = await an_admin(db_session)
    job = await a_job(db_session, owner, job_embedding=None)
    service = TalentPoolService(db_session, cv_service=None)

    # Past the access check, the job simply has no embedding yet.
    for allowed in (colleague, admin):
        with pytest.raises(ValidationException, match="embedding"):
            await service.get_job_matches(job_id=job.id, current_user=allowed)
    with pytest.raises(PermissionDeniedException):
        await service.get_job_matches(job_id=job.id, current_user=stranger)


# Stamping


@pytest.mark.asyncio
async def test_a_shortlist_copy_for_another_job_keeps_the_company(db_session):
    from app.modules.talent_pool.shortlist import _add_to_pipeline

    owner, organization = await company(db_session)
    first_job = await a_job(db_session, owner)
    second_job = await a_job(db_session, owner)
    profile = await cv(db_session, owner, sourced_for_job_id=first_job.id)
    await db_session.refresh(profile, ["parsed_submission"])

    copy = await _add_to_pipeline(db_session, profile, second_job, {})

    assert copy.id != profile.id
    stored = (
        await db_session.execute(
            select(TalentPoolProfiles.organization_id).where(TalentPoolProfiles.id == copy.id)
        )
    ).scalar_one()
    assert stored == organization.id
