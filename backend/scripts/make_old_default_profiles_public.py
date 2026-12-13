"""Make Public the profiles that are "Applied only" only because that was the old default.

Decision of 2026-12-13 in docs/08_DECISIONS.md: employers find a registered candidate by their
profile visibility (Public), no longer by the signup "CV sharing" box. Until 2026-10-26 every new
profile started as Applied only (migration p22_0031 changed the default for new profiles only), so
most profiles that are Applied only never chose it, and most of those people ticked the box ("I
consent to my CV and profile being shared with potential employers"). Without this they would
disappear from Talent Matches and Candidate Search when the visibility rule ships.

It moves to Public only a profile that is Applied only, whose candidate ticked the box, and that was
created before 2026-10-26. A profile made after that date chose Applied only itself and is left
alone, and so is every Private profile. Candidates can change it back on their profile page.

Run it BEFORE the visibility rule deploys, so nobody drops out of search in between. With the old
rule still live it changes nothing in search (the box still decides there); employers who are
shown these profiles see the name, as for every Public profile.

It makes no model call and costs nothing. Only rows that still match are changed, so it is safe to
run again (a second run reports 0). With --apply it prints the ids it changed: keep that output,
it is what an undo needs (set those ids back to APPLIED_ONLY).

It reports by default and CHANGES NOTHING. Run it from inside the API container, in module mode:

    # 1. see what would happen (changes nothing)
    docker compose -f docker-compose.prod.yml exec -T api python -m scripts.make_old_default_profiles_public

    # 2. do it (take a database backup first, see docs/postgres-backup-restore.md), keeping the ids
    docker compose -f docker-compose.prod.yml exec -T api python -m scripts.make_old_default_profiles_public --apply --yes | tee made_public_ids.txt
"""

import argparse
import asyncio
import sys
import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.core.model_registry  # noqa: F401 (registers every mapper before any query)
from app.core.config import settings
from app.modules.candidates.enums import VisibilityStatus
from app.modules.candidates.models import CandidateProfile

# The day new profiles started as Public (decision 34, migration p22_0031).
DEFAULT_CHANGED_AT = datetime(2026, 10, 26, tzinfo=UTC)


def _on_the_old_default():
    """SQL: Applied only, the box ticked, and created while Applied only was the default."""
    return (
        (CandidateProfile.visibility == VisibilityStatus.APPLIED_ONLY.value)
        & CandidateProfile.cv_sharing_consent.is_(True)
        & (CandidateProfile.created_at < DEFAULT_CHANGED_AT)
    )


async def make_public(session: AsyncSession, apply: bool) -> list[uuid.UUID] | int:
    """Dry run: how many profiles would change. Apply: change them and return their ids. The
    caller commits."""
    if not apply:
        return (
            await session.execute(
                select(func.count()).select_from(CandidateProfile).where(_on_the_old_default())
            )
        ).scalar_one()
    result = await session.execute(
        update(CandidateProfile)
        .where(_on_the_old_default())
        .values(visibility=VisibilityStatus.PUBLIC.value)
        .returning(CandidateProfile.id)
        .execution_options(synchronize_session=False)
    )
    return [row[0] for row in result]


async def run(apply: bool) -> int:
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with Session() as session:
            outcome = await make_public(session, apply)
            await session.commit()
    finally:
        await engine.dispose()
    if not apply:
        print("DRY RUN (changes nothing)")
        print(f"Profiles to make Public: {outcome}")
        print("\nNothing was changed. To do it: add --apply --yes (take a backup first).")
        return 0
    print("APPLIED")
    print(f"Profiles made Public: {len(outcome)}")
    print("Ids changed (keep these; an undo sets them back to APPLIED_ONLY):")
    for profile_id in outcome:
        print(profile_id)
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
