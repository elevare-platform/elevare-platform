"""Merge talent pool profiles that are the same CV in the same pool into one CV on all their jobs.

One CV can be on several jobs, with a score and a status for each (plan 16.5), so the copies made
before that are no longer needed: the same file added for an Accountant job and an Auditor job
becomes one CV on both.

No profile is deleted. For each set of copies one profile is kept, everything that points at
the others (introduction requests, saved candidates, interview list entries, interviews, role and
match notifications, scoring costs, per-job scores and statuses, shortlist results, "seen"
marks) is moved onto it, and the others are ARCHIVED with a note saying which profile they were
merged into. Where the kept profile already has the same fact (the same employer saved both, a
score for the same job), the copy's row is dropped instead of moved; its note is kept. A name or
email typed in on a copy is kept too.

What counts as a copy (the same rule the upload uses, talent_pool/dedupe.py): the same CV file in
the same pool, whatever jobs the copies are on. A pool is one company's uploads, Elevare's (what
any admin added), or one uploader's when the CV has no company. Never across pools: a company's
private CVs stay private.
The profile kept is the one bound to an application or a candidate, then one already promoted or
invited, then one that could be read, then a scored one, then the one with most work attached,
then the oldest. "Promoted" is a status of the whole CV, so after a merge it shows on every job
the CV is on (docs/08_DECISIONS.md, 2026-12-16).
Sets with the old empty-text hash are skipped: every CV with no readable text used to get the
same hash, so those are unrelated people, not copies.

Only the same FILE is merged. Different CVs of the same person are never merged: the screens show
their newest CV instead (search, and a job's pipeline unless the older one has the employer's
work on it), with nothing changed in the data (docs/08_DECISIONS.md, 2026-12-13/14).

On a job two copies were on, the kept profile keeps its own score (taking the copy's when it has
none, the CV being the same). "Shortlisted" on either wins; after that a CV archived for the job
on one copy only stays in view ("new"): archiving the extra copy must not hide the person.

Left out: a CV linked to a candidate's own account (plan 16.1: it is hidden and offered to them).
A set is left for a person to look at (and reported) when merging it could lose something:
two of its profiles are promoted to an application, two belong to a self-registered candidate,
two have an interview for the same job, different names or emails were typed in on them, or the
one that must be kept could not be read while a copy could.

It reports by default and CHANGES NOTHING. A "dry run" (the default) runs every real statement
and rolls it back, so the counts it prints are what a real run does. Each set is its own
transaction, checked before it is saved: the kept CV must be on exactly the jobs the copies were
on. A set that fails is undone and reported, and the rest go on. Running it again is safe.

Run it from inside the API container, in module mode (the working directory there is /app), at a
quiet time: no CV upload, mail import or rescore going. It refuses to change anything while a
"Shortlist from pool" is running.

    # 1. see what would happen (changes nothing)
    docker compose -f docker-compose.prod.yml exec -T api python -m scripts.dedup_talent_pool

    # 2. do it, for a few sets first
    docker compose -f docker-compose.prod.yml exec -T api python -m scripts.dedup_talent_pool --apply --yes --limit 5

    # 3. then all of them
    docker compose -f docker-compose.prod.yml exec -T api python -m scripts.dedup_talent_pool --apply --yes

Take a database backup first (see docs/postgres-backup-restore.md): it is the only full undo.
Setting an archived copy's status to 'new' brings the copy back, but not what was moved off it.
"""

import argparse
import asyncio
import hashlib
import hmac
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import settings
from app.modules.talent_pool.dedupe import lock_cv
from app.modules.talent_pool.job_entries import SCORE_FIELDS
from app.modules.users.enums import UserRole

# Tables with a talent_pool_profile_id that moves to the kept profile as it is.
MOVE_AS_IS = ("introduction_requests", "match_notifications", "fit_scoring_costs")
ELEVARE = "Elevare"
# What a merge was planned on; a set where any of it changed since is left for the next run.
PLANNED_ON = (
    "status",
    "organization_id",
    "candidate_profile_id",
    "promoted_application_id",
    "override_name",
    "override_email",
)


