"""Celery tasks for the AI module — CV parsing pipeline, scoring, and embeddings."""

import asyncio
import json
import logging
import uuid
from datetime import UTC, datetime

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.core.model_registry  # noqa: F401 — ensures all mappers are registered before any DB use
from app.core.celery_app import celery
from app.core.config import settings
from app.core.cv_pipeline.layer7_llm import CV_READ_FAILED_MESSAGE, CVReadFailed
from app.core.cv_pipeline.usability import UNREADABLE_REASON, parsed_data_is_usable
from app.core.quality_signals import (
    CV_UNREADABLE_PARSE,
    SCORE_NOT_SAVED,
    report_quality_signal,
)
from app.modules.ai.enums import CVParsingStatus
from app.modules.ai.repository import AIRepository
from app.modules.ai.scoring_outcome import (
    CV_UNREADABLE,
    PLAN_LIMIT,
    SCORING_FAILED,
    ScoringFailed,
    failure_fields,
)
from app.modules.ai.scoring_service import (
    hash_cv_scoring_inputs,
    hash_job_scoring_inputs,
)
from app.modules.ai.service import AnthropicCVExtractionService
from app.modules.applications.repository import ApplicationRepository
from app.modules.candidates.repository import CandidateRepository
from app.modules.jobs.repository import JobRepository
from app.modules.talent_pool.models import TalentPoolProfiles
from app.modules.talent_pool.repository import TalentPoolRepository, still_in_pool

logger = logging.getLogger(__name__)

_nlp = None


def _get_nlp():
    """Return the shared spaCy model, loading it at most once per worker
    process instead of once per CV. spacy.load() re-reads and
    re-deserialises the model from disk every time it's called — doing
    that on every single pipeline task adds real memory churn under a
    burst of concurrent CV processing (e.g. a large mailbox import),
    on top of an already-tight worker memory budget."""
    global _nlp
    if _nlp is None:
        import spacy

        _nlp = spacy.load("en_core_web_sm")
    return _nlp


def _json_serialise(obj):
    """Custom JSON serialiser for types not handled by stdlib json."""
    from datetime import date, datetime

    if isinstance(obj, datetime | date):
        return obj.isoformat()
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serialisable")


CACHE_TTL_SECONDS = 60 * 60 * 24 * 7  # 7 days
# Waits before each of the three retries when the model could not be reached. After the last
# one the CV stays "failed" until it is read again (Rescore, or scripts/reread_failed_cvs.py).
CV_READ_RETRY_SECONDS = (60, 300, 900)


def _failed_parse_reason(submission) -> str:
    """Why a candidate whose CV parse failed has no score: a CV that was never read (the model
    could not be reached) can be tried again, so it is not called unreadable."""
    if submission.error_message == CV_READ_FAILED_MESSAGE:
        return SCORING_FAILED
    return CV_UNREADABLE


def _fit_score_needs_escalation(reasoning) -> bool:
    """Whether a fast-model fit-reasoning result should be re-run on the deep model.

    Triggers when the call failed (`reasoning.failed`: it errored, was cut off or
    gave no usable score), or when the fast model's own score lands inside the
    configured "important enough to double-check" band.
    """
    if reasoning.failed:
        return True
    low, high = settings.ai_fit_score_escalation_band
    return low <= reasoning.score <= high


async def _generate_tiered_fit_reasoning(ai_service, candidate_context, job_context):
    """Run fit reasoning on the fast model first, escalating to the deep model
    only when the fast model's own output signals it's a hard/important case.

    Returns (final_reasoning, all_attempts) — all_attempts lists every LLM
    call actually made, for accurate per-model cost tracking.
    """
    first_model = (
        settings.anthropic_model_fast
        if settings.ai_tiering_enabled
        else settings.anthropic_model
    )
    reasoning = await ai_service.generate_fit_reasoning(
        candidate_context=candidate_context,
        job_context=job_context,
        model=first_model,
    )
    attempts = [reasoning]

    if settings.ai_tiering_enabled and _fit_score_needs_escalation(reasoning):
        logger.info(
            "Fit reasoning escalated from %s to %s — score=%s",
            settings.anthropic_model_fast,
            settings.anthropic_model,
            reasoning.score,
        )
        reasoning = await ai_service.generate_fit_reasoning(
            candidate_context=candidate_context,
            job_context=job_context,
            model=settings.anthropic_model,
        )
        attempts.append(reasoning)
    elif reasoning.failed:
        # Tiering is off, so there is no deep model to escalate to: try the same
        # model once more before giving up on this attempt.
        reasoning = await ai_service.generate_fit_reasoning(
            candidate_context=candidate_context,
            job_context=job_context,
            model=first_model,
        )
        attempts.append(reasoning)

    return reasoning, attempts


async def _save_unscored(db, repo, row, reason: str, *, job_id=None) -> None:
    """Record why a candidate has no score (see scoring_outcome.py) and commit.

    Saves no score and no hash, so nothing treats the row as already scored; a real
    score already on the row is left alone. For a pool CV, ``job_id`` is the job it was being
    scored for (its own job when left out: a CV that cannot be read fails for every job); see
    ``_save_pool_unscored``.
    """
    if isinstance(row, TalentPoolProfiles):
        recorded = await _save_pool_unscored(
            db, repo, row, reason, job_id or row.sourced_for_job_id
        )
    else:
        fields = failure_fields(row, reason)
        if fields:
            await repo.update(row.id, fields)
        recorded = bool(fields)
    if recorded:
        # Only when something was recorded: a row that keeps its real score is not news.
        # And not for a spent allowance: that is expected, not something to be warned about.
        if reason != PLAN_LIMIT:
            report_quality_signal(
                SCORE_NOT_SAVED,
                reason=reason,
                kind=type(row).__name__,
                row_id=row.id,
            )
    await db.commit()


async def _save_pool_unscored(db, repo, row, reason: str, job_id) -> bool:
    """Plan 5B: a pool CV's failure for a job goes to its entry for that job, and to the CV's
    own score columns only when that job is the one the CV is on (or there is no job). Whether
    anything was recorded."""
    from app.modules.talent_pool import job_entries

    recorded = False
    if job_id is None or job_id == row.sourced_for_job_id:
        fields = failure_fields(row, reason)
        if fields:
            await repo.update(row.id, fields)
            recorded = True
    if job_id is not None:
        entry = await job_entries.get_or_make(db, row, job_id)
        fields = failure_fields(entry, reason)
        if fields:
            await job_entries.record_score(db, row, job_id, fields)
            recorded = True
    return recorded


async def _scoring_room(db, job) -> int | None:
    """How many more AI scores the company that owns ``job`` has this month, or None when it
    has no limit (an admin's job, a job whose owner has no company record, a plan without a
    limit, or plan gating switched off)."""
    from app.modules.billing.allowance import AllowanceService
    from app.modules.users.models import User

    employer = await db.get(User, job.employer_id)
    if employer is None or employer.role == "ADMIN" or employer.organization_id is None:
        return None
    return (await AllowanceService(db).ai_scores(employer.organization_id)).remaining


async def _may_score(
    db, job, *, application_id=None, talent_pool_profile_id=None
) -> bool:
    """Whether the company that owns ``job`` may have one more candidate AI-scored this month.

    Admins, and a job whose owner has no company record, are not limited. The rule itself
    (and the exception for a candidate already scored on this job this month) is in
    ``billing/allowance.py``. While plan gating is switched off nothing is limited.
    """
    from app.modules.billing.allowance import AllowanceService
    from app.modules.users.models import User

    employer = await db.get(User, job.employer_id)
    if employer is None or employer.role == "ADMIN" or employer.organization_id is None:
        return True
    return await AllowanceService(db).may_score(
        employer.organization_id,
        job.id,
        application_id=application_id,
        talent_pool_profile_id=talent_pool_profile_id,
    )


class _ParsingInProgress(Exception):
    """Internal signal that CV parsing hasn't finished yet — retry on a fixed delay."""


# Parsing runs on its own async pipeline (up to task_soft_time_limit=240s), so a
# scoring task that finds it unfinished polls on a fixed cadence: 10 tries 30s apart
# is 5 minutes, longer than a parse can take. The default exponential backoff
# exhausts its 3 retries in ~10-15s, long before parsing can realistically finish.
PARSING_RETRY_SECONDS = 30
PARSING_MAX_RETRIES = 10


async def _record_fit_costs(ai_repo, attempts, **ids) -> None:
    """Write one cost row per fit-reasoning call that actually reached the model,
    failed ones included: a cut-off or unusable reply is billed all the same."""
    from app.core.ai_pricing import compute_anthropic_cost_usd

    for attempt in attempts:
        if not (attempt.input_tokens or attempt.output_tokens):
            continue
        await ai_repo.create_fit_scoring_cost_row(
            **ids,
            input_tokens=attempt.input_tokens,
            output_tokens=attempt.output_tokens,
            cost_usd=compute_anthropic_cost_usd(
                attempt.model,
                attempt.input_tokens,
                attempt.output_tokens,
            ),
            model=attempt.model,
        )


@celery.task(bind=True, autoretry_for=(Exception,), retry_backoff=True, max_retries=3)
def run_full_pipeline_task(
    self,
    submission_id: str,
    cache_key: str,
    file: bytes | None = None,
    r2_key: str | None = None,
):
    """Celery task — synchronous wrapper around the async pipeline.

    Accepts either raw file bytes (legacy/manual upload path) or a pre-uploaded
    R2 key (ingestion path — avoids passing large bytes through Redis).
    Exactly one of file or r2_key must be provided.
    """
    try:
        asyncio.run(
            _run_pipeline_async(submission_id, cache_key, file=file, r2_key=r2_key)
        )
    except CVReadFailed as exc:
        # An outage or a rate limit outlasts the default few-second backoff. The file is
        # stored by now, so a waiting retry holds its key, not the file itself.
        stored_key = exc.r2_key or r2_key
        retry_kwargs = {
            "submission_id": submission_id,
            "cache_key": cache_key,
            "file": None if stored_key else file,
            "r2_key": stored_key,
        }
        delay = CV_READ_RETRY_SECONDS[
            min(self.request.retries, len(CV_READ_RETRY_SECONDS) - 1)
        ]
        raise self.retry(args=(), kwargs=retry_kwargs, countdown=delay, exc=exc) from exc


