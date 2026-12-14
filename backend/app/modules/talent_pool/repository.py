"""Data-access layer for TalentPoolProfiles."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import sqlalchemy as sa
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.pagination import paginate_cursor
from app.modules.candidates.models import CandidateProfile
from app.modules.candidates.visibility import findable_by_employers
from app.modules.talent_pool.enums import SourceType, TalentPoolStatus
from app.modules.talent_pool.models import TalentPoolJobEntry, TalentPoolProfiles
from app.modules.users.enums import UserRole

_PROMOTED = (TalentPoolStatus.PROMOTED_PENDING.value, TalentPoolStatus.PROMOTED.value)


def _entry_value(column, job_id: uuid.UUID):
    """SQL: the value of ``column`` on the CV's entry for the job (NULL when it has none), as
    a subquery on the CV row, so a list stays a query on one table (pagination needs it)."""
    return (
        select(column)
        .where(
            TalentPoolJobEntry.talent_pool_profile_id == TalentPoolProfiles.id,
            TalentPoolJobEntry.job_id == job_id,
        )
        .correlate(TalentPoolProfiles)
        .scalar_subquery()
    )


def _status_for_job_is(status: str, job_id: uuid.UUID):
    """SQL twin of ``job_entries.status_for_job``: promoted (on the CV) wins, otherwise the
    entry's status, "new" without an entry."""
    if status in _PROMOTED:
        return TalentPoolProfiles.status == status
    return sa.and_(
        TalentPoolProfiles.status.not_in(_PROMOTED),
        func.coalesce(
            _entry_value(TalentPoolJobEntry.status, job_id), TalentPoolStatus.NEW.value
        )
        == status,
    )


def still_in_pool():
    """SQL: the CV may be offered (Talent Matches, candidate search): it has not been taken out
    with "Remove from pool", and it is not an imported copy of someone who now has their own
    account (``not_linked_to_candidate``), and it is not an older copy of the same person in the
    same pool (``newest_copy_of_person``). A registered candidate's own row always counts: it
    cannot be removed, so an old "archived" on it must not hide them with no way back."""
    return sa.and_(
        sa.or_(
            TalentPoolProfiles.candidate_profile_id.is_not(None),
            TalentPoolProfiles.status != TalentPoolStatus.ARCHIVED.value,
        ),
        not_linked_to_candidate(),
        newest_copy_of_person(),
    )


def newest_copy_of_person():
    """SQL: the CV is not an older copy of a person whose newer CV is in the same pool.

    Decision of 2026-12-13 in docs/08_DECISIONS.md (plan 16.2): Ada sent one CV for a software
    job and another for a technical assistant job, so the pool holds her twice. Each job's
    pipeline keeps the CV sent for it, and a company's own pool list still shows every CV it
    added (this is not used there), but Talent Matches, Candidate Search and the new-matches
    count show her once, with her newest CV.

    The same person: the same email at the top of the CV (``contact_email``, already cleaned of
    shared and placeholder addresses by ``dedupe.normalise_email``). The same pool: the same
    company, the same uploader when there is no company, or Elevare's shared pool (no company,
    added by an admin). Never across pools: a company's own upload must not hide or reveal
    another pool's CV. Newest: added to the pool last (the email's own date is not stored). A
    newer copy hides this one only while it is itself offered (not removed from the pool, not
    linked to an account). A registered candidate's own row is never hidden."""
    from sqlalchemy.orm import aliased

    from app.modules.ai.models import ParsedCVSubmission
    from app.modules.users.models import User

    newer = aliased(TalentPoolProfiles, name="newer_copy")
    newer_cv = aliased(ParsedCVSubmission, name="newer_copy_cv")
    this_cv = aliased(ParsedCVSubmission, name="this_copy_cv")
    this_adder = aliased(User, name="this_copy_adder")
    newer_adder = aliased(User, name="newer_copy_adder")
    admin = UserRole.ADMIN.value
    same_pool = sa.or_(
        sa.and_(
            TalentPoolProfiles.organization_id.is_not(None),
            newer.organization_id == TalentPoolProfiles.organization_id,
        ),
        sa.and_(
            TalentPoolProfiles.organization_id.is_(None),
            newer.organization_id.is_(None),
            sa.or_(
                newer.added_by == TalentPoolProfiles.added_by,
                sa.and_(this_adder.role == admin, newer_adder.role == admin),
            ),
        ),
    )
    newer_copy = (
        select(newer.id)
        .select_from(this_cv)
        .join(newer_cv, newer_cv.contact_email == this_cv.contact_email)
        .join(newer, newer.parsed_submission_id == newer_cv.id)
        .join(this_adder, this_adder.id == TalentPoolProfiles.added_by)
        .join(newer_adder, newer_adder.id == newer.added_by)
        .where(
            this_cv.id == TalentPoolProfiles.parsed_submission_id,
            TalentPoolProfiles.candidate_profile_id.is_(None),
            newer.id != TalentPoolProfiles.id,
            newer.candidate_profile_id.is_(None),
            newer.status != TalentPoolStatus.ARCHIVED.value,
            newer.linked_candidate_profile_id.is_(None),
            same_pool,
            sa.or_(
                newer.created_at > TalentPoolProfiles.created_at,
                sa.and_(
                    newer.created_at == TalentPoolProfiles.created_at,
                    newer.id > TalentPoolProfiles.id,
                ),
            ),
        )
        .correlate(TalentPoolProfiles)
    )
    return ~newer_copy.exists()