def empty_text_hash() -> str:
    """The hash older code gave to EVERY CV with no extractable text."""
    return hmac.new(settings.hmac_secret.encode(), b"", hashlib.sha256).hexdigest()


@dataclass
class Merge:
    """Move `losers` into `keeper`. `reason` says what the set is."""

    keeper: dict
    losers: list[dict]
    reason: str
    skip: str | None = None  # set when it must not be merged automatically
    moved: Counter = field(default_factory=Counter)

    @property
    def ids(self) -> list:
        return [p["id"] for p in (self.keeper, *self.losers)]


def _read(profile: dict) -> bool:
    return (profile["parse_status"] or "").lower() == "completed"


def _rank(profile: dict, children: Counter) -> tuple:
    """Which profile to keep (the highest): see the top of this file."""
    return (
        profile["promoted_application_id"] is not None,
        profile["candidate_profile_id"] is not None,
        ("promoted_pending", "promoted").index(profile["status"]) + 1
        if profile["status"] in ("promoted_pending", "promoted")
        else 0,
        _read(profile),
        profile["ai_score"] is not None,
        children[profile["id"]],
        -profile["created_at"].timestamp(),
        str(profile["id"]),
    )


def _bound(profile: dict) -> bool:
    """Tied to an application or a self-registered candidate: it cannot be merged away."""
    return profile["promoted_application_id"] is not None or profile["candidate_profile_id"] is not None


def _typed_in_differ(profiles: list[dict], column: str) -> bool:
    """Two of them had different values typed in (a correction someone made by hand)."""
    return len({p[column].strip().lower() for p in profiles if p[column] and p[column].strip()}) > 1


def _group_merge(profiles: list[dict], children: Counter) -> Merge:
    ordered = sorted(profiles, key=lambda p: _rank(p, children), reverse=True)
    keeper, losers = ordered[0], ordered[1:]
    skip = None
    if sum(p["promoted_application_id"] is not None for p in ordered) > 1:
        skip = "more than one is promoted to an application"
    elif sum(p["candidate_profile_id"] is not None for p in ordered) > 1:
        skip = "more than one belongs to a self-registered candidate"
    elif any(_bound(loser) for loser in losers):
        skip = "a profile bound to an application or a candidate would be merged away"
    elif _typed_in_differ(ordered, "override_name"):
        skip = "different names were typed in on them"
    elif _typed_in_differ(ordered, "override_email"):
        skip = "different emails were typed in on them"
    elif not _read(keeper) and any(_read(loser) for loser in losers):
        skip = "the one that must be kept could not be read, and a copy could"
    jobs = len({job for p in ordered for job in p["jobs"]})
    where = {0: "on no job", 1: "on 1 job"}.get(jobs, f"on {jobs} jobs")
    return Merge(keeper, losers, f"{len(ordered)} copies, {where}", skip)


def plan_merges(profiles: list[dict], children: Counter, ignore_hash: str) -> list[Merge]:
    """One merge for each CV file that is in the same pool more than once. Pure: no database."""
    copies: dict[tuple, list[dict]] = defaultdict(list)
    for profile in profiles:
        if profile["cv_text_hash"] and profile["cv_text_hash"] != ignore_hash:
            copies[(profile["cv_text_hash"], profile["pool"])].append(profile)
    return [_group_merge(group, children) for group in copies.values() if len(group) > 1]


