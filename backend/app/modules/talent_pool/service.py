"""Business logic for the talent pool — CV submission, listing, promotion, and scoring."""

import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cv_pipeline.usability import parsed_data_is_usable
from app.core.exceptions import (
    JobNotFoundError,
    PermissionDeniedException,
    PlanLimitReachedException,
    PlatformError,
    ProfileNotFoundException,
    SubmissionNotFound,
    ValidationException,
)
from app.core.ownership import owns_pool_cv, pool_cv_company
from app.modules.ai.cv_parsing_service import CVParsingService
from app.modules.ai.enums import CVParsingStatus
from app.modules.ai.repository import AIRepository
from app.modules.ai.scoring_outcome import CV_UNREADABLE
from app.modules.ai.tasks import _failed_parse_reason, score_talent_pool_profile_task
from app.modules.auth.service import AuthService
from app.modules.candidates.enums import VisibilityStatus
from app.modules.jobs.repository import JobRepository
from app.modules.seen.service import SeenService
from app.modules.talent_pool import dedupe, job_entries, person_links
from app.modules.talent_pool.enums import TalentPoolStatus
from app.modules.talent_pool.models import TalentPoolProfiles
from app.modules.talent_pool.repository import TalentPoolRepository
from app.modules.talent_pool.schema import (
    TalentMatchListResponse,
    TalentPoolNameResponse,
    TalentPoolProfileResponse,
    TalentPoolPromoteResponse,
    TalentPoolStatusUpdateRequest,
    TalentPoolSubmitRequest,
)
from app.modules.users.enums import AccountStatus, UserRole
from app.modules.users.models import User
from app.modules.users.repository import UserRepository

logger = logging.getLogger(__name__)

# Starter orgs can source and store unlimited CVs into the pool, but can
# only ever browse this many of them — a visibility cap, not a storage cap.
# Uploading past this point still works; paging/viewing past it doesn't.
STARTER_TALENT_POOL_VISIBLE_LIMIT = 5

_READ_FINISHED = frozenset(
    {
        CVParsingStatus.COMPLETED.value,
        CVParsingStatus.FLAGGED.value,
        CVParsingStatus.FAILED.value,
    }
)


def _is_unreadable(submission) -> bool:
    """Whether the CV was read and nothing usable came out. A CV still waiting to be read, or
    one the reading service never reached (it can be tried again), is not unreadable."""
    if submission.parse_status not in _READ_FINISHED:
        return False
    if parsed_data_is_usable(submission.parsed_data):
        return False
    return _failed_parse_reason(submission) == CV_UNREADABLE


async def resolve_match_display_fields(
    db: AsyncSession,
    profile: TalentPoolProfiles,
    employer_id: uuid.UUID,
    override_mask: bool = False,
) -> dict:
    """Resolve display fields for a talent pool profile, respecting candidate visibility.

    Works for both self-registered candidates (prefers CandidateProfile data)
    and sourced-only CVs (falls back to parsed_submission data).

    ``override_mask=True`` reveals the name regardless of visibility — used
    once the candidate has ACCEPTED an introduction request from this
    employer, which is itself a candidate-granted exception to their
    visibility setting.
    """
    from app.modules.candidates.repository import CandidateRepository

    parsed_current_title: str | None = None
    parsed_profession: str | None = None
    parsed_name: str | None = None
    parsed_skills: list[str] = []
    parsed_location: str | None = None
    parsed_years: int | None = None
    parsed_summary: str | None = None

    # Source data from parsed submission (works for both sourced and registered profiles)
    submission = profile.parsed_submission
    if submission and submission.parsed_data:
        pd = submission.parsed_data
        parsed_current_title = pd.get("current_title")
        parsed_profession = pd.get("profession")
        parsed_name = pd.get("full_name") or (
            f"{pd.get('first_name', '')} {pd.get('last_name', '')}".strip() or None
        )
        parsed_skills = pd.get("skills") or []
        parsed_years = pd.get("years_experience")
        parsed_summary = pd.get("summary")

    # For self-registered candidates, prefer structured profile data
    candidate_profile = profile.candidate_profile
    if candidate_profile:
        parsed_location = candidate_profile.location
        parsed_years = candidate_profile.years_of_experience or parsed_years
        parsed_skills = candidate_profile.skills or parsed_skills
        if candidate_profile.user:
            u = candidate_profile.user
            visibility = candidate_profile.visibility
            if override_mask:
                parsed_name = f"{u.first_name} {u.last_name}".strip()
            elif visibility == VisibilityStatus.PRIVATE.value:
                parsed_name = None
            elif visibility == VisibilityStatus.APPLIED_ONLY.value:
                candidate_repo = CandidateRepository(db)
                has_applied = await candidate_repo.candidate_has_applied_to_employer(
                    candidate_profile_id=candidate_profile.id,
                    employer_id=employer_id,
                )
                parsed_name = (
                    f"{u.first_name} {u.last_name}".strip() if has_applied else None
                )
            else:
                # PUBLIC — always show
                parsed_name = f"{u.first_name} {u.last_name}".strip()

    # A name an employer typed in replaces the one read from the CV. Only for a sourced
    # candidate: a self-registered one has the name on their own account.
    name_overridden = bool(profile.override_name) and candidate_profile is None
    if name_overridden:
        parsed_name = profile.override_name

    return {
        "name": parsed_name,
        "name_overridden": name_overridden,
        "current_title": parsed_current_title,
        "profession": parsed_profession,
        # Full list, not truncated — callers need the complete set for
        # skill-overlap scoring against job.required_skills. Truncate to
        # top_skills for display separately.
        "skills": parsed_skills,
        "location": parsed_location,
        "years_of_experience": parsed_years,
        "summary": parsed_summary,
    }


