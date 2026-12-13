"""Tests for AccessTokenService — job access tokens and the public applicant view."""

from unittest.mock import patch

import pytest

from app.core.storage import MockStorageService
from app.modules.applications.models import Application
from app.modules.candidates.models import CandidateCvs, CandidateProfile
from app.modules.jobs.access_token_schema import CreateAccessTokenRequest
from app.modules.jobs.access_token_service import AccessTokenService
from app.modules.users.enums import UserRole
from app.modules.users.models import User
from tests.conftest import make_employer, make_job, make_user


def make_candidate(**overrides) -> User:
    """Build an unsaved candidate User instance."""
    return make_user(role=UserRole.CANDIDATE.value, **overrides)


@pytest.fixture(autouse=True)
def mock_storage():
    """Force MockStorageService for every test in this module — no real R2 calls."""
    with patch(
        "app.modules.jobs.access_token_service.get_storage_service",
        return_value=MockStorageService(),
    ):
        yield


async def _create_token(db_session, job, employer, **overrides) -> str:
    """Create an access token via the service and return its raw token string."""
    from app.modules.jobs.access_token_repository import AccessTokenRepository

    service = AccessTokenService(db_session)
    data = CreateAccessTokenRequest(
        expires_in_days=7,
        disclose_names=overrides.get("disclose_names", False),
        show_cv=overrides.get("show_cv", False),
    )
    response = await service.create_access_token(job.id, data, employer)
    repo = AccessTokenRepository(db_session)
    token = await repo.get_by_id(response.id)
    return token.token


@pytest.mark.asyncio
async def test_create_access_token_persists_show_cv(db_session):
    """create_access_token stores show_cv and reflects it in the response."""
    employer = make_employer()
    db_session.add(employer)
    await db_session.flush()

    job = make_job(employer.id)
    db_session.add(job)
    await db_session.flush()

    service = AccessTokenService(db_session)
    data = CreateAccessTokenRequest(expires_in_days=7, show_cv=True)
    result = await service.create_access_token(job.id, data, employer)

    assert result.show_cv is True


@pytest.mark.asyncio
async def test_create_access_token_defaults_show_cv_false(db_session):
    """create_access_token defaults show_cv to False when omitted."""
    employer = make_employer()
    db_session.add(employer)
    await db_session.flush()

    job = make_job(employer.id)
    db_session.add(job)
    await db_session.flush()

    service = AccessTokenService(db_session)
    data = CreateAccessTokenRequest(expires_in_days=7)
    result = await service.create_access_token(job.id, data, employer)

    assert result.show_cv is False


async def _make_platform_applicant(
    db_session, job, *, visibility: str = "PUBLIC", cv_sharing_consent: bool = False
):
    """Create a candidate with a CV and an application to `job`. The signup box defaults to
    unticked: it decides nothing since 2026-12-13, visibility does."""
    candidate = make_candidate()
    db_session.add(candidate)
    await db_session.flush()

    profile = CandidateProfile(
        user_id=candidate.id,
        visibility=visibility,
        cv_sharing_consent=cv_sharing_consent,
    )
    db_session.add(profile)
    await db_session.flush()

    cv = CandidateCvs(
        candidate_id=profile.id,
        key="cv-files/some-candidate.pdf",
        filename="resume.pdf",
    )
    db_session.add(cv)
    await db_session.flush()

    application = Application(
        candidate_id=candidate.id,
        job_id=job.id,
        cv_id=cv.id,
        ai_score=80,
    )
    db_session.add(application)
    await db_session.flush()

    return candidate, application, cv


@pytest.mark.asyncio
async def test_public_applicants_hides_cv_when_show_cv_false(db_session):
    """cv_download_url stays None for platform applicants when the token has show_cv=False."""
    employer = make_employer()
    db_session.add(employer)
    await db_session.flush()

    job = make_job(employer.id)
    db_session.add(job)
    await db_session.flush()

    await _make_platform_applicant(db_session, job)

    token_str = await _create_token(db_session, job, employer, show_cv=False)

    service = AccessTokenService(db_session)
    result = await service.get_public_applicants(token_str)

    assert result.applicants[0].cv_download_url is None


@pytest.mark.asyncio
async def test_public_applicants_shows_cv_when_show_cv_and_public(db_session):
    """cv_download_url is populated when show_cv=True AND the profile is Public, even with the
    signup box unticked."""
    employer = make_employer()
    db_session.add(employer)
    await db_session.flush()

    job = make_job(employer.id)
    db_session.add(job)
    await db_session.flush()

    _, _, cv = await _make_platform_applicant(db_session, job)

    token_str = await _create_token(db_session, job, employer, show_cv=True)

    service = AccessTokenService(db_session)
    result = await service.get_public_applicants(token_str)

    assert result.applicants[0].cv_download_url == f"https://mock-storage/{cv.key}"


@pytest.mark.asyncio
@pytest.mark.parametrize("visibility", ["APPLIED_ONLY", "PRIVATE"])
async def test_public_applicants_hide_name_and_cv_unless_the_profile_is_public(
    db_session, visibility
):
    """show_cv and disclose_names do not override the candidate's visibility: only a Public
    profile is shown to Elevare's clients, even if they ticked the signup box."""
    employer = make_employer()
    db_session.add(employer)
    await db_session.flush()

    job = make_job(employer.id)
    db_session.add(job)
    await db_session.flush()

    await _make_platform_applicant(
        db_session, job, visibility=visibility, cv_sharing_consent=True
    )

    token_str = await _create_token(
        db_session, job, employer, show_cv=True, disclose_names=True
    )

    service = AccessTokenService(db_session)
    result = await service.get_public_applicants(token_str)

    assert result.applicants[0].cv_download_url is None
    assert result.applicants[0].full_name is None