async def _run_pipeline_async(
    submission_id_str: str,
    cache_key: str,
    file: bytes | None = None,
    r2_key: str | None = None,
) -> None:
    import dataclasses

    import redis.asyncio as aioredis
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from app.core.config import settings
    from app.core.cv_pipeline.pipeline import run_extraction_pipeline
    from app.modules.ai.cv_parsing_repo import CVParsingRepo
    from app.modules.ai.models import CVParsingCost
    from app.modules.ai.service import AnthropicCVExtractionService

    submission_id = uuid.UUID(submission_id_str)

    # Create a fresh engine and session for this event loop — avoids
    # "Future attached to a different loop" from reusing the module-level engine
    engine = create_async_engine(
        settings.database_url, pool_pre_ping=True, poolclass=NullPool
    )
    SessionLocal = async_sessionmaker(bind=engine, expire_on_commit=False)

    async with SessionLocal() as db:
        from app.core.storage import get_storage_service

        repo = CVParsingRepo(db, get_storage_service())

        nlp = _get_nlp()

        ai_service = AnthropicCVExtractionService()
        redis = aioredis.from_url(settings.redis_url)

        try:
            from datetime import UTC as _UTC
            from datetime import datetime as _datetime

            timestamp = _datetime.now(_UTC).strftime("%Y%m%d%H%M%S")
            submission_obj = await repo.get_by_id(submission_id)
            if not submission_obj:
                logger.error(
                    "Pipeline task: submission %s not found — may not be committed yet",
                    submission_id,
                )
                raise ValueError(f"Submission {submission_id} not found in DB")

            storage = get_storage_service()

            if r2_key:
                # File was pre-uploaded by the ingestion pipeline — download it
                # so the extraction pipeline can process it without Redis holding bytes
                file = await storage.download_file(r2_key)
                # Ensure the submission row has the r2_key recorded
                if not submission_obj.r2_key:
                    await repo.update(submission_id, {"r2_key": r2_key})
            else:
                # Manual upload path — upload bytes to R2 now
                uploader = submission_obj.uploaded_by or "system"
                r2_key = f"cv-parsing/{uploader}/{timestamp}_{submission_obj.filename}"
                await storage.upload_file(file, r2_key, "application/pdf")
                await repo.update(submission_id, {"r2_key": r2_key})

            await repo.update(
                submission_id, {"parse_status": CVParsingStatus.PROCESSING.value}
            )
            (
                cv_result,
                (deterministic, llm_result, lang_result),
                llm_attempts,
            ) = await run_extraction_pipeline(file, nlp, ai_service)

            flag_reasons = []
            # Nothing readable (no job, education or skill) was found. This used to
            # be saved as an ordinary completed parse that scored as a real 0.
            if not cv_result.usable:
                flag_reasons.append(UNREADABLE_REASON)
                report_quality_signal(
                    CV_UNREADABLE_PARSE,
                    submission_id=submission_id,
                    scanned=cv_result.is_scanned,
                    english=lang_result.is_english,
                    confidence=round(cv_result.overall_confidence, 2),
                )
            if not lang_result.is_english:
                flag_reasons.append("CV is not written in English")
            if cv_result.is_scanned:
                flag_reasons.append("Scanned PDF — OCR used")
            if cv_result.overall_confidence < 0.6:
                flag_reasons.append("Low confidence extraction")

            parse_status = (
                CVParsingStatus.FLAGGED.value
                if flag_reasons
                else CVParsingStatus.COMPLETED.value
            )

            parsed_data = json.loads(
                json.dumps(dataclasses.asdict(cv_result), default=_json_serialise)
            )
            deterministic_data = json.loads(
                json.dumps(dataclasses.asdict(deterministic), default=_json_serialise)
            )
            llm_data = json.loads(
                json.dumps(dataclasses.asdict(llm_result), default=_json_serialise)
            )

            await repo.update(
                submission_id,
                {
                    "parse_status": parse_status,
                    "parsed_data": parsed_data,
                    "deterministic_data": deterministic_data,
                    "llm_data": llm_data,
                    "flag_reasons": flag_reasons or None,
                    # A retry that worked: the earlier attempt's error no longer applies.
                    "error_message": None,
                },
            )
            # The email that recognises this person (talent_pool/dedupe.py), when reading the
            # text at upload found none (a Word file, an address lower down). Never replaces one.
            from sqlalchemy import update

            from app.modules.ai.models import ParsedCVSubmission
            from app.modules.talent_pool.dedupe import normalise_email

            found_email = normalise_email(parsed_data.get("email"))
            if found_email:
                await db.execute(
                    update(ParsedCVSubmission)
                    .where(
                        ParsedCVSubmission.id == submission_id,
                        ParsedCVSubmission.contact_email.is_(None),
                    )
                    .values(contact_email=found_email)
                )

            # An unreadable parse is not cached: the same CV uploaded again must be
            # read again, not handed this empty profile for the next 7 days.
            if cv_result.usable:
                await redis.setex(
                    cache_key, CACHE_TTL_SECONDS, json.dumps(parsed_data, default=str)
                )

            from app.core.ai_pricing import compute_anthropic_cost_usd

            for attempt in llm_attempts:
                if not (attempt.input_tokens or attempt.output_tokens):
                    continue
                db.add(
                    CVParsingCost(
                        submission_id=submission_id,
                        input_tokens=attempt.input_tokens,
                        output_tokens=attempt.output_tokens,
                        cost_usd=compute_anthropic_cost_usd(
                            attempt.model,
                            attempt.input_tokens,
                            attempt.output_tokens,
                        ),
                        model=attempt.model,
                    )
                )

            await db.commit()

            # --- Trigger talent pool scoring for any profile linked to this submission
            # Handles the race where scoring was queued before parsing completed
            try:
                from sqlalchemy import select as _select

                from app.modules.talent_pool.models import TalentPoolProfiles

                tp_result = await db.execute(
                    _select(TalentPoolProfiles).where(
                        TalentPoolProfiles.parsed_submission_id == submission_id
                    )
                )
                for tp in list(tp_result.scalars().all()):
                    if tp.sourced_for_job_id:
                        score_talent_pool_profile_task.delay(
                            str(tp.id), str(tp.sourced_for_job_id)
                        )
                        logger.info(
                            "Pipeline complete — queued talent pool scoring for profile %s",
                            tp.id,
                        )
                    # Always queue embedding generation regardless of job context
                    from app.modules.ai.tasks import (
                        generate_talent_pool_embedding_task as _gen_tp_emb,
                    )

                    _gen_tp_emb.delay(str(tp.id))
            except Exception:
                logger.warning(
                    "Failed to trigger talent pool scoring after pipeline",
                    exc_info=True,
                )

            # --- Trigger scoring for applications that used this CV and are still
            # unscored: a candidate who applied while the CV was being read has
            # one waiting. Scoring is idempotent (it skips when nothing changed),
            # and the waiting task would find the parse within 30s anyway; this
            # only makes it prompt.
            try:
                from sqlalchemy import select as _select

                from app.modules.applications.models import Application
                from app.modules.candidates.models import CandidateCvs

                waiting = await db.execute(
                    _select(Application.id)
                    .join(CandidateCvs, CandidateCvs.id == Application.cv_id)
                    .where(
                        CandidateCvs.submission_id == submission_id,
                        Application.ai_score.is_(None),
                    )
                )
                for application_id in list(waiting.scalars().all()):
                    score_application_task.delay(str(application_id))
                    logger.info(
                        "Pipeline complete — queued scoring for application %s",
                        application_id,
                    )
            except Exception:
                logger.warning(
                    "Failed to trigger application scoring after pipeline",
                    exc_info=True,
                )

        except Exception as e:
            logger.error(
                f"Pipeline task failed for submission {submission_id}", exc_info=True
            )
            try:
                await repo.update(
                    submission_id,
                    {
                        "parse_status": CVParsingStatus.FAILED.value,
                        "error_message": str(e),
                    },
                )
                await db.commit()
                if isinstance(e, CVReadFailed):
                    e.r2_key = r2_key
            except Exception:
                pass
            raise
        finally:
            await redis.aclose()
            await engine.dispose()
            # aclose() is the correct async close method for AsyncAnthropic
            try:
                await ai_service._client.close()
            except Exception:
                pass


@celery.task(bind=True, autoretry_for=(Exception,), retry_backoff=True, max_retries=3)
def compute_match_score_task(self, application_id: str) -> None:
    """Compute the deterministic/embedding-based match_score for an application.

    Runs independently of score_application_task's LLM-based ai_score — both
    fields coexist on the application. Previously ran via FastAPI
    BackgroundTasks (in-process, no retry, lost on a crash/redeploy between
    response and execution); moved to Celery for the same durability
    score_application_task already has.
    """
    asyncio.run(_compute_match_score_async(application_id))