async def get_top_matches_for_job(
    db: AsyncSession,
    job,
    employer_id: uuid.UUID,
    limit: int = 20,
    exclude_user_ids: list[uuid.UUID] | None = None,
) -> list[tuple[TalentPoolProfiles, int, list[str]]]:
    """Return the top N talent pool profiles for a job: embedding closeness times the skill
    overlap, best first. The Celery task and the API endpoint share it, so they always agree.

    Every profile that may match is measured (``measure_matches_for_job``, exact), and there is
    no floor: skills only ORDER the list. Before 2026-12-10 an approximate index search and a
    floor of 40 (with a CV whose skills share none of the job's halved) left a handful of
    matches out of thousands on production.

    ``employer_id`` is the job's owner: their company's own CVs are included (D2), plus
    Elevare's and consenting candidates.

    Returns list of (profile, final_score, matched_skills) sorted by final_score descending.
    matched_skills is the intersection of candidate skills and job.required_skills (max 3).
    """
    from sqlalchemy import select

    from app.modules.ai.scoring_service import compute_skill_overlap_modulator

    organization_id = (
        await db.execute(select(User.organization_id).where(User.id == employer_id))
    ).scalar_one_or_none()
    repo = TalentPoolRepository(db)
    measured = await repo.measure_matches_for_job(
        job_embedding=job.job_embedding,
        employer_id=employer_id,
        exclude_user_ids=exclude_user_ids or [],
        organization_id=organization_id,
    )

    job_skills_lower = {s.lower() for s in (job.required_skills or [])}

    ranked: list[tuple[int, float, uuid.UUID, list[str]]] = []
    for profile_id, distance, skills in measured:
        embedding_score = max(0, min(100, round((1 - distance) * 100)))
        modulator = compute_skill_overlap_modulator(skills, job.required_skills)
        final_score = max(0, min(100, round(embedding_score * modulator)))
        matched = [s for s in skills if s.lower() in job_skills_lower][:3]
        ranked.append((final_score, distance, profile_id, matched))
    # Best score first; between equals the closer one, then a fixed order.
    ranked.sort(key=lambda row: (-row[0], row[1], str(row[2])))
    ranked = ranked[:limit]

    profiles = await repo.load_for_matches([profile_id for _, _, profile_id, _ in ranked])
    return [
        (profiles[profile_id], score, matched)
        for score, _, profile_id, matched in ranked
        if profile_id in profiles
    ]


@dataclass
class _Added:
    """What happened to one uploaded CV: ``queued`` (a new profile), ``duplicate`` (already in
    the pool, nothing added), ``attached`` (already in the pool, now on this job too),
    ``already_applied`` (the person applied for this job; nothing added) or ``registered`` (an
    admin's upload of someone with their own account; nothing added, ``profile`` is their own
    profile when they have one yet). See ``dedupe``."""

    status: Literal["queued", "duplicate", "attached", "already_applied", "registered"]
    profile: TalentPoolProfiles | None
    submission_id: uuid.UUID | None


ALREADY_APPLIED_MESSAGE = (
    "This person has already applied for this job. Their application and its score are on the "
    "job's applicants list."
)
REGISTERED_MESSAGE = (
    "This person has their own candidate account, so their own profile is used instead of this CV."
)


