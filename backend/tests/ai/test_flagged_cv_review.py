"""Reviewing a flagged CV (decision of 2026-12-14): an admin corrects what was read, then approves
it (it joins Talent Matches and Candidate Search) or removes it from the pool. Every change is in
the admin audit log with the values before it."""

from unittest.mock import MagicMock

import pytest
from sqlalchemy import select

from app.core.storage import MockStorageService, get_storage_service
from app.main import app
from app.modules.admin.models import AuditLog
from app.modules.ai import tasks as ai_tasks
from app.modules.ai.enums import CVParsingStatus
from app.modules.ai.models import ParsedCVSubmission
from app.modules.auth.jwt_handler import create_token_pair
from app.modules.candidates.models import CandidateCvs
from tests.conftest import make_admin, make_employer
from tests.interviews.conftest import (
    make_candidate_profile,
    make_candidate_user,
    make_talent_pool_profile,
)

SCAN = ["Scanned PDF — OCR used"]
READ = {
    "full_name": "Curriculum Vitae",
    "current_title": "Page 1",
    "skills": ["Excel"],
    "summary": None,
    "usable": True,
}


@pytest.fixture(autouse=True)
def override_storage():
    app.dependency_overrides[get_storage_service] = lambda: MockStorageService()
    yield
    app.dependency_overrides.pop(get_storage_service, None)


@pytest.fixture
def queued(monkeypatch):
    delay = MagicMock()
    monkeypatch.setattr(ai_tasks.generate_talent_pool_embedding_task, "delay", delay)
    return delay


async def signed_in(db_session, user):
    db_session.add(user)
    await db_session.flush()
    return {"Authorization": f"Bearer {create_token_pair(user.id, user.role)['access_token']}"}


async def flagged_cv(db_session, owner, *, parsed=READ, status=CVParsingStatus.FLAGGED.value, pool=True):
    submission = ParsedCVSubmission(
        filename="scan.pdf",
        uploaded_by=owner.id,
        parse_status=status,
        parsed_data=dict(parsed) if parsed is not None else None,
        flag_reasons=SCAN if status == CVParsingStatus.FLAGGED.value else None,
    )
    db_session.add(submission)
    await db_session.flush()
    profile = None
    if pool:
        profile = await make_talent_pool_profile(
            db_session, owner.id, parsed_submission_id=submission.id
        )
    return submission, profile


async def reload(db_session, submission):
    result = await db_session.execute(
        select(ParsedCVSubmission)
        .where(ParsedCVSubmission.id == submission.id)
        .execution_options(populate_existing=True)
    )
    return result.scalar_one()


async def audit(db_session, submission):
    result = await db_session.execute(
        select(AuditLog).where(AuditLog.target_id == submission.id).order_by(AuditLog.created_at)
    )
    return list(result.scalars().all())


async def test_an_admin_corrects_only_the_fields_sent(client, db_session):
    admin = make_admin()
    headers = await signed_in(db_session, admin)
    submission, _ = await flagged_cv(db_session, admin)

    resp = await client.patch(
        f"/api/v1/cv-parsing/submissions/{submission.id}/fields",
        json={
            "full_name": "  Ada Obi ",
            "skills": ["Costing", " costing", "", "Excel"],
            "summary": "   ",
        },
        headers=headers,
    )

    assert resp.status_code == 200, resp.text
    saved = await reload(db_session, submission)
    assert saved.parse_status == CVParsingStatus.FLAGGED.value  # editing alone approves nothing
    assert saved.parsed_data["full_name"] == "Ada Obi"
    assert saved.parsed_data["skills"] == ["Costing", "Excel"]
    assert saved.parsed_data["current_title"] == "Page 1"  # not sent, not touched
    assert saved.parsed_data["summary"] is None
    [entry] = await audit(db_session, submission)
    assert entry.action == "CV_FIELDS_EDITED"
    assert entry.admin_id == admin.id
    # Only what changed is logged; the reader's values are kept there.
    assert entry.log_metadata == {
        "before": {"full_name": "Curriculum Vitae", "skills": ["Excel"]},
        "after": {"full_name": "Ada Obi", "skills": ["Costing", "Excel"]},
    }


async def test_approving_makes_it_a_clean_cv_and_builds_its_matching_data(
    client, db_session, queued
):
    admin = make_admin()
    headers = await signed_in(db_session, admin)
    submission, profile = await flagged_cv(db_session, admin)

    resp = await client.post(
        f"/api/v1/cv-parsing/submissions/{submission.id}/approve", headers=headers
    )

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["parse_status"] == "completed"
    assert body["flag_reasons"] == SCAN  # kept: the screen says why it was flagged
    assert body["talent_pool_profile_id"] == str(profile.id)
    saved = await reload(db_session, submission)
    assert saved.parse_status == CVParsingStatus.COMPLETED.value
    [entry] = await audit(db_session, submission)
    assert entry.action == "CV_APPROVED"
    assert entry.log_metadata == {"flag_reasons": SCAN}
    queued.assert_called_once_with(str(profile.id))


