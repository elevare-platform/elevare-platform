"""Background work for the talent pool: the "Shortlist from pool" run (``shortlist.py``)."""

from __future__ import annotations

import asyncio
import logging
import uuid

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.core.model_registry  # noqa: F401 — all mappers registered before any DB use
from app.core.celery_app import celery
from app.core.config import settings
from app.modules.talent_pool import shortlist

logger = logging.getLogger(__name__)


@celery.task
def run_job_shortlist_task(run_id: str) -> None:
    """Work through one shortlist run for a while, then hand over to a fresh task until it is
    done, so no single task comes near the worker's time limit. Safe to run twice at once:
    each CV is taken under a row lock and finished in its own transaction."""
    outcome = asyncio.run(_run(uuid.UUID(run_id)))
    if outcome == "more":
        run_job_shortlist_task.delay(run_id)


async def _run(run_id: uuid.UUID) -> str:
    engine = create_async_engine(settings.database_url, pool_pre_ping=True, poolclass=NullPool)
    session_local = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_local() as db:
            return await shortlist.process(db, run_id, shortlist.TASK_BUDGET_SECONDS)
    except Exception:
        # Not retried automatically: a retry could only repeat what failed. The run stops
        # moving, the page shows it as stalled, and starting again picks up what is left.
        logger.exception("shortlist run %s failed", run_id)
        return "done"
    finally:
        await engine.dispose()