async def _compute_match_score_async(application_id_str: str) -> None:
    from app.modules.ai.service import get_ai_service
    from app.modules.jobs.schemas import build_full_description

    application_id = uuid.UUID(application_id_str)

    engine = create_async_engine(
        settings.database_url, pool_pre_ping=True, poolclass=NullPool
    )
    SessionLocal = async_sessionmaker(engine, expire_on_commit=False)
    ai_service = None

    async with SessionLocal() as db:
        try:
            app_repo = ApplicationRepository(db)
            candidate_repo = CandidateRepository(db)
            job_repo = JobRepository(db)

            application = await app_repo.get_by_id(application_id)
            if not application:
                # Enqueued before apply_to_job's commit — a worker that wins
                # the race against the transaction won't see the row yet.
                # Raise (not return) so autoretry_for retries instead of
                # silently skipping the score forever.
                logger.warning(
                    "compute_match_score: application %s not found — may not "
                    "be committed yet, will retry",
                    application_id,
                )
                raise ValueError(f"Application {application_id} not found in DB")

            job = await job_repo.get_by_id(application.job_id)
            if not job:
                logger.warning(
                    "compute_match_score: job not found for application %s, skipping",
                    application_id,
                )
                return

            candidate = await candidate_repo.get_by_user_id(application.candidate_id)

            job_description = build_full_description(
                about_the_role=job.about_the_role,
                key_responsibilities=job.key_responsibilities,
                requirements=job.requirements,
                preferred_certifications=job.preferred_certifications,
                technical_competencies=job.technical_competencies,
                what_we_offer=job.what_we_offer,
                legacy_description=job.description,
            )

            ai_service = get_ai_service()
            result = await ai_service.compute_match_score(
                candidate.skills or [] if candidate else [],
                job_description,
                job.title or "",
                job.required_skills or [],
                candidate_embedding=candidate.profile_embedding if candidate else None,
                job_embedding=job.job_embedding,
            )

            await app_repo.update(
                application_id,
                {
                    "match_score": result.score,
                    "score_computed_at": result.computed_at,
                },
            )
            await db.commit()

            logger.info(
                "compute_match_score: scored application %s -> %s",
                application_id,
                result.score,
            )
        except Exception:
            logger.exception(
                "compute_match_score: failed for application %s", application_id
            )
            raise
        finally:
            close = getattr(ai_service, "close", None)
            if callable(close):
                try:
                    await close()
                except Exception:
                    pass
            await engine.dispose()


@celery.task(bind=True, autoretry_for=(Exception,), retry_backoff=True, max_retries=3)
def score_application_task(self, application_id: str) -> None:
    """Compute ai_score, strengths, weaknesses, and fit_summary for an application.

    Exits early (no LLM call, no write) if both content hashes match the stored values.
    Re-fires automatically when job description/skills changes via the job update endpoint.
    A CV that is still being read is waited for (see PARSING_RETRY_SECONDS), and the
    pipeline queues this task again when it finishes.
    """
    try:
        asyncio.run(
            _score_application_async(
                application_id,
                final_attempt=self.request.retries >= PARSING_MAX_RETRIES,
            )
        )
    except _ParsingInProgress as exc:
        raise self.retry(
            countdown=PARSING_RETRY_SECONDS, max_retries=PARSING_MAX_RETRIES, exc=exc
        ) from exc


async def _score_application_async(
    application_id_str: str, final_attempt: bool = False
) -> None:
    application_id = uuid.UUID(application_id_str)

    # Create a fresh engine and session for this event loop — avoids
    # "Future attached to a different loop" from reusing the module-level engine
    engine = create_async_engine(
        settings.database_url, pool_pre_ping=True, poolclass=NullPool
    )
    sessionLocal = async_sessionmaker(engine, expire_on_commit=False)

    async with sessionLocal() as db:
        try:
            app_repo = ApplicationRepository(db)
            ai_repo = AIRepository(db)
            candidate_repo = CandidateRepository(db)
            job_repo = JobRepository(db)

            application = await app_repo.get_by_id(application_id)
            if not application:
                # Raise (not return) so autoretry_for kicks in — this task is
                # enqueued before apply_to_job's commit, so a worker that wins
                # the race against the transaction won't see the row yet.
                # A silent return here would permanently skip AI scoring for
                # the application with no retry and no visibility beyond a log line.
                logger.warning(
                    "score_application: Application %s not found — may not be "
                    "committed yet, will retry",
                    application_id,
                )
                raise ValueError(f"Application {application_id} not found in DB")

            # --- Load parsed CV data via the chain: Application -> CandidateCVs -> ParsedCVSubmission
            if not application.cv_id:
                logger.info(
                    "score_application: No CV for application {application_id}. Skipping."
                )
                return

            cv = await candidate_repo.get_cv(application.cv_id)
            if not cv:
                logger.warning(
                    "score_application: No CV found for application {application_id}"
                )
                return

            submission = await ai_repo.get_submission_by_id(cv.submission_id)
            if (
                submission
                and not submission.parsed_data
                and submission.parse_status == CVParsingStatus.FAILED.value
            ):
                # The CV could not be parsed at all: say so, rather than leaving
                # a blank that looks like "scoring has not happened yet".
                logger.info(
                    "score_application: CV parse failed for application %s; not scoring",
                    application_id,
                )
                await _save_unscored(
                    db, app_repo, application, _failed_parse_reason(submission)
                )
                return
            if (
                submission
                and not submission.parsed_data
                and submission.parse_status
                in (
                    CVParsingStatus.PENDING.value,
                    CVParsingStatus.PROCESSING.value,
                )
            ):
                # The CV was uploaded a moment ago and is still being read. This
                # used to skip the application for good, leaving it unscored with
                # nothing to say why: wait and look again.
                if final_attempt:
                    logger.error(
                        "score_application: parsing still not finished for application %s after %d tries; giving up",
                        application_id,
                        PARSING_MAX_RETRIES,
                    )
                    await _save_unscored(db, app_repo, application, SCORING_FAILED)
                    return
                logger.info(
                    "score_application: parsing still in progress for application %s, retrying in %ds",
                    application_id,
                    PARSING_RETRY_SECONDS,
                )
                raise _ParsingInProgress(
                    f"Parsing not complete for submission {submission.id} — will retry"
                )
            if not submission or not submission.parsed_data:
                logger.info(
                    "score_application: No parsed submission for application %s. Skipping.",
                    application_id,
                )
                return

            # Nothing readable in the parse: scoring it would only make up a number
            # (it used to be saved as a real score of 0). No model call, no score,
            # no hash.
            if not parsed_data_is_usable(submission.parsed_data):
                logger.info(
                    "score_application: CV for application %s is unreadable; not scoring",
                    application_id,
                )
                await _save_unscored(db, app_repo, application, CV_UNREADABLE)
                return

            job = await job_repo.get_by_id(application.job_id)
            if not job:
                logger.warning(
                    f"score_application: Job not found for application {application_id}. Skipping."
                )
                return

            # The company's monthly AI-scoring allowance is used up: save the applicant as
            # "not scored, plan limit reached" and make no model call.
            if not await _may_score(db, job, application_id=application.id):
                logger.info(
                    "score_application: monthly AI-scoring allowance spent; not scoring application %s",
                    application_id,
                )
                await _save_unscored(db, app_repo, application, PLAN_LIMIT)
                return

            # --- Hash-based cache check - skip LLM if nothing changed
            from app.modules.jobs.schemas import build_full_description

            effective_description = build_full_description(
                about_the_role=job.about_the_role,
                key_responsibilities=job.key_responsibilities,
                requirements=job.requirements,
                preferred_certifications=job.preferred_certifications,
                technical_competencies=job.technical_competencies,
                what_we_offer=job.what_we_offer,
                legacy_description=job.description,
            )
            job_hash = hash_job_scoring_inputs(
                effective_description, job.required_skills or [], job.seniority_level
            )
            cv_hash = hash_cv_scoring_inputs(submission.parsed_data)

            # --- Skip LLM if nothing changed
            if (
                application.ai_score_job_hash == job_hash
                and application.ai_score_cv_hash == cv_hash
                and application.ai_score is not None
            ):
                logger.info(
                    f"score_application: Cache hit for application {application_id}. Skipping LLM."
                )
                return

            # --- LLM Layer ---
            parsed = submission.parsed_data
            ai_service = AnthropicCVExtractionService()

            try:
                # Build rich candidate context from work history
                work_history_lines = []
                for role in parsed.get("work_history") or []:
                    t = role.get("title") or ""
                    c = role.get("company") or ""
                    d = role.get("description") or ""
                    if t or d:
                        work_history_lines.append(
                            f"- {t}{' at ' + c if c else ''}: {d}".strip()
                        )
                work_history_text = "\n".join(work_history_lines) or "Not provided"

                candidate_context = (
                    f"Current title: {parsed.get('current_title') or 'Unknown'}\n"
                    f"Profession: {parsed.get('profession') or 'Unknown'}\n"
                    f"Years experience: {parsed.get('years_experience') or 'Unknown'}\n"
                    f"Work history:\n{work_history_text}\n"
                    f"Skills: {', '.join(parsed.get('skills') or [])}\n"
                    f"Summary: {parsed.get('summary') or ''}"
                )

                job_context = (
                    f"About the role: {job.about_the_role or job.description or ''}\n"
                    f"Key responsibilities: {job.key_responsibilities or ''}\n"
                    f"Requirements: {job.requirements or ''}\n"
                    f"Technical competencies: {job.technical_competencies or ''}\n"
                    f"Preferred certifications: {job.preferred_certifications or ''}"
                )

                reasoning, fit_attempts = await _generate_tiered_fit_reasoning(
                    ai_service, candidate_context, job_context
                )
            finally:
                # Close before the session/engine tears down so the loop is still alive
                await ai_service._client.close()

            # Failed calls are billed too, so their cost rows are written either way.
            await _record_fit_costs(
                ai_repo,
                fit_attempts,
                job_id=application.job_id,
                application_id=application_id,
            )

            if reasoning.failed:
                # No score and no hash: the row says why, nothing treats it as
                # already scored, and raising lets Celery try again with backoff.
                await _save_unscored(db, app_repo, application, SCORING_FAILED)
                raise ScoringFailed(
                    f"Scoring failed for application {application_id}"
                )

            await app_repo.update(
                application_id,
                {
                    "ai_score": reasoning.score,
                    "ai_strengths": reasoning.strengths,
                    "ai_weaknesses": reasoning.weaknesses,
                    "ai_fit_summary": reasoning.fit_summary,
                    "ai_score_job_hash": job_hash,
                    "ai_score_cv_hash": cv_hash,
                    "ai_score_failure": None,
                    "ai_score_computed_at": datetime.now(UTC),
                },
            )

            await db.commit()
            logger.info(
                f"score_application: scored application {application_id} -> {reasoning.score}"
            )
        except Exception:
            logger.exception(
                "score_application: failed for application %s", application_id
            )
            raise
        finally:
            await engine.dispose()


