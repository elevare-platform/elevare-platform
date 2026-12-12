"""One person, one record: a CV Elevare held of someone who signs up is offered, then linked.

Decision of 2026-12-11 (docs/08_DECISIONS.md, "A CV we already hold of someone who signs up is
offered to them, then linked"; talent_pool/person_links.py)."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select

from app.core.storage import MockStorageService, get_storage_service
from app.main import app
from app.modules.ai import tasks as ai_tasks
from app.modules.ai.enums import CVParsingStatus
from app.modules.ai.models import ParsedCVSubmission
from app.modules.auth.jwt_handler import create_token_pair
from app.modules.auth.models import EmailVerificationToken
from app.modules.auth.security import generate_token, hash_token
from app.modules.auth.service import AuthService
from app.modules.candidates.models import CandidateCvs
from app.modules.talent_pool.models import TalentPoolProfiles
from app.modules.talent_pool.person_links import (
    application_ids_in_pipeline,
    applied_profile_ids,
    link_for_candidate,
)
from app.modules.talent_pool.repository import still_in_pool
from app.modules.talent_pool.service import TalentPoolService
from scripts import link_registered_candidates
from tests.conftest import make_admin, make_employer, make_job, make_organization_for
from tests.interviews.conftest import (
    make_application,
    make_candidate_profile,
    make_candidate_user,
    make_talent_pool_profile,
)

PDF = b"%PDF-1.4 fake pdf content for testing purposes"


@pytest.fixture
def storage():
    """One in-memory store shared by the test and the app, so a held CV's file can be read."""
    store = MockStorageService()
    app.dependency_overrides[get_storage_service] = lambda: store
    yield store
    app.dependency_overrides.pop(get_storage_service, None)


@pytest.fixture
def no_reading(monkeypatch):
    """Adding a CV must not queue a paid read when what was read before is reused."""
    queued = MagicMock()
    monkeypatch.setattr(ai_tasks.run_full_pipeline_task, "delay", queued)
    monkeypatch.setattr(ai_tasks.generate_candidate_embedding_task, "delay", MagicMock())
    monkeypatch.setattr(
        "app.core.cv_pipeline.layer1_extraction.extract_text_from_pdf",
        lambda data: SimpleNamespace(text="Ada Obi\nQuantity Surveyor"),
    )
    return queued


def an_email() -> str:
    return f"ada.{uuid.uuid4().hex[:10]}@gmail.com"


def headers(user) -> dict:
    return {"Authorization": f"Bearer {create_token_pair(user.id, user.role)['access_token']}"}


async def admin(db_session):
    user = make_admin()
    db_session.add(user)
    await db_session.flush()
    return user


async def candidate(db_session, email=None, **overrides):
    """A verified, active candidate with their profile (and their own pool row)."""
    fields = {"email": email or an_email(), "email_verified": True, **overrides}
    user = make_candidate_user(**fields)
    db_session.add(user)
    await db_session.flush()
    profile = await make_candidate_profile(db_session, user)
    await make_talent_pool_profile(db_session, user.id, candidate_profile_id=profile.id)
    return user, profile


async def held_cv(db_session, uploader, email, storage=None, filename="ada.pdf", **overrides):
    """A CV in the pool with this email at its top, its file stored (when ``storage``)."""
    key = f"cv-ingestion/{uuid.uuid4().hex}/{filename}"
    if storage is not None:
        await storage.upload_file(PDF, key, "application/pdf")
    submission = ParsedCVSubmission(
        uploaded_by=uploader.id,
        filename=filename,
        r2_key=key,
        cv_text_hash=uuid.uuid4().hex,
        contact_email=email,
        parse_status=CVParsingStatus.COMPLETED.value,
        parsed_data={"full_name": "Ada Obi", "skills": ["Costing"]},
    )
    db_session.add(submission)
    await db_session.flush()
    return await make_talent_pool_profile(
        db_session, uploader.id, parsed_submission_id=submission.id, **overrides
    )


# --- linking ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_verifying_the_email_links_the_cvs_elevare_holds_of_that_person(db_session):
    elevare = await admin(db_session)
    email = an_email()
    copy = await held_cv(db_session, elevare, email)
    user = make_candidate_user(email=email.upper(), account_status="PENDING_VERIFICATION")
    db_session.add(user)
    await db_session.flush()
    profile = await make_candidate_profile(db_session, user)
    raw = generate_token()
    db_session.add(
        EmailVerificationToken(
            user_id=user.id,
            token=hash_token(raw),
            expires_at=datetime.now(UTC) + timedelta(hours=1),
            is_used=False,
        )
    )
    await db_session.flush()

    await AuthService(db_session).verify_email(raw)

    await db_session.refresh(copy)
    assert copy.linked_candidate_profile_id == profile.id
    assert copy.linked_at is not None


