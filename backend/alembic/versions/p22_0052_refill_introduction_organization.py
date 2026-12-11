"""Fill the company of introductions and role notifications made since p22_0051

Revision ID: p22_0052
Revises: p22_0051

p22_0051 added ``organization_id`` to ``introduction_requests`` and ``role_notifications`` one
deploy before the code that stamps it on every new row. Rows made between those two deploys have
none yet; this fills them the same way. Until it runs, those rows count for their maker alone.

Data only, no schema change: one UPDATE per table, touching at most the rows made between two
deploys. Downgrade does nothing (the values are correct either way).
"""

from alembic import op

revision: str = "p22_0052"
down_revision: str | None = "p22_0051"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("introduction_requests", "role_notifications"):
        op.execute(
            f"""
            UPDATE {table} AS r
            SET organization_id = u.organization_id
            FROM users AS u
            WHERE u.id = r.employer_id
              AND u.role = 'EMPLOYER'
              AND u.organization_id IS NOT NULL
              AND r.organization_id IS NULL
            """
        )


def downgrade() -> None:
    pass
