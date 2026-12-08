"""What an import or a sync does when the mail provider fails, and where the sync starts from."""

from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app.modules.ingestion import tasks as ingestion_tasks
from app.modules.ingestion.adapters import gmail, zoho
from app.modules.ingestion.adapters.base import MailLoginError
from app.modules.ingestion.enums import ImportStatus, IntegrationStatus
from app.modules.ingestion.schema import TriggerImportRequest
from app.modules.ingestion.service import IngestionService

from .test_resumable_import import (
    _make_connected_integration,
    _make_run,
    _no_attachment_message,
    _patch_run_import_to_use_test_session,
)

FOR_NOW = MailLoginError("Zoho refused the login for now", permanent=False)
FOR_GOOD = MailLoginError("Reconnect the mailbox", permanent=True)


@pytest.fixture
def adapter(db_session, monkeypatch):
    """A mailbox of one page with one email and no CV, newest message at cursor "start"."""
    _patch_run_import_to_use_test_session(monkeypatch, db_session)
    box = AsyncMock()
    box.get_current_history_id.return_value = "start"
    box.list_messages.return_value = (["m1"], None)
    box.get_message.side_effect = _no_attachment_message
    monkeypatch.setattr(IngestionService, "get_valid_adapter", AsyncMock(return_value=box))
    monkeypatch.setattr(IngestionService, "ensure_fresh_token", AsyncMock())
    return box


async def start(db_session, **run):
    integration = await _make_connected_integration(db_session)
    return integration, await _make_run(db_session, integration.id, **run)


# --- where the sync starts from ---------------------------------------------------------------


async def test_the_sync_starts_from_when_the_import_started(db_session, adapter):
    integration, run = await start(db_session)

    async def mail_arrives_meanwhile(**kwargs):
        assert integration.sync_cursor == "start"  # already set before the first page
        integration.sync_cursor = "moved on by the sync"
        return ["m1"], None

    adapter.list_messages.side_effect = mail_arrives_meanwhile

    await ingestion_tasks._run_import_async(str(run.id), str(integration.id))

    assert run.status == ImportStatus.COMPLETED.value
    assert integration.sync_cursor == "moved on by the sync"


async def test_a_cursor_that_could_not_be_set_at_the_start_is_set_at_the_end(db_session, adapter):
    adapter.get_current_history_id.side_effect = [httpx.ConnectError("down"), "late"]
    integration, run = await start(db_session)

    await ingestion_tasks._run_import_async(str(run.id), str(integration.id))

    assert run.status == ImportStatus.COMPLETED.value
    assert integration.sync_cursor == "late"


# --- a failure part way -------------------------------------------------------------------------


async def test_a_failure_that_will_be_retried_keeps_the_run_going_from_the_next_page(
    db_session, adapter
):
    adapter.list_messages.side_effect = [(["m1"], "page-2"), httpx.ConnectError("down")]
    integration, run = await start(db_session)
    ids = (str(run.id), str(integration.id))

    with pytest.raises(httpx.ConnectError):
        await ingestion_tasks._run_import_async(*ids, final_attempt=False)

    assert (run.status, run.resume_page_token) == (ImportStatus.RUNNING.value, "page-2")

    adapter.list_messages.side_effect = [(["m2"], None)]
    await ingestion_tasks._run_import_async(*ids, final_attempt=False)

    assert adapter.list_messages.await_args.kwargs["page_token"] == "page-2"
    assert run.status == ImportStatus.COMPLETED.value
    assert run.total_emails_found == 2


async def test_the_last_failure_fails_the_run_but_leaves_the_mailbox_connected(
    db_session, adapter
):
    adapter.list_messages.side_effect = FOR_NOW
    integration, run = await start(db_session)

    with pytest.raises(MailLoginError):
        await ingestion_tasks._run_import_async(str(run.id), str(integration.id))

    assert (run.status, run.error_message) == (ImportStatus.FAILED.value, str(FOR_NOW))
    assert integration.status == IntegrationStatus.CONNECTED.value


async def test_a_login_that_is_gone_fails_at_once_and_asks_for_a_reconnect(db_session, adapter):
    adapter.list_messages.side_effect = FOR_GOOD
    integration, run = await start(db_session)

    await ingestion_tasks._run_import_async(  # does not raise, so Celery does not retry
        str(run.id), str(integration.id), final_attempt=False
    )

    assert run.status == ImportStatus.FAILED.value
    assert integration.status == IntegrationStatus.ERROR.value


@pytest.mark.parametrize(
    ("error", "status"),
    [(FOR_NOW, IntegrationStatus.CONNECTED), (FOR_GOOD, IntegrationStatus.ERROR)],
)
async def test_only_a_login_that_is_gone_stops_the_sync(
    db_session, monkeypatch, adapter, error, status
):
    monkeypatch.setattr(IngestionService, "get_valid_adapter", AsyncMock(side_effect=error))
    integration = await _make_connected_integration(db_session, sync_cursor="1")

    await ingestion_tasks._sync_one(integration)

    assert integration.status == status.value


# --- the login replies ----------------------------------------------------------------------------


async def refresh(module, status_code, body, **extra):
    reply = httpx.Response(status_code, json=body, request=httpx.Request("POST", "https://x.test"))
    with patch("httpx.AsyncClient.post", AsyncMock(return_value=reply)):
        return await module.refresh_access_token(
            refresh_token="r", client_id="c", client_secret="s", **extra
        )


@pytest.mark.parametrize(("error", "permanent"), [("invalid_code", True), ("Access Denied", False)])
async def test_a_login_zoho_refuses_with_a_200_is_a_clear_error(error, permanent):
    with pytest.raises(MailLoginError, match=error) as refused:
        await refresh(zoho, 200, {"error": error}, accounts_url="https://accounts.zoho.com")

    assert refused.value.permanent is permanent


async def test_a_revoked_google_login_asks_for_a_reconnect():
    with pytest.raises(MailLoginError) as refused:
        await refresh(gmail, 400, {"error": "invalid_grant"})

    assert refused.value.permanent is True


# --- no job, no search ------------------------------------------------------------------------------


async def test_a_job_or_search_sent_by_an_old_page_is_ignored(db_session, monkeypatch):
    from app.modules.ingestion.router import trigger_import

    queued = MagicMock()
    monkeypatch.setattr(ingestion_tasks.run_historical_import_task, "delay", queued)
    integration = await _make_connected_integration(db_session)
    body = TriggerImportRequest(
        query_filter='has:attachment "Junior Quantity Surveyor"',
        sourced_for_job_id="f9d2cd55-a851-4562-a06c-56266f723581",
    )

    run = await trigger_import(
        integration.id,
        body,
        current_user=MagicMock(id=integration.user_id),
        service=IngestionService(db_session, AsyncMock()),
    )

    assert run.query_filter == "has:attachment"
    queued.assert_called_once_with(str(run.id), str(integration.id))