async def load(session: AsyncSession) -> tuple[list[dict], Counter]:
    rows = (
        await session.execute(
            text(
                """
                SELECT p.id, p.sourced_for_job_id, p.status, p.created_at, p.organization_id,
                       p.candidate_profile_id, p.promoted_application_id,
                       p.override_name, p.override_email,
                       CASE WHEN p.organization_id IS NOT NULL THEN 'company ' || p.organization_id
                            WHEN u.role = :admin THEN :elevare
                            ELSE 'uploader ' || p.added_by END AS pool,
                       (SELECT max(e.ai_score) FROM talent_pool_job_entries e
                        WHERE e.talent_pool_profile_id = p.id) AS ai_score,
                       ARRAY(SELECT e.job_id FROM talent_pool_job_entries e
                             WHERE e.talent_pool_profile_id = p.id AND e.in_pipeline) AS jobs,
                       s.cv_text_hash, s.parse_status
                FROM talent_pool_profiles p
                JOIN parsed_cv_submissions s ON s.id = p.parsed_submission_id
                JOIN users u ON u.id = p.added_by
                WHERE p.status <> 'archived' AND s.cv_text_hash IS NOT NULL
                  AND p.linked_candidate_profile_id IS NULL
                ORDER BY p.created_at, p.id
                """
            ),
            {"admin": UserRole.ADMIN.value, "elevare": ELEVARE},
        )
    ).mappings().all()
    children: Counter = Counter()
    for table in (*MOVE_AS_IS, "saved_candidates", "interview_list_entries", "interviews", "role_notifications"):
        counted = await session.execute(
            text(f"SELECT talent_pool_profile_id AS id, count(*) AS n FROM {table} GROUP BY 1")  # noqa: S608
        )
        for row in counted.mappings():
            children[row["id"]] += row["n"]
    return [dict(r) for r in rows], children


async def interview_conflict(session: AsyncSession, profile_ids: list) -> bool:
    """Any two of the profiles have an interview for the same job (only one may)."""
    found = await session.execute(
        text(
            """
            SELECT job_id FROM interviews WHERE talent_pool_profile_id = ANY(:ids)
            GROUP BY job_id HAVING count(*) > 1 LIMIT 1
            """
        ),
        {"ids": profile_ids},
    )
    return found.first() is not None


async def shortlist_running(session: AsyncSession) -> bool:
    """A "Shortlist from pool" is going (one that has not moved for 15 minutes is dead)."""
    found = await session.execute(
        text(
            """
            SELECT 1 FROM job_shortlist_runs WHERE status IN ('queued', 'running')
              AND coalesce(last_progress_at, created_at) > now() - interval '15 minutes' LIMIT 1
            """
        )
    )
    return found.first() is not None


async def _pipeline_jobs(session: AsyncSession, profile_ids: list) -> set:
    found = await session.execute(
        text(
            """
            SELECT DISTINCT job_id FROM talent_pool_job_entries
            WHERE talent_pool_profile_id = ANY(:ids) AND in_pipeline
            """
        ),
        {"ids": profile_ids},
    )
    return set(found.scalars().all())


async def _changed_since_planned(session: AsyncSession, merge: Merge) -> bool:
    """Lock the profiles, and say whether one is not as it was when the merge was planned."""
    rows = (
        await session.execute(
            text(
                f"""
                SELECT id, linked_candidate_profile_id, {", ".join(PLANNED_ON)}
                FROM talent_pool_profiles WHERE id = ANY(:ids) ORDER BY id FOR UPDATE
                """  # noqa: S608 (column names are constants)
            ),
            {"ids": merge.ids},
        )
    ).mappings().all()
    now = {row["id"]: row for row in rows}
    for planned in (merge.keeper, *merge.losers):
        row = now.get(planned["id"])
        if row is None or row["linked_candidate_profile_id"] is not None:
            return True
        if any(row[column] != planned[column] for column in PLANNED_ON):
            return True
    return False


async def _move(session: AsyncSession, sql: str, keeper_id, loser_id) -> int:
    result = await session.execute(text(sql), {"keeper": keeper_id, "loser": loser_id})
    return result.rowcount or 0


