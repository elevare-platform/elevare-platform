"""Pydantic and dataclass schemas for the AI module."""

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.modules.ai.enums import (
    CVParsingStatus,
    JobDescriptionField,
    JobDescriptionMode,
)


class MatchResult(BaseModel):
    """Result of a keyword-based candidate-to-job match computation."""

    score: int
    matched_keywords: list[str]
    total_job_keywords: int
    computed_at: datetime


class MatchRequest(BaseModel):
    """Request payload for triggering a match score computation."""

    candidate_id: uuid.UUID
    job_id: uuid.UUID


class SubmissionResponse(BaseModel):
    """Response schema for a parsed CV submission record."""

    id: uuid.UUID
    uploaded_by_email: str | None = None
    filename: str
    parse_status: CVParsingStatus
    parsed_data: dict | None = None
    deterministic_data: dict | None = None
    llm_data: dict | None = None
    flag_reasons: list[str] | None = None
    created_at: datetime
    # The talent pool CV made from this upload (None when the upload made none, e.g. a CV read on
    # the CV Parser page only), and whether it was taken out of the pool ("Remove from pool").
    talent_pool_profile_id: uuid.UUID | None = None
    removed_from_pool: bool = False
    # A candidate's own CV (attached to their account): an admin does not edit or approve it.
    candidate_owned: bool = False

    model_config = ConfigDict(from_attributes=True)

    @classmethod
    def from_submission(cls, submission, review: "SubmissionReviewInfo | None" = None) -> "SubmissionResponse":
        """Build a SubmissionResponse from an ORM ParsedCVSubmission instance."""
        review = review or SubmissionReviewInfo()
        return cls(
            id=submission.id,
            uploaded_by_email=(
                submission.uploader.email if submission.uploader else None
            ),
            filename=submission.filename,
            parse_status=submission.parse_status,
            parsed_data=submission.parsed_data,
            deterministic_data=submission.deterministic_data,
            llm_data=submission.llm_data,
            flag_reasons=submission.flag_reasons,
            created_at=submission.created_at,
            talent_pool_profile_id=review.talent_pool_profile_id,
            removed_from_pool=review.removed_from_pool,
            candidate_owned=review.candidate_owned,
        )


@dataclass
class SubmissionReviewInfo:
    """What the review screen needs to know about an upload beyond the row itself."""

    talent_pool_profile_id: uuid.UUID | None = None
    removed_from_pool: bool = False
    candidate_owned: bool = False


class FlaggedCVFieldsUpdate(BaseModel):
    """An admin's corrections to what was read from a flagged CV. Only the fields sent change;
    sending null clears a field. Email is not here: it is how the same person is recognised."""

    model_config = ConfigDict(extra="forbid")

    full_name: str | None = Field(default=None, max_length=200)
    current_title: str | None = Field(default=None, max_length=200)
    seniority_level: str | None = Field(default=None, max_length=50)
    years_experience: int | None = Field(default=None, ge=0, le=70)
    location: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=50)
    skills: list[Annotated[str, Field(max_length=100)]] | None = Field(default=None, max_length=100)
    summary: str | None = Field(default=None, max_length=5000)


@dataclass
class FitReasoningResult:
    """Structured output from the LLM fit-reasoning step.

    ``failed`` is True when the call errored, was cut off at the token limit, or
    returned no usable score. ``score`` is then meaningless: callers must not store
    it, because 0 is also a legitimate score for a candidate who is a poor fit. The
    token counts are still filled whenever a reply arrived, because a failed call
    costs money too.
    """

    score: int = 0
    strengths: list[str] = field(default_factory=list)
    weaknesses: list[str] = field(default_factory=list)
    fit_summary: str = ""
    input_tokens: int = 0
    output_tokens: int = 0
    model: str = ""
    failed: bool = False