@celery.task(bind=True, autoretry_for=(Exception,), retry_backoff=True, max_retries=3)
def score_talent_pool_profile_task(
    self, profile_id: str, job_id: str | None = None
) -> None:
    """Compute ai_score, strengths, weaknesses, and fit_summary for a Talent Pool profile.

    job_id is optional — if not provided, falls back to profile.sourced_for_job_id.
    Pass job_id explicitly when scoring retroactively from score_against_job.
    """
    try:
        asyncio.run(
            _score_talent_pool_profile_async(
                profile_id,
                job_id,
                final_attempt=self.request.retries >= PARSING_MAX_RETRIES,
            )
        )
    except _ParsingInProgress as exc:
        raise self.retry(
            countdown=PARSING_RETRY_SECONDS, max_retries=PARSING_MAX_RETRIES, exc=exc
        ) from exc


def job_scoring_hash(job) -> str:
    """The hash of what a job's score depends on; a score with this hash is current."""
    from app.modules.jobs.schemas import build_full_description

    effective_description = build_full_description(
        about_the_role=job.about_the_role,
        key_responsibilities=job.key_responsibilities,
        requirements=job.requirements,
        preferred_certifications=job.preferred_certifications,
        technical_competencies=job.technical_competencies,
        what_we_offer=job.what_we_offer,
        legacy_description=job.description,
    )
    return hash_job_scoring_inputs(
        effective_description, job.required_skills or [], job.seniority_level
    )


async def score_pool_cv_against_job(ai_repo, parsed: dict, job, *, talent_pool_profile_id):
    """One paid model call: how well a CV read into ``parsed`` fits ``job``. Its cost rows are
    written whether or not it worked (a failed call is billed too); ``reasoning.failed`` says
    whether there is a score. Writes nothing else: the caller decides where the score goes."""
    ai_service = AnthropicCVExtractionService()

    try:
        # Build rich candidate context from work history
        tp_work_history_lines = []
        for role in parsed.get("work_history") or []:
            t = role.get("title") or ""
            c = role.get("company") or ""
            d = role.get("description") or ""
            if t or d:
                tp_work_history_lines.append(f"- {t}{' at ' + c if c else ''}: {d}".strip())
        tp_work_history_text = "\n".join(tp_work_history_lines) or "Not provided"

        candidate_context = (
            f"Current title: {parsed.get('current_title') or 'Unknown'}\n"
            f"Profession: {parsed.get('profession') or 'Unknown'}\n"
            f"Years experience: {parsed.get('years_experience') or 'Unknown'}\n"
            f"Work history:\n{tp_work_history_text}\n"
            f"Skills: {', '.join(parsed.get('skills') or [])}\n"
            f"Summary: {parsed.get('summary') or ''}"
        )

        job_context = (
            f"About the role: {job.about_the_role or job.description or ''}\n"
            f"Key responsibilities: {job.key_responsibilities or ''}\n"
            f"Requirements: {job.requirements or ''}\n"
            f"Technical competencies: {job.technical_competencies or ''}\n"
            f"Preferred certifications: {job.preferred_certifications or ''}"
        )

        reasoning, fit_attempts = await _generate_tiered_fit_reasoning(
            ai_service, candidate_context, job_context
        )
    finally:
        # Close before the session/engine tears down so the loop is still alive
        await ai_service._client.close()

    await _record_fit_costs(
        ai_repo, fit_attempts, job_id=job.id, talent_pool_profile_id=talent_pool_profile_id
    )
    return reasoning


async def _score_talent_pool_profile_async(
    profile_id_str: str, job_id_str: str | None = None, final_attempt: bool = False
) -> None:
    profile_id = uuid.UUID(profile_id_str)

    # Create a fresh engine and session for this event loop — avoids
    # "Future attached to a different loop" from reusing the module-level engine
    engine = create_async_engine(
        settings.database_url, pool_pre_ping=True, poolclass=NullPool
    )
    sessionLocal = async_sessionmaker(engine, expire_on_commit=False)

    async with sessionLocal() as db:
        try:
            talent_pool_repo = TalentPoolRepository(db)
            ai_repo = AIRepository(db)
            job_repo = JobRepository(db)

            talent_pool = await talent_pool_repo.get_by_id(profile_id)
            if not talent_pool:
                logger.warning(
                    f"score_talent_pool_profile: Talent pool profile {profile_id} not found."
                )
                return

            # --- Load parsed CV data via the chain: TalentPool -> ParsedCVSubmission
            if not talent_pool.parsed_submission_id:
                # Self-registered candidates who never went through the
                # talent-pool CV upload flow have no ParsedCVSubmission of
                # their own — fall back to the CV on their candidate profile
                # so on-demand scoring still works for them.
                if not talent_pool.candidate_profile_id:
                    logger.info(
                        "score_talent_pool_profile: No parsed submission for talent pool profile %s. Skipping.",
                        profile_id,
                    )
                    return

                from app.modules.candidates.repository import CandidateProfileRepository

                candidate_repo = CandidateProfileRepository(db)
                candidate = await candidate_repo.get_by_id(
                    talent_pool.candidate_profile_id
                )
                if not candidate or not candidate.cv_id:
                    logger.warning(
                        "score_talent_pool_profile: no CV on file for candidate profile %s (talent pool profile %s)",
                        talent_pool.candidate_profile_id,
                        profile_id,
                    )
                    return

                cv = await candidate_repo.get_cv(candidate.cv_id)
                if not cv or not cv.submission_id:
                    logger.warning(
                        "score_talent_pool_profile: candidate %s's CV has no parsed submission (talent pool profile %s)",
                        candidate.id,
                        profile_id,
                    )
                    return

                talent_pool.parsed_submission_id = cv.submission_id
                await talent_pool_repo.update(
                    talent_pool.id, {"parsed_submission_id": cv.submission_id}
                )
                await db.commit()
                logger.info(
                    "score_talent_pool_profile: found parsed submission via candidate "
                    "profile for talent pool profile %s. Continuing.",
                    profile_id,
                )

            submission = await ai_repo.get_submission_by_id(
                talent_pool.parsed_submission_id
            )
            if not submission:
                logger.warning(
                    "score_talent_pool_profile: submission not found for profile %s",
                    profile_id,
                )
                return

            if not submission.parsed_data:
                # Parsing hasn't completed yet — reschedule after a delay
                # The pipeline task will also trigger scoring once it completes
                from app.modules.ai.enums import CVParsingStatus

                if submission.parse_status in (
                    CVParsingStatus.PENDING.value,
                    CVParsingStatus.PROCESSING.value,
                ):
                    if final_attempt:
                        # Parsing never finished in the time we waited: say so,
                        # rather than leaving a blank that looks like "not scored yet".
                        logger.error(
                            "score_talent_pool_profile: parsing still not finished for profile %s after %d tries; giving up",
                            profile_id,
                            PARSING_MAX_RETRIES,
                        )
                        await _save_unscored(
                            db, talent_pool_repo, talent_pool, SCORING_FAILED
                        )
                        return
                    logger.info(
                        "score_talent_pool_profile: parsing still in progress for profile %s, retrying in %ds",
                        profile_id,
                        PARSING_RETRY_SECONDS,
                    )
                    raise _ParsingInProgress(
                        f"Parsing not complete for submission {submission.id} — will retry"
                    )
                else:
                    logger.warning(
                        "score_talent_pool_profile: submission %s has status %s with no parsed_data, skipping",
                        submission.id,
                        submission.parse_status,
                    )
                    if submission.parse_status == CVParsingStatus.FAILED.value:
                        # The CV could not be parsed at all: say so, rather than
                        # leaving a blank that looks like "not scored yet".
                        await _save_unscored(
                            db,
                            talent_pool_repo,
                            talent_pool,
                            _failed_parse_reason(submission),
                        )
                    return

            # Nothing readable in the parse: scoring it would only make up a number
            # (it used to be saved as a real score of 0). No model call, no score,
            # no hash.
            if not parsed_data_is_usable(submission.parsed_data):
                logger.info(
                    "score_talent_pool_profile: CV for profile %s is unreadable; not scoring",
                    profile_id,
                )
                await _save_unscored(db, talent_pool_repo, talent_pool, CV_UNREADABLE)
                return

            # Use explicitly passed job_id first, fall back to profile's sourced_for_job_id
            effective_job_id = (
                uuid.UUID(job_id_str) if job_id_str else talent_pool.sourced_for_job_id
            )
            if not effective_job_id:
                logger.info(
                    "score_talent_pool_profile: No job context for profile %s. Skipping.",
                    profile_id,
                )
                return

            job = await job_repo.get_by_id(effective_job_id)
            if not job:
                logger.warning(
                    f"score_talent_pool_profile: Job not found for talent pool profile {profile_id}. Skipping."
                )
                return

            # The company's monthly AI-scoring allowance is used up: save the profile as
            # "not scored, plan limit reached" and make no model call.
            if not await _may_score(db, job, talent_pool_profile_id=talent_pool.id):
                logger.info(
                    "score_talent_pool_profile: monthly AI-scoring allowance spent; not scoring profile %s",
                    profile_id,
                )
                await _save_unscored(
                    db, talent_pool_repo, talent_pool, PLAN_LIMIT, job_id=job.id
                )
                return

            # --- Hash-based cache check - skip LLM if nothing changed
            from app.modules.jobs.schemas import build_full_description

            effective_description = build_full_description(
                about_the_role=job.about_the_role,
                key_responsibilities=job.key_responsibilities,
                requirements=job.requirements,
                preferred_certifications=job.preferred_certifications,
                technical_competencies=job.technical_competencies,
                what_we_offer=job.what_we_offer,
                legacy_description=job.description,
            )
            job_hash = hash_job_scoring_inputs(
                effective_description, job.required_skills or [], job.seniority_level
            )
            cv_hash = hash_cv_scoring_inputs(submission.parsed_data)

            # --- Skip LLM if nothing changed: the CV's score for THIS job (plan 5B entry)
            from app.modules.talent_pool import job_entries

            entry = await job_entries.get(db, talent_pool.id, job.id)
            if (
                entry is not None
                and entry.ai_score_job_hash == job_hash
                and entry.ai_score_cv_hash == cv_hash
                and entry.ai_score is not None
            ):
                logger.info(
                    f"score_talent_profile_pool: Cache hit for talent_profile_pool {profile_id}. Skipping LLM."
                )
                return

            # --- LLM Layer ---
            reasoning = await score_pool_cv_against_job(
                ai_repo, submission.parsed_data, job, talent_pool_profile_id=profile_id
            )

            if reasoning.failed:
                # No score and no hash: the row says why, nothing treats it as
                # already scored, and raising lets Celery try again with backoff.
                await _save_unscored(
                    db, talent_pool_repo, talent_pool, SCORING_FAILED, job_id=job.id
                )
                raise ScoringFailed(
                    f"Scoring failed for talent pool profile {profile_id}"
                )

            score_fields = {
                "ai_score": reasoning.score,
                "ai_strengths": reasoning.strengths,
                "ai_weaknesses": reasoning.weaknesses,
                "ai_fit_summary": reasoning.fit_summary,
                "ai_score_job_hash": job_hash,
                "ai_score_cv_hash": cv_hash,
                "ai_score_failure": None,
                "ai_score_computed_at": datetime.now(UTC),
            }
            # Plan 5B: the score is this job's, on the CV's entry for it. The CV's own columns
            # hold only the score for the job it is on (kept until step 3), so a score for
            # another job no longer overwrites it.
            if job.id == talent_pool.sourced_for_job_id:
                await talent_pool_repo.update(profile_id, score_fields)
            await job_entries.record_score(db, talent_pool, job.id, score_fields)

            await db.commit()
            logger.info(
                f"score_talent_pool_profile: scored talent_pool_profile {profile_id} -> {reasoning.score}"
            )
        except Exception:
            logger.exception(
                "score_talent_pool_profile: failed for talent_pool_profile %s",
                profile_id,
            )
            raise
        finally:
            await engine.dispose()


