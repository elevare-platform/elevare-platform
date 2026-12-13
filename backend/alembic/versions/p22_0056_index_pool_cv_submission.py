"""Index a talent pool CV by its parsed submission (plan 16.2)

Revision ID: p22_0056
Revises: p22_0055

Talent Matches and Candidate Search now show one person once: an older copy of the same person
(the same email at the top of the CV) in the same pool is hidden behind the newest
(``talent_pool.repository.newest_copy_of_person``, decision of 2026-12-13). That check looks up,
for every CV it measures, the other pool CVs whose submission carries the same email, so it needs
to find a pool row by ``parsed_submission_id``, which had no index.

Safe on the live database: one plain index on a table of a few thousand rows (built in well under
a second; writes wait only for that). Nothing else changes. The code that uses it works without it,
only slower, so the seconds before this migration finishes are harmless.
"""

from alembic import op

revision: str = "p22_0056"
down_revision: str | None = "p22_0055"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_talent_pool_profiles_parsed_submission_id",
        "talent_pool_profiles",
        ["parsed_submission_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_talent_pool_profiles_parsed_submission_id", table_name="talent_pool_profiles"
    )
