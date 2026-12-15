"""Read again the CVs that were never really read because the model could not be reached.

Written for 2026-12-03 to 2026-12-08, when the Anthropic credit ran out: each CV uploaded then
was saved with only what the keyword layers found, often as "completed". Picked up, for CVs
uploaded since ``--since``:
  * a saved parse the model took no part in (a file with no text in it at all is left out:
    reading it again would not help);
  * a copy made from such a parse;
  * a parse marked failed because the reading service was unavailable (what the code saves now),
    once its own retries are over.

Only CVs still in use are read: on a candidate's profile, in the talent pool, or uploaded by an
employer or admin. A CV its candidate has deleted is left alone.

For each one the saved parse is cleared and the normal pipeline reads the stored file again. Any
score made from the old parse is cleared too, and the candidate is scored again when the read
finishes. Applications keep their status. Nothing is deleted.

It reports by default and CHANGES NOTHING. Either way it first makes one tiny model call, and it
stops there if that fails, so nothing is cleared while there is no credit. It is safe to run again.

Run it from inside the API container, in module mode (the working directory there is /app):

    # 1. see what would happen (changes nothing)
    docker compose -f docker-compose.prod.yml exec -T api python -m scripts.reread_failed_cvs --since 2026-12-03

    # 2. do it (take a database backup first, see docs/postgres-backup-restore.md)
    docker compose -f docker-compose.prod.yml exec -T api python -m scripts.reread_failed_cvs --since 2026-12-03 --apply --yes
"""

import argparse
import asyncio
import sys
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

import redis.asyncio as aioredis
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.core.model_registry  # noqa: F401 (registers every mapper before any query)
from app.core.config import settings
from app.core.cv_pipeline.layer7_llm import CV_READ_FAILED_MESSAGE
from app.modules.ai.enums import CVParsingStatus
from app.modules.ai.models import ParsedCVSubmission
from app.modules.ai.scoring_outcome import has_real_score, reset_fields
from app.modules.applications.models import Application
from app.modules.candidates.models import CandidateCvs
from app.modules.talent_pool.models import TalentPoolJobEntry, TalentPoolProfiles

# Rough upper figures from the 2026-12-03 import, for the estimate only.
READ_COST_USD = 0.01
SCORE_COST_USD = 0.005

FIND_SQL = """
WITH unread AS (
    SELECT s.id, s.cv_text_hash, s.parsed_data
    FROM parsed_cv_submissions s
    WHERE s.created_at >= :since
      AND s.parse_status IN ('completed', 'flagged')
      AND jsonb_typeof(s.llm_data) = 'object'
      AND coalesce(s.llm_data->>'model', '') = ''
      AND coalesce(s.parsed_data->>'detected_language', '') <> 'unknown'
), picked AS (
    SELECT id FROM unread
    UNION
    SELECT c.id
    FROM parsed_cv_submissions c
    JOIN unread u ON u.cv_text_hash = c.cv_text_hash AND u.parsed_data = c.parsed_data
    WHERE jsonb_typeof(c.llm_data) IS DISTINCT FROM 'object'
    UNION
    SELECT s.id
    FROM parsed_cv_submissions s
    WHERE s.created_at >= :since
      AND s.parse_status = 'failed'
      AND s.error_message = :failed_message
      AND s.updated_at < now() - interval '1 hour'
)
SELECT s.id
FROM parsed_cv_submissions s
JOIN picked ON picked.id = s.id
LEFT JOIN users u ON u.id = s.uploaded_by
WHERE EXISTS (SELECT 1 FROM candidate_cv c WHERE c.submission_id = s.id)
   OR EXISTS (SELECT 1 FROM talent_pool_profiles p WHERE p.parsed_submission_id = s.id)
   OR u.role IN ('EMPLOYER', 'ADMIN')
ORDER BY s.created_at, s.id
"""


@dataclass
class Item:
    """One CV to read again, and the candidates whose score depends on it."""

    submission: ParsedCVSubmission
    rows: list = field(default_factory=list)


async def find(session: AsyncSession, since: datetime) -> tuple[list[Item], int]:
    """The CVs to read again, and how many more have no stored file to read."""
    ids = (
        await session.execute(
            text(FIND_SQL), {"since": since, "failed_message": CV_READ_FAILED_MESSAGE}
        )
    ).scalars()
    items, no_file = [], 0
    for submission_id in list(ids):
        submission = await session.get(ParsedCVSubmission, submission_id)
        if not submission.r2_key:
            no_file += 1
            continue
        items.append(Item(submission, await _dependent_rows(session, submission)))
    return items, no_file