async def test_a_cv_with_nothing_usable_is_corrected_before_it_can_be_approved(
    client, db_session, queued
):
    admin = make_admin()
    headers = await signed_in(db_session, admin)
    submission, _ = await flagged_cv(
        db_session, admin, parsed={"full_name": None, "skills": [], "usable": False}
    )
    url = f"/api/v1/cv-parsing/submissions/{submission.id}"

    refused = await client.post(f"{url}/approve", headers=headers)
    assert refused.status_code == 422
    assert refused.json()["code"] == "CV_NOT_USABLE"
    queued.assert_not_called()

    await client.patch(f"{url}/fields", json={"skills": ["Payroll"]}, headers=headers)
    assert (await reload(db_session, submission)).parsed_data["usable"] is True
    approved = await client.post(f"{url}/approve", headers=headers)
    assert approved.status_code == 200, approved.text


async def test_only_a_flagged_cv_can_be_edited_or_approved(client, db_session, queued):
    admin = make_admin()
    headers = await signed_in(db_session, admin)
    submission, _ = await flagged_cv(db_session, admin, status=CVParsingStatus.COMPLETED.value)
    url = f"/api/v1/cv-parsing/submissions/{submission.id}"

    edit = await client.patch(f"{url}/fields", json={"full_name": "Ada"}, headers=headers)
    approve = await client.post(f"{url}/approve", headers=headers)

    assert edit.status_code == approve.status_code == 409
    assert edit.json()["code"] == approve.json()["code"] == "CV_NOT_FLAGGED"
    assert (await reload(db_session, submission)).parsed_data["full_name"] == "Curriculum Vitae"
    assert await audit(db_session, submission) == []


async def test_a_candidates_own_cv_is_left_to_them(client, db_session, queued):
    admin = make_admin()
    headers = await signed_in(db_session, admin)
    person = make_candidate_user()
    db_session.add(person)
    await db_session.flush()
    candidate = await make_candidate_profile(db_session, person)
    submission, _ = await flagged_cv(db_session, person, pool=False)
    db_session.add(
        CandidateCvs(
            candidate_id=candidate.id, key="k", filename="cv.pdf", submission_id=submission.id
        )
    )
    await db_session.flush()
    url = f"/api/v1/cv-parsing/submissions/{submission.id}"

    edit = await client.patch(f"{url}/fields", json={"full_name": "Ada"}, headers=headers)
    approve = await client.post(f"{url}/approve", headers=headers)

    assert edit.status_code == approve.status_code == 422
    assert edit.json()["code"] == approve.json()["code"] == "CV_OWNED_BY_CANDIDATE"


async def test_employers_cannot_review(client, db_session, queued):
    employer = make_employer()
    headers = await signed_in(db_session, employer)
    submission, _ = await flagged_cv(db_session, employer)
    url = f"/api/v1/cv-parsing/submissions/{submission.id}"

    edit = await client.patch(f"{url}/fields", json={"full_name": "Ada"}, headers=headers)
    approve = await client.post(f"{url}/approve", headers=headers)

    assert edit.status_code == approve.status_code == 403
    assert (await reload(db_session, submission)).parse_status == CVParsingStatus.FLAGGED.value


async def test_bad_edits_are_refused(client, db_session):
    admin = make_admin()
    headers = await signed_in(db_session, admin)
    submission, _ = await flagged_cv(db_session, admin)
    url = f"/api/v1/cv-parsing/submissions/{submission.id}/fields"

    empty = await client.patch(url, json={}, headers=headers)
    email = await client.patch(url, json={"email": "a@b.com"}, headers=headers)
    years = await client.patch(url, json={"years_experience": 200}, headers=headers)
    missing = await client.patch(
        "/api/v1/cv-parsing/submissions/00000000-0000-0000-0000-000000000000/fields",
        json={"full_name": "Ada"},
        headers=headers,
    )

    assert empty.status_code == 422 and empty.json()["code"] == "NOTHING_TO_CHANGE"
    assert email.status_code == 422  # the email recognises the person: not editable here
    assert years.status_code == 422
    assert missing.status_code == 404


async def test_a_removed_cv_is_approved_without_building_matching_data(
    client, db_session, queued
):
    admin = make_admin()
    headers = await signed_in(db_session, admin)
    submission, profile = await flagged_cv(db_session, admin)
    profile.status = "archived"
    await db_session.flush()

    resp = await client.post(
        f"/api/v1/cv-parsing/submissions/{submission.id}/approve", headers=headers
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["removed_from_pool"] is True
    queued.assert_not_called()


async def test_the_list_says_which_pool_cv_and_whose_cv_it_is(client, db_session):
    admin = make_admin()
    headers = await signed_in(db_session, admin)
    in_pool, profile = await flagged_cv(db_session, admin)
    removed, gone = await flagged_cv(db_session, admin)
    gone.status = "archived"
    no_pool, _ = await flagged_cv(db_session, admin, pool=False)
    await db_session.flush()

    resp = await client.get(
        "/api/v1/cv-parsing/submissions", params={"status": "flagged", "limit": 100}, headers=headers
    )

    assert resp.status_code == 200, resp.text
    rows = {row["id"]: row for row in resp.json()["items"]}
    assert rows[str(in_pool.id)]["talent_pool_profile_id"] == str(profile.id)
    assert rows[str(in_pool.id)]["removed_from_pool"] is False
    assert rows[str(removed.id)]["removed_from_pool"] is True
    assert rows[str(no_pool.id)]["talent_pool_profile_id"] is None
    assert rows[str(in_pool.id)]["candidate_owned"] is False
