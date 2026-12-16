"""An employer never gets the email of a CV Elevare added until an introduction is accepted
(docs/09_PROGRESS.md, F4, fixed 2026-12-10).

The Talent Pool list sent the email read from every admin-added CV to every employer, so anyone
could contact Elevare's candidates directly: without the candidate agreeing, and without the
introduction that exists to ask them. The CV file was already held back; now the email is too."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

from app.modules.introductions.enums import IntroductionStatus
from app.modules.introductions.models import IntroductionRequest
from app.modules.talent_pool.schema import TalentPoolStatusUpdateRequest
from tests.conftest import make_admin, make_job
from tests.interviews.conftest import make_candidate_profile, make_candidate_user
from tests.talent_pool.test_candidate_name_override import an_employer, sourced_profile
from tests.talent_pool.test_cv_dedupe import pool


async def with_email(db_session, owner, email):
    profile = await sourced_profile(db_session, owner)
    profile.parsed_submission.parsed_data = {
        **profile.parsed_submission.parsed_data,
        "email": email,
    }
    await db_session.flush()
    return profile


async def listed(db_session, viewer, profile):
    service, _ = pool(db_session)
    page = await service.list_profiles(None, None, None, None, 200, viewer)
    return next(p for p in page["items"] if p.id == profile.id)


async def an_admin(db_session):
    admin = make_admin()
    db_session.add(admin)
    await db_session.flush()
    return admin


async def test_an_employer_does_not_get_the_email_of_elevares_cv(db_session):
    employer, _ = await an_employer(db_session)
    profile = await with_email(db_session, await an_admin(db_session), "ada.pool@gmail.com")

    row = await listed(db_session, employer, profile)

    assert row.ownership == "admin_sourced" and row.has_cv_access is False
    assert row.candidate_email is None
    assert row.candidate_name == "Regional Sales Manager"  # the name still shows


async def test_after_an_accepted_introduction_the_email_is_given(db_session):
    employer, _ = await an_employer(db_session)
    profile = await with_email(db_session, await an_admin(db_session), "ada.intro@gmail.com")
    job = make_job(employer.id)
    db_session.add(job)
    await db_session.flush()
    db_session.add(
        IntroductionRequest(
            employer_id=employer.id,
            job_id=job.id,
            talent_pool_profile_id=profile.id,
            status=IntroductionStatus.ACCEPTED.value,
            token=uuid4().hex,
            expires_at=datetime.now(UTC) + timedelta(days=7),
        )
    )
    await db_session.flush()

    row = await listed(db_session, employer, profile)

    assert row.has_cv_access is True and row.candidate_email == "ada.intro@gmail.com"


async def test_a_pending_introduction_does_not_give_it(db_session):
    employer, _ = await an_employer(db_session)
    profile = await with_email(db_session, await an_admin(db_session), "ada.pending@gmail.com")
    job = make_job(employer.id)
    db_session.add(job)
    await db_session.flush()
    db_session.add(
        IntroductionRequest(
            employer_id=employer.id,
            job_id=job.id,
            talent_pool_profile_id=profile.id,
            status=IntroductionStatus.PENDING.value,
            token=uuid4().hex,
            expires_at=datetime.now(UTC) + timedelta(days=7),
        )
    )
    await db_session.flush()

    assert (await listed(db_session, employer, profile)).candidate_email is None


async def test_the_senders_email_in_the_import_note_is_not_given_either(db_session):
    """A mailbox import notes who sent the CV, and the list printed that note."""
    employer, _ = await an_employer(db_session)
    admin = await an_admin(db_session)
    note = "Zoho import — ada.sent@gmail.com · message 12"
    elevares = await with_email(db_session, admin, "ada.note@gmail.com")
    own = await with_email(db_session, employer, "ada.mine@gmail.com")
    elevares.source_note = own.source_note = note
    job = make_job(employer.id)
    db_session.add(job)
    await db_session.flush()

    assert (await listed(db_session, employer, elevares)).source_note is None
    assert (await listed(db_session, employer, own)).source_note == note
    assert (await listed(db_session, admin, elevares)).source_note == note

    service, _ = pool(db_session)
    change = TalentPoolStatusUpdateRequest(status="archived", job_id=job.id)
    assert (await service.update_status(elevares.id, change, employer)).source_note is None


async def test_elevares_cv_tied_to_a_candidates_account_gives_no_email_either(db_session):
    employer, _ = await an_employer(db_session)
    admin = await an_admin(db_session)
    candidate = make_candidate_user()
    db_session.add(candidate)
    await db_session.flush()
    account = await make_candidate_profile(db_session, candidate)
    profile = await with_email(db_session, admin, "ada.account@gmail.com")
    profile.candidate_profile_id = account.id
    await db_session.flush()

    row = await listed(db_session, employer, profile)
    assert row.ownership == "self_registered" and row.candidate_email is None
    assert (await listed(db_session, admin, profile)).candidate_email == "ada.account@gmail.com"


async def test_the_employers_own_upload_and_an_admin_keep_the_email(db_session):
    employer, _ = await an_employer(db_session)
    admin = await an_admin(db_session)
    own = await with_email(db_session, employer, "ada.own@gmail.com")
    elevares = await with_email(db_session, admin, "ada.admin@gmail.com")

    assert (await listed(db_session, employer, own)).candidate_email == "ada.own@gmail.com"
    assert (await listed(db_session, admin, elevares)).candidate_email == "ada.admin@gmail.com"