@celery.task(bind=True, autoretry_for=(Exception,), retry_backoff=True, max_retries=3)
def generate_candidate_embedding_task(self, profile_id: str) -> None:
    """Generate and store a profile embedding for a candidate.

    Skips if the embedding source hash hasn't changed since last generation.
    """
    asyncio.run(_generate_candidate_embedding_async(profile_id))


async def _generate_candidate_embedding_async(profile_id_str: str) -> None:
    from datetime import UTC as _UTC
    from datetime import datetime as _datetime

    from sqlalchemy import update as _update

    from app.modules.ai.scoring_service import hash_candidate_embedding_source
    from app.modules.ai.service import EmbeddingAIService
    from app.modules.candidates.models import CandidateProfile

    profile_id = uuid.UUID(profile_id_str)

    engine = create_async_engine(
        settings.database_url, pool_pre_ping=True, poolclass=NullPool
    )
    SessionLocal = async_sessionmaker(engine, expire_on_commit=False)
    ai_service = None

    async with SessionLocal() as db:
        try:
            candidate_repo = CandidateRepository(db)
            ai_repo = AIRepository(db)

            profile = await candidate_repo.get_by_id(profile_id)
            if not profile:
                logger.warning(
                    "generate_candidate_embedding: profile %s not found", profile_id
                )
                return

            source_ts = profile.updated_at

            parsed_cv_summary: str | None = None
            parsed_current_title: str | None = None
            parsed_profession: str | None = None
            parsed_skills: list[str] | None = None
            work_history_parts: list[str] = []

            # Resolve parsed CV summary via the default CV → submission chain
            default_cv = next((cv for cv in profile.cvs if cv.is_default), None)
            if default_cv and default_cv.submission_id:
                submission = await ai_repo.get_submission_by_id(
                    default_cv.submission_id
                )
                if submission and submission.parsed_data:
                    pd = submission.parsed_data
                    parsed_cv_summary = pd.get("summary")
                    parsed_current_title = pd.get("current_title")
                    parsed_profession = pd.get("profession")
                    parsed_skills = pd.get("skills")

                    for role in pd.get("work_history") or []:
                        title = role.get("title") or ""
                        description = role.get("description") or ""

                        if description and title:
                            work_history_parts.append(
                                f"{title}: {description}".strip(": ")
                            )

            work_history_text = "\n".join(work_history_parts)
            # Candidate's own curated skills list takes priority over the
            # auto-extracted CV skills, same precedence used for display
            # elsewhere (talent_pool/service.py: resolve_match_display_fields).
            candidate_skills = profile.skills or parsed_skills or []

            # Hash check — skip if source content hasn't changed
            new_hash = hash_candidate_embedding_source(
                current_title=parsed_current_title,
                profession=parsed_profession,
                work_history_text=work_history_text,
                parsed_cv_summary=parsed_cv_summary,
                skills=candidate_skills,
            )

            if (
                profile.embedding_source_hash == new_hash
                and profile.profile_embedding is not None
            ):
                logger.info(
                    "generate_candidate_embedding: hash unchanged for profile %s, skipping",
                    profile_id,
                )
                return

            # Build embedding text - work history and role identity are primary
            # signals. Skills are included so unrelated professions with
            # similar-sounding narrative text (title/summary) don't land at
            # deceptively high similarity — skills are the clearest
            # discriminator between e.g. "HR" and "Machine Learning Engineer".
            skills_text = ", ".join(candidate_skills)
            embedding_text = (
                f"Current title: {parsed_current_title or ''}\n"
                f"Profession: {parsed_profession or ''}\n"
                f"Skills: {skills_text}\n"
                f"Work history:\n{work_history_text}\n"
                f"Summary: {parsed_cv_summary or ''}"
            ).strip()

            ai_service = EmbeddingAIService()
            embedding = await ai_service.generate_embedding(embedding_text)

            # Persist
            write_result = await db.execute(
                _update(CandidateProfile)
                .where(
                    CandidateProfile.id == profile.id,
                    CandidateProfile.embedding_source_updated_at.is_(None)
                    | (CandidateProfile.embedding_source_updated_at <= source_ts),
                )
                .values(
                    profile_embedding=embedding,
                    embedding_source_hash=new_hash,
                    embedding_generated_at=_datetime.now(_UTC),
                    embedding_source_updated_at=source_ts,
                ),
            )

            if write_result.rowcount == 0:
                logger.info(
                    "generate_candidate_embedding: skipped write for profile %s — "
                    "a newer embedding was already stored while this task was running",
                    profile_id,
                )
                return

            # Keep the in-memory object in sync — the notification call below
            # reads profile.profile_embedding, but the write above went through
            # a raw UPDATE that bypasses the ORM's in-memory state.
            profile.profile_embedding = embedding

            # Propagate to the linked talent_pool_profiles row (if any) — that's
            # the table AI Talent Match actually queries. Self-registered
            # candidates never get an embedding generated on their own
            # talent-pool row otherwise (generate_talent_pool_embedding_task
            # only handles sourced-only rows with a parsed_submission_id), so
            # without this they could never appear in AI Talent Match at all.
            try:
                from sqlalchemy import select as _select

                from app.modules.talent_pool.models import TalentPoolProfiles

                tp_result = await db.execute(
                    _select(TalentPoolProfiles).where(
                        TalentPoolProfiles.candidate_profile_id == profile.id
                    )
                )
                tp_profile = tp_result.scalar_one_or_none()
                if tp_profile:
                    tp_profile.profile_embedding = embedding
                    tp_profile.embedding_source_hash = new_hash
                    tp_profile.embedding_generated_at = _datetime.now(_UTC)
            except Exception:
                logger.warning(
                    "generate_candidate_embedding: failed to propagate embedding "
                    "to talent_pool_profiles for candidate %s",
                    profile_id,
                    exc_info=True,
                )
            await db.commit()

            logger.info(
                "generate_candidate_embedding: stored embedding for profile %s",
                profile_id,
            )

            # --- Phase 18: notify candidate of new job matches ---
            try:
                await _notify_candidate_new_matches(
                    db, profile.user_id, profile.profile_embedding
                )
            except Exception:
                logger.warning(
                    "generate_candidate_embedding: failed to create match notifications for %s",
                    profile_id,
                    exc_info=True,
                )

            # Re-queue scoring for all pending applications — keyword fallback may have run first
            try:
                from sqlalchemy import select as _select

                from app.modules.applications.models import Application

                apps_result = await db.execute(
                    _select(Application).where(
                        Application.candidate_id == profile.user_id
                    )
                )
                for app in apps_result.scalars().all():
                    from app.modules.ai.tasks import (
                        score_application_task as _score_app,
                    )

                    _score_app.delay(str(app.id))
                logger.info(
                    "generate_candidate_embedding: re-queued scoring for %d applications",
                    len(apps_result.all() or []),
                )
            except Exception:
                logger.warning(
                    "generate_candidate_embedding: failed to re-queue application scoring",
                    exc_info=True,
                )

        except Exception:
            logger.exception(
                "generate_candidate_embedding: failed for profile %s", profile_id
            )
            raise
        finally:
            if ai_service is not None:
                # AsyncOpenAI owns an httpx.AsyncClient that's never closed
                # otherwise — left to garbage collection, its cleanup runs
                # after asyncio.run() has already torn down this task's event
                # loop, producing a noisy "Event loop is closed" error for
                # every embedding task run.
                try:
                    await ai_service.close()
                except Exception:
                    pass
            await engine.dispose()


