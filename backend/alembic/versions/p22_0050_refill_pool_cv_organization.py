"""Fill the company of talent pool CVs added since p22_0049

Revision ID: p22_0050
Revises: p22_0049

p22_0049 added ``talent_pool_profiles.organization_id`` and filled it, one deploy before the code
that stamps it on every new CV. CVs uploaded between those two deploys have none yet; this fills
them the same way (from the uploading employer's current company). Until it runs, those CVs
behave as before for their uploader (an unstamped CV belongs to whoever uploaded it).

Data only, no schema change: one UPDATE touching at most the CVs uploaded between two deploys.
Downgrade does nothing (the values are correct either way).
"""

from alembic import op

revision: str = "p22_0050"
down_revision: str | None = "p22_0049"
branch_labels = None
depends_on = None


def upgrade() -> None:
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
    pass
