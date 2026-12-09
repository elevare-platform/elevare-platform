"""Pydantic schemas for the ingestion module API."""

from __future__ import annotations

import uuid
from datetime import datetime

from pydantic import BaseModel, Field


class GmailConnectResponse(BaseModel):
    """Returned when the user initiates Gmail OAuth."""

    auth_url: str
    message: str = "Redirect the user to auth_url to connect their Gmail account"


class ImportRunResponse(BaseModel):
    """Current state of an import run."""

    id: uuid.UUID
    integration_id: uuid.UUID
    status: str
    total_emails_found: int
    emails_processed: int
    emails_skipped: int
    emails_failed: int
    emails_deduplicated: int
    started_at: datetime | None
    completed_at: datetime | None
    error_message: str | None
    query_filter: str | None
    created_at: datetime

    model_config = {"from_attributes": True}


class IntegrationResponse(BaseModel):
    """Safe representation of a MailIntegration — no tokens exposed."""

    id: uuid.UUID
    provider: str
    status: str
    email_address: str | None
    last_synced_at: datetime | None
    created_at: datetime
    # Most recent import run for this integration, if any — lets the
    # frontend show live/last-known progress on page load without the
    # user having to keep a browser tab open or remember a run id.
    latest_run: ImportRunResponse | None = None

    model_config = {"from_attributes": True}


class TriggerImportRequest(BaseModel):
    """Optional body for POST /integrations/{id}/import. Both fields are ignored.

    An import always brings in the whole mailbox with no job. Choosing a job used to put
    every CV in the mailbox on that job and pay to score each one. The fields are still
    accepted so a page loaded before this change keeps working.
    """

    query_filter: str | None = Field(default=None, deprecated=True)
    sourced_for_job_id: uuid.UUID | None = Field(default=None, deprecated=True)
