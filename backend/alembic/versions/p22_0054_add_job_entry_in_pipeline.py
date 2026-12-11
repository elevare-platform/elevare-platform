"""Whether a pool CV's per-job entry is in that job's pipeline (plan 5B, deploy 2 groundwork)

Revision ID: p22_0054
Revises: p22_0053

``talent_pool_job_entries.in_pipeline``: true when the CV is in the job's pipeline (uploaded or
shortlisted for it, attached to it); false when the entry only holds a score for a job the CV is
not on (Talent Matches "score this profile"). Decision of 2026-12-11 in docs/08_DECISIONS.md
("5B deploy 2 shape").

Every entry written so far is for the job the CV is on, so the default, true, is right for all
of them, and the code running when this ships writes no value for it (the default fills it).

Safe on the live database: on Postgres 11+ a NOT NULL column with a constant default is added
without rewriting the table (and the table is small). Ships ALONE, before the code that maps it.
"""

import sqlalchemy as sa

from alembic import op

revision: str = "p22_0054"
down_revision: str | None = "p22_0053"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "talent_pool_job_entries",
        sa.Column("in_pipeline", sa.Boolean, nullable=False, server_default=sa.true()),
    )


def downgrade() -> None:
    op.drop_column("talent_pool_job_entries", "in_pipeline")
