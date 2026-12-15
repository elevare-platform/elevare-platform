"""Service layer for CV parsing — submission, retrieval, and candidate creation."""

import hashlib
import hmac
import json
import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime

import redis.asyncio as aioredis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.cost_trend import build_flat_series
from app.core.cv_pipeline.flags import flag_reasons_for_parsed
from app.core.cv_pipeline.layer1_extraction import extract_text_from_pdf
from app.core.cv_pipeline.usability import parsed_data_is_usable
from app.core.exceptions import PermissionDeniedException
from app.core.file_validation import validate_pdf_upload
from app.core.storage import StorageService
from app.modules.ai.cv_parsing_repo import CVParsingRepo
from app.modules.ai.enums import CVParsingStatus
from app.modules.ai.models import ParsedCVSubmission
from app.modules.ai.service import AIService
from app.modules.ai.tasks import run_full_pipeline_task
from app.modules.auth.repository import AuthRepository
from app.modules.candidates.models import CandidateProfile
from app.modules.candidates.repository import CandidateRepository
from app.modules.users.enums import UserRole
from app.modules.users.models import User
from app.modules.users.repository import UserRepository

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 60 * 60 * 24 * 7  # 7 days


def _clean_field(key: str, value):
    """An admin's value for a CV field, tidied: text trimmed (blank means none), skills
    trimmed with blanks and repeats (any case) dropped, in the order typed."""
    if key == "skills":
        skills: list[str] = []
        seen: set[str] = set()
        for skill in value or []:
            skill = skill.strip()
            if skill and skill.lower() not in seen:
                seen.add(skill.lower())
                skills.append(skill)
        return skills
    if isinstance(value, str):
        return value.strip() or None
    return value


def compute_cv_hash(text: str | None, file: bytes) -> str:
    """HMAC-SHA256 that identifies a CV's content (also its Redis cache key).

    It is the hash of the CV's text. A PDF with no extractable text (a scan the OCR could
    not read) is hashed by its bytes instead: hashing the empty text gave every such file
    the SAME hash, so unrelated candidates were treated as one CV. The same function is used
    for CVs uploaded by hand and CVs that arrive by mail, so the same CV matches on both.
    """
    content = text.encode() if text and text.strip() else file
    return hmac.new(settings.hmac_secret.encode(), content, hashlib.sha256).hexdigest()


@dataclass
class StagedSubmission:
    """A submission row created but not yet committed, and the background work that must
    run only after it is committed (a worker cannot see an uncommitted row)."""

    submission: ParsedCVSubmission
    dispatch: Callable[[], None]


