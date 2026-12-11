"""Record which company an introduction request and a role notification belong to

Revision ID: p22_0051
Revises: p22_0050

``introduction_requests.organization_id`` and ``role_notifications.organization_id``: the company
of the employer who asked for the introduction or sent the notification. Same reason as
``talent_pool_profiles.organization_id`` (p22_0049): removing a member clears
``users.organization_id``, so without this an introduction the company paid for, and that the
candidate accepted, stops counting for the company when the member who asked leaves, and a
candidate could be told about the same role again (docs/08_DECISIONS.md, "D2 extended to talent
pool CVs and introductions", known limit 1).

Filled here from each requester's current company (employers only). Rows of members removed
BEFORE this ran cannot be recovered and stay NULL; they keep counting for the requester alone.

Safe on the live database: nullable columns with no default (no table rewrite), a foreign key
and an index on each of two small tables, and one UPDATE of each. Ships ALONE, before the code
that maps the columns; rows added between this and that code are filled again by its migration.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "p22_0051"
down_revision: str | None = "p22_0050"
branch_labels = None
depends_on = None

TABLES = ("introduction_requests", "role_notifications")


def upgrade() -> None:
    for table in TABLES:
        op.add_column(
            table,
            sa.Column(
                "organization_id",
                postgresql.UUID(as_uuid=True),
                sa.ForeignKey(
                    "organizations.id",
                    ondelete="SET NULL",
                    name=f"fk_{table}_organization_id",
                ),
                nullable=True,
            ),
        )
        op.create_index(f"ix_{table}_organization_id", table, ["organization_id"])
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
    for table in TABLES:
        op.drop_index(f"ix_{table}_organization_id", table_name=table)
        op.drop_constraint(f"fk_{table}_organization_id", table, type_="foreignkey")
        op.drop_column(table, "organization_id")
