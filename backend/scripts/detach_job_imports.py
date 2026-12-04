"""Take mail-imported CVs that were wrongly put on a job back off it, keeping the good ones.

Written for the Zoho import of 2026-12-03, which put about 1,800 CVs from the whole mailbox on one
job (Junior Quantity Surveyor) and scored them against it. Nothing is deleted.

For every profile from the given source (default ``zoho_import``) on the given job:
  * KEPT on the job when its score is at least ``--min-score`` (default 70), or when someone has
    acted on it: its pipeline status is no longer ``new``, it was promoted to an application, or
    it has an introduction request, a saved-candidate row, an interview list entry, an interview
    or a role notification. An employer only opening the CV does not count.
  * DETACHED otherwise: ``sourced_for_job_id`` becomes NULL and its score for that job is cleared
    (score, strengths, weaknesses, summary, both score hashes, failure reason, scored-at), so that
    score never shows anywhere as if it described the person in general. The CV stays in the
    talent pool, with its parse and its embedding, ready to be matched to any job.

It reports by default and CHANGES NOTHING. A dry run runs the real statements and rolls them back.
A real run first writes every detached profile's old values to a JSON file, so it can be undone
with ``--restore``.

Run it from inside the API container, in module mode (the working directory there is /app):

    # 1. see what would happen (changes nothing)
    docker compose -f docker-compose.prod.yml exec -T api python -m scripts.detach_job_imports --job-id <JOB_UUID>

    # 2. do it (take a database backup first, see docs/postgres-backup-restore.md)
    docker compose -f docker-compose.prod.yml exec -T api python -m scripts.detach_job_imports --job-id <JOB_UUID> --apply --yes

    # 3. copy the undo file out of the container (its path is printed by step 2)
    docker compose -f docker-compose.prod.yml cp api:/app/<FILE>.json .

    # to undo: copy the file back in, then
    docker compose -f docker-compose.prod.yml exec -T api python -m scripts.detach_job_imports --restore <FILE>.json --apply --yes

Run it when no scoring for that job is still queued: a scoring task that was already queued for a
detached profile would write the job's score back onto it (the 2026-12-03 tasks finished long ago).
"""

import argparse
import asyncio
import json
import sys
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings

# Tables whose row pointing at a profile means a person did something with it.
ACTION_TABLES = (
    "introduction_requests",
    "saved_candidates",
    "interview_list_entries",
    "interviews",
    "role_notifications",
)

# What a detach changes, saved before it so it can be put back.
SCORE_FIELDS = (
    "sourced_for_job_id",
    "ai_score",
    "ai_strengths",
    "ai_weaknesses",
    "ai_fit_summary",
    "ai_score_job_hash",
    "ai_score_cv_hash",
    "ai_score_failure",
    "ai_score_computed_at",
)

DEFAULT_STATUS = "new"
BATCH = 500


@dataclass(frozen=True)
class Verdict:
    action: str  # "keep_score" | "keep_acted" | "detach"
    why: str


def decide(row: dict, acted_on: set, min_score: int) -> Verdict:
    """What to do with one profile. Pure: no database."""
    if row["ai_score"] is not None and row["ai_score"] >= min_score:
        return Verdict("keep_score", f"score {row['ai_score']}")
    if row["promoted_application_id"] is not None:
        return Verdict("keep_acted", "promoted to an application")
    if row["status"] != DEFAULT_STATUS:
        return Verdict("keep_acted", f"status {row['status']}")
    if row["id"] in acted_on:
        return Verdict("keep_acted", "introduction, save, interview list, interview or notification")
    return Verdict("detach", "not scored high enough and nobody acted on it")


