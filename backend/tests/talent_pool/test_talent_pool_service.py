"""Tests for the on-demand talent-pool scoring endpoint and the AI-match
staleness fix — both shipped together as part of the AI Talent Match
"score against this job" feature.
"""

from uuid import uuid4

import pytest
from sqlalchemy import select

from app.core.cv_pipeline.layer7_llm import CV_READ_FAILED_MESSAGE
from app.core.exceptions import (
    JobNotFoundError,
    PermissionDeniedException,
    ProfileNotFoundException,
)
from app.modules.ai.enums import CVParsingStatus
from app.modules.ai.models import ParsedCVSubmission
from app.modules.ai.scoring_service import hash_job_scoring_inputs
from app.modules.jobs.schemas import build_full_description
from app.modules.talent_pool.models import TalentPoolProfiles
from app.modules.talent_pool.service import TalentPoolService
from app.modules.users.models import User
from tests.conftest import (
    make_job,
    make_organization_for,
    make_register_data,
    make_subscription_for,
)
from tests.interviews.conftest import give_job_entries

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def register_and_activate(client, db_session, role: str = "CANDIDATE"):
    from app.modules.auth.jwt_handler import create_token_pair

    data = make_register_data(role="CANDIDATE")
    payload = {
        "first_name": data.first_name,
        "last_name": data.last_name,
        "email": data.email,
        "phone_number": data.phone_number,
        "password": data.password,
        "confirm_password": data.confirm_password,
        "role": "CANDIDATE",
    }
    resp = await client.post("/api/v1/auth/register", json=payload)
    assert resp.status_code == 201
    result = await db_session.execute(select(User).where(User.email == data.email))
    user = result.scalar_one()
    user.role = role
    user.account_status = "ACTIVE"
    await db_session.flush()
    if role == "EMPLOYER":
        organization = await make_organization_for(
            db_session,
            user,
            company_name="Test Corp",
            industry="Technology",
            company_size="11-50",
            is_profile_complete=True,
            kyc_status="APPROVED",
        )
        await make_subscription_for(db_session, organization)
    token_pair = create_token_pair(user.id, role)
    return token_pair["access_token"], user


async def register_starter_employer(client, db_session):
    """Same as register_and_activate(..., "EMPLOYER") but stays on Starter
    (no subscription row) — for testing plan gates from the losing side."""
    from app.modules.auth.jwt_handler import create_token_pair

    data = make_register_data(role="CANDIDATE")
    payload = {
        "first_name": data.first_name,
        "last_name": data.last_name,
        "email": data.email,
        "phone_number": data.phone_number,
        "password": data.password,
        "confirm_password": data.confirm_password,
        "role": "CANDIDATE",
    }
    resp = await client.post("/api/v1/auth/register", json=payload)
    assert resp.status_code == 201
    result = await db_session.execute(select(User).where(User.email == data.email))
    user = result.scalar_one()
    user.role = "EMPLOYER"
    user.account_status = "ACTIVE"
    await db_session.flush()
    await make_organization_for(
        db_session,
        user,
        company_name="Starter Corp",
        industry="Technology",
        company_size="1-10",
        is_profile_complete=True,
        kyc_status="APPROVED",
    )
    token_pair = create_token_pair(user.id, "EMPLOYER")
    return token_pair["access_token"], user


def current_job_hash(job) -> str:
    """Compute the same hash get_job_matches/score_profile_against_job use."""
    return hash_job_scoring_inputs(
        build_full_description(
            about_the_role=job.about_the_role,
            key_responsibilities=job.key_responsibilities,
            requirements=job.requirements,
            preferred_certifications=job.preferred_certifications,
            technical_competencies=job.technical_competencies,
            what_we_offer=job.what_we_offer,
            legacy_description=job.description,
        ),
        job.required_skills or [],
        job.seniority_level,
    )


