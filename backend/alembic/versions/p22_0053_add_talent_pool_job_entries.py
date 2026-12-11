"""A talent pool CV's score and pipeline status per job (plan 5B)

Revision ID: p22_0053
Revises: p22_0052

``talent_pool_job_entries``: one row per (job, pool CV) the CV is on, holding that job's score
and the CV's pipeline status for that job. Today a pool CV has one score slot and one status
slot, so a score or status for one job overwrites another's (docs/08_DECISIONS.md, 2026-12-10,
"A candidate's score AND pipeline status are kept per job"; option (a): one pool row per CV and
one entry per job it is on). "Promoted" stays on the CV: a CV becomes at most one application.

Rolled out expand/contract:
  1a. THIS: the empty table. No code reads or writes it yet, so it ships alone safely.
  1b. Every writer also writes here; a script copies today's scores that were computed for the
      CV's own job (ai_score_job_hash matching the job's current inputs), plus the status.
  2.  Every reader switches here; membership of a job moves here.
  3.  The old columns on talent_pool_profiles are dropped.

Safe on the live database: a new empty table and its indexes; nothing else is touched.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "p22_0053"
down_revision: str | None = "p22_0052"
branch_labels = None
depends_on = None

TABLE = "talent_pool_job_entries"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.Column(
            "job_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "talent_pool_profile_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("talent_pool_profiles.id", ondelete="CASCADE"),
            nullable=False,
        ),
        # Who put the CV on the job (an upload for it, a shortlist, an attach); NULL when not
        # known (rows copied from before this table) or the user was deleted.
        sa.Column(
            "added_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        # new / shortlisted / archived for this job (talent_pool.enums.TalentPoolStatus).
        sa.Column("status", sa.String(20), nullable=False, server_default="new"),
        # The job's score, same meaning as the columns of the same name on
        # talent_pool_profiles and applications (ai/scoring_outcome.py).
        sa.Column("ai_score", sa.Integer, nullable=True),
        sa.Column("ai_strengths", postgresql.JSONB, nullable=True),
        sa.Column("ai_weaknesses", postgresql.JSONB, nullable=True),
        sa.Column("ai_fit_summary", sa.Text, nullable=True),
        sa.Column("ai_score_job_hash", sa.String(64), nullable=True),
        sa.Column("ai_score_cv_hash", sa.String(64), nullable=True),
        sa.Column("ai_score_failure", sa.String(30), nullable=True),
        sa.Column("ai_score_computed_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "job_id", "talent_pool_profile_id", name="uq_talent_pool_job_entries_job_profile"
        ),
    )
    # The unique constraint's index serves "this job's entries"; these serve "this CV's jobs"
    # and a job's pipeline sorted by score.
    op.create_index(
        "ix_talent_pool_job_entries_talent_pool_profile_id", TABLE, ["talent_pool_profile_id"]
    )
    op.create_index("ix_talent_pool_job_entries_job_id_ai_score", TABLE, ["job_id", "ai_score"])


def downgrade() -> None:
    op.drop_index("ix_talent_pool_job_entries_job_id_ai_score", table_name=TABLE)
    op.drop_index("ix_talent_pool_job_entries_talent_pool_profile_id", table_name=TABLE)
    op.drop_table(TABLE)