async def load(session: AsyncSession, job_id: uuid.UUID, source: str) -> list[dict]:
    """The profiles to look at, locked until the transaction ends so nothing changes under us."""
    columns = ", ".join(f"p.{name}" for name in SCORE_FIELDS)
    rows = await session.execute(
        text(
            f"""
            SELECT p.id, p.status, p.promoted_application_id, {columns}
            FROM talent_pool_profiles p
            WHERE p.sourced_for_job_id = :job AND p.source = :source
            ORDER BY p.created_at, p.id
            FOR UPDATE OF p
            """  # noqa: S608 (column names are constants above)
        ),
        {"job": job_id, "source": source},
    )
    return [dict(r) for r in rows.mappings().all()]


async def acted_on_ids(session: AsyncSession, ids: list[uuid.UUID]) -> set:
    """Profiles among ``ids`` that have a row in any of the action tables."""
    found: set = set()
    for start in range(0, len(ids), BATCH):
        chunk = ids[start : start + BATCH]
        for table in ACTION_TABLES:
            rows = await session.execute(
                text(
                    f"SELECT DISTINCT talent_pool_profile_id FROM {table} "  # noqa: S608
                    "WHERE talent_pool_profile_id = ANY(:ids)"
                ),
                {"ids": chunk},
            )
            found.update(r[0] for r in rows)
    return found


async def detach(session: AsyncSession, ids: list[uuid.UUID], job_id: uuid.UUID) -> int:
    """Take these profiles off the job and clear their score for it. The caller commits."""
    changed = 0
    for start in range(0, len(ids), BATCH):
        result = await session.execute(
            text(
                """
                UPDATE talent_pool_profiles
                SET sourced_for_job_id = NULL,
                    ai_score = NULL, ai_strengths = NULL, ai_weaknesses = NULL,
                    ai_fit_summary = NULL, ai_score_job_hash = NULL, ai_score_cv_hash = NULL,
                    ai_score_failure = NULL, ai_score_computed_at = NULL,
                    updated_at = now()
                WHERE id = ANY(:ids) AND sourced_for_job_id = :job
                """
            ),
            {"ids": ids[start : start + BATCH], "job": job_id},
        )
        changed += result.rowcount or 0
    return changed


def to_backup(rows: list[dict]) -> list[dict]:
    """The old values of detached profiles, as JSON-safe dicts."""

    def plain(value):
        if isinstance(value, uuid.UUID):
            return str(value)
        if isinstance(value, datetime):
            return value.isoformat()
        return value

    return [{"id": str(r["id"]), **{f: plain(r[f]) for f in SCORE_FIELDS}} for r in rows]


async def restore(session: AsyncSession, saved: list[dict]) -> int:
    """Put saved values back, only on profiles still without a job. The caller commits."""
    restored = 0
    for item in saved:
        computed_at = item["ai_score_computed_at"]
        result = await session.execute(
            text(
                """
                UPDATE talent_pool_profiles
                SET sourced_for_job_id = :sourced_for_job_id,
                    ai_score = :ai_score,
                    ai_strengths = CAST(:ai_strengths AS jsonb),
                    ai_weaknesses = CAST(:ai_weaknesses AS jsonb),
                    ai_fit_summary = :ai_fit_summary,
                    ai_score_job_hash = :ai_score_job_hash,
                    ai_score_cv_hash = :ai_score_cv_hash,
                    ai_score_failure = :ai_score_failure,
                    ai_score_computed_at = :ai_score_computed_at,
                    updated_at = now()
                WHERE id = :id AND sourced_for_job_id IS NULL
                """
            ),
            {
                "id": uuid.UUID(item["id"]),
                "sourced_for_job_id": uuid.UUID(item["sourced_for_job_id"]),
                "ai_score": item["ai_score"],
                "ai_strengths": None if item["ai_strengths"] is None else json.dumps(item["ai_strengths"]),
                "ai_weaknesses": None if item["ai_weaknesses"] is None else json.dumps(item["ai_weaknesses"]),
                "ai_fit_summary": item["ai_fit_summary"],
                "ai_score_job_hash": item["ai_score_job_hash"],
                "ai_score_cv_hash": item["ai_score_cv_hash"],
                "ai_score_failure": item["ai_score_failure"],
                "ai_score_computed_at": datetime.fromisoformat(computed_at) if computed_at else None,
            },
        )
        restored += result.rowcount or 0
    return restored