def assessment(job_hash) -> dict:
    """A score's fields, for ``give_job_entries``, computed on a job with this hash."""
    return {
        "ai_score_job_hash": job_hash,
        "ai_fit_summary": "Strong fit for the role.",
        "ai_strengths": ["Strong Python skills"],
        "ai_weaknesses": ["No cloud experience"],
    }


READABLE = {"skills": ["Python"], "full_name": "Test Candidate"}
UNREADABLE = {"skills": [], "full_name": None, "work_history": [], "education": []}


async def make_sourced_profile(
    db_session, added_by, parsed_data=READABLE, parse_status=CVParsingStatus.COMPLETED.value, **sub
) -> TalentPoolProfiles:
    """A sourced (non-self-registered) talent pool profile with a parsed CV."""
    submission = ParsedCVSubmission(
        uploaded_by=added_by,
        filename="cv.pdf",
        parse_status=parse_status,
        parsed_data=parsed_data,
        **sub,
    )
    db_session.add(submission)
    await db_session.flush()

    profile = TalentPoolProfiles(
        parsed_submission_id=submission.id,
        added_by=added_by,
        source="other",
        status="new",
    )
    db_session.add(profile)
    await db_session.flush()
    return profile


# ===========================================================================
# POST /talent-pool/{profile_id}/score — on-demand scoring
# ===========================================================================


class TestScoreProfileAgainstJobEndpoint:

    @pytest.mark.asyncio
    async def test_owner_employer_can_queue_scoring(self, client, db_session):
        token, employer = await register_and_activate(client, db_session, "EMPLOYER")
        job = make_job(employer.id, moderation_status="APPROVED")
        db_session.add(job)
        await db_session.flush()
        profile = await make_sourced_profile(db_session, added_by=employer.id)

        resp = await client.post(
            f"/api/v1/talent-pool/{profile.id}/score",
            params={"job_id": str(job.id)},
            headers={"Authorization": f"Bearer {token}"},
        )

        assert resp.status_code == 202
        assert resp.json()["status"] == "queued"

    @pytest.mark.asyncio
    async def test_already_current_short_circuits_without_error(self, client, db_session):
        """A profile already scored against this exact job returns a plain
        dict, not a 500 — the original implementation returned a pydantic
        model where a `dict` return type was declared, which crashed."""
        token, employer = await register_and_activate(client, db_session, "EMPLOYER")
        job = make_job(employer.id, moderation_status="APPROVED")
        db_session.add(job)
        await db_session.flush()
        profile = await make_sourced_profile(db_session, added_by=employer.id)
        await give_job_entries(
            db_session, profile, job_id=job.id, **assessment(current_job_hash(job))
        )

        resp = await client.post(
            f"/api/v1/talent-pool/{profile.id}/score",
            params={"job_id": str(job.id)},
            headers={"Authorization": f"Bearer {token}"},
        )

        assert resp.status_code == 202
        assert resp.json()["status"] == "already_current"

    @pytest.mark.asyncio
    async def test_employer_cannot_score_against_a_job_they_do_not_own(
        self, client, db_session
    ):
        token, employer = await register_and_activate(client, db_session, "EMPLOYER")
        _, other_employer = await register_and_activate(client, db_session, "EMPLOYER")
        job = make_job(other_employer.id, moderation_status="APPROVED")
        db_session.add(job)
        await db_session.flush()
        profile = await make_sourced_profile(db_session, added_by=employer.id)

        resp = await client.post(
            f"/api/v1/talent-pool/{profile.id}/score",
            params={"job_id": str(job.id)},
            headers={"Authorization": f"Bearer {token}"},
        )

        assert resp.status_code == 403

    @pytest.mark.asyncio
    async def test_admin_can_score_against_any_job(self, client, db_session):
        admin_token, admin = await register_and_activate(client, db_session, "ADMIN")
        _, employer = await register_and_activate(client, db_session, "EMPLOYER")
        job = make_job(employer.id, moderation_status="APPROVED")
        db_session.add(job)
        await db_session.flush()
        profile = await make_sourced_profile(db_session, added_by=employer.id)

        resp = await client.post(
            f"/api/v1/talent-pool/{profile.id}/score",
            params={"job_id": str(job.id)},
            headers={"Authorization": f"Bearer {admin_token}"},
        )

        assert resp.status_code == 202
        assert resp.json()["status"] == "queued"

    @pytest.mark.asyncio
    async def test_starter_employer_blocked_from_single_profile_scoring(
        self, client, db_session
    ):
        """Individual scoring is Professional+, same as the bulk endpoint —
        a Starter org shouldn't be able to route around the bulk gate by
        scoring one profile at a time."""
        token, employer = await register_starter_employer(client, db_session)
        job = make_job(employer.id, moderation_status="APPROVED")
        db_session.add(job)
        await db_session.flush()
        profile = await make_sourced_profile(db_session, added_by=employer.id)

        resp = await client.post(
            f"/api/v1/talent-pool/{profile.id}/score",
            params={"job_id": str(job.id)},
            headers={"Authorization": f"Bearer {token}"},
        )

        assert resp.status_code == 403
        assert resp.json()["code"] == "PLAN_UPGRADE_REQUIRED"

    @pytest.mark.asyncio
    async def test_unknown_job_returns_404(self, client, db_session):
        token, employer = await register_and_activate(client, db_session, "EMPLOYER")
        profile = await make_sourced_profile(db_session, added_by=employer.id)

        resp = await client.post(
            f"/api/v1/talent-pool/{profile.id}/score",
            params={"job_id": str(uuid4())},
            headers={"Authorization": f"Bearer {token}"},
        )

        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_unknown_profile_returns_404(self, client, db_session):
        token, employer = await register_and_activate(client, db_session, "EMPLOYER")
        job = make_job(employer.id, moderation_status="APPROVED")
        db_session.add(job)
        await db_session.flush()

        resp = await client.post(
            f"/api/v1/talent-pool/{uuid4()}/score",
            params={"job_id": str(job.id)},
            headers={"Authorization": f"Bearer {token}"},
        )

        assert resp.status_code == 404

    @pytest.mark.asyncio
    async def test_candidate_role_is_forbidden(self, client, db_session):
        token, _candidate = await register_and_activate(client, db_session, "CANDIDATE")

        resp = await client.post(
            f"/api/v1/talent-pool/{uuid4()}/score",
            params={"job_id": str(uuid4())},
            headers={"Authorization": f"Bearer {token}"},
        )

        assert resp.status_code == 403