@pytest.mark.asyncio
async def test_public_applicants_show_the_name_of_a_public_profile(db_session):
    """disclose_names shows the name of a Public profile, with the signup box unticked."""
    employer = make_employer()
    db_session.add(employer)
    await db_session.flush()

    job = make_job(employer.id)
    db_session.add(job)
    await db_session.flush()

    candidate, _, _ = await _make_platform_applicant(db_session, job)

    token_str = await _create_token(db_session, job, employer, disclose_names=True)

    service = AccessTokenService(db_session)
    result = await service.get_public_applicants(token_str)

    assert result.applicants[0].full_name == f"{candidate.first_name} {candidate.last_name}"


async def _make_external_profile(
    db_session, job, added_by_id, *, ai_score: int = 70, r2_key: str = "external/cv.pdf"
):
    from app.modules.ai.models import ParsedCVSubmission
    from app.modules.talent_pool.models import TalentPoolProfiles

    submission = ParsedCVSubmission(
        filename="external.pdf",
        r2_key=r2_key,
        parsed_data={"summary": "External candidate summary."},
    )
    db_session.add(submission)
    await db_session.flush()

    profile = TalentPoolProfiles(
        parsed_submission_id=submission.id,
        sourced_for_job_id=job.id,
        added_by=added_by_id,
        ai_score=ai_score,
    )
    db_session.add(profile)
    from tests.interviews.conftest import give_job_entries

    await give_job_entries(db_session, profile)  # the job's score (plan 5B)

    return profile, submission


@pytest.mark.asyncio
async def test_public_applicants_shows_external_cv_when_show_cv_true(db_session):
    """External talent-pool CVs are exposed once show_cv=True — no consent gate applies."""
    employer = make_employer()
    db_session.add(employer)
    await db_session.flush()

    job = make_job(employer.id)
    db_session.add(job)
    await db_session.flush()

    _, submission = await _make_external_profile(db_session, job, employer.id)

    token_str = await _create_token(db_session, job, employer, show_cv=True)

    service = AccessTokenService(db_session)
    result = await service.get_public_applicants(token_str)

    external = next(a for a in result.applicants if a.source == "external")
    assert external.cv_download_url == f"https://mock-storage/{submission.r2_key}"


@pytest.mark.asyncio
async def test_public_applicants_hides_external_cv_when_show_cv_false(db_session):
    """External CVs stay hidden when the token has show_cv=False."""
    employer = make_employer()
    db_session.add(employer)
    await db_session.flush()

    job = make_job(employer.id)
    db_session.add(job)
    await db_session.flush()

    await _make_external_profile(db_session, job, employer.id)

    token_str = await _create_token(db_session, job, employer, show_cv=False)

    service = AccessTokenService(db_session)
    result = await service.get_public_applicants(token_str)

    external = next(a for a in result.applicants if a.source == "external")
    assert external.cv_download_url is None


@pytest.mark.asyncio
async def test_public_applicants_cv_snippet_still_populated(db_session):
    """Regression guard: cv_snippet keeps working for platform applicants (was dead code)."""
    employer = make_employer()
    db_session.add(employer)
    await db_session.flush()

    job = make_job(employer.id)
    db_session.add(job)
    await db_session.flush()

    from app.modules.ai.models import ParsedCVSubmission

    candidate = make_candidate()
    db_session.add(candidate)
    await db_session.flush()

    profile = CandidateProfile(user_id=candidate.id, cv_sharing_consent=True)
    db_session.add(profile)
    await db_session.flush()

    submission = ParsedCVSubmission(
        filename="resume.pdf",
        r2_key="cv-files/resume.pdf",
        parsed_data={"summary": "A great candidate summary."},
    )
    db_session.add(submission)
    await db_session.flush()

    cv = CandidateCvs(
        candidate_id=profile.id,
        key="cv-files/resume.pdf",
        filename="resume.pdf",
        submission_id=submission.id,
    )
    db_session.add(cv)
    await db_session.flush()

    application = Application(
        candidate_id=candidate.id, job_id=job.id, cv_id=cv.id, ai_score=90
    )
    db_session.add(application)
    await db_session.flush()

    token_str = await _create_token(db_session, job, employer, show_cv=False)

    service = AccessTokenService(db_session)
    result = await service.get_public_applicants(token_str)

    assert result.applicants[0].cv_snippet == "A great candidate summary."


@pytest.mark.asyncio
async def test_public_applicants_include_added_and_scored_dates(db_session):
    """Platform applicants and external CVs both carry the dates the shared page
    shows as "Added 3d ago · Scored 1d ago"."""
    from datetime import UTC, datetime

    employer = make_employer()
    db_session.add(employer)
    await db_session.flush()

    job = make_job(employer.id)
    db_session.add(job)
    await db_session.flush()

    added = datetime(2026, 9, 1, 9, 0, tzinfo=UTC)
    scored = datetime(2026, 9, 2, 9, 0, tzinfo=UTC)

    _, application, _ = await _make_platform_applicant(
        db_session, job, cv_sharing_consent=True
    )
    application.created_at = added
    application.ai_score_computed_at = scored
    profile, _ = await _make_external_profile(db_session, job, employer.id)
    profile.created_at = added
    profile.ai_score_computed_at = scored
    from tests.interviews.conftest import give_job_entries

    await give_job_entries(db_session, profile)  # the job's score carries the date (plan 5B)

    token_str = await _create_token(db_session, job, employer)

    service = AccessTokenService(db_session)
    result = await service.get_public_applicants(token_str)

    assert {a.source for a in result.applicants} == {"applicant", "external"}
    for item in result.applicants:
        assert item.created_at == added
        assert item.ai_score_computed_at == scored