async def _dependent_rows(session: AsyncSession, submission: ParsedCVSubmission) -> list:
    """Applications and pool CVs' per-job entries (plan 5B) on this CV with no score, or one made from this parse.
    A score older than the parse came from an earlier CV and is left alone."""
    applications = await session.execute(
        select(Application)
        .join(CandidateCvs, CandidateCvs.id == Application.cv_id)
        .where(CandidateCvs.submission_id == submission.id)
    )
    entries = await session.execute(
        select(TalentPoolJobEntry)
        .join(
            TalentPoolProfiles,
            TalentPoolProfiles.id == TalentPoolJobEntry.talent_pool_profile_id,
        )
        .where(TalentPoolProfiles.parsed_submission_id == submission.id)
    )
    return [
        row
        for row in [*applications.scalars(), *entries.scalars()]
        if not has_real_score(row)
        or (row.ai_score_computed_at and row.ai_score_computed_at >= submission.created_at)
    ]


def clear(item: Item) -> None:
    """Back to "waiting to be read" and "not scored yet". The caller commits."""
    submission = item.submission
    submission.parse_status = CVParsingStatus.PENDING.value
    submission.parsed_data = None
    submission.deterministic_data = None
    submission.llm_data = None
    submission.flag_reasons = None
    submission.error_message = None
    for row in item.rows:
        for name, value in reset_fields().items():
            setattr(row, name, value)


async def reread(session: AsyncSession, items: list[Item], redis) -> int:
    """Clear and queue each CV, one at a time. Returns how many were queued; stops at the first
    that cannot be, leaving it marked so that the next run picks it up."""
    from app.modules.ai.tasks import run_full_pipeline_task

    queued = 0
    for item in items:
        submission = item.submission
        cache_key = f"cv_parse:{submission.cv_text_hash or submission.id}"
        clear(item)
        await session.commit()
        try:
            # The incomplete parse may be cached, and would be handed to the next upload.
            await redis.delete(cache_key)
            run_full_pipeline_task.delay(
                submission_id=str(submission.id), cache_key=cache_key, r2_key=submission.r2_key
            )
        except Exception as exc:
            submission.parse_status = CVParsingStatus.FAILED.value
            submission.error_message = CV_READ_FAILED_MESSAGE
            await session.commit()
            print(f"Could not queue a CV ({exc}). Stopped; run this again after an hour.")
            break
        queued += 1
    return queued


async def model_error() -> str | None:
    """Make the smallest possible model call. None when it works, else what went wrong."""
    import anthropic

    client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)
    try:
        await client.messages.create(
            model=settings.anthropic_model_fast,
            max_tokens=1,
            messages=[{"role": "user", "content": "ok"}],
        )
    except Exception as exc:
        return str(exc)
    finally:
        await client.close()
    return None


async def run(since: datetime, limit: int, apply: bool) -> int:
    error = await model_error()
    if error:
        print(f"The reading service is not working, so nothing was changed:\n  {error}")
        return 1
    print("Reading service and credit: working")

    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    redis = aioredis.from_url(settings.redis_url)
    try:
        async with Session() as session:
            items, no_file = await find(session, since)
            rows: dict[uuid.UUID, object] = {row.id: row for i in items for row in i.rows}
            replaced = sum(1 for row in rows.values() if has_real_score(row))
            cost = len(items) * READ_COST_USD + len(rows) * SCORE_COST_USD
            print("APPLYING" if apply else "DRY RUN (changes nothing)")
            print(f"CVs uploaded since {since:%Y-%m-%d} that were never read")
            print(f"  to read again:                       {len(items)}")
            print(f"  no stored file, needs a new upload:  {no_file}")
            print(f"  applications and pool profiles on them: {len(rows)}")
            print(f"  of those, scores to be replaced:     {replaced}")
            print(f"  rough cost, at most:                 ${cost:.2f}")

            if len(items) > limit:
                print(f"\nMore than --max {limit}. Nothing was changed.")
                return 1
            if not apply:
                print("\nNothing was changed. To do it: add --apply --yes (take a backup first).")
                return 0
            queued = await reread(session, items, redis)
            print(f"\n{queued} of {len(items)} CV(s) queued. They are read in the background.")
            return 0 if queued == len(items) else 1
    finally:
        await redis.aclose()
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--since",
        required=True,
        type=lambda value: datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC),
        help="only CVs uploaded on or after this day (YYYY-MM-DD)",
    )
    parser.add_argument("--max", type=int, default=200, help="refuse to read more CVs than this")
    parser.add_argument("--apply", action="store_true", help="really do it (default: report only)")
    parser.add_argument("--yes", action="store_true", help="confirm --apply")
    args = parser.parse_args(argv)

    if args.apply and not args.yes:
        print("--apply changes data and spends credit. Add --yes to confirm (and take a backup first).")
        return 2
    return asyncio.run(run(args.since, args.max, args.apply))


if __name__ == "__main__":
    sys.exit(main())
