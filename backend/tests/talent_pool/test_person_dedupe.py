"""The same PERSON is in the pool once, not only the same file (talent_pool/dedupe.py).

Decided 2026-12-04 and 2026-12-09 (docs/08_DECISIONS.md): a CV is matched by the email at its top as
well as by its content; someone who applied for the job is not added to it again; for the shared pool
(an admin's upload, the mail import) someone with their own candidate account is not added at all;
an employer's own upload is never told who has an account here."""

import hashlib
import uuid
from unittest.mock import MagicMock

import pytest
from sqlalchemy import func, select

from app.core.exceptions import JobNotFoundError, PlatformError
from app.modules.ai.enums import CVParsingStatus
from app.modules.ai.models import ParsedCVSubmission
from app.modules.candidates.models import CandidateCvs
from app.modules.talent_pool import job_entries
from app.modules.talent_pool import service as pool_service
from app.modules.talent_pool.dedupe import email_from_cv_text, normalise_email
from app.modules.talent_pool.models import TalentPoolProfiles
from scripts import backfill_cv_contact_email
from tests.conftest import make_admin
from tests.ingestion.test_cv_dedupe_mail import import_cv, mail  # noqa: F401 (fixture)
from tests.interviews.conftest import (
    make_application,
    make_candidate_profile,
    make_candidate_user,
    make_talent_pool_profile,
)
from tests.talent_pool.test_cv_dedupe import add, employer, job_for, payload, pool

PENDING = CVParsingStatus.PENDING.value


@pytest.fixture
def scoring(monkeypatch):
    queued = MagicMock()
    monkeypatch.setattr(pool_service.score_talent_pool_profile_task, "delay", queued)
    return queued


def an_email() -> str:
    return f"ada.{uuid.uuid4().hex[:10]}@gmail.com"


def cv_of(email: str | None, note: str = "") -> bytes:
    """A test CV: its bytes are its text (see StubCVService), different every time."""
    top = f"Ada Obi\n{email}\n" if email else "Ada Obi\n"
    return f"{top}Quantity Surveyor, six years. {note} {uuid.uuid4()}".encode()


async def admin(db_session):
    user = make_admin()
    db_session.add(user)
    await db_session.flush()
    return user


async def candidate(db_session, email=None, **overrides):
    """A registered candidate account with its candidate profile."""
    user = make_candidate_user(email=email or an_email(), **overrides)
    db_session.add(user)
    await db_session.flush()
    return user, await make_candidate_profile(db_session, user)


async def count(db_session, model, **where) -> int:
    query = select(func.count()).select_from(model)
    for name, value in where.items():
        query = query.where(getattr(model, name) == value)
    return (await db_session.execute(query)).scalar_one()


# --- the email that stands for a person -------------------------------------------------------


def test_the_email_is_taken_from_the_top_of_the_cv_and_stored_in_lower_case():
    text = "ADA OBI\nAda.Obi@Gmail.com.\nReferees: chief.eze@firm.ng"
    assert email_from_cv_text(text) == "ada.obi@gmail.com"


def test_an_address_far_down_the_cv_is_not_taken_for_its_owner():
    """A referee's or employer's address lower down would make two different people one."""
    text = "Ada Obi, Quantity Surveyor\n" + "experience " * 400 + "referee: chief.eze@firm.ng"
    assert email_from_cv_text(text) is None


@pytest.mark.parametrize(
    "address",
    ["email@example.com", "yourname@domain.com", "info@acme.ng", "careers@agency.com", "not an email"],
)
def test_placeholder_and_shared_mailboxes_are_never_one_person(address):
    assert normalise_email(address) is None
    assert email_from_cv_text(f"Ada Obi {address}") is None


def test_the_first_personal_address_is_taken_after_a_shared_one():
    assert email_from_cv_text("info@agency.com\nada@gmail.com") == "ada@gmail.com"


# --- an upload by hand ----------------------------------------------------------------------------


async def test_a_different_file_with_the_same_email_is_the_same_person(db_session, scoring):
    owner = await employer(db_session)
    service, stub = pool(db_session)
    email = an_email()

    first = await add(service, owner, cv_of(email, "old version"))
    second = await add(service, owner, cv_of(email.upper(), "new version"))

    assert first.status == "queued"
    assert second.status == "duplicate"
    assert second.profile.id == first.profile.id
    assert len(stub.dispatched) == 1  # the second is not read or paid for
    assert await count(db_session, ParsedCVSubmission, uploaded_by=owner.id) == 1
    stored = await db_session.get(ParsedCVSubmission, first.submission_id)
    assert stored.contact_email == email


