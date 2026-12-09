"""Fill in the email of CVs saved before the email was kept, so the same person is recognised.

New CVs get ``parsed_cv_submissions.contact_email`` when they arrive (talent_pool/dedupe.py). Older
ones have it NULL, so a new CV of the same person would not be matched to them. This copies the
email the reading already found (``parsed_data -> email``) into the column, lower-cased, leaving out
addresses that are not one person's (template placeholders, shared office mailboxes). A CV that was
never read, or in which no email was found, stays NULL.

It makes no model call and costs nothing. It only fills empty values, never replaces one, so it is
safe to run again. It works in batches of 500 rows, each committed on its own.

It reports by default and CHANGES NOTHING. Run it from inside the API container, in module mode:

    # 1. see what would happen (changes nothing)
    docker compose -f docker-compose.prod.yml exec -T api python -m scripts.backfill_cv_contact_email

    # 2. do it (take a database backup first, see docs/postgres-backup-restore.md)
    docker compose -f docker-compose.prod.yml exec -T api python -m scripts.backfill_cv_contact_email --apply --yes
"""

import argparse
import asyncio
import sys
import uuid

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.core.model_registry  # noqa: F401 (registers every mapper before any query)
from app.core.config import settings
from app.modules.ai.models import ParsedCVSubmission
from app.modules.talent_pool.dedupe import normalise_email

BATCH = 500


async def backfill(session: AsyncSession, apply: bool) -> dict[str, int]:
    """Go through every CV with no email kept, in id order. Returns the counts."""
    counts = {"looked_at": 0, "filled": 0, "not_personal": 0, "no_email_found": 0}
    after = uuid.UUID(int=0)
    while True:
        rows = (
            await session.execute(
                select(ParsedCVSubmission.id, ParsedCVSubmission.parsed_data["email"].astext)
                .where(ParsedCVSubmission.contact_email.is_(None), ParsedCVSubmission.id > after)
                .order_by(ParsedCVSubmission.id)
                .limit(BATCH)
            )
        ).all()
        if not rows:
            return counts
        after = rows[-1][0]
        for submission_id, raw in rows:
            counts["looked_at"] += 1
            if not raw:
                counts["no_email_found"] += 1
                continue
            email = normalise_email(raw)
            if email is None:
                counts["not_personal"] += 1
                continue
            counts["filled"] += 1
            if apply:
                await session.execute(
                    update(ParsedCVSubmission)
                    .where(
                        ParsedCVSubmission.id == submission_id,
                        ParsedCVSubmission.contact_email.is_(None),
                    )
                    .values(contact_email=email)
                )
        if apply:
            await session.commit()


async def run(apply: bool) -> int:
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with Session() as session:
            counts = await backfill(session, apply)
    finally:
        await engine.dispose()
    print("APPLIED" if apply else "DRY RUN (changes nothing)")
    print(f"CVs with no email kept:              {counts['looked_at']}")
    print(f"  {'filled' if apply else 'to fill'}:                          {counts['filled']}")
    print(f"  email not one person's, left empty: {counts['not_personal']}")
    print(f"  no email found by the reading:      {counts['no_email_found']}")
    if not apply:
        print("\nNothing was changed. To do it: add --apply --yes (take a backup first).")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="really do it (default: report only)")
    parser.add_argument("--yes", action="store_true", help="confirm --apply")
    args = parser.parse_args(argv)
    if args.apply and not args.yes:
        print("--apply changes data. Add --yes to confirm (and take a backup first).")
        return 2
    return asyncio.run(run(args.apply))


if __name__ == "__main__":
    sys.exit(main())
