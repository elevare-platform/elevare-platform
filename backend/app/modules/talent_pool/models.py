"""SQLAlchemy ORM model for talent pool profiles."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import TYPE_CHECKING

import sqlalchemy as sa
from pgvector.sqlalchemy import Vector
from sqlalchemy import UUID, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.core.database import BaseModel
from app.modules.talent_pool.enums import SourceType, TalentPoolStatus

if TYPE_CHECKING:
    from app.modules.ai.models import ParsedCVSubmission
    from app.modules.applications.models import Application
    from app.modules.candidates.models import CandidateProfile
    from app.modules.introductions.models import IntroductionRequest
    from app.modules.jobs.models import Job
    from app.modules.notifications.models import MatchNotification
    from app.modules.users.models import User


class TalentPoolProfiles(BaseModel):
    """A talent pipeline entry — either a sourced external CV or a self-registered candidate."""

    __tablename__ = "talent_pool_profiles"

    parsed_submission_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("parsed_cv_submissions.id", ondelete="CASCADE"),
        nullable=True,  # null for self-registered candidates who have no CV submission
        index=True,  # migration p22_0056: finding the other copies of the same person
    )
    # Links self-registered candidates back to their structured profile
    # Unique — one pool entry per candidate profile, ever
    candidate_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("candidate_profile.id", ondelete="CASCADE"),
        nullable=True,
        unique=True,
    )
    source: Mapped[str] = mapped_column(
        String(
            20
        ),  # stored as plain string — enum used only for Python-side validation
        nullable=False,
        index=True,
        default=SourceType.OTHER.value,
        server_default=SourceType.OTHER.value,
    )
    source_note: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    override_email: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
    )
    # The name an employer typed in when the name read from the CV is wrong. Shown in place of
    # the CV's name for a sourced candidate (a self-registered one has a real account name).
    override_name: Mapped[str | None] = mapped_column(
        String(200),
        nullable=True,
    )
    sourced_for_job_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("jobs.id", ondelete="SET NULL"),
        nullable=True,
    )
    added_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=False,
    )
    # The company the CV belongs to: the uploading employer's company, stamped when the row is
    # made (app.core.ownership.pool_cv_company). NULL for Elevare's CVs and candidates' own rows,
    # and for CVs whose uploader was removed from their company before this column existed.
    # A CV with a company belongs to that company only, and stays with it when the member who
    # uploaded it leaves (docs/08_DECISIONS.md, 2026-12-10, D2 extended to talent pool CVs).
    organization_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    # The candidate account this CV is (an imported copy of someone who signed up later, matched
    # on their verified account email; talent_pool/person_links.py). A linked copy is hidden from
    # Talent Matches, Candidate Search, the shortlist and employers' pool browsing, and is offered
    # to the candidate to add to their CVs. It stays in any job pipeline it is already in.
    # Decision of 2026-12-11 in docs/08_DECISIONS.md.
    linked_candidate_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("candidate_profile.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    linked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # When the candidate added this CV to their own CVs or said no; NULL while the offer is open.
    offer_answered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    status: Mapped[str] = mapped_column(
        String(
            20
        ),  # stored as plain string — enum used only for Python-side validation
        nullable=False,
        index=True,
        default=TalentPoolStatus.NEW.value,
        server_default=TalentPoolStatus.NEW.value,
    )
    # unique=True enforces one talent pool profile → one application, ever
    promoted_application_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("applications.id", ondelete="SET NULL"),
        nullable=True,
        unique=True,
    )
    promoted_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )
    # tracks when the most recent invite was sent during promotion flow
    last_invite_sent_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    ai_score: Mapped[int | None] = mapped_column(
        Integer,
        nullable=True,
    )
    ai_strengths: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    ai_weaknesses: Mapped[dict | None] = mapped_column(
        JSONB,
        nullable=True,
    )
    ai_fit_summary: Mapped[str | None] = mapped_column(
        Text,
        nullable=True,
    )
    ai_score_job_hash: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
    )
    ai_score_cv_hash: Mapped[str | None] = mapped_column(
        String(64),
        nullable=True,
    )
    # Why there is no score: "CV_UNREADABLE" (nothing could be read from the CV, so
    # no scoring was attempted) or "SCORING_FAILED" (the scoring call failed and can
    # be tried again). NULL means nothing is wrong. See ai/scoring_outcome.py.
    ai_score_failure: Mapped[str | None] = mapped_column(
        String(30),
        nullable=True,
    )
    ai_score_computed_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True),
        nullable=True,
    )

    # Embedding columns — generated from parsed CV data
    profile_embedding: Mapped[list[float] | None] = mapped_column(
        Vector(1536), nullable=True
    )
    embedding_source_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    embedding_generated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    embedding_source_updated_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # Relationships
    parsed_submission: Mapped[ParsedCVSubmission | None] = relationship(
        "ParsedCVSubmission",
        back_populates="talent_pool_profile",
    )
    candidate_profile: Mapped[CandidateProfile | None] = relationship(
        "CandidateProfile",
        foreign_keys=[candidate_profile_id],
        back_populates="talent_pool_profile",
    )
    sourced_for_job: Mapped[Job] = relationship(
        "Job",
        foreign_keys=[sourced_for_job_id],
        back_populates="talent_pool_job",
    )
    promoted_application: Mapped[Application] = relationship(
        "Application",
        foreign_keys=[promoted_application_id],
        back_populates="promoted_talent_pool_application",
    )
    added_by_user: Mapped[User] = relationship(
        "User",
        foreign_keys=[added_by],
        back_populates="talent_pool_added_by",
    )

    introduction_requests: Mapped[list[IntroductionRequest]] = relationship(
        "IntroductionRequest",
        back_populates="talent_pool_profile",
    )
    match_notifications: Mapped[list[MatchNotification]] = relationship(
        "MatchNotification",
        back_populates="talent_pool_profile",
    )


class JobShortlistRun(BaseModel):
    """One "Shortlist from pool" on a job: the CVs in the pool closest to the job are scored and
    those at the cut-off or above join its pipeline (``talent_pool/shortlist.py``).

    At most one run per job is queued or running at a time: a partial unique index, so two
    clicks at the same moment cannot start two paid runs. ``last_progress_at`` moves with
    every CV; a run that has not moved for a while is taken as dead (its worker was restarted)
    and no longer blocks a new one."""

    __tablename__ = "job_shortlist_runs"
    __table_args__ = (
        sa.Index(
            "uq_job_shortlist_runs_one_active_per_job",
            "job_id",
            unique=True,
            postgresql_where=sa.text("status IN ('queued', 'running')"),
        ),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False, index=True
    )
    started_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # "own": the job's company's own uploads; "all": also Elevare's pool (an admin's run).
    scope: Mapped[str] = mapped_column(String(10), nullable=False)
    # queued | running | completed | failed | abandoned
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="queued")
    requested: Mapped[int] = mapped_column(Integer, nullable=False)
    total: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    added: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    below_cutoff: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    skipped: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    could_not_score: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_progress_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class JobShortlistResult(BaseModel):
    """What a shortlist did with one CV for one job. One row per (job, CV), so "score the next
    50" leaves out everyone already looked at and nobody is paid for twice; only
    ``could_not_score`` is looked at again."""

    __tablename__ = "job_shortlist_results"
    __table_args__ = (
        sa.UniqueConstraint(
            "job_id", "talent_pool_profile_id", name="uq_job_shortlist_results_job_profile"
        ),
    )

    run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("job_shortlist_runs.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False
    )
    # The pool CV that was looked at.
    talent_pool_profile_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("talent_pool_profiles.id", ondelete="CASCADE"),
        nullable=False,
    )
    # The pipeline entry it became, when it was added (the same row, or its copy for this job).
    added_profile_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("talent_pool_profiles.id", ondelete="SET NULL"),
        nullable=True,
    )
    match_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # pending | added | below_cutoff | already_applied | registered | could_not_score
    outcome: Mapped[str] = mapped_column(String(20), nullable=False, default="pending")
    reason: Mapped[str | None] = mapped_column(String(30), nullable=True)


class TalentPoolJobEntry(BaseModel):
    """A pool CV on one job: that job's score and the CV's pipeline status for that job (plan
    5B, migration p22_0053). Today a CV has one score slot and one status slot, so one job's
    overwrote another's.

    Step 2 (now): the job screens read the entries (see ``talent_pool.job_entries``); the old
    score columns on the CV are still written for its own job, step 3 drops them. "Promoted"
    and the CV-wide "removed from the pool" stay on the CV."""

    __tablename__ = "talent_pool_job_entries"
    __table_args__ = (
        sa.UniqueConstraint(
            "job_id", "talent_pool_profile_id", name="uq_talent_pool_job_entries_job_profile"
        ),
        sa.Index("ix_talent_pool_job_entries_job_id_ai_score", "job_id", "ai_score"),
    )

    job_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("jobs.id", ondelete="CASCADE"), nullable=False
    )
    talent_pool_profile_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("talent_pool_profiles.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    # Who put the CV on the job; NULL when not known (copied from before this table).
    added_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    # In the job's pipeline (the CV is on the job), or only the CV's score for a job it is not
    # on (Talent Matches), which the pipeline does not list. Migration p22_0054.
    in_pipeline: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=True, server_default=sa.true()
    )
    # new | shortlisted | archived, for this job.
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default=TalentPoolStatus.NEW.value,
        server_default=TalentPoolStatus.NEW.value,
    )
    # The job's score: same meaning as the columns of the same name on TalentPoolProfiles.
    ai_score: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ai_strengths: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    ai_weaknesses: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    ai_fit_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    ai_score_job_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ai_score_cv_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ai_score_failure: Mapped[str | None] = mapped_column(String(30), nullable=True)
    ai_score_computed_at: Mapped[datetime | None] = mapped_column(
        sa.DateTime(timezone=True), nullable=True
    )