async def test_a_different_cv_of_the_person_for_another_job_is_kept_for_that_job(db_session, scoring):
    """Ada sends one CV for the software job and another for the assistant job: each job keeps
    the one sent for it (decision of 2026-12-13). The same file would have joined instead."""
    owner = await employer(db_session)
    software, assistant = await job_for(db_session, owner), await job_for(db_session, owner)
    service, _ = pool(db_session)
    email = an_email()

    first = await add(service, owner, cv_of(email, "software"), job=software)
    second = await add(service, owner, cv_of(email, "assistant"), job=assistant)

    assert second.status == "queued"
    assert second.profile.id != first.profile.id
    assert await job_entries.job_ids(db_session, first.profile.id) == [software.id]
    assert await job_entries.job_ids(db_session, second.profile.id) == [assistant.id]


async def test_another_employers_cv_of_the_same_person_is_never_matched(db_session, scoring):
    service, _ = pool(db_session)
    email = an_email()
    await add(service, await employer(db_session), cv_of(email))

    other = await employer(db_session)
    added = await add(service, other, cv_of(email))

    assert added.status == "queued"
    assert added.profile.added_by == other.id


async def test_an_employer_gets_their_own_copy_of_a_registered_candidates_cv(db_session, scoring):
    """Never told the person has an account (or any employer could test who does)."""
    owner = await employer(db_session)
    job = await job_for(db_session, owner)
    user, _ = await candidate(db_session)
    service, stub = pool(db_session)

    added = await add(service, owner, cv_of(user.email), job=job)

    assert added.status == "queued"
    assert added.profile.added_by == owner.id
    assert len(stub.dispatched) == 1


async def test_someone_who_applied_for_the_job_is_not_added_to_it_again(db_session, scoring):
    owner = await employer(db_session)
    job = await job_for(db_session, owner)
    user, _ = await candidate(db_session)
    await make_application(db_session, user.id, job.id)
    service, stub = pool(db_session)

    added = await add(service, owner, cv_of(user.email.upper()), job=job)

    assert added.status == "already_applied"
    assert added.profile is None
    assert stub.dispatched == []
    assert await count(db_session, TalentPoolProfiles, added_by=owner.id) == 0
    scoring.assert_not_called()


async def test_an_applicant_is_recognised_by_their_cv_file_when_it_has_no_email(db_session, scoring):
    owner = await employer(db_session)
    job = await job_for(db_session, owner)
    user, profile = await candidate(db_session)
    await make_application(db_session, user.id, job.id)
    cv = cv_of(None)
    own_cv = ParsedCVSubmission(
        filename="mine.pdf", parse_status=PENDING, cv_text_hash=hashlib.sha256(cv).hexdigest()
    )
    db_session.add(own_cv)
    await db_session.flush()
    db_session.add(CandidateCvs(candidate_id=profile.id, key="k", filename="mine.pdf", submission_id=own_cv.id))
    await db_session.flush()
    service, _ = pool(db_session)

    added = await add(service, owner, cv, job=job)

    assert added.status == "already_applied"


async def test_an_applicant_for_another_job_is_still_added_for_this_one(db_session, scoring):
    owner = await employer(db_session)
    job, other_job = await job_for(db_session, owner), await job_for(db_session, owner)
    user, _ = await candidate(db_session)
    await make_application(db_session, user.id, other_job.id)
    service, _ = pool(db_session)

    added = await add(service, owner, cv_of(user.email), job=job)

    assert added.status == "queued"


async def test_the_single_upload_says_plainly_that_the_person_applied(db_session, scoring):
    owner = await employer(db_session)
    job = await job_for(db_session, owner)
    user, _ = await candidate(db_session)
    await make_application(db_session, user.id, job.id)
    service, _ = pool(db_session)

    with pytest.raises(PlatformError) as refused:
        await service.submit(cv_of(user.email), "cv.pdf", payload(job.id), owner)

    assert refused.value.status_code == 409
    assert refused.value.code == "ALREADY_APPLIED"
    assert "already applied" in refused.value.message


async def test_a_cv_cannot_be_uploaded_for_another_companys_job(db_session, scoring):
    """It would land on their pipeline, and "already applied" would tell who applied there."""
    theirs = await job_for(db_session, await employer(db_session))
    service, stub = pool(db_session)

    with pytest.raises(JobNotFoundError):
        await service.submit_batch([(cv_of(an_email()), "cv.pdf")], payload(theirs.id), await employer(db_session))
    assert stub.dispatched == []


# --- the shared pool: an admin's upload -----------------------------------------------------------


