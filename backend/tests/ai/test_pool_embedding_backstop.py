"""The hourly backstop for sourced CVs that were read cleanly but never got an embedding
(341 on production, 2026-12-10): without one a CV is invisible to Talent Matches and to
"Shortlist from pool". It only makes embeddings; it never starts a paid score."""

from unittest.mock import MagicMock

from app.modules.ai import tasks as ai_tasks
from app.modules.ai.enums import CVParsingStatus
from app.modules.ai.models import ParsedCVSubmission
from tests.conftest import make_employer
from tests.interviews.conftest import (
    make_candidate_profile,
    make_candidate_user,
    make_talent_pool_profile,
)

READ = {"full_name": "Ada Obi", "skills": ["Costing"]}


async def pool_cv(db_session, owner, *, status=CVParsingStatus.COMPLETED.value, parsed=READ, **row):
    submission = ParsedCVSubmission(
        filename="cv.pdf", uploaded_by=owner.id, parse_status=status, parsed_data=parsed
    )
    db_session.add(submission)
    await db_session.flush()
    return await make_talent_pool_profile(
        db_session, owner.id, parsed_submission_id=submission.id, **row
    )


async def test_only_clean_sourced_cvs_without_an_embedding_are_picked(db_session):
    owner = make_employer()
    db_session.add(owner)
    await db_session.flush()
    missing = await pool_cv(db_session, owner)
    has_one = await pool_cv(db_session, owner, profile_embedding=[0.1] * 1536)
    failed = await pool_cv(db_session, owner, status=CVParsingStatus.FAILED.value)
    flagged = await pool_cv(db_session, owner, status=CVParsingStatus.FLAGGED.value)
    unread = await pool_cv(db_session, owner, parsed=None)
    archived = await pool_cv(db_session, owner)
    archived.status = "archived"
    person = make_candidate_user()
    db_session.add(person)
    await db_session.flush()
    own_account = await make_talent_pool_profile(
        db_session,
        person.id,
        candidate_profile_id=(await make_candidate_profile(db_session, person)).id,
    )
    await db_session.flush()

    picked = set(await ai_tasks.missing_talent_pool_embeddings(db_session, 10_000))

    assert missing.id in picked
    assert not {has_one.id, failed.id, flagged.id, unread.id, archived.id, own_account.id} & picked


async def test_the_batch_is_capped(db_session):
    owner = make_employer()
    db_session.add(owner)
    await db_session.flush()
    for _ in range(3):
        await pool_cv(db_session, owner)

    assert len(await ai_tasks.missing_talent_pool_embeddings(db_session, 2)) == 2


async def test_the_backstop_queues_embeddings_that_never_start_a_score(monkeypatch):
    async def missing(db, limit):
        return ["p1", "p2"]

    queued = MagicMock()
    monkeypatch.setattr(ai_tasks, "missing_talent_pool_embeddings", missing)
    monkeypatch.setattr(ai_tasks.generate_talent_pool_embedding_task, "delay", queued)

    await ai_tasks._backfill_missing_talent_pool_embeddings_async()

    assert [c.args for c in queued.call_args_list] == [("p1",), ("p2",)]
    assert all(c.kwargs == {"rescore": False} for c in queued.call_args_list)


def test_the_embedding_task_passes_the_no_score_choice_on(monkeypatch):
    seen = {}

    async def fake(profile_id, rescore=True):
        seen[profile_id] = rescore

    monkeypatch.setattr(ai_tasks, "_generate_talent_pool_embedding_async", fake)

    ai_tasks.generate_talent_pool_embedding_task.run("a", rescore=False)
    ai_tasks.generate_talent_pool_embedding_task.run("b")

    assert seen == {"a": False, "b": True}


def test_it_runs_every_hour():
    from app.core.celery_app import celery

    entry = celery.conf.beat_schedule["backfill-missing-talent-pool-embeddings"]
    assert entry["task"] == "app.modules.ai.tasks.backfill_missing_talent_pool_embeddings_task"
    assert entry["schedule"] == 3600
