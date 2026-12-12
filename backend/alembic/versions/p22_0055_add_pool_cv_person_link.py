"""Link a talent pool CV to the candidate account of the same person (plan 16.1)

Revision ID: p22_0055
Revises: p22_0054

A CV imported into Elevare's shared pool (mail import, admin upload) can be of someone who later
signs up. Decision of 2026-12-11 in docs/08_DECISIONS.md ("A CV we already hold of someone who
signs up is offered to them, then linked"): the copy is linked to their account, hidden from
Talent Matches, Candidate Search and new shortlists, and offered to them to add to their CVs.

- ``linked_candidate_profile_id``: the candidate this CV is (matched on their verified account
  email). NULL for every row until the code that links them ships.
- ``linked_at``: when it was linked.
- ``offer_answered_at``: when the candidate added it to their CVs or said no; NULL while the
  offer is still open.

Safe on the live database: three nullable columns with no default (no table rewrite), a foreign
key and an index on a table of a few thousand rows; nothing is filled here. Ships ALONE, before
the code that maps the columns, so that code never meets a database without them.
"""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "p22_0055"
down_revision: str | None = "p22_0054"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "talent_pool_profiles",
        sa.Column(
            "linked_candidate_profile_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey(
                "candidate_profile.id",
                ondelete="SET NULL",
                name="fk_talent_pool_profiles_linked_candidate_profile_id",
            ),
            nullable=True,
        ),
    )
    op.add_column(
        "talent_pool_profiles",
        sa.Column("linked_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "talent_pool_profiles",
        sa.Column("offer_answered_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index(
        "ix_talent_pool_profiles_linked_candidate_profile_id",
        "talent_pool_profiles",
        ["linked_candidate_profile_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_talent_pool_profiles_linked_candidate_profile_id",
        table_name="talent_pool_profiles",
    )
    op.drop_column("talent_pool_profiles", "offer_answered_at")
    op.drop_column("talent_pool_profiles", "linked_at")
    op.drop_column("talent_pool_profiles", "linked_candidate_profile_id")
