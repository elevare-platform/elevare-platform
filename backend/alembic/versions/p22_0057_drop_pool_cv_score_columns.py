"""Drop the old score columns from talent pool CVs (plan 5B step 3, second deploy)

Revision ID: p22_0057
Revises: p22_0056

A pool CV's score belongs to one job and is kept in ``talent_pool_job_entries`` (p22_0053). The
release before this one stopped reading and writing the CV's own score columns, so no running code
uses them. It must be live before this runs.

Permanent: scores that exist only in these columns are lost (checked on production 2026-12-15:
1203 old scores, of which 771 have a score on a job entry, 291 are for CVs on no job and 141 were
for another job or an earlier version of the CV's job; no screen shows them). ``downgrade`` brings
the columns back empty.

Safe on the live database: dropping a column does not rewrite the table, so it is instant, but it
needs the table to itself for that moment. If a long query holds the table, this gives up after 10
seconds instead of making every other request wait behind it; nothing is changed then, the site
keeps working, and the deploy can be run again.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "p22_0057"
down_revision: str | None = "p22_0056"
branch_labels = None
depends_on = None

TABLE = "talent_pool_profiles"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '10s'")
    op.drop_column(TABLE, "ai_score")
    op.drop_column(TABLE, "ai_strengths")
    op.drop_column(TABLE, "ai_weaknesses")
    op.drop_column(TABLE, "ai_fit_summary")
    op.drop_column(TABLE, "ai_score_job_hash")
    op.drop_column(TABLE, "ai_score_cv_hash")
    op.drop_column(TABLE, "ai_score_failure")
    op.drop_column(TABLE, "ai_score_computed_at")


def downgrade() -> None:
    op.add_column(TABLE, sa.Column("ai_score", sa.Integer, nullable=True))
    op.add_column(TABLE, sa.Column("ai_strengths", postgresql.JSONB, nullable=True))
    op.add_column(TABLE, sa.Column("ai_weaknesses", postgresql.JSONB, nullable=True))
    op.add_column(TABLE, sa.Column("ai_fit_summary", sa.Text, nullable=True))
    op.add_column(TABLE, sa.Column("ai_score_job_hash", sa.String(64), nullable=True))
    op.add_column(TABLE, sa.Column("ai_score_cv_hash", sa.String(64), nullable=True))
    op.add_column(TABLE, sa.Column("ai_score_failure", sa.String(30), nullable=True))
    op.add_column(
        TABLE, sa.Column("ai_score_computed_at", sa.DateTime(timezone=True), nullable=True)
    )
