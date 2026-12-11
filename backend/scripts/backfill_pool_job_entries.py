"""Copy each pool CV's status and score into its entry for the job it is on (plan 5B, step 1b).

``talent_pool_job_entries`` (migration p22_0053) holds a pool CV's score and pipeline status per
job. Since step 1b every change is written there too (``talent_pool/job_entries.py``); this fills
it for the CVs that were on a job before that. For each pool CV with a job
(``sourced_for_job_id``) and no entry for it yet:

* the status is copied when it is a per-job one (new, shortlisted, archived); promoted ones stay
  on the CV and the entry gets "new";
* the score is copied ONLY when it was computed for that job as it is now (``ai_score_job_hash``
  equals the job's current scoring hash). A score computed for another job, or for the job
  before it was edited, is left out: the entry starts unscored and a rescore fills it.

It makes no model call and costs nothing. It never changes an entry that exists (one written by
the new code is newer), so it is safe to run again, and safe while the site is in use. It works
in batches of 500 CVs, each committed on its own.

It reports by default and CHANGES NOTHING. Run it from inside the API container, in module mode:

    # 1. see what would happen (changes nothing)
    docker compose -f docker-compose.prod.yml exec -T api python -m scripts.backfill_pool_job_entries

    # 2. do it (take a database backup first, see docs/postgres-backup-restore.md)
    docker compose -f docker-compose.prod.yml exec -T api python -m scripts.backfill_pool_job_entries --apply --yes
"""

import argparse
import asyncio
import sys
import uuid

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.core.model_registry  # noqa: F401 (registers every mapper before any query)
from app.core.config import settings
from app.modules.ai.tasks import job_scoring_hash
from app.modules.jobs.models import Job
from app.modules.talent_pool.job_entries import PER_JOB_STATUSES, SCORE_FIELDS
from app.modules.talent_pool.models import TalentPoolJobEntry, TalentPoolProfiles

BATCH = 500


async def backfill(session: AsyncSession, apply: bool) -> dict[str, int]:
    """Go through every pool CV on a job, in id order. Returns the counts."""
    counts = {
        "looked_at": 0,
        "already_there": 0,
        "made": 0,
        "with_score": 0,
        "score_for_another_job": 0,
        "no_score": 0,
    }
    job_hashes: dict[uuid.UUID, str] = {}
    after = uuid.UUID(int=0)
    while True:
        profiles = (
            (
                await session.execute(
                    select(TalentPoolProfiles)
                    .where(
                        TalentPoolProfiles.sourced_for_job_id.is_not(None),
                        TalentPoolProfiles.id > after,
                    )
                    .order_by(TalentPoolProfiles.id)
                    .limit(BATCH)
                )
            )
            .scalars()
            .all()
        )
        if not profiles:
            return counts
        after = profiles[-1].id

        existing = set(
            (
                await session.execute(
                    select(
                        TalentPoolJobEntry.talent_pool_profile_id, TalentPoolJobEntry.job_id
                    ).where(
                        TalentPoolJobEntry.talent_pool_profile_id.in_([p.id for p in profiles])
                    )
                )
            ).tuples()
        )
        missing_jobs = {p.sourced_for_job_id for p in profiles} - job_hashes.keys()
        if missing_jobs:
            for job in (
                await session.execute(select(Job).where(Job.id.in_(missing_jobs)))
            ).scalars():
                job_hashes[job.id] = job_scoring_hash(job)

        for profile in profiles:
            counts["looked_at"] += 1
            if (profile.id, profile.sourced_for_job_id) in existing:
                counts["already_there"] += 1
                continue
            values: dict = {}
            if profile.status in PER_JOB_STATUSES:
                values["status"] = profile.status
            if profile.ai_score_job_hash is None:
                counts["no_score"] += 1
            elif profile.ai_score_job_hash == job_hashes.get(profile.sourced_for_job_id):
                values.update({field: getattr(profile, field) for field in SCORE_FIELDS})
                counts["with_score"] += 1
            else:
                counts["score_for_another_job"] += 1
            counts["made"] += 1
            if apply:
                await session.execute(
                    insert(TalentPoolJobEntry)
                    .values(
                        id=uuid.uuid4(),
                        job_id=profile.sourced_for_job_id,
                        talent_pool_profile_id=profile.id,
                        **values,
                    )
                    .on_conflict_do_nothing(constraint="uq_talent_pool_job_entries_job_profile")
                )
        if apply:
            await session.commit()
        session.expunge_all()  # keep memory flat over thousands of CVs


async def run(apply: bool) -> int:
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with Session() as session:
            counts = await backfill(session, apply)
    finally:
        await engine.dispose()
    print("APPLIED" if apply else "DRY RUN (changes nothing)")
    print(f"Pool CVs on a job:                        {counts['looked_at']}")
    print(f"  entry already there (left alone):       {counts['already_there']}")
    print(f"  entries {'made' if apply else 'to make'}:                         {counts['made']}")
    print(f"    with this job's score:                {counts['with_score']}")
    print(f"    score was for another job, left out:  {counts['score_for_another_job']}")
    print(f"    no score yet:                         {counts['no_score']}")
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