@celery.task(bind=True, autoretry_for=(Exception,), retry_backoff=True, max_retries=3)
def generate_job_embedding_task(self, job_id: str) -> None:
    """Generate and store a job embedding.

    Skips if the embedding source hash hasn't changed since last generation.
    """
    asyncio.run(_generate_job_embedding_async(job_id))


async def _generate_job_embedding_async(job_id_str: str) -> None:
    from datetime import UTC as _UTC
    from datetime import datetime as _datetime

    from sqlalchemy import update as _update

    from app.modules.ai.scoring_service import hash_job_embedding_source
    from app.modules.ai.service import EmbeddingAIService
    from app.modules.jobs.models import Job

    job_id = uuid.UUID(job_id_str)

    engine = create_async_engine(
        settings.database_url, pool_pre_ping=True, poolclass=NullPool
    )
    SessionLocal = async_sessionmaker(engine, expire_on_commit=False)
    ai_service = None

    async with SessionLocal() as db:
        try:
            job_repo = JobRepository(db)

            job = await job_repo.get_by_id(job_id)
            if not job:
                logger.warning("generate_job_embedding: job %s not found", job_id)
                return

            source_ts = job.updated_at

            # Hash check — skip if source content hasn't changed
            from app.modules.jobs.schemas import build_full_description

            effective_description = build_full_description(
                about_the_role=job.about_the_role,
                key_responsibilities=job.key_responsibilities,
                requirements=job.requirements,
                preferred_certifications=job.preferred_certifications,
                technical_competencies=job.technical_competencies,
                what_we_offer=job.what_we_offer,
                legacy_description=job.description,
            )
            new_hash = hash_job_embedding_source(
                description=effective_description,
                required_skills=job.required_skills,
                title=job.title,
            )
            if job.embedding_source_hash == new_hash and job.job_embedding is not None:
                logger.info(
                    "generate_job_embedding: hash unchanged for job %s, skipping",
                    job_id,
                )
                return

            # Build embedding text and generate vector — title and required_skills
            # are the strongest role-identity signals and must anchor the vector,
            # otherwise unrelated professions can land at non-trivial similarity.
            skills_text = ", ".join(job.required_skills or [])
            embedding_text = (
                f"Job title: {job.title}\n"
                f"Required skills: {skills_text}\n"
                f"Job description: {effective_description}"
            )

            ai_service = EmbeddingAIService()
            embedding = await ai_service.generate_embedding(embedding_text)

            # Persist — conditional write so a stale, late-finishing task
            # (e.g. two rapid job edits racing) can't overwrite a newer result.
            write_result = await db.execute(
                _update(Job)
                .where(
                    Job.id == job.id,
                    Job.embedding_source_updated_at.is_(None)
                    | (Job.embedding_source_updated_at <= source_ts),
                )
                .values(
                    job_embedding=embedding,
                    embedding_source_hash=new_hash,
                    embedding_generated_at=_datetime.now(_UTC),
                    embedding_source_updated_at=source_ts,
                )
            )

            if write_result.rowcount == 0:
                logger.info(
                    "generate_job_embedding: skipped write for job %s — "
                    "a newer embedding was already stored while this task was running",
                    job_id,
                )
                return

            # Keep the in-memory object in sync — the notification call below
            # reads job.job_embedding, but the write above went through a raw
            # UPDATE that bypasses the ORM's in-memory state.
            job.job_embedding = embedding
            await db.commit()

            logger.info("generate_job_embedding: stored embedding for job %s", job_id)

            # --- Phase 18: notify employer of new candidate matches ---
            if job.employer_id:
                try:
                    await _notify_employer_new_matches(
                        db, job.employer_id, job_id, job.job_embedding, job.title
                    )
                except Exception:
                    logger.warning(
                        "generate_job_embedding: failed to create match notifications for job %s",
                        job_id,
                        exc_info=True,
                    )

        except Exception:
            logger.exception("generate_job_embedding: failed for job %s", job_id)
            raise
        finally:
            if ai_service is not None:
                try:
                    await ai_service.close()
                except Exception:
                    pass
            await engine.dispose()


@celery.task
def recompute_stale_scores_task() -> None:
    """Nightly Celery beat task — re-queues scoring for applications where the
    candidate's profile was updated after ai_score was last computed.

    Runs off-peak (configured in celery beat schedule).
    Only touches applications that are genuinely stale — bounded and cheap.
    """
    asyncio.run(_recompute_stale_scores_async())


async def _recompute_stale_scores_async() -> None:
    from sqlalchemy import select as _select

    from app.modules.applications.models import Application
    from app.modules.candidates.models import CandidateProfile

    engine = create_async_engine(
        settings.database_url, pool_pre_ping=True, poolclass=NullPool
    )
    SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

    async with SessionLocal() as db:
        try:
            # Find applications where the candidate's profile was updated
            # after the ai_score was last computed — these scores are stale.
            stmt = (
                _select(Application.id)
                .join(
                    CandidateProfile,
                    CandidateProfile.user_id == Application.candidate_id,
                )
                .where(
                    Application.ai_score.is_not(None),
                    Application.ai_score_computed_at.is_not(None),
                    CandidateProfile.updated_at > Application.ai_score_computed_at,
                )
            )
            result = await db.execute(stmt)
            stale_ids = result.scalars().all()

            for app_id in stale_ids:
                score_application_task.delay(str(app_id))

            logger.info(
                "recompute_stale_scores: re-queued %d stale application(s)",
                len(stale_ids),
            )

        except Exception:
            logger.exception("recompute_stale_scores: failed")
            raise
        finally:
            await engine.dispose()


@celery.task
def backfill_missing_candidate_embeddings_task() -> None:
    """Hourly Celery beat task — backstop for candidates whose embedding was
    never generated despite having a complete profile.

    This is a safety net, not the primary trigger. The primary trigger is
    the explicit .delay() call fired at the moment a profile becomes
    complete (update_my_profile / upload_cv in candidates/service.py). This
    task exists to catch what that trigger misses: candidates who completed
    their profile before the trigger existed, or any case where the trigger
    call was skipped due to a bug or an untriggered code path (e.g. a direct
    DB write, an admin action). Runs off-peak-friendly on an hourly cadence
    since it's a backstop, not the happy path.
    """
    asyncio.run(_backfill_missing_candidate_embeddings_async())


async def _backfill_missing_candidate_embeddings_async() -> None:
    from sqlalchemy import select as _select

    from app.modules.candidates.models import CandidateProfile

    # Caps how many embedding API calls a single run can trigger — this
    # task runs hourly, so a bounded backlog drains within a few hours
    # instead of one run enqueueing an unbounded, costly burst if a lot of
    # profiles were ever missed at once (e.g. a bug in the primary trigger
    # going unnoticed for a while).
    BATCH_LIMIT = 500

    engine = create_async_engine(
        settings.database_url, pool_pre_ping=True, poolclass=NullPool
    )
    SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

    async with SessionLocal() as db:
        try:
            stmt = (
                _select(CandidateProfile.id)
                .where(
                    CandidateProfile.is_profile_complete.is_(True),
                    CandidateProfile.profile_embedding.is_(None),
                )
                .limit(BATCH_LIMIT)
            )
            result = await db.execute(stmt)
            missing_ids = result.scalars().all()

            for profile_id in missing_ids:
                generate_candidate_embedding_task.delay(str(profile_id))

            logger.info(
                "backfill_missing_candidate_embeddings: queued %d candidate(s)",
                len(missing_ids),
            )

        except Exception:
            logger.exception("backfill_missing_candidate_embeddings: failed")
            raise
        finally:
            await engine.dispose()


@celery.task
def backfill_missing_talent_pool_embeddings_task() -> None:
    """Hourly backstop: sourced CVs that were read cleanly but never got the embedding that
    matching and the shortlist search by (341 of them on production, 2026-12-10). Without one
    a CV is invisible to Talent Matches and to "Shortlist from pool".

    The primary trigger is still the end of the CV pipeline; this catches what it missed (a
    failed embedding call after its retries, or rows made before the trigger existed). It
    never queues a paid score: embeddings are cheap (OpenAI), scores are not."""
    asyncio.run(_backfill_missing_talent_pool_embeddings_async())


# One run queues at most this many, so a large backlog drains over a few hours.
POOL_EMBEDDING_BACKFILL_BATCH = 500