@pytest.mark.asyncio
async def test_only_a_verified_account_email_links(db_session):
    elevare = await admin(db_session)
    email = an_email()
    copy = await held_cv(db_session, elevare, email)
    user, profile = await candidate(db_session, email=email, email_verified=False)

    assert await link_for_candidate(db_session, user, profile.id) == 0
    await db_session.refresh(copy)
    assert copy.linked_candidate_profile_id is None


@pytest.mark.asyncio
async def test_an_employers_own_upload_is_never_linked(db_session):
    """It would tell the employer the person has an account here (decision of 2026-12-09)."""
    employer = make_employer()
    db_session.add(employer)
    await db_session.flush()
    await make_organization_for(db_session, employer)
    email = an_email()
    own = await held_cv(db_session, employer, email)
    user, profile = await candidate(db_session, email=email)

    assert await link_for_candidate(db_session, user, profile.id) == 0
    await db_session.refresh(own)
    assert own.linked_candidate_profile_id is None


@pytest.mark.asyncio
async def test_linking_is_safe_to_repeat_and_never_moves_a_copy_to_someone_else(db_session):
    elevare = await admin(db_session)
    email = an_email()
    copy = await held_cv(db_session, elevare, email)
    user, profile = await candidate(db_session, email=email)
    other, other_profile = await candidate(db_session)

    assert await link_for_candidate(db_session, user, profile.id) == 1
    assert await link_for_candidate(db_session, user, profile.id) == 0
    # The same address in other capitals (emails are unique only as typed; a known gap).
    other.email = email.upper()
    assert await link_for_candidate(db_session, other, other_profile.id) == 0
    await db_session.refresh(copy)
    assert copy.linked_candidate_profile_id == profile.id


# --- hidden from employers ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_linked_copy_is_not_offered_in_matches_or_search(db_session):
    elevare = await admin(db_session)
    email = an_email()
    copy = await held_cv(db_session, elevare, email)
    other = await held_cv(db_session, elevare, an_email())
    user, profile = await candidate(db_session, email=email)
    await link_for_candidate(db_session, user, profile.id)

    offered = set(
        (
            await db_session.execute(
                select(TalentPoolProfiles.id).where(
                    TalentPoolProfiles.id.in_([copy.id, other.id]), still_in_pool()
                )
            )
        ).scalars()
    )
    assert offered == {other.id}


@pytest.mark.asyncio
async def test_employers_browsing_the_pool_no_longer_see_it_but_the_job_pipeline_keeps_it(
    db_session,
):
    elevare = await admin(db_session)
    employer = make_employer()
    db_session.add(employer)
    await db_session.flush()
    await make_organization_for(db_session, employer)
    job = make_job(employer.id)
    db_session.add(job)
    await db_session.flush()
    email = an_email()
    in_pipeline = await held_cv(db_session, elevare, email, sourced_for_job_id=job.id)
    loose = await held_cv(db_session, elevare, email)
    user, profile = await candidate(db_session, email=email)
    await link_for_candidate(db_session, user, profile.id)
    service = TalentPoolService(db_session, cv_service=None)

    def ids(result):
        return {item.id for item in result["items"]}

    pool = await service.list_profiles(None, None, None, None, 50, employer)
    assert not ids(pool) & {in_pipeline.id, loose.id}
    pipeline = await service.list_profiles(None, None, job.id, None, 50, employer)
    assert in_pipeline.id in ids(pipeline)
    everything = await service.list_profiles(None, None, None, None, 50, elevare)
    assert {in_pipeline.id, loose.id} <= ids(everything)  # admins still see every CV


@pytest.mark.asyncio
async def test_a_linked_copy_is_left_out_of_a_shortlist(db_session):
    from tests.talent_pool.test_job_shortlist import (
        DIMS,
        company,
        cv,
        job_of,
        shortlist,
    )

    axis = uuid.uuid4().int % DIMS
    owner, _ = await company(db_session)
    elevare = await admin(db_session)
    job = await job_of(db_session, owner, axis)
    email = an_email()
    linked = await cv(db_session, elevare, axis, email=email)
    kept = await cv(db_session, elevare, axis, email=an_email())
    user, profile = await candidate(db_session, email=email)
    await link_for_candidate(db_session, user, profile.id)

    ranked = {p.id for p, _ in await shortlist.rank(db_session, job, "all", 50)}
    assert kept.id in ranked
    assert linked.id not in ranked