async def test_an_admin_upload_of_a_registered_candidate_points_to_their_own_profile(db_session, scoring):
    owner = await admin(db_session)
    user, profile = await candidate(db_session)
    own = await make_talent_pool_profile(db_session, owner.id, candidate_profile_id=profile.id)
    service, stub = pool(db_session)

    results = await service.submit_batch([(cv_of(user.email), "cv.pdf")], payload(), owner)

    assert results[0]["status"] == "registered"
    assert results[0]["profile_id"] == str(own.id)
    assert "own candidate account" in results[0]["error"]
    assert stub.dispatched == []
    assert await count(db_session, ParsedCVSubmission, uploaded_by=owner.id) == 0


async def test_a_registered_candidate_with_no_pool_profile_yet_is_a_clear_409(db_session, scoring):
    owner = await admin(db_session)
    user, _ = await candidate(db_session)
    service, _ = pool(db_session)

    with pytest.raises(PlatformError) as refused:
        await service.submit(cv_of(user.email), "cv.pdf", payload(), owner)

    assert refused.value.status_code == 409
    assert refused.value.code == "CANDIDATE_REGISTERED"


async def test_a_closed_account_does_not_keep_a_person_out_of_the_pool(db_session, scoring):
    owner = await admin(db_session)
    user, _ = await candidate(db_session, account_status="DEACTIVATED")
    service, _ = pool(db_session)

    added = await add(service, owner, cv_of(user.email))

    assert added.status == "queued"


# --- the mail import --------------------------------------------------------------------------------


async def test_the_mail_import_skips_a_registered_candidate_and_pays_nothing(db_session, mail):  # noqa: F811
    mail.owner = await admin(db_session)
    user, _ = await candidate(db_session)
    mail.text = f"Ada Obi\n{user.email}\nQuantity Surveyor"

    outcome = await import_cv(db_session, data=cv_of(None))

    assert outcome == "deduplicated"
    mail.pipeline.assert_not_called()
    assert await count(db_session, TalentPoolProfiles, added_by=mail.owner.id) == 0


async def test_the_sender_counts_only_when_the_cv_has_no_email(db_session, mail, monkeypatch):  # noqa: F811
    from app.modules.ingestion import tasks as ingestion_tasks

    mail.owner = await admin(db_session)
    user, _ = await candidate(db_session)

    async def from_sender(text):
        mail.text = text
        return await ingestion_tasks._process_attachment(
            attachment_data=cv_of(None), filename="cv.pdf", sender_email=user.email,
            message_id="m", integration_id="i", sourced_for_job_id=None, db=db_session,
        )

    assert await from_sender("Ada Obi, Quantity Surveyor") == "deduplicated"
    # A CV with someone else's email in it, sent from the account's address: the CV wins.
    assert await from_sender(f"Bola Ade\n{an_email()}\nSurveyor") == "queued"


async def test_two_mailed_files_of_one_person_are_one_profile(db_session, mail):  # noqa: F811
    mail.owner = await admin(db_session)
    email = an_email()

    mail.text = f"Ada Obi\n{email}\nCV from 2024"
    first = await import_cv(db_session, data=cv_of(None))
    mail.text = f"Ada Obi\n{email}\nCV from 2026, rewritten"
    second = await import_cv(db_session, data=cv_of(None))

    assert (first, second) == ("queued", "deduplicated")
    assert mail.pipeline.call_count == 1
    stored = (
        await db_session.execute(
            select(ParsedCVSubmission.contact_email).where(ParsedCVSubmission.uploaded_by == mail.owner.id)
        )
    ).scalars().all()
    assert stored == [email]


# --- the backfill of CVs saved before the email was kept -----------------------------------------


async def test_the_backfill_fills_only_empty_personal_emails_and_a_dry_run_changes_nothing(db_session):
    email = an_email()

    def row(parsed_email, kept=None):
        submission = ParsedCVSubmission(
            filename="old.pdf", parse_status=PENDING, cv_text_hash=uuid.uuid4().hex,
            parsed_data={"email": parsed_email} if parsed_email is not None else None,
            contact_email=kept,
        )
        db_session.add(submission)
        return submission

    filled, shared, unread, kept = (
        row(email.upper()), row("info@agency.com"), row(None), row(an_email(), kept="already@kept.ng"),
    )
    await db_session.flush()

    await backfill_cv_contact_email.backfill(db_session, apply=False)
    for submission in (filled, shared, unread, kept):
        await db_session.refresh(submission)
    assert filled.contact_email is None

    counts = await backfill_cv_contact_email.backfill(db_session, apply=True)
    for submission in (filled, shared, unread, kept):
        await db_session.refresh(submission)

    assert counts["filled"] >= 1
    assert filled.contact_email == email
    assert shared.contact_email is None
    assert unread.contact_email is None
    assert kept.contact_email == "already@kept.ng"
