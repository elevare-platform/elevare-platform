"""Add the tables behind "Shortlist from pool" on a job

Revision ID: p22_0048
Revises: p22_0047

``job_shortlist_runs``: one row per shortlist on a job (its progress and counts). A partial unique
index allows at most one queued or running run per job, so two clicks cannot start two paid runs.
``job_shortlist_results``: what the shortlist did with each CV for that job (added, below the
cut-off, already applied, could not be scored), one row per (job, CV), so a later run never pays
for the same CV again. See docs/08_DECISIONS.md, "Mailbox fills the pool; jobs are shortlisted
from the pool".

Safe on the live database: two new, empty tables; no existing table is changed. No existing code
reads them, so it does not matter whether this finishes before or after the new containers start.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "p22_0048"
down_revision: str | None = "p22_0047"
branch_labels = None
depends_on = None


def _audit_columns() -> list[sa.Column]:
    return [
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
    ]


def upgrade() -> None:
    op.create_table(
        "job_shortlist_runs",
        *_audit_columns(),
        sa.Column(
            "job_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("jobs.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "started_by",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("scope", sa.String(10), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("requested", sa.Integer, nullable=False),
        sa.Column("total", sa.Integer, nullable=False, server_default="0"),
        sa.Column("added", sa.Integer, nullable=False, server_default="0"),
        sa.Column("below_cutoff", sa.Integer, nullable=False, server_default="0"),
        sa.Column("skipped", sa.Integer, nullable=False, server_default="0"),
        sa.Column("could_not_score", sa.Integer, nullable=False, server_default="0"),
        sa.Column("error", sa.Text, nullable=True),
        sa.Column("last_progress_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_job_shortlist_runs_job_id", "job_shortlist_runs", ["job_id"])
    op.create_index(
        "uq_job_shortlist_runs_one_active_per_job",
        "job_shortlist_runs",
        ["job_id"],
        unique=True,
        postgresql_where=sa.text("status IN ('queued', 'running')"),
    )

    op.create_table(
        "job_shortlist_results",
        *_audit_columns(),
        sa.Column(
            "run_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("job_shortlist_runs.id", ondelete="CASCADE"),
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
        sa.Column(
            "added_profile_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("talent_pool_profiles.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("match_score", sa.Integer, nullable=True),
        sa.Column("score", sa.Integer, nullable=True),
        sa.Column("outcome", sa.String(20), nullable=False),
        sa.Column("reason", sa.String(30), nullable=True),
        sa.UniqueConstraint(
            "job_id", "talent_pool_profile_id", name="uq_job_shortlist_results_job_profile"
        ),
    )
    op.create_index("ix_job_shortlist_results_run_id", "job_shortlist_results", ["run_id"])


def downgrade() -> None:
    op.drop_index("ix_job_shortlist_results_run_id", table_name="job_shortlist_results")
    op.drop_table("job_shortlist_results")
    op.drop_index("uq_job_shortlist_runs_one_active_per_job", table_name="job_shortlist_runs")
    op.drop_index("ix_job_shortlist_runs_job_id", table_name="job_shortlist_runs")
    op.drop_table("job_shortlist_runs")
