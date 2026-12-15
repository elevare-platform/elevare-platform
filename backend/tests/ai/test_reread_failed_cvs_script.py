"""The script that reads again the CVs saved while the model could not be reached.

It must pick up only CVs that were never read and are still in use, replace only scores made from
the incomplete parse, and change nothing while the model is still unreachable."""

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.cv_pipeline.layer7_llm import CV_READ_FAILED_MESSAGE
from app.modules.ai import tasks as ai_tasks
from app.modules.ai.models import ParsedCVSubmission
from app.modules.candidates.models import CandidateCvs
from scripts import reread_failed_cvs as script
from tests.conftest import make_employer, make_job
from tests.interviews.conftest import (
    make_application,
    make_candidate_profile,
    make_candidate_user,
    make_talent_pool_profile,
    pool_score,
)

SINCE = datetime.now(UTC) - timedelta(days=5)
THIN = {"skills": ["Excel"], "work_history": [], "detected_language": "en"}


async def add_submission(db_session, **overrides):
    values = {
        "filename": "cv.pdf",
        "parse_status": "completed",
        "parsed_data": THIN,
        "llm_data": {"model": ""},
        "r2_key": "cv-parsing/cv.pdf",
        "cv_text_hash": uuid.uuid4().hex,
        **overrides,
    }
    row = ParsedCVSubmission(**values)
    db_session.add(row)
    await db_session.flush()
    return row


async def registered(db_session, **overrides):
    """A CV on a registered candidate's profile. Returns (submission, user, cv)."""
    user = make_candidate_user()
    db_session.add(user)
    await db_session.flush()
    candidate = await make_candidate_profile(db_session, user)
    submission = await add_submission(db_session, uploaded_by=user.id, **overrides)
    cv = CandidateCvs(
        candidate_id=candidate.id, key="cv.pdf", filename="cv.pdf", submission_id=submission.id
    )
    db_session.add(cv)
    await db_session.flush()
    return submission, user, cv


async def add_job(db_session):
    employer = make_employer()
    db_session.add(employer)
    await db_session.flush()
    job = make_job(employer.id)
    db_session.add(job)
    await db_session.flush()
    return employer, job


async def found_ids(db_session):
    items, _ = await script.find(db_session, SINCE)
    return {item.submission.id for item in items}


async def test_it_finds_only_cvs_that_were_never_read(db_session):
    long_ago = datetime.now(UTC) - timedelta(hours=3)
    unread, _, _ = await registered(db_session)
    flagged, _, _ = await registered(db_session, parse_status="flagged")
    copy, _, _ = await registered(
        db_session, llm_data=None, cv_text_hash=unread.cv_text_hash
    )
    failed, _, _ = await registered(
        db_session,
        parse_status="failed",
        parsed_data=None,
        llm_data=None,
        error_message=CV_READ_FAILED_MESSAGE,
        updated_at=long_ago,
    )

    # None of these: really read; a file with no text; a copy of a good parse; still being
    # retried; failed for another reason; uploaded before the outage.
    await registered(db_session, llm_data={"model": "claude"})
    await registered(db_session, parsed_data={"detected_language": "unknown"})
    await registered(db_session, llm_data=None)
    await registered(
        db_session, parse_status="failed", llm_data=None, error_message=CV_READ_FAILED_MESSAGE
    )
    await registered(
        db_session, parse_status="failed", llm_data=None, error_message="x", updated_at=long_ago
    )
    await registered(db_session, created_at=SINCE - timedelta(days=1))

    assert await found_ids(db_session) == {unread.id, flagged.id, copy.id, failed.id}


async def test_a_cv_its_candidate_deleted_is_left_alone_but_an_employers_upload_is_not(db_session):
    _, user, _ = await registered(db_session, llm_data={"model": "claude"})
    employer, _ = await add_job(db_session)
    await add_submission(db_session, uploaded_by=user.id)  # no candidate_cv row any more
    parser_upload = await add_submission(db_session, uploaded_by=employer.id)

    assert await found_ids(db_session) == {parser_upload.id}


async def test_a_cv_with_no_stored_file_is_counted_not_cleared(db_session):
    await registered(db_session, r2_key=None)

    items, no_file = await script.find(db_session, SINCE)

    assert (items, no_file) == ([], 1)


@pytest.fixture
def pipeline(monkeypatch):
    queued = MagicMock()
    monkeypatch.setattr(ai_tasks.run_full_pipeline_task, "delay", queued)
    return queued


async def test_it_clears_the_parse_and_only_the_scores_made_from_it(db_session, pipeline):
    submission, user, cv = await registered(db_session)
    employer, job = await add_job(db_session)
    scored = {"ai_fit_summary": "Weak", "ai_score_cv_hash": "h"}
    application = await make_application(
        db_session,
        user.id,
        job.id,
        cv_id=cv.id,
        ai_score=20,
        ai_score_computed_at=datetime.now(UTC) + timedelta(minutes=1),
        **scored,
    )
    status = application.status
    earlier = await make_talent_pool_profile(
        db_session,
        employer.id,
        parsed_submission_id=submission.id,
        sourced_for_job_id=job.id,
        ai_score=80,
        ai_score_computed_at=submission.created_at - timedelta(days=30),
        **scored,
    )
    pooled = await make_talent_pool_profile(
        db_session,
        employer.id,
        parsed_submission_id=submission.id,
        sourced_for_job_id=job.id,
        ai_score=15,
        ai_score_computed_at=datetime.now(UTC) + timedelta(minutes=1),
        **scored,
    )
    redis = AsyncMock()

    items, _ = await script.find(db_session, SINCE)
    assert await script.reread(db_session, items, redis) == 1

    await db_session.refresh(submission)
    assert (submission.parse_status, submission.parsed_data) == ("pending", None)
    assert (application.ai_score, application.ai_score_cv_hash) == (None, None)
    assert application.status == status
    # A pool CV's score is on its entry for the job (plan 5B).
    cleared = await pool_score(db_session, pooled)
    assert (cleared.ai_score, cleared.ai_score_cv_hash) == (None, None)
    assert (await pool_score(db_session, earlier)).ai_score == 80  # from an earlier CV
    key = f"cv_parse:{submission.cv_text_hash}"
    redis.delete.assert_awaited_once_with(key)
    pipeline.assert_called_once_with(
        submission_id=str(submission.id), cache_key=key, r2_key="cv-parsing/cv.pdf"
    )
    assert await found_ids(db_session) == set()  # running it again does not queue it twice


async def test_a_cv_that_cannot_be_queued_is_left_marked_for_the_next_run(db_session, pipeline):
    pipeline.side_effect = ConnectionError("redis down")
    submission, _, _ = await registered(db_session)

    items, _ = await script.find(db_session, SINCE)

    assert await script.reread(db_session, items, AsyncMock()) == 0
    assert submission.parse_status == "failed"
    assert submission.error_message == CV_READ_FAILED_MESSAGE


async def test_nothing_is_touched_while_the_model_is_unreachable(monkeypatch, capsys):
    monkeypatch.setattr(script, "model_error", AsyncMock(return_value="credit balance is too low"))
    engine = MagicMock()
    monkeypatch.setattr(script, "create_async_engine", engine)

    assert await script.run(SINCE, 200, apply=True) == 1

    engine.assert_not_called()
    assert "credit balance is too low" in capsys.readouterr().out


def test_apply_needs_yes(monkeypatch):
    run = MagicMock()
    monkeypatch.setattr(script, "run", run)

    assert script.main(["--since", "2026-12-03", "--apply"]) == 2
    run.assert_not_called()