class TalentPoolService:
    """Orchestrates talent pool CV submissions, scoring, and candidate promotion."""

    def __init__(self, db: AsyncSession, cv_service: CVParsingService):
        """Initialise with a database session and a CVParsingService dependency."""
        self._db = db
        self._cv_service = cv_service
        self._repo = TalentPoolRepository(db)
        self._ai_repo = AIRepository(db)
        self._user_repo = UserRepository(db)
        self._auth_service = AuthService(db)

    async def _enrich(
        self, profile, response: TalentPoolProfileResponse
    ) -> TalentPoolProfileResponse:
        """Populate candidate_name, email, and current_title from parsed CV data."""
        if profile.parsed_submission_id:
            submission = await self._ai_repo.get_submission_by_id(
                profile.parsed_submission_id
            )
            if submission and _is_unreadable(submission):
                # About the CV, not a job: no job can score it. (A job's list then shows that
                # job's own reason instead, ``job_entries.show_for_job``.)
                response.ai_score_failure = CV_UNREADABLE
            if submission and submission.parsed_data:
                data = submission.parsed_data
                full_name = data.get("full_name") or (
                    f"{data.get('first_name', '')} {data.get('last_name', '')}".strip()
                    or None
                )
                response.candidate_name = full_name
                response.candidate_email = data.get("email")
                response.candidate_current_title = data.get("current_title")
                response.summary = data.get("summary")
                response.skills = data.get("skills") or []
        if profile.override_email:
            response.candidate_email = profile.override_email
        if profile.override_name and profile.candidate_profile_id is None:
            response.candidate_name = profile.override_name
            response.name_overridden = True
        return response

    async def _can_auto_score(
        self, current_user: User, job_id: uuid.UUID | None = None
    ) -> bool:
        """Whether uploads for this org may trigger LLM scoring as a
        side effect. Scoring is a paid-tier feature (see the gates on
        POST /score-against-job and POST /{id}/score) — without this check,
        attaching a job to an upload would silently score it for free and
        bypass those gates entirely.

        The one exception on Starter is the company's free taste: an upload attached to its
        taste job (its first job, once the company is verified) is scored.
        """
        if current_user.role == UserRole.ADMIN.value:
            return True
        from app.modules.billing.service import BillingService
        from app.modules.billing.starter_rules import is_taste_job

        plan = await BillingService(self._db).get_effective_plan(
            current_user.organization_id
        )
        if plan.code != "starter":
            return True
        return job_id is not None and await is_taste_job(
            self._db, current_user.organization_id, job_id
        )

    async def submit(
        self,
        file: bytes,
        filename: str,
        data: TalentPoolSubmitRequest,
        current_user: User,
    ):
        """Submit a single CV into the talent pool and queue parsing/scoring.

        A CV that is already in the pool is not added again: the existing profile is
        returned with ``already_in_pool`` set (see ``dedupe`` for the rule). A person who already
        applied for the job, or (an admin's upload) has their own account and no profile yet, is
        a 409 saying so."""
        await self._require_job_access(current_user, data.sourced_for_job_id)
        added = await self._add_cv(
            file,
            filename,
            data,
            current_user,
            await self._can_auto_score(current_user, data.sourced_for_job_id),
        )
        if added.status == "already_applied":
            raise PlatformError(ALREADY_APPLIED_MESSAGE, "ALREADY_APPLIED", 409)
        if added.profile is None:
            raise PlatformError(REGISTERED_MESSAGE, "CANDIDATE_REGISTERED", 409)
        response = TalentPoolProfileResponse.model_validate(added.profile)
        response.already_in_pool = added.status in ("duplicate", "registered")
        if added.status != "registered" and data.sourced_for_job_id:
            # The job it was uploaded for, not the first one the CV was ever on.
            response.sourced_for_job_id = data.sourced_for_job_id
        return await self._enrich(added.profile, response)

    async def _require_job_access(self, current_user: User, job_id: uuid.UUID | None) -> None:
        """A CV can be uploaded only for a job of the uploader's own company (an admin: any job).
        Without this an employer could put CVs on another company's job, and learn from the
        "already applied" answer who applied to it. 404 either way, so a job id says nothing."""
        if job_id is None:
            return
        from app.core.ownership import can_manage_job

        job = await JobRepository(self._db).get_by_id(job_id)
        if job is None or (
            current_user.role != UserRole.ADMIN.value and not can_manage_job(current_user, job)
        ):
            raise JobNotFoundError()

    async def _add_cv(
        self,
        file: bytes,
        filename: str,
        data: TalentPoolSubmitRequest,
        current_user: User,
        can_auto_score: bool,
    ) -> "_Added":
        """Find or create the profile for one uploaded CV. Used by both upload paths, so a
        single upload and a batch cannot disagree about what a duplicate is.

        The duplicate check happens BEFORE any submission is made (a duplicate used to leave
        a submission with no profile behind it), under a lock on the CV's content, and the
        submission and profile are made in one transaction, so two uploads of the same CV at
        the same moment find each other's work instead of both adding it."""
        cv_hash, email = self._cv_service.identify(file, filename)
        is_admin = current_user.role == UserRole.ADMIN.value
        job_id = data.sourced_for_job_id

        await dedupe.lock_cv(self._db, cv_hash)
        if email:
            await dedupe.lock_person(self._db, email)

        # The same person, before the same file (dedupe): nothing is read or paid for them.
        if job_id is not None:
            people = await dedupe.candidate_accounts(self._db, email, cv_hash, active_only=False)
            if await dedupe.application_for(self._db, job_id, people):
                await self._db.commit()  # nothing changed; ends the transaction and the locks
                return _Added("already_applied", None, None)
        if is_admin:
            people = await dedupe.candidate_accounts(self._db, email, cv_hash, active_only=True)
            if people:
                own = await dedupe.own_pool_profile(self._db, people)
                await self._db.commit()
                return _Added("registered", own, None)

        company_id = pool_cv_company(current_user)
        found = await dedupe.find_in_scope(
            self._db, cv_hash, current_user.id, is_admin, email=email, owner_org_id=company_id
        )
        decision = dedupe.decide(
            found, job_id, current_user.id, company_id, owner_is_admin=is_admin
        )

        if decision.action == "duplicate":
            await self._db.commit()  # nothing changed; this ends the transaction and the lock
            return _Added("duplicate", decision.existing, None)

        if decision.action == "attach":
            # Already in the pool, and uploaded again for a job it is not on: it joins that
            # job's pipeline, rather than becoming a second profile. Other jobs keep it.
            profile = decision.existing
            await job_entries.put_on_job(self._db, profile, job_id, added_by=current_user.id)
            await self._db.commit()
            if can_auto_score:
                score_talent_pool_profile_task.delay(str(profile.id), str(job_id))
            return _Added("attached", profile, None)

        staged = await self._cv_service.stage_cv(
            current_user, file, filename, cv_hash, contact_email=email
        )
        profile = await self._repo.create(
            {
                "parsed_submission_id": staged.submission.id,
                "source": data.source,
                "source_note": data.source_note,
                "sourced_for_job_id": data.sourced_for_job_id,
                "added_by": current_user.id,
                "organization_id": company_id,
                "status": TalentPoolStatus.NEW.value,
            }
        )
        await job_entries.put_on_job(self._db, profile, job_id, added_by=current_user.id)
        await self._db.commit()
        # Only after the commit: a worker cannot see rows that are not committed yet.
        staged.dispatch()
        if job_id and can_auto_score:
            score_talent_pool_profile_task.delay(str(profile.id), str(job_id))
        return _Added("queued", profile, staged.submission.id)

    async def submit_batch(
        self,
        files: list[tuple[bytes, str]],  # list of (file_bytes, filename)
        data: TalentPoolSubmitRequest,
        current_user: User,
    ) -> list[dict]:
        """Upload multiple CVs in one request. Returns per-file status."""
        await self._require_job_access(current_user, data.sourced_for_job_id)
        can_auto_score = await self._can_auto_score(current_user, data.sourced_for_job_id)
        results = []
        for file_bytes, filename in files:
            try:
                added = await self._add_cv(
                    file_bytes, filename, data, current_user, can_auto_score
                )
                if added.status in ("already_applied", "registered"):
                    # Nothing added; ``error`` carries the sentence the screen shows.
                    results.append(
                        {
                            "filename": filename,
                            "status": added.status,
                            "profile_id": str(added.profile.id) if added.profile else None,
                            "submission_id": None,
                            "linked_job_id": None,
                            "error": ALREADY_APPLIED_MESSAGE
                            if added.status == "already_applied"
                            else REGISTERED_MESSAGE,
                        }
                    )
                    continue
                # The job uploaded for; without one, the job a CV already here was first added for.
                linked_job_id = data.sourced_for_job_id or added.profile.sourced_for_job_id
                results.append(
                    {
                        "filename": filename,
                        # queued: a new profile; duplicate: already in the pool, nothing
                        # added; attached: already in the pool, now on this job too
                        "status": added.status,
                        "profile_id": str(added.profile.id),
                        "submission_id": str(added.submission_id)
                        if added.submission_id
                        else None,
                        "linked_job_id": str(linked_job_id) if linked_job_id else None,
                    }
                )
            except PlanLimitReachedException as e:
                # This month's allowance is spent. A CV that is already in the pool still
                # goes through (it costs nothing), so only the new ones report this.
                # Nothing was written for this file (the check comes first), so a commit
                # just ends the transaction and releases its lock, as the duplicate path does.
                await self._db.commit()
                results.append(
                    {"filename": filename, "status": "limit_reached", "error": e.message}
                )
            except Exception as e:
                logger.error("Batch submit failed for %s: %s", filename, e)
                # One bad file must not poison the session for the files after it.
                await self._db.rollback()
                results.append(
                    {"filename": filename, "status": "failed", "error": str(e)}
                )
        return results

    async def list_profiles(
        self,
        status: str | None,
        source: str | None,
        job_id: uuid.UUID | None,
        cursor: str | None,
        limit: int,
        current_user,
        sort: str | None = None,
        min_score: int | None = None,
        added_within_days: int | None = None,
        unseen: bool = False,
    ) -> dict:
        """Return paginated talent pool profiles, enriched with parsed CV data. Each carries
        ``is_new`` (added after the viewer first used the markers, and not yet opened);
        ``unseen`` keeps only those."""
        is_admin = current_user.role == UserRole.ADMIN.value
        seen = SeenService(self._db)
        baseline = await seen.baseline(current_user.id)
        await self._db.commit()  # made the first time; nothing else has been written yet

        capped = False
        if not is_admin:
            from app.modules.billing.service import BillingService

            plan = await BillingService(self._db).get_effective_plan(
                current_user.organization_id
            )
            if plan.code == "starter":
                capped = True
                cursor = None  # Starter never pages past the visible cap
                limit = min(limit, STARTER_TALENT_POOL_VISIBLE_LIMIT)

        result = await self._repo.list(
            status=status,
            source=source,
            job_id=job_id,
            cursor=cursor,
            limit=limit,
            viewer_id=current_user.id,
            is_admin=is_admin,
            sort=sort,
            min_score=min_score,
            added_within_days=added_within_days,
            unseen_since=baseline if (unseen and baseline is not None) else None,
            viewer_org_id=current_user.organization_id,
        )
        opened = await seen.opened_profile_ids(
            current_user.id, [profile.id for profile in result["items"]]
        )
        if capped:
            result["items"] = result["items"][:STARTER_TALENT_POOL_VISIBLE_LIMIT]
            result["next_cursor"] = None

        from app.modules.introductions.repository import IntroductionRepository

        intro_repo = IntroductionRepository(self._db)
        # A job's pipeline shows each CV's status and score for that job (plan 5B).
        entries = (
            await job_entries.for_job(
                self._db, [profile.id for profile in result["items"]], job_id
            )
            if job_id
            else None
        )
        # On a job's pipeline: the CVs whose person also applied for it (one person, two rows).
        applied = (
            await person_links.applied_profile_ids(
                self._db, job_id, [profile.id for profile in result["items"]]
            )
            if job_id
            else set()
        )

        # How many jobs each CV is on, asked before it is removed from the pool. Only for those
        # who may remove it: how many companies have Elevare's CV on a job is not theirs to see.
        removable = [
            profile.id
            for profile in result["items"]
            if is_admin or owns_pool_cv(current_user, profile)
        ]
        on_jobs = await job_entries.jobs_by_cv(self._db, removable)

        enriched = []
        for profile in result["items"]:
            resp = TalentPoolProfileResponse.model_validate(profile)
            if job_id:
                # The job being looked at, not the first one the CV was ever on.
                resp.sourced_for_job_id = job_id
            if profile.id in removable:
                resp.pipeline_job_count = len(on_jobs.get(profile.id, ()))
            resp = await self._enrich(profile, resp)
            resp.removed_from_pool = profile.status == TalentPoolStatus.ARCHIVED.value
            resp.also_applied = profile.id in applied
            if entries is not None:
                job_entries.show_for_job(resp, profile, entries.get(profile.id))
            resp.is_new = (
                baseline is not None and profile.created_at > baseline and profile.id not in opened
            )

            is_owner = owns_pool_cv(current_user, profile)
            if profile.candidate_profile_id is not None:
                resp.ownership = "self_registered"
                resp.has_cv_access = True
                if not (is_owner or is_admin):
                    resp.candidate_email = None  # theirs to give, as for Elevare's CVs below
                    resp.source_note = None
            elif is_owner:
                resp.ownership = "own_sourced"
                resp.has_cv_access = True
            elif is_admin:
                resp.ownership = "admin_sourced"
                resp.has_cv_access = True
            else:
                resp.ownership = "admin_sourced"
                # Elevare's own note. For a CV from the mailbox it holds the sender's email,
                # which is usually the candidate's.
                resp.source_note = None
                resp.has_cv_access = await intro_repo.has_accepted_introduction(
                    employer_id=current_user.id,
                    talent_pool_profile_id=profile.id,
                    organization_id=current_user.organization_id,
                )
                if not resp.has_cv_access:
                    # Elevare's CV: the contact details are what the introduction gives, once
                    # the candidate accepts. Sending the email here let any employer contact
                    # them directly, without the candidate's agreement or the introduction.
                    resp.candidate_email = None

            enriched.append(resp)
        result["items"] = enriched
        return result

    async def new_count(self, current_user: User, job_id: uuid.UUID | None = None) -> int:
        """How many CVs the employer can see that were added after they first used the markers
        and that they have not opened: the number on the "Not opened yet" tab. With ``job_id``,
        only the CVs sourced for that job (a job's Pipeline tab)."""
        is_admin = current_user.role == UserRole.ADMIN.value
        baseline = await SeenService(self._db).baseline(current_user.id)
        await self._db.commit()  # the baseline is made the first time
        if baseline is None:  # the markers cannot be kept yet (migration pending)
            return 0
        return await self._repo.count_unseen(
            current_user.id, is_admin, baseline, job_id, viewer_org_id=current_user.organization_id
        )

    async def new_matches_count(self, job_id: uuid.UUID, current_user: User) -> int:
        """How many Talent Matches of a job nobody has looked at yet. 404 for a job the user may
        not manage (an admin: any job)."""
        from app.modules.notifications.match_repository import (
            MatchNotificationRepository,
        )

        await self._require_job_access(current_user, job_id)
        return await MatchNotificationRepository(self._db).count_new_for_job(job_id)

    async def mark_seen(self, profile_id: uuid.UUID, current_user: User) -> None:
        """The employer opened this CV. Only a CV they could see in the list can be marked, so
        the answer never reveals whether someone else's CV exists. Safe to repeat."""
        is_admin = current_user.role == UserRole.ADMIN.value
        if not await self._repo.visible_profile_exists(
            profile_id, current_user.id, is_admin, viewer_org_id=current_user.organization_id
        ):
            raise ProfileNotFoundException()
        await SeenService(self._db).mark_profile_opened(current_user.id, profile_id)
        await self._db.commit()

    async def get_profile(
        self,
        id: uuid.UUID,
        current_user: User,
        job_id: uuid.UUID | None = None,
    ) -> TalentPoolProfileResponse:
        """Fetch a single talent pool profile by ID — sourced CVs only.

        This backs ``SourcedCvModal``, which by design only shows sourced
        (no-login) candidates. Self-registered candidates are viewed through
        ``GET /api/v1/candidates/{id}``, which already enforces the
        candidate's visibility setting — so a profile with
        ``candidate_profile_id`` set has no business being fetched here at
        all.

        Access to the sourced candidate's identity, CV, and AI assessment is
        only granted if the requester sourced it themselves, is an admin, or
        has an ACCEPTED introduction for this candidate (from any job — an
        acceptance is the candidate agreeing to be introduced to this
        employer, not to one specific posting). Everyone else gets a 403,
        not a partial/empty profile — there is no legitimate "preview" tier
        for a sourced CV the employer hasn't been granted access to.

        Without a ``job_id`` (e.g. the job-less Candidate Search flow) there
        is no job to judge relevance against, so the assessment is never
        included. With a ``job_id``, ``status`` and the assessment are the
        CV's for that job (its plan 5B entry), and the assessment only while
        its ``ai_score_job_hash`` still matches that job's current scoring
        inputs — otherwise it is stale (the job was edited since).
        """
        from app.core.storage import get_storage_service

        profile = await self._repo.get_by_id(id)
        if not profile:
            raise SubmissionNotFound()

        await self._check_sourced_cv_access(profile, current_user)

        response = TalentPoolProfileResponse.model_validate(profile)
        response = await self._enrich(profile, response)
        if not self._may_read_note(current_user, profile):
            response.source_note = None

        response.removed_from_pool = profile.status == TalentPoolStatus.ARCHIVED.value

        # Only surface the AI assessment if it's verifiably about the job
        # currently being viewed from — never guess, never show it
        # unqualified. Plan 5B: it is the CV's entry for that job, and still
        # only while the job is unchanged since it was scored.
        assessment_is_current_for_job = False
        entry = await job_entries.get(self._db, profile.id, job_id) if job_id else None
        if entry is not None:
            job_entries.show_for_job(response, profile, entry)
        if entry is not None and entry.ai_score_job_hash:
            job = await JobRepository(self._db).get_by_id(job_id)
            if job:
                from app.modules.ai.tasks import job_scoring_hash

                assessment_is_current_for_job = (
                    job_scoring_hash(job) == entry.ai_score_job_hash
                )
        elif job_id:
            response.status = job_entries.status_for_job(profile, entry)

        if not assessment_is_current_for_job:
            response.ai_score = None
            response.ai_fit_summary = None
            response.ai_strengths = None
            response.ai_weaknesses = None
            response.ai_score_computed_at = None

        if profile.parsed_submission_id:
            submission = await self._ai_repo.get_submission_by_id(
                profile.parsed_submission_id
            )
            if submission and submission.r2_key:
                storage_service = get_storage_service()
                response.cv_download_url = await storage_service.generate_presigned_url(
                    submission.r2_key, expires_seconds=600
                )

        return response

    async def _check_sourced_cv_access(self, profile, current_user: User) -> None:
        """Raise unless the requester is entitled to view/modify this sourced profile.

        Shared by ``get_profile`` (read) and ``update_email`` (write) — the
        same access rule applies to viewing a sourced CV and mutating its
        contact details, so both must check it, not just the read path.
        Entitled: their company sourced it, an admin, or they or a colleague hold an ACCEPTED
        introduction for this candidate (from any job).
        """
        from app.modules.introductions.repository import IntroductionRepository

        if profile.candidate_profile_id is not None:
            raise PermissionDeniedException(
                "Self-registered candidates are managed via /candidates/{id}, not this endpoint."
            )

        is_admin = current_user.role == UserRole.ADMIN.value
        entitled = is_admin or owns_pool_cv(current_user, profile)
        if not entitled:
            entitled = await IntroductionRepository(self._db).has_accepted_introduction(
                employer_id=current_user.id,
                talent_pool_profile_id=profile.id,
                organization_id=current_user.organization_id,
            )

        if not entitled:
            raise PermissionDeniedException(
                "You don't have access to this candidate's CV yet."
            )

    async def update_email(
        self,
        profile_id: uuid.UUID,
        email: str,
        current_user: User,
    ) -> TalentPoolProfileResponse:
        """Set an employer-entered override email for a candidate with no resolvable one.

        Used when the AI CV-parsing pipeline couldn't extract an email from
        a sourced CV, blocking the AI interview invite — see
        ``resolve_candidate_email`` in interviews/service.py for the
        priority this participates in.
        """
        profile = await self._repo.get_by_id(profile_id)
        if not profile:
            raise SubmissionNotFound()

        await self._check_sourced_cv_access(profile, current_user)

        profile = await self._repo.update(profile_id, {"override_email": email})
        await self._db.commit()
        return await self.get_profile(profile_id, current_user)

    async def update_name(
        self,
        profile_id: uuid.UUID,
        name: str | None,
        current_user: User,
    ) -> TalentPoolNameResponse:
        """Set, or take away, the name an employer types in when the name read from a sourced
        CV is wrong. It replaces the CV's name everywhere the candidate is shown; the CV and its
        parsed data are not changed. ``name`` is already cleaned and ``None`` clears it.

        Who may: anyone in the company of the person who sourced the candidate (decision D2), or
        an Elevare admin. The name is shown to everyone who sees this profile, so a person who
        only holds an accepted introduction to an admin-sourced candidate may not change it.
        """
        profile = await self._repo.get_by_id(profile_id)
        if not profile:
            raise SubmissionNotFound()
        if profile.candidate_profile_id is not None:
            raise ValidationException(
                "This candidate registered themselves, so their name comes from their own profile.",
                code="NAME_NOT_EDITABLE",
            )
        if not await self._may_edit_name(profile, current_user):
            raise PermissionDeniedException("You don't have access to change this candidate's name.")

        before = profile.override_name
        profile = await self._repo.update(profile_id, {"override_name": name})
        await self._db.commit()
        logger.info(
            "talent pool name %s: profile=%s by user=%s (was %r, now %r)",
            "set" if name else "cleared",
            profile_id,
            current_user.id,
            before,
            name,
        )
        response = TalentPoolProfileResponse.model_validate(profile)
        await self._enrich(profile, response)
        return TalentPoolNameResponse(
            id=profile.id,
            candidate_name=response.candidate_name,
            name_overridden=response.name_overridden,
        )

    async def _may_edit_name(self, profile, current_user: User) -> bool:
        """An admin, or anyone in the company the CV belongs to (``owns_pool_cv``)."""
        if current_user.role == UserRole.ADMIN.value:
            return True
        return owns_pool_cv(current_user, profile)

    @staticmethod
    def _may_read_note(current_user: User, profile) -> bool:
        """``source_note`` is for whoever added the CV and Elevare: a mailbox import writes the
        sender's email in it."""
        return current_user.role == UserRole.ADMIN.value or owns_pool_cv(current_user, profile)

    async def update_status(
        self,
        profile_id: uuid.UUID,
        data: TalentPoolStatusUpdateRequest,
        current_user: User,
    ) -> TalentPoolProfileResponse:
        """Set a CV's status (new / shortlisted / archived) for ONE job (plan 5B): its entry
        for ``data.job_id``, or for the one job the CV is on when the request names none (what
        the screens sent before job_id existed; on several jobs it must be named). Only someone
        who may manage that job (an admin: any job), and only for a CV they can see (their
        company's, Elevare's, or a registered candidate shown in Talent Matches). A CV not on
        the job gets an entry outside its pipeline. The CV-wide "remove from the pool" is ``set_in_pool``.

        Sends a shortlist notification email when the status becomes SHORTLISTED, only to a
        candidate the company may contact: its own upload, a registered candidate whose profile
        is Public, or any for an admin. Never for Elevare's CV, whose contact goes through an introduction.
        """
        if data.status not in job_entries.PER_JOB_STATUSES:
            raise ValidationException(
                f"Invalid status. Allowed: {sorted(job_entries.PER_JOB_STATUSES)}"
            )

        is_admin = current_user.role == UserRole.ADMIN.value
        profile = await self._repo.get_by_id(profile_id)
        # A registered candidate is there for an employer only while their profile is Public,
        # the rule Talent Matches shows them by.
        findable = profile is not None and await self._repo.candidate_is_findable(profile)
        if profile is None or not (
            findable
            or await self._repo.visible_profile_exists(
                profile_id, current_user.id, is_admin, current_user.organization_id
            )
        ):
            raise SubmissionNotFound()
        job_id = data.job_id
        if job_id is None:
            on_jobs = await job_entries.job_ids(self._db, profile.id)
            if len(on_jobs) != 1:
                raise ValidationException(
                    "A candidate's status is for one job. Open the job to change it there."
                )
            job_id = on_jobs[0]
        await self._require_job_access(current_user, job_id)

        entry = await job_entries.get_or_make(self._db, profile, job_id)
        became_shortlisted = (
            data.status == TalentPoolStatus.SHORTLISTED.value
            and entry.status != TalentPoolStatus.SHORTLISTED.value
        )
        entry.status = data.status
        await self._db.commit()

        may_contact = (
            is_admin
            or findable
            or owns_pool_cv(current_user, profile)
        )
        if became_shortlisted and may_contact:
            await self._send_shortlisted_email(profile)

        response = TalentPoolProfileResponse.model_validate(profile)
        if not self._may_read_note(current_user, profile):
            response.source_note = None
        response.removed_from_pool = profile.status == TalentPoolStatus.ARCHIVED.value
        return job_entries.show_for_job(response, profile, entry)

    async def set_in_pool(
        self, profile_id: uuid.UUID, current_user: User, *, in_pool: bool
    ) -> TalentPoolProfileResponse:
        """"Remove from pool" / "Return to pool": the CV-wide archive (decision 2026-12-11), for
        junk, duplicates and people who asked to be removed. Only the CV's company
        (``owns_pool_cv``) or an admin; Elevare's CVs only an admin. Not for a registered
        candidate's own profile, nor a CV that became an application. Its per-job statuses
        stay as they are."""
        is_admin = current_user.role == UserRole.ADMIN.value
        profile = await self._repo.get_by_id(profile_id)
        if profile is None or not await self._repo.visible_profile_exists(
            profile_id, current_user.id, is_admin, current_user.organization_id
        ):
            raise SubmissionNotFound()
        if not (is_admin or owns_pool_cv(current_user, profile)):
            raise PermissionDeniedException(
                "Only the company that added this candidate can remove them from the pool."
            )
        if profile.candidate_profile_id is not None:
            raise ValidationException(
                "A registered candidate manages their own profile and cannot be removed here."
            )
        if profile.status in (
            TalentPoolStatus.PROMOTED_PENDING.value,
            TalentPoolStatus.PROMOTED.value,
        ):
            raise ValidationException(
                "This candidate has been invited to apply, so they stay in the pool."
            )

        profile.status = (
            TalentPoolStatus.NEW.value if in_pool else TalentPoolStatus.ARCHIVED.value
        )
        await self._db.commit()
        response = TalentPoolProfileResponse.model_validate(profile)
        response.removed_from_pool = not in_pool
        return response

    async def _send_shortlisted_email(self, profile) -> None:
        """Tell the candidate they were shortlisted, if an email can be found. Never raises."""
        profile_id = profile.id
        try:
            candidate_email: str | None = None

            # Try parsed submission first (sourced CVs and registered candidates who uploaded)
            if profile.parsed_submission_id:
                submission = await self._ai_repo.get_submission_by_id(
                    profile.parsed_submission_id
                )
                candidate_email = (
                    (submission.parsed_data or {}).get("email") if submission else None
                )

            # Fallback — self-registered candidate with no parsed submission
            if not candidate_email and profile.candidate_profile_id:
                from sqlalchemy import select

                from app.modules.candidates.models import CandidateProfile
                from app.modules.users.models import User as UserModel

                result = await self._db.execute(
                    select(UserModel.email)
                    .join(CandidateProfile, CandidateProfile.user_id == UserModel.id)
                    .where(CandidateProfile.id == profile.candidate_profile_id)
                )
                candidate_email = result.scalar_one_or_none()

            if candidate_email:
                from app.core.config import settings
                from app.core.email import get_email_service

                email_service = get_email_service()
                if settings.email_stub_mode:
                    logger.info("Talent pool shortlist notification → %s", candidate_email)
                else:
                    await email_service.send_status_update(
                        candidate_email=candidate_email,
                        job_title="a role",
                        new_status="shortlisted",
                    )
        except Exception:
            logger.warning("Failed to send shortlist notification for profile %s", profile_id)

    async def promote(
        self,
        profile_id: uuid.UUID,
        current_user,
    ) -> TalentPoolPromoteResponse:
        """Begin promotion — send an invite to the candidate.

        Returns a conflict response if an active user already exists for
        the parsed email. The application is created only after the
        candidate confirms via the invite link.
        """
        profile = await self._repo.get_by_id(profile_id)
        if not profile:
            raise SubmissionNotFound()

        # Load Parsed data to get email
        submission = await self._ai_repo.get_submission_by_id(
            profile.parsed_submission_id
        )
        if not submission or not submission.parsed_data:
            raise ValidationException("Parsed data not available.")

        email = (submission.parsed_data or {}).get("email")
        if not email:
            raise ValidationException(
                "Parsed CV has no email address — cannot send invite"
            )

        existing_user = await self._user_repo.get_user_by_email(email)
        if existing_user and existing_user.account_status == AccountStatus.ACTIVE.value:
            return TalentPoolPromoteResponse(
                message="A user with this email already exists and is active. Manual review required.",
                status="conflict",
                conflict_email=email,
            )

        # Trigger invite via existing auth flow
        await self._auth_service.create_invite(
            email,
            role=UserRole.CANDIDATE.value,
            admin_id=current_user.id,
        )

        logger.info("Talent pool promote invite sent to %s", email)

        await self._repo.update(
            profile_id,
            {
                "status": TalentPoolStatus.PROMOTED_PENDING.value,
                "last_invite_sent_at": datetime.now(UTC),
            },
        )
        await self._db.commit()

        return TalentPoolPromoteResponse(
            message="Invite sent. Profile will be promoted once candidate confirms.",
            status="invite_sent",
        )

    async def _job_for_scoring(self, current_user: User, job_id: uuid.UUID):
        """The job, when the user may have candidates scored on it: a job of their own company
        (an admin: any job) on a plan that includes scoring (Starter: only its free taste
        job). 404 for a job that is not theirs, so a job id says nothing."""
        from app.core.exceptions import PlanUpgradeRequiredException

        await self._require_job_access(current_user, job_id)
        if not await self._can_auto_score(current_user, job_id):
            raise PlanUpgradeRequiredException()
        return await JobRepository(self._db).get_by_id(job_id)

    async def start_shortlist(self, job_id: uuid.UUID, current_user: User) -> dict:
        """Start "Shortlist from pool" on a job (``shortlist.py``). 409 ``SHORTLIST_RUNNING``
        while one is going."""
        from app.modules.talent_pool import shortlist
        from app.modules.talent_pool.tasks import run_job_shortlist_task

        job = await self._job_for_scoring(current_user, job_id)
        run = await shortlist.start_run(self._db, job, current_user)
        # Only after the commit (in start_run): a worker cannot see an uncommitted run.
        run_job_shortlist_task.delay(str(run.id))
        return shortlist.run_view(run)

    async def shortlist_status(self, job_id: uuid.UUID, current_user: User) -> dict:
        """The job's latest shortlist, or ``{"run": None}``. Same access as starting one,
        without the plan check, so a company that changed plan still sees its last result."""
        from app.modules.talent_pool import shortlist

        await self._require_job_access(current_user, job_id)
        run = await shortlist.latest_run(self._db, job_id)
        return {"run": shortlist.run_view(run) if run else None}

    async def score_against_job(self, job_id: uuid.UUID, current_user: User) -> dict:
        """Queue scoring for the job's own unscored pipeline CVs (those sourced for it).

        It used to score every CV in the pool with no job as well, for any job id: other
        companies' private uploads and all of Elevare's pool, at Elevare's cost, writing that
        job's score onto shared rows. Bringing pool CVs into a job is the shortlist's work now.
        Hash-based idempotency in the task prevents redundant LLM calls.
        """
        from app.modules.ai.tasks import score_talent_pool_profile_task

        await self._job_for_scoring(current_user, job_id)
        profiles = await self._repo.list_unscored_for_job(job_id)
        queued = 0
        for profile in profiles:
            score_talent_pool_profile_task.delay(str(profile.id), str(job_id))
            queued += 1

        return {"queued": queued, "job_id": str(job_id)}

    async def get_job_matches(
        self,
        job_id: uuid.UUID,
        current_user: User,
        limit: int = 20,
    ) -> "TalentMatchListResponse":
        """Return AI-matched talent pool profiles for a job, ranked by embedding similarity.

        Open to anyone who may manage the job (its owner or a colleague, D2) and to admins.
        The CVs, and which of them are the company's own, are judged for the job's company, so
        every colleague (and an admin checking the job) sees the same list.
        """
        from app.core.ownership import can_manage_job
        from app.core.storage import get_storage_service
        from app.modules.ai.scoring_service import hash_job_scoring_inputs
        from app.modules.applications.repository import ApplicationRepository
        from app.modules.introductions.repository import IntroductionRepository
        from app.modules.jobs.schemas import build_full_description
        from app.modules.notifications.match_repository import (
            MatchNotificationRepository,
        )
        from app.modules.talent_pool.schema import (
            TalentMatchListResponse,
            TalentMatchResponse,
        )

        job_repo = JobRepository(self._db)
        application_repo = ApplicationRepository(self._db)
        storage_service = get_storage_service()

        job = await job_repo.get_by_id(job_id)
        if not job:
            raise JobNotFoundError()

        # Admins can view matches for any job; employers their company's
        is_admin = current_user.role == UserRole.ADMIN.value
        if not is_admin and not can_manage_job(current_user, job):
            raise PermissionDeniedException()
        owner = job.employer
        employer_id = job.employer_id

        if job.job_embedding is None:
            raise ValidationException(
                "Job embedding not yet generated — check back shortly."
            )

        # A CV's score for this job is on its entry for the job (plan 5B); it is shown only
        # if it was computed against this job's current inputs, the same rule get_profile
        # enforces for the single-profile view.
        current_job_hash = hash_job_scoring_inputs(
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

        user_ids = await application_repo.get_user_ids_for_job(job_id)

        # Fetch which profiles are flagged as new before building the response
        match_notif_repo = MatchNotificationRepository(self._db)
        new_profile_ids = await match_notif_repo.get_new_profile_ids_for_job(job_id)

        # Use the shared helper — same scoring logic as the Celery task
        top_matches = await get_top_matches_for_job(
            self._db, job, employer_id, limit=limit, exclude_user_ids=user_ids
        )

        scored: list[dict] = []
        for profile, final_score, matched_skills in top_matches:
            fields = await resolve_match_display_fields(self._db, profile, employer_id)
            if profile.candidate_profile_id:
                ownership = "self_registered"
            elif owner is not None and owns_pool_cv(owner, profile):
                ownership = "own_sourced"
            else:
                ownership = "admin_sourced"
            scored.append(
                {
                    "profile": profile,
                    "fields": fields,
                    "ownership": ownership,
                    "final_score": final_score,
                    "matched_skills": matched_skills,
                }
            )

        # Each CV's score for THIS job (plan 5B entries), shown only while the job's inputs
        # are what it was scored on.
        current_scores = {
            profile_id: job_entry
            for profile_id, job_entry in (
                await job_entries.for_job(
                    self._db, [match["profile"].id for match in scored], job_id
                )
            ).items()
            if job_entry.ai_score_job_hash == current_job_hash
        }

        # Pass 2 — only for the final set that will actually display, resolve
        # the CV download URL (presigned URL generation + an extra query for
        # the admin_sourced/accepted-introduction check).
        items: list[TalentMatchResponse] = []
        for entry in scored:
            profile = entry["profile"]
            fields = entry["fields"]
            ownership = entry["ownership"]
            cv_download_url: str | None = None

            if ownership == "own_sourced":
                # The company owns this CV — always provide the download URL
                if profile.parsed_submission and profile.parsed_submission.r2_key:
                    cv_download_url = await storage_service.generate_presigned_url(
                        profile.parsed_submission.r2_key,
                        expires_seconds=600,
                    )
            elif ownership == "admin_sourced":
                # Only unlock the URL for an admin, or once the candidate accepted an
                # introduction from anyone in the job's company
                unlocked = is_admin or await IntroductionRepository(
                    self._db
                ).has_accepted_introduction(
                    employer_id=employer_id,
                    talent_pool_profile_id=profile.id,
                    organization_id=owner.organization_id if owner is not None else None,
                )
                if (
                    unlocked
                    and profile.parsed_submission
                    and profile.parsed_submission.r2_key
                ):
                    cv_download_url = await storage_service.generate_presigned_url(
                        profile.parsed_submission.r2_key,
                        expires_seconds=600,
                    )

            matched_skills = entry["matched_skills"]
            matched_lower = {s.lower() for s in matched_skills}
            remaining_skills = [
                s for s in fields["skills"] if s.lower() not in matched_lower
            ]

            items.append(
                TalentMatchResponse.from_match(
                    profile=profile,
                    similarity_score=entry["final_score"],
                    candidate_name=fields["name"],
                    current_title=fields["current_title"],
                    profession=fields["profession"],
                    years_of_experience=fields["years_of_experience"],
                    location=fields["location"],
                    top_skills=remaining_skills[:5],
                    matched_skills=matched_skills,
                    ownership=ownership,
                    cv_download_url=cv_download_url,
                    is_new=profile.id in new_profile_ids,
                    assessment=current_scores.get(profile.id),
                )
            )

        # Mark all new matches as viewed now that the employer has seen them
        await match_notif_repo.mark_job_matches_viewed(job_id)
        await self._db.commit()

        return TalentMatchListResponse(
            items=items,
            count=len(items),
            job_id=job_id,
        )

    async def score_profile_against_job(
        self,
        profile_id: uuid.UUID,
        job_id: uuid.UUID,
        current_user: User,
    ) -> dict:
        """
        Score a single profile against a given job.
        """
        from app.modules.ai.scoring_service import hash_job_scoring_inputs
        from app.modules.jobs.schemas import build_full_description

        profile = await self._repo.get_by_id(profile_id)
        if not profile:
            raise ProfileNotFoundException()

        job_repo = JobRepository(self._db)
        job = await job_repo.get_by_id(job_id)
        if not job:
            raise JobNotFoundError()

        # Admins can trigger scoring for any job; employers only their own company's (D2).
        from app.core.ownership import can_manage_job

        if current_user.role != "ADMIN" and not can_manage_job(current_user, job):
            raise PermissionDeniedException()

        current_job_hash = hash_job_scoring_inputs(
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

        # Plan 5B: its score for THIS job, on its entry for the job.
        entry = await job_entries.get(self._db, profile.id, job.id)
        if entry is not None and entry.ai_score_job_hash == current_job_hash:
            return {"status": "already_current"}

        try:
            score_talent_pool_profile_task.delay(
                str(profile.id),
                str(job.id),
            )
            return {"status": "queued"}
        except Exception as e:
            logger.error(f"Error scoring profile against job: {str(e)}")
            raise e