async def _merge_job_entries(session: AsyncSession, merge: Merge, keeper_id, loser_id) -> None:
    """Per-job scores and statuses (plan 5B), one row per (job, CV). The CVs are the same file.

    On a job both are on: the kept profile keeps its own row; it is in the pipeline if either
    was, the status is as at the top of this file (a row outside the pipeline only holds a score,
    so its "new" says nothing), and a score the kept row lacks is taken from the copy. On a job
    only the copy is on: the row moves as it is."""
    status = """
        CASE WHEN 'shortlisted' IN (k.status, s.status) THEN 'shortlisted'
             WHEN s.in_pipeline AND NOT k.in_pipeline THEN s.status
             WHEN k.in_pipeline AND NOT s.in_pipeline THEN k.status
             WHEN 'new' IN (k.status, s.status) THEN 'new'
             ELSE k.status END
    """
    merge.moved["talent_pool_job_entries (status kept from the copy)"] += await _move(
        session,
        f"""
        UPDATE talent_pool_job_entries k
        SET in_pipeline = k.in_pipeline OR s.in_pipeline, status = {status}
        FROM talent_pool_job_entries s
        WHERE k.talent_pool_profile_id = :keeper AND s.talent_pool_profile_id = :loser
          AND k.job_id = s.job_id
          AND ((s.in_pipeline AND NOT k.in_pipeline) OR k.status <> {status})
        """,  # noqa: S608 (the status rule is a constant)
        keeper_id,
        loser_id,
    )
    assign = ", ".join(f"{column} = s.{column}" for column in SCORE_FIELDS)
    merge.moved["talent_pool_job_entries (score taken from the copy)"] += await _move(
        session,
        f"""
        UPDATE talent_pool_job_entries k SET {assign}
        FROM talent_pool_job_entries s
        WHERE k.talent_pool_profile_id = :keeper AND s.talent_pool_profile_id = :loser
          AND k.job_id = s.job_id AND k.ai_score IS NULL AND s.ai_score IS NOT NULL
        """,  # noqa: S608 (column names are constants)
        keeper_id,
        loser_id,
    )
    merge.moved["talent_pool_job_entries (already on the kept profile, dropped)"] += await _move(
        session,
        """
        DELETE FROM talent_pool_job_entries s WHERE s.talent_pool_profile_id = :loser AND EXISTS (
          SELECT 1 FROM talent_pool_job_entries k
          WHERE k.talent_pool_profile_id = :keeper AND k.job_id = s.job_id)
        """,
        keeper_id,
        loser_id,
    )
    merge.moved["talent_pool_job_entries"] += await _move(
        session,
        "UPDATE talent_pool_job_entries SET talent_pool_profile_id = :keeper WHERE talent_pool_profile_id = :loser",
        keeper_id,
        loser_id,
    )


