"""Link the CVs Elevare holds of people who already have a candidate account (plan 16.1).

Since 2026-12-11 a CV in Elevare's shared pool (mail import, admin upload) whose email is a
candidate's verified account email is linked to that candidate when they verify their email
(talent_pool/person_links.py, decision of 2026-12-11 in docs/08_DECISIONS.md). This does the same
for the accounts verified before that: the copies are linked, which hides them from Talent Matches,
Candidate Search, the shortlist and employers' pool browsing; a copy already in a job's pipeline
stays there. Each candidate is then offered the copies the next time they sign in.

Nothing is deleted. It makes no model call and costs nothing. Linking only fills empty links, so it
is safe to run again. It works one candidate at a time, each committed on its own.

It reports by default and CHANGES NOTHING. Run it from inside the API container, in module mode:

    # 1. see what would happen (changes nothing)
    docker compose -f docker-compose.prod.yml exec -T api python -m scripts.link_registered_candidates

    # 2. do it (take a database backup first, see docs/postgres-backup-restore.md)
    docker compose -f docker-compose.prod.yml exec -T api python -m scripts.link_registered_candidates --apply --yes
"""

import argparse
import asyncio
import sys
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.core.model_registry  # noqa: F401 (registers every mapper before any query)
from app.core.config import settings
from app.modules.ai.models import ParsedCVSubmission
from app.modules.candidates.models import CandidateProfile
from app.modules.talent_pool.dedupe import normalise_email
from app.modules.talent_pool.models import TalentPoolProfiles
from app.modules.talent_pool.person_links import in_shared_pool, link_for_candidate
from app.modules.users.enums import AccountStatus, UserRole
from app.modules.users.models import User

BATCH = 500


async def _copies_to_link(session: AsyncSession, email: str) -> int:
    """How many unlinked shared-pool copies carry this email (what ``link_for_candidate`` would
    link)."""
    copies = select(ParsedCVSubmission.id).where(ParsedCVSubmission.contact_email == email)
    return (
        await session.execute(
            select(func.count())
            .select_from(TalentPoolProfiles)
            .where(
                TalentPoolProfiles.linked_candidate_profile_id.is_(None),
                TalentPoolProfiles.parsed_submission_id.in_(copies),
                in_shared_pool(),
            )
        )
    ).scalar_one()


async def link_all(session: AsyncSession, apply: bool) -> dict[str, int]:
    """Go through every verified, active candidate with a profile, in user id order."""
    counts = {"candidates": 0, "candidates_with_copies": 0, "copies": 0}
    after = uuid.UUID(int=0)
    while True:
        rows = (
            await session.execute(
                select(User, CandidateProfile.id)
                .join(CandidateProfile, CandidateProfile.user_id == User.id)
                .where(
                    User.role == UserRole.CANDIDATE.value,
                    User.email_verified.is_(True),
                    User.account_status == AccountStatus.ACTIVE.value,
                    User.id > after,
                )
                .order_by(User.id)
                .limit(BATCH)
            )
        ).all()
        if not rows:
            return counts
        after = rows[-1][0].id
        for user, profile_id in rows:
            counts["candidates"] += 1
            email = normalise_email(user.email)
            if email is None:
                continue
            if apply:
                linked = await link_for_candidate(session, user, profile_id)
                await session.commit()
            else:
                linked = await _copies_to_link(session, email)
            if linked:
                counts["candidates_with_copies"] += 1
                counts["copies"] += linked


async def run(apply: bool) -> int:
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with Session() as session:
            counts = await link_all(session, apply)
    finally:
        await engine.dispose()
    print("APPLIED" if apply else "DRY RUN (changes nothing)")
    print(f"Verified candidates looked at:       {counts['candidates']}")
    print(f"  with CVs of theirs in Elevare's pool: {counts['candidates_with_copies']}")
    print(f"  CVs {'linked' if apply else 'to link'}:                       {counts['copies']}")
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
