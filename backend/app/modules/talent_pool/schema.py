"""Pydantic schemas for the talent pool module."""

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, field_validator

from app.modules.talent_pool.models import TalentPoolProfiles


class TalentPoolSubmitRequest(BaseModel):
    """Request body for submitting an application to the talent pool."""

    model_config = ConfigDict(from_attributes=True)

    sourced_for_job_id: uuid.UUID | None = None
    source: str = "email"  # email, referral, linkedin, other
    source_note: str | None = None


class TalentPoolStatusUpdateRequest(BaseModel):
    """Payload for updating a talent pool profile's status."""

    status: str  # new, shortlisted, archived
    # The job this status is for (plan 5B: a CV has a status per job). Left out, the job the CV
    # is on; a CV on no job then gets a 422.
    job_id: uuid.UUID | None = None


class TalentPoolEmailUpdateRequest(BaseModel):
    """Payload for an employer-entered override email on a sourced candidate."""

    email: EmailStr


MAX_NAME_CHARS = 120


class TalentPoolNameUpdateRequest(BaseModel):
    """Payload for the name an employer types in when the name read from a CV is wrong. Empty or
    null takes the typed name away, so the name read from the CV is shown again."""

    name: str | None = None

    @field_validator("name")
    @classmethod
    def _clean(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = " ".join(value.split())
        if not cleaned:
            return None
        if len(cleaned) > MAX_NAME_CHARS:
            raise ValueError(f"The name can be at most {MAX_NAME_CHARS} characters.")
        if any(ord(char) < 32 or ord(char) == 127 for char in cleaned):
            raise ValueError("The name cannot contain control characters.")
        return cleaned


class TalentPoolNameResponse(BaseModel):
    """The name shown for a candidate after it was set or cleared."""

    id: uuid.UUID
    candidate_name: str | None
    # True when the name shown is the one an employer typed, not the one read from the CV.
    name_overridden: bool


class TalentPoolProfileResponse(BaseModel):
    """Full talent pool profile returned by the API, enriched with parsed CV data."""

    id: uuid.UUID
    parsed_submission_id: uuid.UUID | None = None
    candidate_profile_id: uuid.UUID | None = None
    source: str
    source_note: str | None = None
    sourced_for_job_id: uuid.UUID | None = None
    added_by: uuid.UUID
    status: str
    promoted_application_id: uuid.UUID | None = None
    promoted_at: datetime | None = None
    last_invite_sent_at: datetime | None = None
    created_at: datetime
    # True until the employer opens this CV, for a CV added after they first used the markers
    # (docs/08_DECISIONS.md, item 35). Only set on the list.
    is_new: bool = False
    # Set on the answer to an upload that found the CV already in the pool: nothing was added,
    # this is the profile that was already there (its job is ``sourced_for_job_id``).
    already_in_pool: bool = False
    # The CV's company (or an admin) took it out of the pool ("Remove from pool", the CV-wide
    # archive). On a job's pipeline ``status`` is the CV's status for that job (plan 5B), so
    # this is how a removed CV is told apart there.
    removed_from_pool: bool = False
    # How many jobs' pipelines the CV is in: "Remove from pool" takes it off all of them, so the
    # screen says so first. Only on the list, and only for someone who may remove it.
    pipeline_job_count: int | None = None
    # On a job's pipeline: this person also applied for the job (the email in the CV is the
    # applicant's account email), so the two rows are one person. Only set on a job's list.
    also_applied: bool = False

    # Enriched from parsed_data — not stored on the model, populated by the service
    candidate_name: str | None = None
    # True when ``candidate_name`` is the one an employer typed in, not the one read from the CV.
    name_overridden: bool = False
    candidate_email: str | None = None
    candidate_current_title: str | None = None
    # General, job-independent CV summary and skills — always valid to show,
    # unlike ai_fit_summary/strengths/weaknesses below which are only
    # meaningful next to a specific job (see ai_score_job_hash staleness
    # handling in get_profile).
    summary: str | None = None
    skills: list[str] = []

    ai_score: int | None = None
    ai_fit_summary: str | None = None
    ai_strengths: list[str] | None = None
    ai_weaknesses: list[str] | None = None
    ai_score_computed_at: datetime | None = None
    # Why there is no score: "CV_UNREADABLE" or "SCORING_FAILED"; None otherwise.
    # Unlike the assessment above it is never hidden for being stale: it explains
    # the absence of a score.
    ai_score_failure: str | None = None

    # Populated by the service only once the requester's access is verified —
    # never present on an unentitled fetch.
    cv_download_url: str | None = None

    # Populated by list_profiles only (get_profile has already resolved
    # access by the time it returns) — lets the frontend decide whether to
    # show "View CV" or "Request Introduction" without a per-row API call.
    ownership: str | None = None  # "self_registered" | "own_sourced" | "admin_sourced"
    has_cv_access: bool | None = None

    model_config = ConfigDict(from_attributes=True)


class TalentPoolPromoteResponse(BaseModel):
    """Response after a talent pool promotion attempt."""

    message: str
    status: str  # "invite_sent" or "conflict"
    conflict_email: str | None = None  # populated when an active user already exists


class TalentMatchResponse(BaseModel):
    """Single AI-matched talent pool profile returned to the employer."""

    model_config = ConfigDict(from_attributes=True)

    profile_id: uuid.UUID
    similarity_score: int
    candidate_name: str | None = None
    current_title: str | None = None
    profession: str | None = None
    years_of_experience: int | None = None
    location: str | None = None
    top_skills: list[str] = []
    candidate_profile_id: uuid.UUID | None = None  # None for sourced-only CVs
    ownership: Literal["self_registered", "own_sourced", "admin_sourced"]
    cv_download_url: str | None = None

    ai_strengths: list[str] | None = None
    ai_weaknesses: list[str] | None = None
    ai_fit_summary: str | None = None
    is_new: bool = False
    matched_skills: list[str] = []

    @classmethod
    def from_match(
        cls,
        profile: "TalentPoolProfiles",
        similarity_score: int,
        candidate_name: str | None = None,
        current_title: str | None = None,
        profession: str | None = None,
        years_of_experience: int | None = None,
        location: str | None = None,
        top_skills: list[str] | None = None,
        matched_skills: list[str] | None = None,
        ownership: str = "admin_sourced",
        cv_download_url: str | None = None,
        is_new: bool = False,
        assessment=None,
    ) -> "TalentMatchResponse":
        """``assessment``: the CV's score for this job (its plan 5B entry), only when it is
        current for the job's inputs; None shows no assessment."""
        return cls(
            profile_id=profile.id,
            similarity_score=max(0, min(100, similarity_score)),
            candidate_name=candidate_name,
            current_title=current_title,
            profession=profession,
            years_of_experience=years_of_experience,
            location=location,
            top_skills=top_skills or [],
            matched_skills=matched_skills or [],
            candidate_profile_id=profile.candidate_profile_id,
            ownership=ownership,
            cv_download_url=cv_download_url,
            ai_strengths=assessment.ai_strengths if assessment is not None else None,
            ai_weaknesses=assessment.ai_weaknesses if assessment is not None else None,
            ai_fit_summary=assessment.ai_fit_summary if assessment is not None else None,
            is_new=is_new,
        )


class TalentMatchListResponse(BaseModel):
    items: list[TalentMatchResponse]
    count: int
    job_id: uuid.UUID