def newest_copy_on_job(job_id: uuid.UUID):
    """SQL: in this job's pipeline, the CV is not an older CV of a person whose newer CV is on the
    same job, unless the employer has already worked on the older one for this job.

    Decision of 2026-12-14 in docs/08_DECISIONS.md (plan 16.2): Ada sent her March CV and then
    her July CV for the same job. The pipeline shows July only; nothing in the data changes, so
    if July is removed from the pool, March shows again. But if the employer shortlisted March,
    invited her to an interview, asked for an introduction or put her on an interview list for
    this job, March stays visible too: their work must never seem to vanish.

    The same person: the same email at the top of the CV, as in ``newest_copy_of_person``. Both
    are on the job, so the employer sees both anyway: no pool boundary is needed. Newest: added to
    the pool last."""
    from sqlalchemy.orm import aliased

    from app.modules.ai.models import ParsedCVSubmission
    from app.modules.interview_list.models import InterviewListEntry
    from app.modules.interviews.models import Interview
    from app.modules.introductions.models import IntroductionRequest

    newer = aliased(TalentPoolProfiles, name="newer_on_job")
    newer_cv = aliased(ParsedCVSubmission, name="newer_on_job_cv")
    this_cv = aliased(ParsedCVSubmission, name="this_on_job_cv")
    newer_copy = (
        select(newer.id)
        .select_from(this_cv)
        .join(newer_cv, newer_cv.contact_email == this_cv.contact_email)
        .join(newer, newer.parsed_submission_id == newer_cv.id)
        .where(
            this_cv.id == TalentPoolProfiles.parsed_submission_id,
            TalentPoolProfiles.candidate_profile_id.is_(None),
            newer.id != TalentPoolProfiles.id,
            newer.sourced_for_job_id == job_id,
            newer.candidate_profile_id.is_(None),
            newer.status != TalentPoolStatus.ARCHIVED.value,
            newer.linked_candidate_profile_id.is_(None),
            sa.or_(
                newer.created_at > TalentPoolProfiles.created_at,
                sa.and_(
                    newer.created_at == TalentPoolProfiles.created_at,
                    newer.id > TalentPoolProfiles.id,
                ),
            ),
        )
        .correlate(TalentPoolProfiles)
    )

    def on_this_job(model):
        return (
            select(model.id)
            .where(model.talent_pool_profile_id == TalentPoolProfiles.id, model.job_id == job_id)
            .correlate(TalentPoolProfiles)
            .exists()
        )

    worked_on = sa.or_(
        TalentPoolProfiles.status.in_(_PROMOTED),
        _status_for_job_is(TalentPoolStatus.SHORTLISTED.value, job_id),
        on_this_job(Interview),
        on_this_job(IntroductionRequest),
        on_this_job(InterviewListEntry),
    )
    return sa.or_(~newer_copy.exists(), worked_on)