async def merge_one(session: AsyncSession, merge: Merge) -> None:
    """Run one merge's statements. The caller commits or rolls back."""
    keeper_id = merge.keeper["id"]
    for loser in merge.losers:
        loser_id = loser["id"]
        for table in MOVE_AS_IS:
            merge.moved[table] += await _move(
                session,
                f"UPDATE {table} SET talent_pool_profile_id = :keeper WHERE talent_pool_profile_id = :loser",  # noqa: S608
                keeper_id,
                loser_id,
            )
        # Interviews: the pair (job, profile) is unique; a conflict was ruled out before this.
        merge.moved["interviews"] += await _move(
            session,
            "UPDATE interviews SET talent_pool_profile_id = :keeper WHERE talent_pool_profile_id = :loser",
            keeper_id,
            loser_id,
        )
        # Where the kept profile already has the same row, the loser's is the same fact twice.
        # Only a note written on it is something more, and is added to the kept row's.
        for table, same, has_note in (
            ("saved_candidates", "k.employer_id = s.employer_id", True),
            ("interview_list_entries", "k.employer_id = s.employer_id AND k.job_id = s.job_id", True),
            ("role_notifications", "k.employer_id = s.employer_id AND k.job_id = s.job_id", False),
        ):
            if has_note:
                merge.moved[f"{table} (note kept from the copy)"] += await _move(
                    session,
                    f"""
                    UPDATE {table} k
                    SET note = CASE WHEN coalesce(btrim(k.note), '') = '' THEN s.note
                                    ELSE k.note || chr(10) || s.note END
                    FROM {table} s
                    WHERE k.talent_pool_profile_id = :keeper AND s.talent_pool_profile_id = :loser
                      AND {same} AND coalesce(btrim(s.note), '') <> ''
                      AND k.note IS DISTINCT FROM s.note
                    """,  # noqa: S608
                    keeper_id,
                    loser_id,
                )
            merge.moved[f"{table} (already on the kept profile, dropped)"] += await _move(
                session,
                f"""
                DELETE FROM {table} s WHERE s.talent_pool_profile_id = :loser AND EXISTS (
                  SELECT 1 FROM {table} k WHERE k.talent_pool_profile_id = :keeper AND {same})
                """,  # noqa: S608
                keeper_id,
                loser_id,
            )
            merge.moved[table] += await _move(
                session,
                f"UPDATE {table} SET talent_pool_profile_id = :keeper WHERE talent_pool_profile_id = :loser",  # noqa: S608
                keeper_id,
                loser_id,
            )
        await _merge_job_entries(session, merge, keeper_id, loser_id)
        # Shortlist results: one per (job, CV). "This CV was looked at for this job" is kept, so
        # a later shortlist never pays for it again.
        merge.moved["job_shortlist_results (already on the kept profile, dropped)"] += await _move(
            session,
            """
            DELETE FROM job_shortlist_results s WHERE s.talent_pool_profile_id = :loser AND EXISTS (
              SELECT 1 FROM job_shortlist_results k
              WHERE k.talent_pool_profile_id = :keeper AND k.job_id = s.job_id)
            """,
            keeper_id,
            loser_id,
        )
        merge.moved["job_shortlist_results"] += await _move(
            session,
            "UPDATE job_shortlist_results SET talent_pool_profile_id = :keeper WHERE talent_pool_profile_id = :loser",
            keeper_id,
            loser_id,
        )
        await _move(
            session,
            "UPDATE job_shortlist_results SET added_profile_id = :keeper WHERE added_profile_id = :loser",
            keeper_id,
            loser_id,
        )
        # "Seen" marks: an employer who opened the copy has seen this CV.
        merge.moved["talent_pool_profile_views (already on the kept profile, dropped)"] += await _move(
            session,
            """
            DELETE FROM talent_pool_profile_views s WHERE s.talent_pool_profile_id = :loser AND EXISTS (
              SELECT 1 FROM talent_pool_profile_views k
              WHERE k.talent_pool_profile_id = :keeper AND k.employer_id = s.employer_id)
            """,
            keeper_id,
            loser_id,
        )
        merge.moved["talent_pool_profile_views"] += await _move(
            session,
            "UPDATE talent_pool_profile_views SET talent_pool_profile_id = :keeper WHERE talent_pool_profile_id = :loser",
            keeper_id,
            loser_id,
        )
        # What was typed in by hand on the copy, and the job it was first added for, where the
        # kept profile has none. (Two different names or emails: ruled out when planning.)
        merge.moved["name or email typed in on the copy, kept"] += await _move(
            session,
            """
            UPDATE talent_pool_profiles k
            SET override_name = coalesce(nullif(btrim(k.override_name), ''), s.override_name),
                override_email = coalesce(nullif(btrim(k.override_email), ''), s.override_email)
            FROM talent_pool_profiles s
            WHERE k.id = :keeper AND s.id = :loser
              AND ((coalesce(btrim(k.override_name), '') = '' AND s.override_name IS NOT NULL)
                OR (coalesce(btrim(k.override_email), '') = '' AND s.override_email IS NOT NULL))
            """,
            keeper_id,
            loser_id,
        )
        await _move(
            session,
            """
            UPDATE talent_pool_profiles k SET sourced_for_job_id = s.sourced_for_job_id
            FROM talent_pool_profiles s
            WHERE k.id = :keeper AND s.id = :loser AND k.sourced_for_job_id IS NULL
            """,
            keeper_id,
            loser_id,
        )
        await session.execute(
            text(
                """
                UPDATE talent_pool_profiles
                SET status = 'archived',
                    source_note = left(coalesce(source_note, '') || ' [merged into ' || :keeper || ']', 1000)
                WHERE id = :loser
                """
            ),
            {"keeper": str(keeper_id), "loser": loser_id},
        )
        merge.moved["profiles archived"] += 1


