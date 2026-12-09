"""FastAPI router for the candidate ingestion module.

Endpoints:
  GET  /connect/gmail              — initiate OAuth flow, returns auth URL
  GET  /callback/gmail             — OAuth callback, stores tokens
  POST /integrations/{id}/import   — trigger historical import
  GET  /integrations/{id}/runs/{run_id} — poll import status
  GET  /integrations               — list user's integrations
  DELETE /integrations/{id}        — disconnect an integration
"""

from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends, Query
from fastapi.responses import RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.dependencies import get_db, get_redis_client, require_role
from app.core.storage import get_storage_service
from app.modules.ingestion.schema import (
    GmailConnectResponse,
    ImportRunResponse,
    IntegrationResponse,
    TriggerImportRequest,
)
from app.modules.ingestion.service import (
    IngestionService,
    claim_oauth_state,
    issue_oauth_state,
)
from app.modules.users.models import User

logger = logging.getLogger(__name__)

router = APIRouter()

# Mail ingestion (historical import) is the single most expensive ungated
# operation in the codebase — a run can page through up to 200 pages over
# up to 2 hours, and each matching attachment triggers its own CV-parsing
# LLM call. Restricted to admin-only for now (was admin-or-employer);
# revisit as a Professional/Enterprise self-serve perk once it has real
# rate-limiting under it.
_require_admin = require_role("ADMIN")


def _get_service(db: AsyncSession = Depends(get_db)) -> IngestionService:
    return IngestionService(db=db, storage=get_storage_service())


# ------------------------------------------------------------------ #
# OAuth
# ------------------------------------------------------------------ #


@router.get("/connect/gmail", response_model=GmailConnectResponse)
async def connect_gmail(
    current_user: User = Depends(_require_admin),
    service: IngestionService = Depends(_get_service),
    redis=Depends(get_redis_client),
):
    """Initiate Gmail OAuth2 flow. Returns the URL to redirect the user to."""
    state = await issue_oauth_state(redis, current_user.id)
    return GmailConnectResponse(auth_url=service.get_gmail_auth_url(state))


@router.get("/connect/zoho", response_model=GmailConnectResponse)
async def connect_zoho(
    current_user: User = Depends(_require_admin),
    service: IngestionService = Depends(_get_service),
    redis=Depends(get_redis_client),
):
    """Initiate Zoho Mail OAuth2 flow. Returns the URL to redirect the user to."""
    state = await issue_oauth_state(redis, current_user.id)
    auth_url = service.get_zoho_auth_url(state)
    return GmailConnectResponse(
        auth_url=auth_url,
        message="Redirect the user to auth_url to connect their Zoho Mail account",
    )


@router.get("/callback/gmail")
async def gmail_callback(
    code: str = Query(..., description="OAuth authorisation code from Google"),
    state: str = Query(..., description="State parameter echoed back by Google"),
    service: IngestionService = Depends(_get_service),
    redis=Depends(get_redis_client),
):
    """OAuth callback — Google redirects here after the user approves.

    Stores the integration then redirects the browser back to the
    frontend mail ingestion page with a success indicator.
    """
    user_id = await claim_oauth_state(redis, state)
    if user_id is None:
        logger.warning("Gmail OAuth callback with an unknown or used state")
        return RedirectResponse(
            url=f"{settings.app_url}/admin/mail-ingestion?connected=error",
            status_code=302,
        )

    try:
        await service.handle_gmail_callback(
            code=code,
            state=state,
            requesting_user_id=user_id,
        )
    except Exception:
        return RedirectResponse(
            url=f"{settings.app_url}/admin/mail-ingestion?connected=error",
            status_code=302,
        )

    # Redirect back to the frontend — the page will reload integrations
    return RedirectResponse(
        url=f"{settings.app_url}/admin/mail-ingestion?connected=success",
        status_code=302,
    )


@router.get("/callback/zoho")
async def zoho_callback(
    code: str = Query(..., description="OAuth authorisation code from Zoho"),
    state: str = Query(..., description="State parameter echoed back by Zoho"),
    service: IngestionService = Depends(_get_service),
    redis=Depends(get_redis_client),
):
    """OAuth callback — Zoho redirects here after the user approves."""
    user_id = await claim_oauth_state(redis, state)
    if user_id is None:
        logger.warning("Zoho OAuth callback with an unknown or used state")
        return RedirectResponse(
            url=f"{settings.app_url}/admin/mail-ingestion?connected=error",
            status_code=302,
        )

    try:
        await service.handle_zoho_callback(
            code=code,
            state=state,
            requesting_user_id=user_id,
        )
    except Exception:
        logger.exception("Zoho OAuth callback failed for user %s", user_id)
        return RedirectResponse(
            url=f"{settings.app_url}/admin/mail-ingestion?connected=error",
            status_code=302,
        )

    return RedirectResponse(
        url=f"{settings.app_url}/admin/mail-ingestion?connected=success",
        status_code=302,
    )


# ------------------------------------------------------------------ #
# Integrations
# ------------------------------------------------------------------ #


@router.get("/integrations", response_model=list[IntegrationResponse])
async def list_integrations(
    current_user: User = Depends(_require_admin),
    service: IngestionService = Depends(_get_service),
):
    """List all mail integrations for the current user."""
    integrations = await service.get_integration_status(current_user.id)
    return [IntegrationResponse.model_validate(i) for i in integrations]


@router.delete("/integrations/{integration_id}", status_code=204)
async def disconnect_integration(
    integration_id: uuid.UUID,
    current_user: User = Depends(_require_admin),
    service: IngestionService = Depends(_get_service),
):
    """Disconnect a mail integration and wipe its stored tokens."""
    await service.disconnect_integration(integration_id, current_user.id)


# ------------------------------------------------------------------ #
# Import
# ------------------------------------------------------------------ #


@router.post(
    "/integrations/{integration_id}/import",
    response_model=ImportRunResponse,
    status_code=202,
)
async def trigger_import(
    integration_id: uuid.UUID,
    body: TriggerImportRequest = TriggerImportRequest(),
    current_user: User = Depends(_require_admin),
    service: IngestionService = Depends(_get_service),
):
    """Import every CV in a connected mailbox into the talent pool.

    Returns immediately with a run ID. Poll GET /runs/{run_id} for progress.
    The body's fields are ignored (see TriggerImportRequest).
    """
    run = await service.trigger_historical_import(
        integration_id=integration_id,
        requesting_user_id=current_user.id,
    )
    return ImportRunResponse.model_validate(run)


@router.get(
    "/integrations/{integration_id}/runs/{run_id}",
    response_model=ImportRunResponse,
)
async def get_import_run(
    integration_id: uuid.UUID,
    run_id: uuid.UUID,
    current_user: User = Depends(_require_admin),
    service: IngestionService = Depends(_get_service),
):
    """Poll the status of an import run."""
    run = await service.get_import_run_status(run_id, current_user.id)
    return ImportRunResponse.model_validate(run)