@dataclass
class InterviewScoringResult:
    """Structured output from the LLM interview-scoring step.

    ``failed`` is True when the call errored, was cut off, or returned no
    usable score. ``score`` is then meaningless: callers must not store it,
    because 0 is also a legitimate score for a genuinely poor interview.
    """

    score: int = 0
    summary: str = ""
    strengths: list[str] = field(default_factory=list)
    weaknesses: list[str] = field(default_factory=list)
    missing_evidence: list[str] = field(default_factory=list)
    contradictions: list[str] = field(default_factory=list)
    # The scorecard report (docs/08_DECISIONS.md, item 31). All optional: a reply without them
    # is still a valid score, shown as before.
    role_assessed: str = ""
    competencies: list[dict] = field(default_factory=list)
    recommendation: str | None = None
    # Set when the interview was scored with a job's scoring profile: the weighted report
    # (rows, points, whether complete, the band, the key flags). ``score`` is then the total
    # only when it is complete.
    weighted: dict | None = None
    # Set when the interview has a practical case: its separate report out of 5 (rows, the case
    # score, whether complete). Never part of ``score`` (docs/08_DECISIONS.md, item 43).
    practical: dict | None = None
    claims_to_verify: list[str] = field(default_factory=list)
    # Questions a human could put to the candidate's referees (the client's assessment record).
    reference_check_questions: list[str] = field(default_factory=list)
    # Technical or access conditions that affected the evidence (a reload, an answer that could
    # not be written down): a reassessment may be needed, and none of it counts against the
    # candidate.
    technical_flags: list[str] = field(default_factory=list)
    candidate_reported: list[str] = field(default_factory=list)
    follow_up_questions: list[str] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    failed: bool = False


Confidence = Literal["high", "medium", "low"]


class CVWorkEntry(BaseModel):
    """One job in a CV's work history, as the extraction model returns it."""

    company: str | None
    title: str | None
    start_date: str | None
    end_date: str | None
    duration_months: int | None
    description: str | None
    is_current: bool


class CVEducationEntry(BaseModel):
    """One education entry in a CV, as the extraction model returns it."""

    institution: str | None
    degree: str | None
    field: str | None
    graduation_year: int | None
    qualification_type: str | None


class CVFieldConfidence(BaseModel):
    """How sure the model is of each part of its answer. A fixed set of keys, not
    a free dictionary, because the structured-output schema must be closed."""

    skills: Confidence
    years_experience: Confidence
    current_title: Confidence
    profession: Confidence
    seniority_level: Confidence
    summary: Confidence
    work_history: Confidence
    education: Confidence


class DraftedInterviewQuestion(BaseModel):
    """One question the model drafted, and the seconds it suggests to answer it."""

    question: str
    seconds: int


class DraftedInterviewQuestions(BaseModel):
    """What the question drafting model must return (sent to the API as a JSON schema).
    Its numbers and wording are checked again before anything is shown or saved
    (interviews/question_rules.py), so this only has to give the API a shape."""

    questions: list[DraftedInterviewQuestion]


class DraftedCompetency(BaseModel):
    """One competency of a drafted scoring profile."""

    name: str
    weight: int


class ScoringProfileDraft(BaseModel):
    """What the scoring profile drafting model must return (sent to the API as a JSON schema). Its
    names and weights are checked and repaired before anything is saved
    (interviews/auto_profile.py), so this only has to give the API a shape."""

    competencies: list[DraftedCompetency]


class InterviewFollowUpDecision(BaseModel):
    """What the follow-up model must return (sent to the API as a JSON schema). When no
    follow-up is needed ``question`` is empty. The wording is checked again before the
    candidate sees it (interviews/strict.py), so this only has to give the API a shape."""

    needs_follow_up: bool
    question: str


class CVExtractionOutput(BaseModel):
    """What the CV extraction model must return. Sent to the API as a JSON schema,
    so the reply always has this shape; "nothing found" is an empty list or null.

    Every field is required (a missing fact is null or an empty list, never an
    omitted key), which is what lets the API enforce the shape.
    """

    full_name: str | None
    skills: list[str]
    years_experience: int | None
    current_title: str | None
    profession: str | None
    seniority_level: Literal["junior", "mid", "senior", "lead", "executive"] | None
    summary: str | None
    work_history: list[CVWorkEntry]
    education: list[CVEducationEntry]
    field_confidence: CVFieldConfidence


class JobContext(BaseModel):
    """Contextual metadata about the job, used to guide AI generation."""

    title: str
    seniority: str | None = None
    skills: list[str] | None = None
    industry: str | None = None
    company_name: str | None = None


class JobDescriptionRequest(BaseModel):
    """Request payload for the AI job description writer."""

    mode: JobDescriptionMode
    field: JobDescriptionField
    current_text: str | None = None
    job_context: JobContext


class JobDescriptionResponse(BaseModel):
    """Response payload from the AI job description writer."""

    generated_text: str
    mode: JobDescriptionMode
    field: JobDescriptionField