async def missing_talent_pool_embeddings(db, limit: int) -> list[uuid.UUID]:
    """Sourced CVs read cleanly with no embedding, oldest first (archived ones are left)."""
    from sqlalchemy import func as _func
    from sqlalchemy import select as _select

    from app.modules.ai.models import ParsedCVSubmission
    from app.modules.talent_pool.enums import TalentPoolStatus
    from app.modules.talent_pool.models import TalentPoolProfiles

    result = await db.execute(
        _select(TalentPoolProfiles.id)
        .join(ParsedCVSubmission, ParsedCVSubmission.id == TalentPoolProfiles.parsed_submission_id)
        .where(
            TalentPoolProfiles.candidate_profile_id.is_(None),
            TalentPoolProfiles.profile_embedding.is_(None),
            TalentPoolProfiles.status != TalentPoolStatus.ARCHIVED.value,
            ParsedCVSubmission.parse_status == CVParsingStatus.COMPLETED.value,
            # A real parse is a JSON object; SQL NULL and a stored JSON null are both nothing.
            _func.jsonb_typeof(ParsedCVSubmission.parsed_data) == "object",
        )
        .order_by(TalentPoolProfiles.created_at, TalentPoolProfiles.id)
        .limit(limit)
    )
    return list(result.scalars().all())


async def _backfill_missing_talent_pool_embeddings_async() -> None:
    engine = create_async_engine(settings.database_url, pool_pre_ping=True, poolclass=NullPool)
    SessionLocal = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with SessionLocal() as db:
            missing = await missing_talent_pool_embeddings(db, POOL_EMBEDDING_BACKFILL_BATCH)
        for profile_id in missing:
            generate_talent_pool_embedding_task.delay(str(profile_id), rescore=False)
        logger.info("backfill_missing_talent_pool_embeddings: queued %d CV(s)", len(missing))
    finally:
        await engine.dispose()


@celery.task(bind=True, autoretry_for=(Exception,), retry_backoff=True, max_retries=3)
def generate_talent_pool_embedding_task(self, profile_id: str, rescore: bool = True) -> None:
    """Generate and store a profile embedding for a talent pool profile.

    Skips if the embedding source hash hasn't changed since last generation. ``rescore=False``
    (the backstop) never queues a score afterwards.
    """
    asyncio.run(_generate_talent_pool_embedding_async(profile_id, rescore=rescore))


async def _generate_talent_pool_embedding_async(profile_id_str: str, rescore: bool = True) -> None:
    from datetime import UTC as _UTC
    from datetime import datetime as _datetime

    from sqlalchemy import update as _update

    from app.modules.ai.enums import CVParsingStatus
    from app.modules.ai.scoring_service import hash_talent_pool_embedding_source
    from app.modules.ai.service import EmbeddingAIService
    from app.modules.talent_pool.models import TalentPoolProfiles

    profile_id = uuid.UUID(profile_id_str)

    engine = create_async_engine(
        settings.database_url, pool_pre_ping=True, poolclass=NullPool
    )
    SessionLocal = async_sessionmaker(engine, expire_on_commit=False)
    ai_service = None

    async with SessionLocal() as db:
        try:
            talent_pool_repo = TalentPoolRepository(db)
            ai_repo = AIRepository(db)

            profile = await talent_pool_repo.get_by_id(profile_id)
            if not profile:
                logger.warning(
                    "generate_talent_pool_embedding: profile %s not found", profile_id
                )
                return

            if not profile.parsed_submission_id:
                logger.info(
                    "generate_talent_pool_embedding: no submission for profile %s, skipping",
                    profile_id,
                )
                return

            submission = await ai_repo.get_submission_by_id(
                profile.parsed_submission_id
            )
            if not submission or not submission.parsed_data:
                logger.info(
                    "generate_talent_pool_embedding: no parsed data for profile %s, skipping",
                    profile_id,
                )
                return

            if submission.parse_status != CVParsingStatus.COMPLETED.value:
                # FLAGGED (low confidence / non-English / scanned-OCR) or
                # FAILED — don't spend an embedding call on a document that
                # may not even be a real CV. measure_matches_for_job also
                # excludes these at query time; this just stops generating
                # them in the first place.
                logger.info(
                    "generate_talent_pool_embedding: parse_status=%s for profile %s, skipping",
                    submission.parse_status,
                    profile_id,
                )
                return

            # The submission's parsed_data is what embedding_text is built
            # from below (not any field on profile itself), so that's the
            # timestamp that determines whether a write is stale.
            source_ts = submission.updated_at

            parsed = submission.parsed_data
            summary = parsed.get("summary") or ""
            current_title = parsed.get("current_title") or ""
            profession = parsed.get("profession") or ""
            tp_work_history_parts: list[str] = []

            for role in parsed.get("work_history") or []:
                title = role.get("title") or ""
                description = role.get("description") or ""
                if title or description:
                    tp_work_history_parts.append(f"{title}: {description}".strip(": "))

            tp_work_history_text = "\n".join(tp_work_history_parts)
            tp_skills = parsed.get("skills") or []

            new_hash = hash_talent_pool_embedding_source(
                current_title=current_title,
                profession=profession,
                work_history_text=tp_work_history_text,
                summary=summary,
                skills=tp_skills,
            )

            if (
                profile.embedding_source_hash == new_hash
                and profile.profile_embedding is not None
            ):
                logger.info(
                    "generate_talent_pool_embedding: hash unchanged for profile %s, skipping",
                    profile_id,
                )
                return

            embedding_text = (
                f"Current title: {current_title}\n"
                f"Profession: {profession}\n"
                f"Skills: {', '.join(tp_skills)}\n"
                f"Work history:\n{tp_work_history_text}\n"
                f"Summary: {summary}"
            )

            ai_service = EmbeddingAIService()
            embedding = await ai_service.generate_embedding(embedding_text)

            # Persist — conditional write so a stale, late-finishing task
            # can't overwrite a newer result.
            write_result = await db.execute(
                _update(TalentPoolProfiles)
                .where(
                    TalentPoolProfiles.id == profile.id,
                    TalentPoolProfiles.embedding_source_updated_at.is_(None)
                    | (TalentPoolProfiles.embedding_source_updated_at <= source_ts),
                )
                .values(
                    profile_embedding=embedding,
                    embedding_source_hash=new_hash,
                    embedding_generated_at=_datetime.now(_UTC),
                    embedding_source_updated_at=source_ts,
                )
            )

            if write_result.rowcount == 0:
                logger.info(
                    "generate_talent_pool_embedding: skipped write for profile %s — "
                    "a newer embedding was already stored while this task was running",
                    profile_id,
                )
                return

            profile.profile_embedding = embedding
            await db.commit()

            logger.info(
                "generate_talent_pool_embedding: stored embedding for profile %s",
                profile_id,
            )

            # Re-queue scoring now that embedding exists — keyword fallback may have run first.
            # Not from the backstop: it must never start paid scores on its own.
            if rescore and profile.sourced_for_job_id:
                from app.modules.ai.tasks import (
                    score_talent_pool_profile_task as _score_tp,
                )

                _score_tp.delay(str(profile_id), str(profile.sourced_for_job_id))
                logger.info(
                    "generate_talent_pool_embedding: re-queued scoring for profile %s",
                    profile_id,
                )

        except Exception:
            logger.exception(
                "generate_talent_pool_embedding: failed for profile %s", profile_id
            )
            raise
        finally:
            if ai_service is not None:
                try:
                    await ai_service.close()
                except Exception:
                    pass
            await engine.dispose()


@celery.task(bind=True, autoretry_for=(Exception,), retry_backoff=True, max_retries=3)
def upload_cv_to_r2_task(
    self, submission_id: str, uploaded_by_id: str, filename: str, file: bytes
) -> None:
    """Upload a CV file to R2 and set the r2_key on the submission row.

    Used for cache-hit submissions where parsing is skipped but the file
    still needs to be stored so the download endpoint works.
    """
    asyncio.run(_upload_cv_to_r2_async(submission_id, uploaded_by_id, filename, file))


async def _upload_cv_to_r2_async(
    submission_id_str: str,
    uploaded_by_id_str: str,
    filename: str,
    file: bytes,
) -> None:
    from datetime import UTC as _UTC
    from datetime import datetime as _datetime

    engine = create_async_engine(
        settings.database_url, pool_pre_ping=True, poolclass=NullPool
    )
    SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

    async with SessionLocal() as db:
        try:
            from app.core.storage import get_storage_service
            from app.modules.ai.cv_parsing_repo import CVParsingRepo

            repo = CVParsingRepo(db, get_storage_service())
            storage = get_storage_service()

            timestamp = _datetime.now(_UTC).strftime("%Y%m%d%H%M%S")
            r2_key = f"cv-parsing/{uploaded_by_id_str}/{timestamp}_{filename}"

            await storage.upload_file(file, r2_key, "application/pdf")
            await repo.update(uuid.UUID(submission_id_str), {"r2_key": r2_key})
            await db.commit()

            logger.info(
                "upload_cv_to_r2: stored %s for submission %s",
                r2_key,
                submission_id_str,
            )

        except Exception:
            logger.exception(
                "upload_cv_to_r2: failed for submission %s", submission_id_str
            )
            raise
        finally:
            await engine.dispose()


# ---------------------------------------------------------------------------
# Phase 18 — notification helpers (called from embedding tasks)
# ---------------------------------------------------------------------------