class CVParsingService:
    """Orchestrates CV upload, text extraction, cache lookup, and pipeline dispatch."""

    def __init__(
        self,
        db: AsyncSession,
        storage: StorageService,
        redis: aioredis.Redis,
        ai_service: AIService,
        nlp,
    ) -> None:
        """Initialise the service with all required dependencies."""
        self._db = db
        self._storage = storage
        self._redis = redis
        self._ai_service = ai_service
        self._nlp = nlp
        self._repo = CVParsingRepo(db, storage)
        self._auth_repo = AuthRepository(db)
        self._user_repo = UserRepository(db)
        self._candidate_repo = CandidateRepository(db)

    def fingerprint(self, file: bytes, filename: str) -> str:
        """Validate an upload and return the hash that identifies its content.

        Touches no database and creates nothing, so a duplicate can be recognised
        before any submission row exists (a duplicate upload used to leave an orphan
        submission with no profile behind it). The same function is used for CVs that
        arrive by mail, so the same CV gets the same hash on both paths.
        """
        return CVParsingService.identify(file, filename)[0]

    @staticmethod
    def identify(file: bytes, filename: str) -> tuple[str, str | None]:
        """``fingerprint``, plus the email at the top of the CV (or None): what recognises the
        same person (talent_pool/dedupe.py). Read from the text, before any paid model read."""
        from app.modules.talent_pool.dedupe import email_from_cv_text

        # Validate PDF — synchronous, fast
        validate_pdf_upload(file, filename)
        # Layer 1: text extraction — synchronous
        cv_text = extract_text_from_pdf(file).text
        return compute_cv_hash(cv_text, file), email_from_cv_text(cv_text)

    async def submit_cv_for_parsing(
        self,
        uploaded_by: User,
        file: bytes,
        filename: str,
    ) -> ParsedCVSubmission:
        """Validate, hash, cache-check, and dispatch a CV for async parsing.

        Returns a ParsedCVSubmission row immediately — either COMPLETED (cache
        hit) or PENDING (cache miss, Celery task queued).
        """
        cv_text_hash, contact_email = self.identify(file, filename)
        staged = await self.stage_cv(
            uploaded_by, file, filename, cv_text_hash, contact_email=contact_email
        )
        await self._db.commit()
        staged.dispatch()
        return staged.submission

    async def stage_cv(
        self,
        uploaded_by: User,
        file: bytes,
        filename: str,
        cv_text_hash: str,
        *,
        contact_email: str | None = None,
    ) -> "StagedSubmission":
        """Create the submission row (flushed, NOT committed) and say what to run after.

        For a caller that must create more rows in the same transaction (the talent
        pool makes the profile together with the submission, so a concurrent upload of
        the same CV finds both or neither). After committing, call ``dispatch()``: the
        background work must not start before the row is visible to the workers.

        This is the one place every employer upload creates a submission, so it is also
        where the company's monthly CV-upload allowance is checked. A duplicate never gets
        here (it is found before), so it costs no allowance. Admins are not limited, and a
        candidate uploading their own CV has no company, so neither is affected.
        """
        if uploaded_by.role != UserRole.ADMIN.value:
            from app.modules.billing.allowance import AllowanceService

            await AllowanceService(self._db).require_cv_upload(uploaded_by.organization_id)

        cache_key = f"cv_parse:{cv_text_hash}"

        # Cache hit — return immediately, no pipeline needed
        cached = await self._redis.get(cache_key)
        parsed_data = json.loads(cached) if cached else None
        if parsed_data is not None and not parsed_data_is_usable(parsed_data):
            # A cached parse with nothing readable in it is not an answer: serving
            # it would give this upload the same empty profile for the rest of the
            # cache lifetime (7 days). Parse it again instead.
            logger.info(
                "CV Parse cache entry holds an unreadable parse; parsing again",
                extra={"hash": cv_text_hash},
            )
            parsed_data = None
        if parsed_data:
            # Reuse the r2_key from an existing submission with the same content
            # so the download endpoint works without a redundant upload
            existing_with_r2 = await self._repo.get_with_r2_key_by_hash(cv_text_hash)
            r2_key = existing_with_r2.r2_key if existing_with_r2 else None

            # The cache holds the read, not its status: apply the flag rule again, or a CV
            # flagged the first time would skip review when uploaded again.
            reasons = flag_reasons_for_parsed(parsed_data)
            submission = await self._repo.submit_cv_for_parsing(
                filename,
                uploaded_by.id,
                cv_text_hash,
                CVParsingStatus.FLAGGED.value if reasons else CVParsingStatus.COMPLETED.value,
                parsed_data,
                r2_key=r2_key,
                contact_email=contact_email,
                flag_reasons=reasons or None,
            )
            logger.info("CV Parse cache hit", extra={"hash": cv_text_hash})

            def dispatch_cache_hit() -> None:
                # No existing r2_key — queue a background upload so the file is downloadable
                if not r2_key:
                    from app.modules.ai.tasks import upload_cv_to_r2_task

                    upload_cv_to_r2_task.delay(
                        str(submission.id), str(uploaded_by.id), filename, file
                    )

            return StagedSubmission(submission, dispatch_cache_hit)

        # Cache miss — create PENDING row immediately and return.
        # R2 upload + full pipeline runs in Celery, so the response is instant.
        submission = await self._repo.submit_cv_for_parsing(
            filename,
            uploaded_by.id,
            cv_text_hash,
            parse_status=CVParsingStatus.PENDING.value,
            r2_key=None,  # set by the Celery task once uploaded
            contact_email=contact_email,
        )

        def dispatch_cache_miss() -> None:
            # Fire Celery task — passes raw file bytes, task handles R2 upload + pipeline
            run_full_pipeline_task.delay(
                submission_id=str(submission.id),
                cache_key=cache_key,
                file=file,
            )

        return StagedSubmission(submission, dispatch_cache_miss)

    async def get_submission(
        self,
        submission_id: uuid.UUID,
        requesting_user: User,
    ) -> ParsedCVSubmission:
        """Fetch a submission by ID, enforcing ownership for employer users."""
        from app.core.exceptions import PermissionDeniedException, SubmissionNotFound

        submission = await self._repo.get_by_id(submission_id)
        if not submission:
            raise SubmissionNotFound()

        # Employers can only see their own submissions
        if requesting_user.role == UserRole.EMPLOYER.value:
            if submission.uploaded_by != requesting_user.id:
                raise PermissionDeniedException()

        return submission

    async def list_submissions(
        self,
        requesting_user: User,
        status: str | None = None,
        cursor: str | None = None,
        limit: int = 20,
    ) -> dict:
        """Return paginated submissions, serialised as SubmissionResponse objects."""
        from app.modules.ai.schema import SubmissionResponse

        result = await self._repo.list_submission(
            requesting_user, status, cursor, limit
        )
        review = await self._repo.review_info_for([s.id for s in result["items"]])
        result["items"] = [
            SubmissionResponse.from_submission(s, review[s.id]) for s in result["items"]
        ]
        return result

    # ── Reviewing a flagged CV (admins) ──────────────────────────────────────────────────────
    # A CV is flagged when the reader was unsure of it (a scan, a low-confidence read, not in
    # English). A flagged CV is kept out of Talent Matches and Candidate Search. An admin can
    # correct what was read, then approve it (it then joins matches and search like any CV read
    # cleanly), or take it out of the pool ("Remove from pool", talent_pool). Decision of
    # 2026-12-14 in docs/08_DECISIONS.md. Every change is written to the admin audit log, with
    # the values before it, so what the reader read is never lost.

    async def _flagged_for_review(self, submission_id: uuid.UUID) -> ParsedCVSubmission:
        """The flagged submission, locked; refuses one that cannot be reviewed."""
        from app.core.exceptions import SubmissionNotFound, ValidationException

        submission = await self._repo.get_for_review(submission_id)
        if submission is None:
            raise SubmissionNotFound()
        review = (await self._repo.review_info_for([submission.id]))[submission.id]
        if review.candidate_owned:
            raise ValidationException(
                "This CV belongs to a candidate's own account, so only they can change it.",
                code="CV_OWNED_BY_CANDIDATE",
            )
        if submission.parse_status != CVParsingStatus.FLAGGED.value:
            raise ValidationException(
                "This CV is no longer waiting for review. Refresh the list to see where it is.",
                code="CV_NOT_FLAGGED",
                status_code=409,
            )
        if not isinstance(submission.parsed_data, dict):
            raise ValidationException(
                "Nothing was read from this CV, so there is nothing to correct or approve.",
                code="CV_NOT_READ",
            )
        return submission

    async def _response(self, submission: ParsedCVSubmission):
        from app.modules.ai.schema import SubmissionResponse

        review = await self._repo.review_info_for([submission.id])
        return SubmissionResponse.from_submission(submission, review[submission.id])

    async def edit_flagged_fields(
        self, submission_id: uuid.UUID, changes: dict, admin: User
    ):
        """Correct what was read from a flagged CV. ``changes`` holds only the fields sent.
        Nothing else happens until the CV is approved."""
        from app.core.exceptions import ValidationException
        from app.modules.admin.repository import AdminRepository

        if not changes:
            raise ValidationException("Nothing to change.", code="NOTHING_TO_CHANGE")
        submission = await self._flagged_for_review(submission_id)

        cleaned = {key: _clean_field(key, value) for key, value in changes.items()}
        before = submission.parsed_data
        changed = {key: value for key, value in cleaned.items() if before.get(key) != value}
        if changed:
            after = {**before, **changed}
            # Matching and scoring skip a CV with nothing to judge it on: keep that in step.
            after["usable"] = parsed_data_is_usable(after)
            submission.parsed_data = after
            await AdminRepository(self._db).write_audit_log(
                admin_id=admin.id,
                action="CV_FIELDS_EDITED",
                target_type="cv_submission",
                target_id=submission.id,
                log_metadata={
                    "before": {key: before.get(key) for key in changed},
                    "after": changed,
                },
            )
        response = await self._response(submission)
        await self._db.commit()
        return response

    async def approve_flagged(self, submission_id: uuid.UUID, admin: User):
        """Accept a flagged CV as it stands (corrected or not): it is treated from now on like
        a CV read cleanly. Its pool CV gets its matching data and, when it was added for a job,
        its score for that job, the same work a clean read starts."""
        from app.core.exceptions import ValidationException
        from app.modules.admin.repository import AdminRepository

        submission = await self._flagged_for_review(submission_id)
        if not parsed_data_is_usable(submission.parsed_data):
            raise ValidationException(
                "Nothing usable was read from this CV. Add at least one skill before approving it.",
                code="CV_NOT_USABLE",
            )
        submission.parse_status = CVParsingStatus.COMPLETED.value
        # flag_reasons stay: the screen shows the CV was approved after a flag, and why.
        await AdminRepository(self._db).write_audit_log(
            admin_id=admin.id,
            action="CV_APPROVED",
            target_type="cv_submission",
            target_id=submission.id,
            log_metadata={"flag_reasons": list(submission.flag_reasons or [])},
        )
        response = await self._response(submission)
        await self._db.commit()

        if response.talent_pool_profile_id and not response.removed_from_pool:
            try:
                from app.modules.ai.tasks import generate_talent_pool_embedding_task

                generate_talent_pool_embedding_task.delay(str(response.talent_pool_profile_id))
            except Exception:
                # The hourly backstop (missing_talent_pool_embeddings) picks it up instead.
                logger.warning(
                    "approve_flagged: could not queue the embedding for submission %s",
                    submission.id,
                    exc_info=True,
                )
        return response

    async def get_monthly_cost_summary(self) -> dict:
        """Return the current month's total LLM cost and call count.

        ``total_cost_usd`` is None (not 0) whenever there were calls but no
        price was configured for the model used — coalescing that to 0
        would silently hide the fact that real, billed calls happened with
        unknown cost. Distinguish "no calls this month" (total_llm_calls=0)
        from "calls happened, price unknown" (total_llm_calls>0, cost=None).
        """
        now = datetime.now(UTC)
        row = await self._repo.get_monthly_cost_summary()
        return {
            "month": now.strftime("%Y-%m"),
            "total_cost_usd": float(row.total_cost) if row.total_cost is not None else None,
            "total_llm_calls": row.total_calls or 0,
        }

    async def get_cost_trend(
        self, from_date: date | None = None, to_date: date | None = None
    ) -> dict:
        """Return a gap-free monthly series of cost/call totals, optionally
        bounded by [from_date, to_date]. A month with real calls but no
        priced model has total_cost_usd=None (same "unknown, not free"
        rule as the point-in-time summary); a month with zero calls is a
        real 0.
        """
        rows = await self._repo.get_cost_trend(from_date, to_date)
        return {"series": build_flat_series(rows, from_date, to_date)}

    async def generate_cv_url(
        self, submission_id: uuid.UUID, requesting_user: User
    ) -> str:
        """Generate a 15-minute presigned URL for a parsed CV, enforcing ownership."""
        submission = await self._repo.get_by_id(submission_id)

        if not submission:
            from app.core.exceptions import SubmissionNotFound

            raise SubmissionNotFound()

        if (
            submission.uploaded_by != requesting_user.id
            and requesting_user.role != UserRole.ADMIN.value
        ):
            raise PermissionDeniedException()

        if not submission.r2_key:
            from fastapi import HTTPException

            raise HTTPException(
                status_code=425,
                detail="CV file is still being processed. Please try again in a few seconds.",
            )

        return await self._storage.generate_presigned_url(submission.r2_key, 60 * 15)

    async def create_candidate_from_submission(
        self,
        submission_id: uuid.UUID,
        requesting_user: User,
    ) -> CandidateProfile:
        """Create or merge a CandidateProfile from parsed CV submission data."""
        from app.core.exceptions import SubmissionNotFound
        from app.modules.candidates.schema import (
            EducationCreateSchema,
            WorkExperienceCreateSchema,
        )

        submission = await self._repo.get_by_id(submission_id)
        if not submission:
            raise SubmissionNotFound()

        parsed_data = submission.parsed_data or {}
        email = parsed_data.get("email")

        existing_user = None
        if email:
            existing_user = await self._user_repo.get_user_by_email(email)

        # If user exists, check for existing profile — never create a duplicate
        if existing_user:
            existing_profile = await self._candidate_repo.get_by_user_id(
                existing_user.id
            )
            if existing_profile:
                # Non-destructive merge — only fill fields that are currently empty
                updated = False
                if not existing_profile.skills and parsed_data.get("skills"):
                    existing_profile.skills = parsed_data["skills"]
                    updated = True
                if not existing_profile.years_of_experience and parsed_data.get(
                    "years_experience"
                ):
                    existing_profile.years_of_experience = parsed_data[
                        "years_experience"
                    ]
                    updated = True
                if not existing_profile.linkedin_url and parsed_data.get(
                    "linkedin_url"
                ):
                    existing_profile.linkedin_url = parsed_data["linkedin_url"]
                    updated = True

                if updated:
                    await self._db.flush()
                    await self._db.commit()

                return existing_profile

        # No existing profile — create one
        user_id = existing_user.id if existing_user else None
        profile = await self._candidate_repo.create(
            user_id=user_id,
            skills=parsed_data.get("skills"),
            years_of_experience=parsed_data.get("years_experience"),
            linkedin_url=parsed_data.get("linkedin_url"),
        )

        for entry in parsed_data.get("work_history", []):
            if entry.get("company") or entry.get("title"):
                await self._candidate_repo.add_work_experience(
                    profile.id,
                    WorkExperienceCreateSchema(
                        company_name=entry.get("company") or "",
                        job_title=entry.get("title") or "",
                        description=entry.get("description"),
                        is_current=entry.get("is_current", False),
                    ),
                )

        for entry in parsed_data.get("education", []):
            if entry.get("institution") or entry.get("degree"):
                await self._candidate_repo.add_education(
                    profile.id,
                    EducationCreateSchema(
                        institution_name=entry.get("institution") or "",
                        degree=entry.get("degree") or "",
                        field_of_study=entry.get("field") or "",
                    ),
                )

        await self._db.commit()
        return profile