# --- the offer ------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_older_account_is_linked_and_offered_its_cvs_when_it_asks(
    client, db_session, storage
):
    elevare = await admin(db_session)
    email = an_email()
    copy = await held_cv(db_session, elevare, email, storage)
    await held_cv(db_session, elevare, email, storage, filename="ada.docx")  # PDFs only
    user, profile = await candidate(db_session, email=email)

    resp = await client.get("/api/v1/candidates/me/found-cvs", headers=headers(user))

    assert resp.status_code == 200
    assert [item["id"] for item in resp.json()] == [str(copy.id)]
    assert resp.json()[0]["filename"] == "ada.pdf"
    await db_session.refresh(copy)
    assert copy.linked_candidate_profile_id == profile.id


@pytest.mark.asyncio
async def test_adding_a_found_cv_makes_it_theirs_without_reading_it_again(
    client, db_session, storage, no_reading
):
    elevare = await admin(db_session)
    email = an_email()
    copy = await held_cv(db_session, elevare, email, storage)
    user, profile = await candidate(db_session, email=email)
    await link_for_candidate(db_session, user, profile.id)

    resp = await client.post(
        "/api/v1/candidates/me/found-cvs/answer",
        json={"add": [str(copy.id)]},
        headers=headers(user),
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["declined"] == 0
    [added] = body["added"]
    assert added["filename"] == "ada.pdf"
    assert added["is_default"] is True  # their first CV
    cv = await db_session.get(CandidateCvs, uuid.UUID(added["id"]))
    assert cv.candidate_id == profile.id
    assert cv.key != (await db_session.get(ParsedCVSubmission, copy.parsed_submission_id)).r2_key
    submission = await db_session.get(ParsedCVSubmission, cv.submission_id)
    assert submission.parse_status == CVParsingStatus.COMPLETED.value
    assert submission.parsed_data["full_name"] == "Ada Obi"
    no_reading.assert_not_called()
    await db_session.refresh(copy)
    assert copy.offer_answered_at is not None
    assert copy.linked_candidate_profile_id == profile.id  # still hidden from employers
    again = await client.get("/api/v1/candidates/me/found-cvs", headers=headers(user))
    assert again.json() == []


@pytest.mark.asyncio
async def test_a_declined_cv_is_not_offered_again_and_stays_hidden(client, db_session, storage):
    elevare = await admin(db_session)
    email = an_email()
    copy = await held_cv(db_session, elevare, email, storage)
    user, profile = await candidate(db_session, email=email)
    await link_for_candidate(db_session, user, profile.id)

    resp = await client.post(
        "/api/v1/candidates/me/found-cvs/answer",
        json={"decline": [str(copy.id)]},
        headers=headers(user),
    )

    assert resp.status_code == 200
    assert resp.json() == {"added": [], "declined": 1}
    await db_session.refresh(copy)
    assert copy.offer_answered_at is not None
    assert copy.linked_candidate_profile_id == profile.id
    cvs = (await db_session.execute(select(CandidateCvs).where(CandidateCvs.candidate_id == profile.id))).all()
    assert cvs == []


@pytest.mark.asyncio
async def test_adding_past_five_cvs_is_refused_before_anything_changes(
    client, db_session, storage
):
    elevare = await admin(db_session)
    email = an_email()
    copy = await held_cv(db_session, elevare, email, storage)
    user, profile = await candidate(db_session, email=email)
    await link_for_candidate(db_session, user, profile.id)
    for number in range(5):
        db_session.add(
            CandidateCvs(
                candidate_id=profile.id, key=f"k{number}", filename="mine.pdf", is_default=number == 0
            )
        )
    await db_session.flush()

    resp = await client.post(
        "/api/v1/candidates/me/found-cvs/answer",
        json={"add": [str(copy.id)]},
        headers=headers(user),
    )

    assert resp.status_code == 422
    assert resp.json()["code"] == "FOUND_CV_LIMIT"
    await db_session.refresh(copy)
    assert copy.offer_answered_at is None


@pytest.mark.asyncio
async def test_a_candidate_cannot_answer_for_a_cv_that_is_not_theirs(client, db_session, storage):
    elevare = await admin(db_session)
    email = an_email()
    copy = await held_cv(db_session, elevare, email, storage)
    owner, owner_profile = await candidate(db_session, email=email)
    await link_for_candidate(db_session, owner, owner_profile.id)
    stranger, _ = await candidate(db_session)

    resp = await client.post(
        "/api/v1/candidates/me/found-cvs/answer",
        json={"add": [str(copy.id)]},
        headers=headers(stranger),
    )

    assert resp.status_code == 404
    assert resp.json()["code"] == "FOUND_CV_NOT_FOUND"
    await db_session.refresh(copy)
    assert copy.offer_answered_at is None


@pytest.mark.asyncio
async def test_uploading_a_cv_with_someone_elses_email_hands_over_nothing(
    client, db_session, storage, monkeypatch
):
    """Only the VERIFIED account email counts, never an email inside an uploaded CV."""
    elevare = await admin(db_session)
    victim_email = an_email()
    copy = await held_cv(db_session, elevare, victim_email, storage)
    stranger, _ = await candidate(db_session)
    monkeypatch.setattr(ai_tasks.run_full_pipeline_task, "delay", MagicMock())
    monkeypatch.setattr(
        "app.core.cv_pipeline.layer1_extraction.extract_text_from_pdf",
        lambda data: SimpleNamespace(text=f"Someone\n{victim_email}\n"),
    )

    upload = await client.post(
        "/api/v1/candidates/me/cv",
        files={"file": ("fake.pdf", PDF, "application/pdf")},
        headers=headers(stranger),
    )
    found = await client.get("/api/v1/candidates/me/found-cvs", headers=headers(stranger))

    assert upload.status_code == 201
    assert found.json() == []
    await db_session.refresh(copy)
    assert copy.linked_candidate_profile_id is None


# --- one person on a job they applied to ----------------------------------------------------------


@pytest.mark.asyncio
async def test_a_cv_in_the_pipeline_and_the_application_of_the_same_person_are_joined(
    db_session,
):
    elevare = await admin(db_session)
    employer = make_employer()
    db_session.add(employer)
    await db_session.flush()
    await make_organization_for(db_session, employer)
    job = make_job(employer.id)
    other_job = make_job(employer.id)
    db_session.add_all([job, other_job])
    await db_session.flush()
    email = an_email()
    shared = await held_cv(db_session, elevare, email, sourced_for_job_id=job.id)
    own = await held_cv(db_session, employer, email, sourced_for_job_id=job.id)
    stranger = await held_cv(db_session, elevare, an_email(), sourced_for_job_id=job.id)
    on_other_job = await held_cv(db_session, employer, email, sourced_for_job_id=other_job.id)
    user, _ = await candidate(db_session, email=email)
    application = await make_application(db_session, user.id, job.id)

    ids = [shared.id, own.id, stranger.id, on_other_job.id]
    assert await applied_profile_ids(db_session, job.id, ids) == {shared.id, own.id}
    assert await applied_profile_ids(db_session, other_job.id, ids) == set()  # not applied there
    assert await application_ids_in_pipeline(db_session, job.id, [application.id]) == {
        application.id
    }


@pytest.mark.asyncio
async def test_the_employer_sees_the_link_on_both_rows_and_the_candidate_never_does(
    client, db_session
):
    from app.modules.applications.schema import CandidateApplicationResponse

    elevare = await admin(db_session)
    job = make_job(elevare.id)
    db_session.add(job)
    await db_session.flush()
    email = an_email()
    copy = await held_cv(db_session, elevare, email, sourced_for_job_id=job.id)
    user, _ = await candidate(db_session, email=email)
    application = await make_application(db_session, user.id, job.id)

    applicants = await client.get(f"/api/v1/applications/job/{job.id}", headers=headers(elevare))
    pipeline = await TalentPoolService(db_session, cv_service=None).list_profiles(
        None, None, job.id, None, 50, elevare
    )

    assert applicants.status_code == 200
    [row] = [item for item in applicants.json()["items"] if item["id"] == str(application.id)]
    assert row["also_in_pipeline"] is True
    assert [item.also_applied for item in pipeline["items"] if item.id == copy.id] == [True]
    stripped = CandidateApplicationResponse.model_validate(
        {**row, "status_updated_at": datetime.now(UTC)}
    )
    assert stripped.also_in_pipeline is False


# --- the script for accounts that already exist ---------------------------------------------------


@pytest.mark.asyncio
async def test_the_script_reports_first_then_links(db_session):
    elevare = await admin(db_session)
    email = an_email()
    copy = await held_cv(db_session, elevare, email)
    await candidate(db_session, email=email)

    dry = await link_registered_candidates.link_all(db_session, apply=False)
    await db_session.refresh(copy)
    assert copy.linked_candidate_profile_id is None
    assert dry["copies"] >= 1

    done = await link_registered_candidates.link_all(db_session, apply=True)
    await db_session.refresh(copy)
    assert copy.linked_candidate_profile_id is not None
    assert done["copies"] == dry["copies"]
    again = await link_registered_candidates.link_all(db_session, apply=True)
    assert again["copies"] == 0
