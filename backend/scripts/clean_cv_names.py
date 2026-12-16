"""Clean the names saved for CVs read before the name fix (app/core/cv_pipeline/person_name.py).

The name shown for a CV used to be a guess, or the job title, so saved names include addresses,
degrees, headings and job titles. This applies the rule new CVs get to the names already saved:
  * tidied: the name is there with something stuck on it ("ITODO JOSEPH OCHE / N24 Iorvihi
    Street" becomes "ITODO JOSEPH OCHE");
  * removed: it is not a name (a job title, a degree, a heading). The screens then show
    "Unidentified" until the CV is read again or someone types the name in.

It calls no model and costs nothing, so it cannot find the real name, and it cannot tell that a
single word such as "Palmgroove" is a place: single words are counted and left as they are.

Left alone: a name an employer typed in (kept elsewhere, and shown first), a name an admin
corrected on the CV Parser page, and candidates' own accounts. Scores and matching do not use the
name, so nothing is scored or matched again. The old value is kept in the saved read as
``full_name_before_cleanup``.

It reports by default and CHANGES NOTHING, and prints counts only, no names. Safe to run again.

Run it from inside the API container, in module mode (the working directory there is /app):

    # 1. see what would happen (changes nothing)
    docker compose -f docker-compose.prod.yml exec -T api python -m scripts.clean_cv_names

    # 2. do it (take a database backup first, see docs/postgres-backup-restore.md)
    docker compose -f docker-compose.prod.yml exec -T api python -m scripts.clean_cv_names --apply --yes
"""

import argparse
import asyncio
import sys
import uuid
from collections import Counter

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.core.cv_pipeline.person_name import clean_name

BATCH = 500
TIDIED, REMOVED, ONE_WORD, FINE = (
    "tidied",
    "removed (not a name)",
    "one word only, left as it is",
    "already fine",
)

FIND_SQL = """
SELECT s.id, s.parsed_data->>'full_name' AS name, s.parsed_data->>'current_title' AS title,
       CASE WHEN jsonb_typeof(s.parsed_data->'work_history') = 'array' THEN
         ARRAY(SELECT job->>'title' FROM jsonb_array_elements(s.parsed_data->'work_history') job)
       END AS titles
FROM parsed_cv_submissions s
WHERE s.id > :after AND jsonb_typeof(s.parsed_data) = 'object'
  AND coalesce(s.parsed_data->>'full_name', '') <> ''
  AND NOT EXISTS (
    SELECT 1 FROM admin_audit_log a
    WHERE a.target_type = 'cv_submission' AND a.target_id = s.id
      AND a.action = 'CV_FIELDS_EDITED' AND a.log_metadata->'after' ? 'full_name')
ORDER BY s.id LIMIT :batch
"""

# Plain SQL on purpose: ``updated_at`` says when the CV was last read, and must not move. The old
# value is checked again, so a name changed meanwhile (a new read, an admin) is not overwritten.
SAVE_SQL = """
UPDATE parsed_cv_submissions
SET parsed_data = parsed_data || jsonb_build_object(
  'full_name', CAST(:new AS text), 'full_name_before_cleanup', CAST(:old AS text))
WHERE id = :id AND parsed_data->>'full_name' = :old
"""


def decide(name: str, titles: list[str | None]) -> tuple[str, str | None]:
    """What to do with a saved name, and the name after it."""
    cleaned = clean_name(name, not_these=tuple(titles))
    if cleaned is None:
        return REMOVED, None
    if cleaned != name:
        return TIDIED, cleaned
    return (FINE if len(cleaned.split()) > 1 else ONE_WORD), cleaned


async def clean(session: AsyncSession, apply: bool) -> Counter:
    """Go through every saved read, a batch (and a transaction) at a time."""
    counts: Counter = Counter()
    after = uuid.UUID(int=0)
    while True:
        found = await session.execute(text(FIND_SQL), {"after": after, "batch": BATCH})
        rows = found.mappings().all()
        if not rows:
            return counts
        for row in rows:
            outcome, new = decide(row["name"], [row["title"], *(row["titles"] or [])])
            if apply and outcome in (TIDIED, REMOVED):
                saved = await session.execute(
                    text(SAVE_SQL), {"id": row["id"], "old": row["name"], "new": new}
                )
                if not saved.rowcount:
                    outcome = "changed while this was running, left alone"
            counts[outcome] += 1
        if apply:
            await session.commit()
        after = rows[-1]["id"]


async def run(apply: bool) -> int:
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as session:
            counts = await clean(session, apply)
    finally:
        await engine.dispose()
    print("APPLIED" if apply else "DRY RUN (changes nothing)")
    print(f"{sum(counts.values())} CVs with a saved name looked at.")
    for outcome, count in sorted(counts.items()):
        print(f"  {outcome}: {count}")
    if not apply:
        print("\nNothing was changed. To do it: add --apply --yes.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="really change them (default: report only)")
    parser.add_argument("--yes", action="store_true", help="confirm --apply")
    args = parser.parse_args(argv)
    if args.apply and not args.yes:
        print("--apply changes data. Add --yes to confirm (and take a backup first).")
        return 2
    return asyncio.run(run(args.apply))


if __name__ == "__main__":
    sys.exit(main())