# ===========================================================================
# score_profile_against_job — service-level exception mapping
# ===========================================================================


class TestScoreProfileAgainstJobService:

    @pytest.mark.asyncio
    async def test_raises_profile_not_found(self, db_session):
        from tests.conftest import make_employer

        employer = make_employer()
        db_session.add(employer)
        await db_session.flush()
        job = make_job(employer.id)
        db_session.add(job)
        await db_session.flush()

        service = TalentPoolService(db_session, cv_service=None)
        with pytest.raises(ProfileNotFoundException):
            await service.score_profile_against_job(uuid4(), job.id, employer)

    @pytest.mark.asyncio
    async def test_raises_job_not_found(self, db_session):
        from tests.conftest import make_employer

        employer = make_employer()
        db_session.add(employer)
        await db_session.flush()
        profile = await make_sourced_profile(db_session, added_by=employer.id)

        service = TalentPoolService(db_session, cv_service=None)
        with pytest.raises(JobNotFoundError):
            await service.score_profile_against_job(profile.id, uuid4(), employer)

    @pytest.mark.asyncio
    async def test_raises_permission_denied_for_non_owner(self, db_session):
        from tests.conftest import make_employer

        employer = make_employer()
        other_employer = make_employer()
        db_session.add_all([employer, other_employer])
        await db_session.flush()
        job = make_job(other_employer.id)
        db_session.add(job)
        await db_session.flush()
        profile = await make_sourced_profile(db_session, added_by=employer.id)

        service = TalentPoolService(db_session, cv_service=None)
        with pytest.raises(PermissionDeniedException):
            await service.score_profile_against_job(profile.id, job.id, employer)


