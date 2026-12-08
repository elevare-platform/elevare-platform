"""A CV the model could not be reached for is a failed read, never a saved one.

It used to be saved with whatever the keyword layers matched, often as "completed", cached for
a week and scored as if that were the whole CV."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from celery.exceptions import Retry

from app.core.cv_pipeline import pipeline
from app.core.cv_pipeline.layer7_llm import (
    CV_READ_FAILED_MESSAGE,
    CVReadFailed,
    LLMExtractionResult,
)
from app.core.storage import MockStorageService
from app.modules.ai import tasks as ai_tasks
from app.modules.ai.enums import CVParsingStatus
from app.modules.ai.models import ParsedCVSubmission
from app.modules.ai.scoring_outcome import CV_UNREADABLE, SCORING_FAILED

from .test_cv_parsing_cost import _patch_engine_to_use_test_session
from .test_pipeline_full_text import make_ai_service, stub_slow_layers  # noqa: F401


async def test_a_failed_read_is_marked_failed_and_nothing_is_saved_or_cached(
    db_session, monkeypatch
):
    _patch_engine_to_use_test_session(monkeypatch, db_session)
    redis = AsyncMock()
    monkeypatch.setattr("redis.asyncio.from_url", lambda *a, **k: redis)
    monkeypatch.setattr("app.core.storage.get_storage_service", lambda: MockStorageService())
    monkeypatch.setattr(
        "app.core.cv_pipeline.pipeline.run_extraction_pipeline",
        AsyncMock(side_effect=CVReadFailed()),
    )
    submission = ParsedCVSubmission(
        filename="cv.pdf", parse_status=CVParsingStatus.PENDING.value
    )
    db_session.add(submission)
    await db_session.flush()

    with pytest.raises(CVReadFailed) as failure:
        await ai_tasks._run_pipeline_async(str(submission.id), "key", file=b"%PDF-1.4")

    assert submission.parse_status == CVParsingStatus.FAILED.value
    assert submission.error_message == CV_READ_FAILED_MESSAGE
    assert submission.parsed_data is None
    redis.setex.assert_not_awaited()
    # The file was stored, so the retry can fetch it instead of carrying it.
    assert failure.value.r2_key == submission.r2_key is not None


@pytest.mark.parametrize(("retries", "wait"), [(0, 60), (1, 300), (2, 900)])
def test_a_failed_read_is_retried_later_from_the_stored_file(monkeypatch, retries, wait):
    error = CVReadFailed()
    error.r2_key = "cv-parsing/stored.pdf"
    monkeypatch.setattr(ai_tasks, "_run_pipeline_async", AsyncMock(side_effect=error))
    task = ai_tasks.run_full_pipeline_task
    retry = MagicMock(return_value=Retry())
    monkeypatch.setattr(task, "retry", retry)

    task.push_request(retries=retries)
    try:
        with pytest.raises(Retry):
            task.run(submission_id="s", cache_key="k", file=b"%PDF")
    finally:
        task.pop_request()

    assert retry.call_args.kwargs["countdown"] == wait
    assert retry.call_args.kwargs["kwargs"] == {
        "submission_id": "s",
        "cache_key": "k",
        "file": None,
        "r2_key": "cv-parsing/stored.pdf",
    }


async def test_a_failed_second_opinion_keeps_what_the_first_model_read(monkeypatch):
    monkeypatch.setattr(pipeline.settings, "ai_tiering_enabled", True)
    first = LLMExtractionResult(model="fast", skills=["Negotiation"])  # low confidence
    service = make_ai_service(first, CVReadFailed())

    result, _, attempts = await pipeline.run_extraction_pipeline(b"%PDF", None, service)

    assert "Negotiation" in result.skills
    assert attempts == [first]


async def test_a_failed_second_opinion_fails_the_read_when_the_first_found_nothing(monkeypatch):
    monkeypatch.setattr(pipeline.settings, "ai_tiering_enabled", True)
    service = make_ai_service(LLMExtractionResult(model="fast"), CVReadFailed())

    with pytest.raises(CVReadFailed):
        await pipeline.run_extraction_pipeline(b"%PDF", None, service)


def test_a_cv_that_was_never_read_is_not_called_unreadable():
    never_read = SimpleNamespace(error_message=CV_READ_FAILED_MESSAGE)
    broken = SimpleNamespace(error_message="Could not store the CV file")

    assert ai_tasks._failed_parse_reason(never_read) == SCORING_FAILED
    assert ai_tasks._failed_parse_reason(broken) == CV_UNREADABLE