async def _notify_candidate_new_matches(db, user_id, candidate_embedding) -> None:
    """Create a 'new job matches' notification for a candidate after their embedding updates.

    Finds the top-N active jobs by cosine similarity and fires one notification
    summarising the count. Skips if no matches exist or no OpenAI key is configured
    (embedding not available in that env).
    """
    from sqlalchemy import select as _select
    from sqlalchemy import text as _text

    from app.modules.jobs.enums import JobStatus, ModerationStatus
    from app.modules.jobs.models import Job
    from app.modules.notifications.models import MatchNotification
    from app.modules.notifications.repository import NotificationRepository
    from app.modules.talent_pool.models import TalentPoolProfiles

    if not candidate_embedding:
        return

    await db.execute(_text("SET ivfflat.probes = 10"))

    distance = Job.job_embedding.cosine_distance(candidate_embedding)
    stmt = (
        _select(Job, distance.label("distance"))
        .where(Job.job_embedding.is_not(None))
        .where(Job.status == JobStatus.ACTIVE.value)
        .where(Job.moderation_status == ModerationStatus.APPROVED.value)
        .order_by(distance.asc())
        .limit(10)
    )
    result = await db.execute(stmt)
    rows = result.all()

    # Only notify for jobs with meaningful similarity (cosine distance < 0.6 → > 70% sim)
    strong_matches = [r for r in rows if r[1] < 0.6]
    if not strong_matches:
        return

    # Resolve the talent_pool_profiles row for this candidate (if any)
    tp_result = await db.execute(
        _select(TalentPoolProfiles).where(
            TalentPoolProfiles.candidate_profile_id.is_not(None)
        )
        # We need the row linked to this user — join via candidate_profile
        # but keep it simple: look up by user_id via the candidate_profile relation
    )
    # Look up talent pool profile linked to this user
    from app.modules.candidates.models import CandidateProfile

    cp_result = await db.execute(
        _select(CandidateProfile).where(CandidateProfile.user_id == user_id)
    )
    cp = cp_result.scalar_one_or_none()
    tp_profile_id = None
    if cp:
        tp_result = await db.execute(
            _select(TalentPoolProfiles).where(
                TalentPoolProfiles.candidate_profile_id == cp.id
            )
        )
        tp = tp_result.scalar_one_or_none()
        if tp:
            tp_profile_id = tp.id

    # Write a match_notifications row per strong match (skip if already exists)
    for job, dist in strong_matches:
        score = max(0, min(100, round((1 - dist) * 100)))
        existing = await db.execute(
            _select(MatchNotification).where(
                MatchNotification.job_id == job.id,
                MatchNotification.talent_pool_profile_id == tp_profile_id,
            )
        )
        if existing.scalar_one_or_none() is None and tp_profile_id:
            db.add(
                MatchNotification(
                    job_id=job.id,
                    talent_pool_profile_id=tp_profile_id,
                    score=score,
                    is_new=True,
                )
            )

    count = len(strong_matches)
    top_job = strong_matches[0][0]
    body = f'Top match: "{top_job.title}"' if top_job.title else None

    repo = NotificationRepository(db)
    await repo.create(
        recipient_id=user_id,
        type="NEW_JOB_MATCHES",
        title=f"{count} new job{'s' if count != 1 else ''} match your profile",
        body=body,
        entity_type="JOB",
        entity_id=top_job.id,
    )
    await db.commit()


async def _employer_has_ai_matching(db, employer_id) -> bool:
    """Whether this employer's company may use AI Talent Matches (Professional and above).

    Admins, and an employer with no company record, are not restricted: the same
    exceptions the plan gates on the matches endpoints make. The plan is read through
    ``get_effective_plan``, so the exemption list and the gating switch both apply.
    """
    from app.modules.billing.service import BillingService
    from app.modules.users.models import User

    employer = await db.get(User, employer_id)
    if employer is None or employer.role == "ADMIN" or employer.organization_id is None:
        return True
    plan = await BillingService(db).get_effective_plan(employer.organization_id)
    return plan.code != "starter"


async def _notify_employer_new_matches(
    db, employer_id, job_id, job_embedding, job_title: str
) -> None:
    """Create a 'new candidate matches' notification for an employer after a job embedding updates.

    Queries the talent pool for the top-N matching candidates and fires one summary notification.
    Also writes a match_notifications row per strong match so the frontend can highlight new cards.
    """
    from sqlalchemy import select as _select
    from sqlalchemy import text as _text

    from app.modules.ai.enums import CVParsingStatus
    from app.modules.ai.models import ParsedCVSubmission
    from app.modules.notifications.models import MatchNotification
    from app.modules.notifications.repository import NotificationRepository
    from app.modules.talent_pool.models import TalentPoolProfiles

    if job_embedding is None or len(job_embedding) == 0:
        return

    # AI Talent Matches are a Professional feature, so a Starter company is not told about
    # matches it cannot open. (Same helper the matches endpoints use.)
    if not await _employer_has_ai_matching(db, employer_id):
        return

    await db.execute(_text("SET ivfflat.probes = 10"))

    distance = TalentPoolProfiles.profile_embedding.cosine_distance(job_embedding)
    stmt = (
        _select(TalentPoolProfiles, distance.label("distance"))
        .outerjoin(
            ParsedCVSubmission,
            TalentPoolProfiles.parsed_submission_id == ParsedCVSubmission.id,
        )
        .where(TalentPoolProfiles.profile_embedding.is_not(None))
        .where(still_in_pool())  # the matches list does not show a removed CV
        .where(
            (TalentPoolProfiles.candidate_profile_id.is_not(None))
            | (ParsedCVSubmission.parse_status == CVParsingStatus.COMPLETED.value)
        )
        .order_by(distance.asc())
        .limit(20)
    )
    result = await db.execute(stmt)
    rows = result.all()

    strong_matches = [r for r in rows if r[1] < 0.6]
    if not strong_matches:
        return

    # Write a match_notifications row per strong match (skip if already exists)
    for profile, dist in strong_matches:
        score = max(0, min(100, round((1 - dist) * 100)))
        existing = await db.execute(
            _select(MatchNotification).where(
                MatchNotification.job_id == job_id,
                MatchNotification.talent_pool_profile_id == profile.id,
            )
        )
        if existing.scalar_one_or_none() is None:
            db.add(
                MatchNotification(
                    job_id=job_id,
                    talent_pool_profile_id=profile.id,
                    score=score,
                    is_new=True,
                )
            )

    count = len(strong_matches)
    repo = NotificationRepository(db)
    await repo.create(
        recipient_id=employer_id,
        type="NEW_CANDIDATE_MATCHES",
        title=f"{count} new candidate{'s' if count != 1 else ''} match '{job_title}'",
        body="Open the Talent Recruiter to review them.",
        entity_type="JOB",
        entity_id=job_id,
    )
    await db.commit()


@celery.task(bind=True, autoretry_for=(Exception,), retry_backoff=True, max_retries=3)
def score_job_against_talent_pool_task(self, job_id: str) -> None:
    """Queue scoring for all talent pool profiles with embeddings against a newly published job.

    Fires when a job transitions to ACTIVE. Each profile is scored individually
    via score_talent_pool_profile_task so the all-pairs explosion is avoided —
    only this specific job is scored, not every job × every candidate.
    """
    try:
        asyncio.run(
            _score_job_against_talent_pool_async(
                job_id, final_attempt=self.request.retries >= EMBEDDING_MAX_RETRIES
            )
        )
    except _EmbeddingNotReady as exc:
        raise self.retry(
            countdown=EMBEDDING_RETRY_SECONDS, max_retries=EMBEDDING_MAX_RETRIES, exc=exc
        ) from exc


class _EmbeddingNotReady(Exception):
    """Internal signal that the job's embedding has not been stored yet: try again."""


# A job's embedding is made by its own task, queued at the same moment as this one when
# an admin creates a job, so this task usually starts first. Wait for it: 6 tries 30
# seconds apart is 3 minutes. (This used to crash with len(None) and lean on Celery's
# default retries, which give up after about 15 seconds.)
EMBEDDING_RETRY_SECONDS = 30
EMBEDDING_MAX_RETRIES = 6


async def _score_job_against_talent_pool_async(
    job_id_str: str, final_attempt: bool = False
) -> None:
    from app.core.exceptions import JobNotFoundError
    from app.modules.jobs.repository import JobRepository as _JobRepo
    from app.modules.talent_pool.service import get_top_matches_for_job

    job_id = uuid.UUID(job_id_str)

    engine = create_async_engine(
        settings.database_url, pool_pre_ping=True, poolclass=NullPool
    )
    SessionLocal = async_sessionmaker(engine, expire_on_commit=False)

    async with SessionLocal() as db:
        try:
            job_repo = _JobRepo(db)
            try:
                job = await job_repo.get_by_id(job_id)
            except JobNotFoundError:
                # Deleted since it was queued: nothing to score, and nothing to retry.
                logger.info("score_job_against_talent_pool: job %s not found", job_id)
                return
            if job.job_embedding is None or len(job.job_embedding) == 0:
                if final_attempt:
                    logger.error(
                        "score_job_against_talent_pool: job %s still has no embedding after %d tries; giving up",
                        job_id,
                        EMBEDDING_MAX_RETRIES,
                    )
                    return
                logger.info(
                    "score_job_against_talent_pool: job %s has no embedding yet, retrying in %ds",
                    job_id,
                    EMBEDDING_RETRY_SECONDS,
                )
                raise _EmbeddingNotReady(f"No embedding yet for job {job_id}")

            # Use the same scoring logic as the API — embedding * modulator,
            # floor filter, top 20. Only these profiles get LLM scoring queued.
            employer_id = job.employer_id

            # Never queue more scorings than the company has room for this month. On Starter
            # that is none, so a publish no longer costs 20 model calls (plan 15.2, gap G2).
            room = await _scoring_room(db, job)
            how_many = 20 if room is None else min(20, room)
            if how_many == 0:
                logger.info(
                    "score_job_against_talent_pool: no AI-scoring allowance left; not scoring the pool for job %s",
                    job_id,
                )
                return
            top_matches = await get_top_matches_for_job(
                db, job, employer_id, limit=how_many
            )

            for profile, _, _matched in top_matches:
                score_talent_pool_profile_task.delay(str(profile.id), job_id_str)

            logger.info(
                "score_job_against_talent_pool: queued LLM scoring for %d top profiles against job %s",
                len(top_matches),
                job_id,
            )
        except _EmbeddingNotReady:
            raise  # expected while the embedding is being made: not an error to report
        except Exception:
            logger.exception("score_job_against_talent_pool: failed for job %s", job_id)
            raise
        finally:
            await engine.dispose()