async def plan_and_detach(
    session: AsyncSession, job_id: uuid.UUID, source: str, min_score: int
) -> tuple[Counter, list[dict], int]:
    """Decide for every profile and run the detach in this session. Returns the counts, the
    detached profiles' old rows, and how many rows the update changed. The caller commits."""
    rows = await load(session, job_id, source)
    acted = await acted_on_ids(session, [r["id"] for r in rows])
    counts: Counter = Counter()
    to_detach: list[dict] = []
    for row in rows:
        verdict = decide(row, acted, min_score)
        counts[verdict.action] += 1
        if verdict.action == "detach":
            to_detach.append(row)
    changed = await detach(session, [r["id"] for r in to_detach], job_id)
    return counts, to_detach, changed


async def run(job_id: uuid.UUID, source: str, min_score: int, apply: bool) -> int:
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with Session() as session:
            job = (
                await session.execute(text("SELECT title FROM jobs WHERE id = :id"), {"id": job_id})
            ).first()
            if job is None:
                print(f"No job with id {job_id}. Nothing done.")
                return 1

            counts, detached, changed = await plan_and_detach(session, job_id, source, min_score)
            total = sum(counts.values())
            print("APPLYING" if apply else "DRY RUN (changes nothing)")
            print(f"Job: {job[0]} ({job_id}); source: {source}; keep at score >= {min_score}")
            print(f"{total} profile(s) looked at")
            print(f"  kept, scored {min_score} or more: {counts['keep_score']}")
            print(f"  kept, someone acted on it:     {counts['keep_acted']}")
            print(f"  taken off the job:              {counts['detach']} (rows changed: {changed})")

            if not apply:
                await session.rollback()
                print("\nNothing was changed. To do it: add --apply --yes (take a backup first).")
                return 0
            if changed != len(detached):
                await session.rollback()
                print("\nThe number of rows changed does not match the plan; rolled back, nothing changed.")
                return 1

            stamp = datetime.now(UTC).strftime("%Y%m%d%H%M%S")
            path = f"detach_job_imports_{job_id}_{stamp}.json"
            with open(path, "w", encoding="utf-8") as fh:
                json.dump({"job_id": str(job_id), "source": source, "profiles": to_backup(detached)}, fh)
            await session.commit()
            print(f"\nDone. Undo file (copy it out of the container now): /app/{path}")
            return 0
    finally:
        await engine.dispose()


async def run_restore(path: str, apply: bool) -> int:
    with open(path, encoding="utf-8") as fh:
        saved = json.load(fh)["profiles"]
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with Session() as session:
            restored = await restore(session, saved)
            print("APPLYING" if apply else "DRY RUN (changes nothing)")
            print(f"{restored} of {len(saved)} profile(s) put back on their job with their old score.")
            if restored < len(saved):
                print("The others are on a job again already and were left as they are.")
            if apply:
                await session.commit()
            else:
                await session.rollback()
                print("Nothing was changed. To do it: add --apply --yes.")
            return 0
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--job-id", type=uuid.UUID, help="the job the CVs were wrongly put on")
    parser.add_argument("--source", default="zoho_import", help="only profiles from this source")
    parser.add_argument("--min-score", type=int, default=70, help="keep profiles scored at least this")
    parser.add_argument("--restore", metavar="FILE", help="undo a run from its undo file")
    parser.add_argument("--apply", action="store_true", help="really change data (default: report only)")
    parser.add_argument("--yes", action="store_true", help="confirm --apply")
    args = parser.parse_args(argv)

    if args.apply and not args.yes:
        print("--apply changes data. Add --yes to confirm (and take a backup first).")
        return 2
    if args.restore:
        return asyncio.run(run_restore(args.restore, args.apply))
    if not args.job_id:
        parser.error("--job-id is required (or --restore FILE)")
    return asyncio.run(run(args.job_id, args.source, args.min_score, args.apply))


if __name__ == "__main__":
    sys.exit(main())