def not_linked_to_candidate():
    """SQL: the CV is not an imported copy linked to the same person's own account. A linked copy
    is never offered to employers: the person's own row, under their own sharing choice, is.
    Decision of 2026-12-11 in docs/08_DECISIONS.md (talent_pool/person_links.py)."""
    return TalentPoolProfiles.linked_candidate_profile_id.is_(None)


def owned_by(viewer_id: uuid.UUID, viewer_org_id: uuid.UUID | None):
    """SQL: the CV is the viewer's company's own upload. The Python twin is
    ``app.core.ownership.owns_pool_cv``; keep the two the same."""
    mine = sa.and_(
        TalentPoolProfiles.organization_id.is_(None),
        TalentPoolProfiles.added_by == viewer_id,
    )
    if viewer_org_id is None:
        return mine
    return sa.or_(mine, TalentPoolProfiles.organization_id == viewer_org_id)


class TalentPoolRepository:
    """Handles all database operations for TalentPoolProfiles."""

    def __init__(self, db: AsyncSession) -> None:
        """Initialise with an async database session."""
        self._db = db

    async def create(self, profile_data: dict) -> TalentPoolProfiles:
        """Create a new talent pool profile and return it."""
        profile = TalentPoolProfiles(**profile_data)
        self._db.add(profile)
        await self._db.flush()
        await self._db.refresh(profile)
        return profile

    async def get_by_id(
        self,
        profile_id: uuid.UUID,
    ) -> TalentPoolProfiles | None:
        """Fetch a talent pool profile by its primary key, or None if not found."""
        result = await self._db.execute(
            select(TalentPoolProfiles).where(TalentPoolProfiles.id == profile_id)
        )
        return result.scalar_one_or_none()

    async def get_by_candidate_profile_id(
        self,
        candidate_profile_id: uuid.UUID,
    ) -> TalentPoolProfiles | None:
        """Fetch the (unique) talent pool profile linked to a self-registered candidate.

        Every self-registered candidate gets exactly one row here at
        registration — this is the bridge from a `candidate_profile_id`
        (e.g. on an Application) to the id everything else in the talent
        pool / introductions / saved-candidates system actually keys on.
        """
        result = await self._db.execute(
            select(TalentPoolProfiles).where(
                TalentPoolProfiles.candidate_profile_id == candidate_profile_id
            )
        )
        return result.scalar_one_or_none()

    @staticmethod
    def _visible_to(
        stmt,
        viewer_id: uuid.UUID | None,
        is_admin: bool,
        viewer_org_id: uuid.UUID | None = None,
    ):
        """Non-admins see their company's uploads (``owned_by``) and the ones admins added;
        admins see everything. An email typed in only to send an interview to has no CV and is
        never part of the Talent Pool page."""
        if not is_admin and viewer_id:
            from sqlalchemy import or_

            from app.modules.users.models import User as UserModel

            # Subquery: is the added_by user an admin?
            admin_subq = (
                select(UserModel.id)
                .where(UserModel.id == TalentPoolProfiles.added_by)
                .where(UserModel.role == UserRole.ADMIN.value)
                .correlate(TalentPoolProfiles)
                .exists()
            )
            stmt = stmt.where(or_(owned_by(viewer_id, viewer_org_id), admin_subq))
        return stmt.where(TalentPoolProfiles.source != SourceType.INTERVIEW_INVITE.value)

    @staticmethod
    def _only_unseen(stmt, viewer_id: uuid.UUID, baseline: datetime):
        """Keep the CVs added after the viewer's baseline that the viewer has not opened."""
        from app.modules.seen.models import TalentPoolProfileView

        opened = (
            select(TalentPoolProfileView.id)
            .where(TalentPoolProfileView.talent_pool_profile_id == TalentPoolProfiles.id)
            .where(TalentPoolProfileView.employer_id == viewer_id)
            .correlate(TalentPoolProfiles)
            .exists()
        )
        return stmt.where(TalentPoolProfiles.created_at > baseline).where(~opened)

    async def count_unseen(
        self,
        viewer_id: uuid.UUID,
        is_admin: bool,
        baseline: datetime,
        job_id: uuid.UUID | None = None,
        viewer_org_id: uuid.UUID | None = None,
    ) -> int:
        """How many CVs the viewer can see that were added after their baseline and not opened;
        only those sourced for ``job_id`` when it is given (the job's Pipeline tab)."""
        stmt = self._only_unseen(
            self._visible_to(
                select(func.count()).select_from(TalentPoolProfiles),
                viewer_id,
                is_admin,
                viewer_org_id,
            ),
            viewer_id,
            baseline,
        )
        if job_id:
            stmt = stmt.where(TalentPoolProfiles.sourced_for_job_id == job_id)
            stmt = stmt.where(newest_copy_on_job(job_id))  # as ``list`` shows the pipeline
        elif not is_admin:
            stmt = stmt.where(not_linked_to_candidate())  # as ``list`` does for the pool
        return (await self._db.execute(stmt)).scalar_one()

    async def visible_profile_exists(
        self,
        profile_id: uuid.UUID,
        viewer_id: uuid.UUID,
        is_admin: bool,
        viewer_org_id: uuid.UUID | None = None,
    ) -> bool:
        """Whether this CV is one the viewer may see (the same rule as the list)."""
        stmt = self._visible_to(
            select(TalentPoolProfiles.id).where(TalentPoolProfiles.id == profile_id),
            viewer_id,
            is_admin,
            viewer_org_id,
        )
        return (await self._db.execute(stmt)).scalar_one_or_none() is not None

    async def candidate_is_findable(self, profile: TalentPoolProfiles) -> bool:
        """Whether this is a registered candidate's row and their profile is Public (what
        ``measure_matches_for_job`` requires to show them; decision of 2026-12-13)."""
        if profile.candidate_profile_id is None:
            return False
        found = await self._db.scalar(
            select(CandidateProfile.id).where(
                CandidateProfile.id == profile.candidate_profile_id,
                findable_by_employers(),
            )
        )
        return found is not None

    async def find_interview_invite(
        self, employer_id: uuid.UUID, email: str
    ) -> uuid.UUID | None:
        """The id of the email-only row this employer made for ``email`` (lower case) before, so
        typing the same address again never makes a second one."""
        result = await self._db.execute(
            select(TalentPoolProfiles.id)
            .where(TalentPoolProfiles.source == SourceType.INTERVIEW_INVITE.value)
            .where(TalentPoolProfiles.added_by == employer_id)
            .where(func.lower(TalentPoolProfiles.override_email) == email)
            .limit(1)
        )
        return result.scalar_one_or_none()

    async def get_by_id_joined_with_other_data(
        self,
        profile_id: uuid.UUID,
    ) -> TalentPoolProfiles | None:
        """Fetch a talent pool profile joined with its parsed submission by primary key."""
        from sqlalchemy.orm import selectinload

        result = await self._db.execute(
            select(TalentPoolProfiles)
            .where(TalentPoolProfiles.id == profile_id)
            .options(selectinload(TalentPoolProfiles.added_by_user))
            .options(selectinload(TalentPoolProfiles.parsed_submission))
            .options(
                selectinload(TalentPoolProfiles.candidate_profile).selectinload(
                    CandidateProfile.user
                )
            )
        )
        return result.scalar_one_or_none()

    async def list(
        self,
        status: str | None = None,
        source: str | None = None,
        job_id: uuid.UUID | None = None,
        cursor: str | None = None,
        limit: int = 20,
        viewer_id: uuid.UUID | None = None,
        is_admin: bool = False,
        added_within_days: int | None = None,
        min_score: int | None = None,
        sort: str | None = None,
        unseen_since: datetime | None = None,
        viewer_org_id: uuid.UUID | None = None,
    ) -> dict:
        """Return paginated talent pool profiles with optional filters.

        Non-admins only see their company's uploads or entries added by admins.
        When ``job_id`` is provided, results are ordered by ai_score descending.
        ``unseen_since`` (the viewer's baseline) keeps only the CVs added after it that the
        viewer has not opened.

        With ``job_id`` (a job's pipeline, plan 5B), ``status``, ``min_score`` and the score
        order are the CV's for THAT job (its ``talent_pool_job_entries`` row); without one
        (the pool), ``status`` is the CV-wide one and the score columns are the CV's.
        """

        stmt = self._visible_to(select(TalentPoolProfiles), viewer_id, is_admin, viewer_org_id)
        if unseen_since is not None and viewer_id:
            stmt = self._only_unseen(stmt, viewer_id, unseen_since)

        if source:
            stmt = stmt.where(TalentPoolProfiles.source == source)
        if added_within_days:
            cutoff = datetime.now(UTC) - timedelta(days=added_within_days)
            stmt = stmt.where(TalentPoolProfiles.created_at >= cutoff)
        use_score = (sort or ("score" if job_id else "newest")) == "score"

        if job_id:
            stmt = stmt.where(TalentPoolProfiles.sourced_for_job_id == job_id)
            stmt = stmt.where(newest_copy_on_job(job_id))
            entry_score = _entry_value(TalentPoolJobEntry.ai_score, job_id)
            if status:
                stmt = stmt.where(_status_for_job_is(status, job_id))
            if min_score is not None:
                stmt = stmt.where(entry_score >= min_score)
            return await paginate_cursor(
                stmt,
                self._db,
                cursor,
                limit,
                sort_expression=entry_score if use_score else None,
            )

        if not is_admin:
            # The pool, browsed by an employer: an imported copy of someone who now has their own
            # account is not shown (it stays in any job pipeline it is in, above). Admins see all.
            stmt = stmt.where(not_linked_to_candidate())
        if status:
            stmt = stmt.where(TalentPoolProfiles.status == status)
        if min_score is not None:
            stmt = stmt.where(TalentPoolProfiles.ai_score >= min_score)
        return await paginate_cursor(
            stmt, self._db, cursor, limit, sort_column="ai_score" if use_score else None
        )

    async def update(
        self, profile_id: uuid.UUID, data: dict
    ) -> TalentPoolProfiles | None:
        """Apply a partial update dict to a profile and return it, or None if not found."""
        profile = await self.get_by_id(profile_id)
        if not profile:
            return None
        for key, value in data.items():
            setattr(profile, key, value)
        await self._db.flush()
        await self._db.refresh(profile)
        return profile

    async def list_unscored_for_job(self, job_id: uuid.UUID):
        """Return the CVs in this job's pipeline (sourced for it) with no score yet.

        CVs with no job are NOT included any more: they are the whole shared pool, and are
        brought into a job by the shortlist (``shortlist.py``), which ranks first and scores
        only the closest.
        """
        stmt = (
            select(TalentPoolProfiles)
            .where(TalentPoolProfiles.parsed_submission_id.is_not(None))
            .where(TalentPoolProfiles.sourced_for_job_id == job_id)
            # Its score for THIS job (plan 5B): a score it got for another job does not count.
            .where(_entry_value(TalentPoolJobEntry.ai_score, job_id).is_(None))
        )
        result = await self._db.execute(stmt)
        return list(result.scalars().all())

    async def measure_matches_for_job(
        self,
        job_embedding: list[float],
        employer_id: uuid.UUID,
        exclude_user_ids: list[uuid.UUID],
        organization_id: uuid.UUID | None = None,
    ) -> list[tuple[uuid.UUID, float, list[str]]]:
        """Every talent pool profile that may match this job, as (id, distance, skills).

        EXACT: every row is measured. It used to be an ``ORDER BY distance LIMIT`` on the
        approximate vector index (ivfflat), which looks at only part of the table; with the
        filters applied after it, a pool of thousands gave a handful of matches on production
        (2026-12-10, docs/09_PROGRESS.md). Only small columns are read, so this stays fast;
        ``load_for_matches`` then loads the few that are shown.

        Covers both sourced profiles (no candidate_profile_id) and self-registered
        candidates. A self-registered candidate is shown only while their profile is Public.
        Profiles whose linked candidate user has already applied are excluded. ``skills`` are
        the candidate's own when they have a profile, else the ones read from the CV (the same
        rule as ``resolve_match_display_fields``).
        """
        from app.modules.ai.enums import CVParsingStatus
        from app.modules.ai.models import ParsedCVSubmission
        from app.modules.candidates.models import CandidateProfile

        distance = TalentPoolProfiles.profile_embedding.cosine_distance(job_embedding)

        from app.modules.users.models import User as UserModel

        # Correlated subquery: is the profile's uploader an admin?
        admin_subq = (
            select(UserModel.id)
            .where(UserModel.id == TalentPoolProfiles.added_by)
            .where(UserModel.role == UserRole.ADMIN.value)
            .correlate(TalentPoolProfiles)
            .exists()
        )

        stmt = (
            select(
                TalentPoolProfiles.id,
                distance.label("distance"),
                CandidateProfile.skills,
                ParsedCVSubmission.parsed_data["skills"],
            )
            .outerjoin(
                CandidateProfile,
                TalentPoolProfiles.candidate_profile_id == CandidateProfile.id,
            )
            .outerjoin(
                ParsedCVSubmission,
                TalentPoolProfiles.parsed_submission_id == ParsedCVSubmission.id,
            )
            .where(TalentPoolProfiles.profile_embedding.is_not(None))
            .where(still_in_pool())
            # Visibility + ownership in one expression:
            # - Self-registered (candidate_profile_id IS NOT NULL): the profile is Public
            # - Sourced (candidate_profile_id IS NULL): only show if added by this employer OR an admin,
            #   AND the CV parse actually completed cleanly — a FLAGGED/FAILED/PENDING
            #   parse means low-confidence extraction, non-English, scanned/OCR, or the
            #   document not being a real CV at all (e.g. a presentation or unrelated
            #   PDF mistakenly uploaded). Those still get an embedding generated from
            #   whatever text WAS extracted and can score deceptively well due to
            #   embedding-model anisotropy — exclude them at the source instead of
            #   trying to catch it downstream in scoring.
            .where(
                sa.or_(
                    sa.and_(
                        TalentPoolProfiles.candidate_profile_id.is_not(None),
                        findable_by_employers(),
                    ),
                    sa.and_(
                        TalentPoolProfiles.candidate_profile_id.is_(None),
                        sa.or_(
                            owned_by(employer_id, organization_id),
                            admin_subq,
                        ),
                        ParsedCVSubmission.parse_status
                        == CVParsingStatus.COMPLETED.value,
                    ),
                )
            )
        )

        if exclude_user_ids:
            stmt = stmt.where(
                sa.or_(
                    CandidateProfile.user_id.is_(None),
                    CandidateProfile.user_id.not_in(exclude_user_ids),
                )
            )

        result = await self._db.execute(stmt)
        rows = []
        for profile_id, dist, own_skills, cv_skills in result.all():
            skills = own_skills or (cv_skills if isinstance(cv_skills, list) else [])
            rows.append((profile_id, dist, [s for s in skills if isinstance(s, str)]))
        return rows

    async def load_for_matches(self, ids: list[uuid.UUID]) -> dict[uuid.UUID, TalentPoolProfiles]:
        """The profiles ``measure_matches_for_job`` picked, with what the match cards show."""
        from sqlalchemy.orm import defer, selectinload

        from app.modules.candidates.models import CandidateProfile

        if not ids:
            return {}
        result = await self._db.execute(
            select(TalentPoolProfiles)
            .where(TalentPoolProfiles.id.in_(ids))
            .options(
                defer(TalentPoolProfiles.profile_embedding),
                selectinload(TalentPoolProfiles.parsed_submission),
                selectinload(TalentPoolProfiles.candidate_profile).selectinload(
                    CandidateProfile.user
                ),
            )
        )
        return {profile.id: profile for profile in result.scalars()}

    async def find_candidates_for_search(
        self,
        employer_id: uuid.UUID,
        query_embedding: list[float] | None = None,
        limit: int = 50,
        organization_id: uuid.UUID | None = None,
    ) -> list[tuple[TalentPoolProfiles, float | None]]:
        """Return talent pool profiles for employer-facing candidate search.

        This is the same table and the same visibility/ownership rule as
        ``measure_matches_for_job`` — covers both self-registered candidates and
        employer-sourced CVs — just entered from a free-text/filter search
        instead of a specific job. Unlike job matching, ``query_embedding``
        is optional: with no free-text query there's nothing to rank by
        distance, so results come back in recency order instead and the
        caller applies filters/scoring in Python (mirroring
        ``get_top_matches_for_job``'s overfetch-then-filter approach).
        """
        from sqlalchemy.orm import selectinload

        from app.modules.ai.enums import CVParsingStatus
        from app.modules.ai.models import ParsedCVSubmission
        from app.modules.candidates.models import CandidateProfile
        from app.modules.users.models import User as UserModel

        distance = None
        select_cols = [TalentPoolProfiles]
        if query_embedding is not None:
            await self._db.execute(text("SET ivfflat.probes = 10"))
            distance = TalentPoolProfiles.profile_embedding.cosine_distance(
                query_embedding
            )
            select_cols.append(distance.label("distance"))

        admin_subq = (
            select(UserModel.id)
            .where(UserModel.id == TalentPoolProfiles.added_by)
            .where(UserModel.role == UserRole.ADMIN.value)
            .correlate(TalentPoolProfiles)
            .exists()
        )

        stmt = (
            select(*select_cols)
            .outerjoin(
                CandidateProfile,
                TalentPoolProfiles.candidate_profile_id == CandidateProfile.id,
            )
            .outerjoin(
                ParsedCVSubmission,
                TalentPoolProfiles.parsed_submission_id == ParsedCVSubmission.id,
            )
            .where(still_in_pool())
            # Same visibility + ownership rule as measure_matches_for_job:
            # - Self-registered: the profile is Public
            # - Sourced: only added-by-this-employer or an admin, and parsed cleanly
            .where(
                sa.or_(
                    sa.and_(
                        TalentPoolProfiles.candidate_profile_id.is_not(None),
                        findable_by_employers(),
                    ),
                    sa.and_(
                        TalentPoolProfiles.candidate_profile_id.is_(None),
                        sa.or_(
                            owned_by(employer_id, organization_id),
                            admin_subq,
                        ),
                        ParsedCVSubmission.parse_status
                        == CVParsingStatus.COMPLETED.value,
                    ),
                )
            )
            .options(
                selectinload(TalentPoolProfiles.parsed_submission),
                selectinload(TalentPoolProfiles.candidate_profile).selectinload(
                    CandidateProfile.user
                ),
                selectinload(TalentPoolProfiles.candidate_profile).selectinload(
                    CandidateProfile.work_experiences
                ),
            )
        )

        if query_embedding is not None:
            stmt = stmt.where(TalentPoolProfiles.profile_embedding.is_not(None))
            stmt = stmt.order_by(distance.asc())
        else:
            stmt = stmt.order_by(TalentPoolProfiles.created_at.desc())

        stmt = stmt.limit(limit)
        result = await self._db.execute(stmt)

        if query_embedding is not None:
            return [(row[0], row[1]) for row in result.all()]
        return [(row, None) for row in result.scalars().all()]