async def merge_set(session: AsyncSession, merge: Merge) -> str | None:
    """Check and merge one set, in the caller's transaction. Returns why not when it must not be
    saved (the caller rolls back either way in a dry run)."""
    # Give up on a row someone is using rather than make them, or this run, wait.
    await session.execute(text("SET LOCAL lock_timeout = '5s'"))
    # The lock an upload of this CV takes: it waits for this set, and then finds the kept one.
    await lock_cv(session, merge.keeper["cv_text_hash"])
    if await _changed_since_planned(session, merge):
        return "changed while this was running; run it again"
    if await interview_conflict(session, merge.ids):
        return "two of them have an interview for the same job"
    before = await _pipeline_jobs(session, merge.ids)
    await merge_one(session, merge)
    if await _pipeline_jobs(session, [merge.keeper["id"]]) != before:
        return "the kept CV would not be on the same jobs; nothing was saved, tell the developer"
    return None


async def run(apply: bool, limit: int | None) -> int:
    engine = create_async_engine(settings.database_url, pool_pre_ping=True)
    try:
        return await _run(async_sessionmaker(engine, expire_on_commit=False), apply, limit)
    finally:
        await engine.dispose()


async def _run(Session, apply: bool, limit: int | None) -> int:
    async with Session() as session:
        if apply and await shortlist_running(session):
            print('A "Shortlist from pool" is running. Nothing was changed: run this when it has finished.')
            return 1
        profiles, children = await load(session)
    merges = plan_merges(profiles, children, empty_text_hash())
    skipped_empty = sum(1 for p in profiles if p["cv_text_hash"] == empty_text_hash())

    todo = [m for m in merges if not m.skip]
    manual = [m for m in merges if m.skip]
    elevares = sum(1 for m in merges if m.keeper["pool"] == ELEVARE)
    if limit:
        todo = todo[:limit]

    print(f"{'APPLYING' if apply else 'DRY RUN (changes nothing)'}")
    print(f"{len(profiles)} active profiles with a CV looked at.")
    print(
        f"{len(merges)} set(s) of copies found ({elevares} in Elevare's pool, {len(merges) - elevares} in "
        f"companies' own): {len(todo)} to check and merge now, {len(manual)} already left for a person."
    )
    if skipped_empty:
        print(f"{skipped_empty} profile(s) left alone: they share the old empty-text hash (unrelated CVs).")
    promoted = sum(
        1
        for m in todo
        if m.keeper["status"] in ("promoted_pending", "promoted")
        and {job for loser in m.losers for job in loser["jobs"]} - set(m.keeper["jobs"])
    )
    if promoted:
        print(f"{promoted} of them will show as promoted on a job where the copy did not.")

    totals: Counter = Counter()
    done = 0
    async with Session() as session:
        for merge in todo:
            try:
                merge.skip = await merge_set(session, merge)
                if apply and not merge.skip:
                    await session.commit()
                else:
                    await session.rollback()
            except DBAPIError as error:
                await session.rollback()
                # The kind of error only: the full text can hold a person's details.
                merge.skip = f"the database refused it ({type(error.orig).__name__}); nothing was saved"
            if merge.skip:
                manual.append(merge)
                continue
            done += 1
            totals.update(merge.moved)
            loser_ids = ", ".join(str(loser["id"]) for loser in merge.losers)
            print(f"  keep {merge.keeper['id']}  merge {loser_ids}  ({merge.reason})")

    if manual:
        print("\nFor a person to look at (nothing was changed for these):")
        for merge in manual:
            print(f"  {', '.join(str(i) for i in merge.ids)}: {merge.skip}")

    print(f"\n{done} set(s) {'merged' if apply else 'would be merged'}.")
    print("Totals" + (" (what a real run would do):" if not apply else ":"))
    for key, value in sorted(totals.items()):
        if value:
            print(f"  {key}: {value}")
    if not apply:
        print("\nNothing was changed. To do it: add --apply --yes (try --limit 5 first).")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="really merge (default: report only)")
    parser.add_argument("--yes", action="store_true", help="confirm --apply")
    parser.add_argument("--limit", type=int, help="merge at most this many sets")
    args = parser.parse_args(argv)
    if args.apply and not args.yes:
        print("--apply changes data. Add --yes to confirm (and take a backup first).")
        return 2
    return asyncio.run(run(args.apply, args.limit))


if __name__ == "__main__":
    sys.exit(main())
