"""Record which company a talent pool CV belongs to

Revision ID: p22_0049
Revises: p22_0048

``talent_pool_profiles.organization_id``: the company of the employer who uploaded the CV, NULL
for Elevare's own CVs (admins have no company) and for candidates' own rows. Decision of
2026-12-10 (docs/08_DECISIONS.md, "D2 extended to talent pool CVs and introductions"): a CV
belongs to the company, every member sees it, and it STAYS with the company when the member who
uploaded it is removed (removal clears ``users.organization_id``, so the uploader's company
cannot be read from the user afterwards).

Filled here from each uploader's current company, for employers only: a user whose role was
corrected from employer to admin can keep a company, and Elevare's CVs must not become that
company's. CVs of members removed BEFORE this ran cannot
be recovered and stay NULL (they were already invisible to the company).

Safe on the live database: a nullable column with no default (no table rewrite), a foreign key
and an index on a table of a few thousand rows, and one UPDATE of those rows (well under a
second). Ships ALONE, before the code that maps the column, so that code never meets a database
without it. Rows added between this and that code are filled again by that code's migration.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "p22_0049"
down_revision: str | None = "p22_0048"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "talent_pool_profiles",
        sa.Column(
            "organization_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "organizations.id",
                ondelete="SET NULL",
                name="fk_talent_pool_profiles_organization_id",
            ),
            nullable=True,
        ),
    )
    op.create_index(
        "ix_talent_pool_profiles_organization_id",
        "talent_pool_profiles",
        ["organization_id"],
    )
    op.execute(
        """
        UPDATE talent_pool_profiles AS p
        SET organization_id = u.organization_id
        FROM users AS u
        WHERE u.id = p.added_by
          AND u.role = 'EMPLOYER'
          AND u.organization_id IS NOT NULL
          AND p.organization_id IS NULL
        """
    )


def downgrade() -> None:
    op.drop_index("ix_talent_pool_profiles_organization_id", table_name="talent_pool_profiles")
    op.drop_constraint(
        "fk_talent_pool_profiles_organization_id", "talent_pool_profiles", type_="foreignkey"
    )
    op.drop_column("talent_pool_profiles", "organization_id")