# ===========================================================================
# get_job_matches — stale AI reasoning must not leak across jobs
# ===========================================================================


class TestGetJobMatchesStaleness:

    @pytest.mark.asyncio
    async def test_ai_fit_summary_shown_when_hash_matches_current_job(
        self, db_session, monkeypatch
    ):
        from tests.conftest import make_employer

        employer = make_employer()
        db_session.add(employer)
        await db_session.flush()
        job = make_job(employer.id, job_embedding=[0.0] * 1536)
        db_session.add(job)
        await db_session.flush()

        profile = await make_sourced_profile(db_session, added_by=employer.id)
        await give_job_entries(
            db_session, profile, job_id=job.id, **assessment(current_job_hash(job))
        )

        async def fake_top_matches(db, job_arg, employer_id, limit=20, exclude_user_ids=None):
            # find_matches_for_job (the real code path this replaces) eager-loads
            # these relationships via selectinload — mirror that so resolve_match_
            # display_fields' plain attribute access doesn't lazy-load outside a
            # greenlet context.
            from sqlalchemy.orm import selectinload

            loaded = (
                await db.execute(
                    select(TalentPoolProfiles)
                    .options(
                        selectinload(TalentPoolProfiles.parsed_submission),
                        selectinload(TalentPoolProfiles.candidate_profile),
                    )
                    .where(TalentPoolProfiles.id == profile.id)
                )
            ).scalar_one()
            return [(loaded, 80, [])]

        monkeypatch.setattr(
            "app.modules.talent_pool.service.get_top_matches_for_job", fake_top_matches
        )

        service = TalentPoolService(db_session, cv_service=None)
        result = await service.get_job_matches(job_id=job.id, current_user=employer)

        assert len(result.items) == 1
        assert result.items[0].ai_fit_summary == "Strong fit for the role."

    @pytest.mark.asyncio
    async def test_ai_fit_summary_hidden_when_the_job_changed_since_the_score(
        self, db_session, monkeypatch
    ):
        from tests.conftest import make_employer

        employer = make_employer()
        db_session.add(employer)
        await db_session.flush()
        job = make_job(employer.id, job_embedding=[0.0] * 1536)
        db_session.add(job)
        await db_session.flush()

        # Scored before the job was edited: the hash no longer matches.
        profile = await make_sourced_profile(db_session, added_by=employer.id)
        await give_job_entries(db_session, profile, job_id=job.id, **assessment("stale-hash"))

        async def fake_top_matches(db, job_arg, employer_id, limit=20, exclude_user_ids=None):
            # find_matches_for_job (the real code path this replaces) eager-loads
            # these relationships via selectinload — mirror that so resolve_match_
            # display_fields' plain attribute access doesn't lazy-load outside a
            # greenlet context.
            from sqlalchemy.orm import selectinload

            loaded = (
                await db.execute(
                    select(TalentPoolProfiles)
                    .options(
                        selectinload(TalentPoolProfiles.parsed_submission),
                        selectinload(TalentPoolProfiles.candidate_profile),
                    )
                    .where(TalentPoolProfiles.id == profile.id)
                )
            ).scalar_one()
            return [(loaded, 80, [])]

        monkeypatch.setattr(
            "app.modules.talent_pool.service.get_top_matches_for_job", fake_top_matches
        )

        service = TalentPoolService(db_session, cv_service=None)
        result = await service.get_job_matches(job_id=job.id, current_user=employer)

        assert len(result.items) == 1
        assert result.items[0].ai_fit_summary is None
        assert result.items[0].ai_strengths is None
        assert result.items[0].ai_weaknesses is None


