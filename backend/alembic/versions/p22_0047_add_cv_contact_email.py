"""Add the email found in a CV, so the same person is recognised on every way in

Revision ID: p22_0047
Revises: p22_0046

``parsed_cv_submissions.contact_email``: the candidate's email as written in the CV, lower-cased, or
NULL when none was found. It is how a CV is matched to a registered candidate or to the same person's
earlier CV (docs/08_DECISIONS.md, "Duplicates are stopped per person, on every entry path"). Two
indexes: one on that column, and one on ``lower(users.email)`` so an account is found whatever the
case it was typed in.

Safe on the live database: one nullable column with no default (no rewrite of the table) and two
plain indexes on tables of a few thousand rows (each held for well under a second). Existing rows stay
NULL until ``scripts/backfill_cv_contact_email.py`` is run. This ships ALONE, before the code that
uses it, so the new code never meets a database without the column.
"""

import sqlalchemy as sa

from alembic import op

revision: str = "p22_0047"
down_revision: str | None = "p22_0046"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "parsed_cv_submissions",
        sa.Column("contact_email", sa.String(320), nullable=True),
    )
    op.create_index(
        "ix_parsed_cv_submissions_contact_email",
        "parsed_cv_submissions",
        ["contact_email"],
    )
    op.create_index("ix_users_email_lower", "users", [sa.text("lower(email)")])


def downgrade() -> None:
    op.drop_index("ix_users_email_lower", table_name="users")
    op.drop_index(
        "ix_parsed_cv_submissions_contact_email", table_name="parsed_cv_submissions"
    )
    op.drop_column("parsed_cv_submissions", "contact_email")