# ===========================================================================
# _can_auto_score — the upload-time auto-scoring side effect must not
# bypass the Professional+ scoring gate
# ===========================================================================


class TestCanAutoScore:

    @pytest.mark.asyncio
    async def test_starter_org_cannot_auto_score(self, db_session):
        from tests.conftest import make_employer

        employer = make_employer()
        db_session.add(employer)
        await db_session.flush()
        await make_organization_for(db_session, employer)

        service = TalentPoolService(db_session, cv_service=None)
        assert await service._can_auto_score(employer) is False

    @pytest.mark.asyncio
    async def test_professional_org_can_auto_score(self, db_session):
        from tests.conftest import make_employer

        employer = make_employer()
        db_session.add(employer)
        await db_session.flush()
        organization = await make_organization_for(db_session, employer)
        await make_subscription_for(db_session, organization)

        service = TalentPoolService(db_session, cv_service=None)
        assert await service._can_auto_score(employer) is True

    @pytest.mark.asyncio
    async def test_admin_can_always_auto_score(self, db_session):
        from tests.conftest import make_admin

        admin = make_admin()
        db_session.add(admin)
        await db_session.flush()

        service = TalentPoolService(db_session, cv_service=None)
        assert await service._can_auto_score(admin) is True


# ===========================================================================
# list_profiles — Starter's talent-pool visibility cap (5 profiles, browse
# only — uploads past the cap still succeed, they just aren't browsable)
# ===========================================================================


class TestTalentPoolVisibilityCap:

    @pytest.mark.asyncio
    async def test_starter_sees_at_most_five_profiles(self, db_session):
        from tests.conftest import make_employer

        employer = make_employer()
        db_session.add(employer)
        await db_session.flush()
        await make_organization_for(db_session, employer)

        for _ in range(8):
            await make_sourced_profile(db_session, added_by=employer.id)

        service = TalentPoolService(db_session, cv_service=None)
        result = await service.list_profiles(
            status=None, source=None, job_id=None, cursor=None, limit=20,
            current_user=employer,
        )

        assert len(result["items"]) == 5
        assert result["next_cursor"] is None

    @pytest.mark.asyncio
    async def test_professional_is_not_capped(self, db_session):
        from tests.conftest import make_employer

        employer = make_employer()
        db_session.add(employer)
        await db_session.flush()
        organization = await make_organization_for(db_session, employer)
        await make_subscription_for(db_session, organization)

        created_ids = {
            (await make_sourced_profile(db_session, added_by=employer.id)).id
            for _ in range(8)
        }

        service = TalentPoolService(db_session, cv_service=None)
        result = await service.list_profiles(
            status=None, source=None, job_id=None, cursor=None, limit=20,
            current_user=employer,
        )

        # Uncapped — every profile this employer created shows up, unlike
        # the Starter cap test above which truncates to 5. Checking IDs
        # rather than a bare count since the shared dev DB may also have
        # unrelated admin-sourced profiles visible to every employer.
        returned_ids = {item.id for item in result["items"]}
        assert created_ids <= returned_ids


class TestWhyAProfileHasNoScore:
    """A profile that could not be scored says why, on the profile itself."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("cv", "reason"),
        [
            ({"parsed_data": UNREADABLE, "parse_status": "flagged"}, "CV_UNREADABLE"),
            ({"parsed_data": None, "parse_status": "failed"}, "CV_UNREADABLE"),
            # The reading service was down: the CV can be read again, so it is not unreadable.
            (
                {
                    "parsed_data": None,
                    "parse_status": "failed",
                    "error_message": CV_READ_FAILED_MESSAGE,
                },
                None,
            ),
            ({"parsed_data": None, "parse_status": "pending"}, None),
            ({}, None),
        ],
    )
    async def test_outside_a_job_only_an_unreadable_cv_says_why(
        self, client, db_session, cv, reason
    ):
        """In the pool list and on the profile, read from the CV itself (plan 5B step 3)."""
        token, employer = await register_and_activate(client, db_session, "EMPLOYER")
        profile = await make_sourced_profile(db_session, added_by=employer.id, **cv)
        headers = {"Authorization": f"Bearer {token}"}

        one = await client.get(f"/api/v1/talent-pool/{profile.id}", headers=headers)
        listed = await client.get(
            "/api/v1/talent-pool", params={"limit": 100}, headers=headers
        )

        assert (one.status_code, listed.status_code) == (200, 200)
        [row] = [i for i in listed.json()["items"] if i["id"] == str(profile.id)]
        for body in (one.json(), row):
            assert body["ai_score"] is None
            assert body["ai_score_failure"] == reason

    @pytest.mark.asyncio
    async def test_the_reason_is_not_hidden_like_a_stale_assessment_is(
        self, client, db_session
    ):
        """The score and summary are hidden unless scored for the job being viewed
        from. The reason explains why there is NO score, so it is always shown."""
        token, employer = await register_and_activate(client, db_session, "EMPLOYER")
        job = make_job(employer.id, moderation_status="APPROVED")
        db_session.add(job)
        await db_session.flush()
        profile = await make_sourced_profile(db_session, added_by=employer.id)
        await give_job_entries(
            db_session,
            profile,
            job_id=job.id,
            ai_score_failure="SCORING_FAILED",
            **assessment("stale-hash"),
        )

        resp = await client.get(
            f"/api/v1/talent-pool/{profile.id}",
            params={"job_id": str(job.id)},
            headers={"Authorization": f"Bearer {token}"},
        )

        assert resp.status_code == 200
        assert resp.json()["ai_fit_summary"] is None  # stale, hidden
        assert resp.json()["ai_score_failure"] == "SCORING_FAILED"

    @pytest.mark.asyncio
    async def test_a_cv_that_cannot_be_read_says_so_from_any_job(self, client, db_session):
        """Plan 5B: a failure for another job is not this job's, but an unreadable CV cannot
        be scored for any job, so that reason shows even with no entry for the job."""
        token, employer = await register_and_activate(client, db_session, "EMPLOYER")
        job = make_job(employer.id, moderation_status="APPROVED")
        db_session.add(job)
        await db_session.flush()
        other_job = make_job(employer.id, moderation_status="APPROVED")
        db_session.add(other_job)
        await db_session.flush()
        unreadable = await make_sourced_profile(
            db_session, added_by=employer.id, parsed_data=UNREADABLE
        )
        failed_elsewhere = await make_sourced_profile(db_session, added_by=employer.id)
        await give_job_entries(
            db_session, failed_elsewhere, job_id=other_job.id, ai_score_failure="SCORING_FAILED"
        )

        def failure(profile):
            return client.get(
                f"/api/v1/talent-pool/{profile.id}",
                params={"job_id": str(job.id)},
                headers={"Authorization": f"Bearer {token}"},
            )

        assert (await failure(unreadable)).json()["ai_score_failure"] == "CV_UNREADABLE"
        assert (await failure(failed_elsewhere)).json()["ai_score_failure"] is None

    @pytest.mark.asyncio
    async def test_a_failed_profile_can_be_queued_for_scoring_again(
        self, client, db_session
    ):
        """It has no job hash, so it is never reported as 'already current'."""
        token, employer = await register_and_activate(client, db_session, "EMPLOYER")
        job = make_job(employer.id, moderation_status="APPROVED")
        db_session.add(job)
        await db_session.flush()
        profile = await make_sourced_profile(db_session, added_by=employer.id)
        await give_job_entries(
            db_session, profile, job_id=job.id, ai_score_failure="SCORING_FAILED"
        )

        resp = await client.post(
            f"/api/v1/talent-pool/{profile.id}/score",
            params={"job_id": str(job.id)},
            headers={"Authorization": f"Bearer {token}"},
        )

        assert resp.status_code == 202
        assert resp.json()["status"] == "queued"
