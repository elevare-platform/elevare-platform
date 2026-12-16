"""AI service module — AIService interface and concrete implementations."""

import json
import logging
import re
from abc import ABC, abstractmethod
from datetime import UTC, datetime

import numpy as np
from openai import AsyncOpenAI

from app.core.config import settings
from app.core.cv_pipeline.layer7_llm import CVReadFailed, LLMExtractionResult
from app.core.provider_alerts import report_if_credit_exhausted

from .schema import (
    CVExtractionOutput,
    FitReasoningResult,
    InterviewScoringResult,
    MatchResult,
)
from .structured import call_structured

logger = logging.getLogger(__name__)

_STOP_WORDS = {
    "the",
    "and",
    "or",
    "for",
    "to",
    "a",
    "in",
    "of",
    "with",
    "is",
    "are",
    "we",
    "you",
    "will",
    "experience",
    "required",
    "must",
    "have",
    "able",
    "good",
    "strong",
    "excellent",
    "knowledge",
    "understanding",
    "work",
    "working",
    "team",
    "role",
    "position",
    "candidate",
    "looking",
}


def _tokenise(text: str) -> set[str]:
    """Lowercase, strip punctuation, split, remove stop words."""
    tokens = re.split(r"[\s\.,\-\/\(\)\[\]]+", text.lower())
    return {t for t in tokens if t and t not in _STOP_WORDS}


class AIService(ABC):
    """Abstract base class defining the AI service interface."""

    @abstractmethod
    async def compute_match_score(
        self,
        candidate_skills: list[str],
        job_description: str,
        job_title: str,
        required_skills: list[str] | None = None,
        candidate_embedding: list[float] | None = None,
        job_embedding: list[float] | None = None,
    ) -> MatchResult:
        """Compute a match score between a candidate's skills and a job.

        `candidate_embedding`/`job_embedding`, when both given, let an
        embedding-capable implementation score by semantic similarity
        instead of keyword overlap — see EmbeddingAIService. Implementations
        that don't support embeddings simply ignore them.
        """
        ...

    @abstractmethod
    async def extract_cv_data(
        self,
        already_extracted: dict,
        model: str | None = None,
        full_text: str = "",
    ) -> LLMExtractionResult:
        """Extract structured data from a CV using AI.

        `full_text` is the whole CV, and the only source the model reads;
        `already_extracted` is what the deterministic and NLP layers found.
        """
        ...

    @abstractmethod
    async def generate_fit_reasoning(
        self,
        candidate_context: str,
        job_context: str,
        model: str | None = None,
    ) -> "FitReasoningResult":
        """Generate fit score and qualitative reasoning for a candidate-job pair."""
        ...

    @abstractmethod
    async def generate_embedding(self, text: str) -> list[float]:
        """Generate a 1536-dim embedding vector for the given text."""
        ...

    @abstractmethod
    async def compute_similarity_score(
        self,
        candidate_embedding: list[float],
        job_embedding: list[float],
    ) -> int:
        """Compute cosine similarity between two embeddings, scaled to 0-100."""
        ...

    @abstractmethod
    async def generate_job_description_text(
        self,
        mode: str,
        field: str,
        current_text: str | None,
        job_context,
    ) -> str:
        """Generate or improve a job description field using AI."""
        ...


class KeywordAIService(AIService):
    """Deterministic keyword-matching implementation of AIService."""

    async def compute_match_score(
        self,
        candidate_skills: list[str],
        job_description: str,
        job_title: str,
        required_skills: list[str] | None = None,
        candidate_embedding: list[float] | None = None,
        job_embedding: list[float] | None = None,
    ) -> MatchResult:
        """Score a candidate against a job using keyword matching.

        Ignores candidate_embedding/job_embedding — this is the
        no-API-key fallback and never computes embeddings.
        """
        if required_skills:
            required_lower = [s.lower() for s in required_skills]
            matched = [s for s in candidate_skills if s.lower() in required_lower]
            total = len(required_skills)
        else:
            job_tokens = _tokenise(f"{job_title} {job_description}")
            matched = [s for s in candidate_skills if s.lower() in job_tokens]
            total = len(job_tokens)

        score = round(len(matched) / total * 100) if total > 0 else 0
        score = max(0, min(100, score))

        return MatchResult(
            score=score,
            matched_keywords=matched,
            total_job_keywords=total,
            computed_at=datetime.now(UTC),
        )

    async def extract_cv_data(
        self,
        already_extracted: dict,
        model: str | None = None,
        full_text: str = "",
    ) -> "LLMExtractionResult":
        """Return an empty extraction result (keyword service does not parse CVs)."""
        from app.core.cv_pipeline.layer7_llm import LLMExtractionResult

        return LLMExtractionResult()

    async def generate_fit_reasoning(
        self,
        candidate_context: str,
        job_context: str,
        model: str | None = None,
    ) -> "FitReasoningResult":
        """Delegate fit reasoning to MockAIService."""
        return await MockAIService().generate_fit_reasoning(
            candidate_context, job_context
        )

    async def generate_embedding(self, text: str) -> list[float]:
        """Generate a 1536-dim embedding vector for the given text."""
        raise NotImplementedError()

    async def compute_similarity_score(
        self,
        candidate_embedding: list[float],
        job_embedding: list[float],
    ) -> int:
        """Compute cosine similarity between two embeddings, scaled to 0-100."""
        raise NotImplementedError()

    async def generate_job_description_text(
        self,
        mode: str,
        field: str,
        current_text: str | None,
        job_context,
    ) -> str:
        """Return a template-based fallback — no LLM required."""
        field_label = field.replace("_", " ")
        if current_text and current_text.strip():
            return f"[Improved] {current_text.strip()}"
        return f"[Generated {field_label} for {job_context.title}]"


class MockAIService(AIService):
    """Fixed-score implementation for tests — no real computation."""

    async def compute_match_score(
        self,
        candidate_skills: list[str],
        job_description: str,
        job_title: str,
        required_skills: list[str] | None = None,
        candidate_embedding: list[float] | None = None,
        job_embedding: list[float] | None = None,
    ) -> MatchResult:
        """Return a fixed score of 75 for test purposes."""
        return MatchResult(
            score=75,
            matched_keywords=candidate_skills[:3] if candidate_skills else [],
            total_job_keywords=10,
            computed_at=datetime.now(UTC),
        )

    async def extract_cv_data(
        self,
        already_extracted: dict,
        model: str | None = None,
        full_text: str = "",
    ) -> LLMExtractionResult:
        """Return an empty extraction result for test purposes."""
        return LLMExtractionResult()

    async def generate_fit_reasoning(
        self,
        candidate_context: str,
        job_context: str,
        model: str | None = None,
    ) -> "FitReasoningResult":
        """Return a canned fit reasoning result for test purposes."""
        return FitReasoningResult(
            score=55,
            strengths=["Strong technical background", "Relevant experience"],
            weaknesses=["Limited leadership exposure"],
            fit_summary="Candidate shows solid alignment with core requirements. Minor gaps in seniority expectations.",
        )

    async def generate_embedding(self, text: str) -> list[float]:
        """Generate a 1536-dim embedding vector for the given text."""
        return [0.1] * 1536

    async def compute_similarity_score(
        self,
        candidate_embedding: list[float],
        job_embedding: list[float],
    ) -> int:
        """Compute cosine similarity between two embeddings, scaled to 0-100."""
        return 75

    async def generate_job_description_text(
        self,
        mode: str,
        field: str,
        current_text: str | None,
        job_context,
    ) -> str:
        """Return a fixed string for test purposes."""
        return f"Mock generated text for {field} in {mode} mode."


class AnthropicCVExtractionService(AIService):
    """CV extraction and fit reasoning service backed by the Anthropic Claude API."""

    def __init__(self) -> None:
        """Initialise the Anthropic async client using the configured API key."""
        import anthropic

        self._client = anthropic.AsyncAnthropic(api_key=settings.anthropic_api_key)

    async def decide_interview_follow_up(
        self,
        *,
        question: str,
        answer: str,
        interview_brief: str,
        earlier_exchange: str = "",
        probes_left: int = 1,
        prepared_probes: list[str] | None = None,
        only_prepared: bool = False,
    ) -> str | None:
        """Decide whether a strict-interview answer needs a follow-up question.

        ``prepared_probes`` are the employer's own probes for this question; with
        ``only_prepared`` the model may only pick one of them (the caller checks it did).

        Returns the follow-up exactly as the model wrote it, or ``None`` when none is needed
        OR the call failed or its reply cannot be used: a follow-up is a nicety, so any
        trouble means the interview simply carries on to the next question. The caller checks
        the wording before the candidate sees it. A cheap, fast model is enough. The answer
        is the candidate's own speech and goes to the model as data (see the prompt).
        """
        from app.modules.ai.prompts.interview_follow_up import (
            build_interview_follow_up_prompt,
            follow_up_system_prompt,
        )

        from .schema import InterviewFollowUpDecision

        try:
            result = await call_structured(
                self._client,
                model=settings.anthropic_model_fast,
                max_tokens=400,
                system=follow_up_system_prompt(
                    has_prepared=bool(prepared_probes), only_prepared=only_prepared
                ),
                user=build_interview_follow_up_prompt(
                    question=question,
                    answer=answer,
                    interview_brief=interview_brief,
                    earlier_exchange=earlier_exchange,
                    probes_left=probes_left,
                    prepared_probes=prepared_probes,
                ),
                output_type=InterviewFollowUpDecision,
            )
        except Exception as e:
            logger.error("LLM interview follow-up decision failed: %s", e)
            report_if_credit_exhausted(e, where="interview_follow_up")
            return None

        if not result.ok:
            logger.error(
                "LLM interview follow-up returned no usable answer: %s (stop_reason=%s)",
                result.error,
                result.stop_reason,
            )
            return None
        decision = result.parsed
        return decision.question if decision.needs_follow_up else None

    async def draft_scoring_profile(
        self, *, job_context: str, interview_brief: str, questions: list[str]
    ) -> list[dict] | None:
        """Draft the competencies (name and weight) a job without a scoring profile will be scored
        on, from the role and its interview questions. Returns the model's list as it wrote it
        (``[{"name", "weight"}, ...]``), or ``None`` when the call failed or its reply cannot be
        used: the caller checks and repairs it before saving anything, and a failure just means
        this interview is scored by the simple scorecard."""
        from app.modules.ai.prompts.scoring_profile_draft import (
            SCORING_PROFILE_DRAFT_SYSTEM_PROMPT,
            build_scoring_profile_draft_prompt,
        )

        from .schema import ScoringProfileDraft

        try:
            result = await call_structured(
                self._client,
                model=settings.anthropic_model,
                max_tokens=800,
                system=SCORING_PROFILE_DRAFT_SYSTEM_PROMPT,
                user=build_scoring_profile_draft_prompt(
                    job_context=job_context, interview_brief=interview_brief, questions=questions
                ),
                output_type=ScoringProfileDraft,
            )
        except Exception as e:
            logger.error("LLM scoring profile draft failed: %s", e)
            report_if_credit_exhausted(e, where="scoring_profile_draft")
            return None

        if not result.ok:
            logger.error(
                "LLM scoring profile draft returned no usable answer: %s (stop_reason=%s)",
                result.error,
                result.stop_reason,
            )
            return None
        return [{"name": item.name, "weight": item.weight} for item in result.parsed.competencies]

    async def draft_interview_questions(
        self,
        *,
        title: str,
        seniority: str | None,
        required_skills: list[str] | None,
        requirements: str | None,
        about_the_role: str | None,
        interview_brief: str,
        count: int,
        total_seconds: int,
        practical: bool = False,
    ) -> list[tuple[str, int]] | None:
        """Draft a job's strict-interview questions from its interview brief. With ``practical``
        the last question is a practical case (a scenario, scored separately).

        Returns ``(question, seconds)`` pairs exactly as the model gave them, or ``None`` when
        the call failed or the reply cannot be used. The caller cleans and limits them
        (``interviews/question_rules.py``) and the employer edits them: nothing here is
        trusted. A cheap, fast model is enough for a short draft the employer reviews.
        """
        from app.modules.ai.prompts.interview_questions import (
            build_interview_questions_prompt,
            interview_questions_system_prompt,
        )

        from .schema import DraftedInterviewQuestions

        try:
            result = await call_structured(
                self._client,
                model=settings.anthropic_model_fast,
                max_tokens=1500,
                system=interview_questions_system_prompt(practical=practical),
                user=build_interview_questions_prompt(
                    title=title,
                    seniority=seniority,
                    required_skills=required_skills,
                    requirements=requirements,
                    about_the_role=about_the_role,
                    interview_brief=interview_brief,
                    count=count,
                    total_seconds=total_seconds,
                    practical=practical,
                ),
                output_type=DraftedInterviewQuestions,
            )
        except Exception as e:
            logger.error("LLM interview question drafting failed: %s", e)
            report_if_credit_exhausted(e, where="interview_questions")
            return None

        if not result.ok:
            logger.error(
                "LLM interview question drafting returned no usable answer: %s (stop_reason=%s)",
                result.error,
                result.stop_reason,
            )
            return None
        logger.info(
            "Drafted interview questions: %d tokens in, %d out",
            result.input_tokens,
            result.output_tokens,
        )
        return [(item.question, item.seconds) for item in result.parsed.questions]

    # Stub for the existing method - this class only handles CV extraction
    async def compute_match_score(
        self,
        candidate_skills,
        job_description,
        job_title,
        required_skills=None,
        candidate_embedding=None,
        job_embedding=None,
    ):
        """Delegate match scoring to KeywordAIService (this class handles CV extraction only)."""
        return await KeywordAIService().compute_match_score(
            candidate_skills,
            job_description,
            job_title,
            required_skills,
        )

    async def extract_cv_data(
        self,
        already_extracted: dict,
        model: str | None = None,
        full_text: str = "",
    ) -> LLMExtractionResult:
        """Extract structured CV data by calling the Claude API.

        `model` defaults to the fast tiering model — pass
        `settings.anthropic_model` explicitly to force the deep model
        (e.g. when re-running an extraction that the fast model got wrong).

        `full_text` is the whole CV, and all the model reads: the header-matched
        sections used to be sent too, but they only repeated the same text and
        came back empty for a CV with unusual headings.

        The reply is requested as a CVExtractionOutput (a JSON schema enforced by
        the API), so there is no hand parsing; a reply that cannot be used is
        logged with its stop_reason and returns an empty extraction. When the
        API gives no reply at all, CVReadFailed is raised.
        """
        from app.modules.ai.prompts.cv_extraction import (
            CV_EXTRACTION_SYSTEM_PROMPT,
            MAX_FULL_TEXT_CHARS,
            build_user_prompt,
        )

        model = model or settings.anthropic_model_fast

        if len(full_text) > MAX_FULL_TEXT_CHARS:
            logger.warning(
                "CV extraction: full text truncated from %d to %d characters",
                len(full_text),
                MAX_FULL_TEXT_CHARS,
            )

        user_prompt = build_user_prompt(
            already_extracted=already_extracted,
            full_text=full_text,
        )

        try:
            result = await call_structured(
                self._client,
                model=model,
                # 2048 was too tight for a detailed CV (long work history,
                # many skills/education entries): the reply hit the cap
                # mid-string and the CV fell back to an empty, low-confidence
                # extraction. A reply cut off now says so (stop_reason).
                max_tokens=5120,
                system=CV_EXTRACTION_SYSTEM_PROMPT,
                user=user_prompt,
                output_type=CVExtractionOutput,
            )
        except Exception as e:
            # The API itself failed (no credit, network, rate limit): the CV was
            # not read. An empty result here was saved as if it had been.
            logger.error("LLM CV extraction failed: %s", e)
            report_if_credit_exhausted(e, where="cv_extraction")
            raise CVReadFailed() from e

        if not result.ok:
            # A reply arrived but cannot be used (cut off, refused, wrong shape).
            # Still an empty extraction for now (phase B of the CV fix changes
            # what happens next), but the call cost money, so its tokens are kept.
            logger.error(
                "LLM CV extraction returned no usable answer: %s (model=%s, stop_reason=%s)",
                result.error,
                model,
                result.stop_reason,
            )
            return LLMExtractionResult(
                model=model,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
            )

        data = result.parsed
        return LLMExtractionResult(
            model=model,
            answered=True,
            full_name=data.full_name,
            skills=data.skills,
            years_experience=data.years_experience,
            current_title=data.current_title,
            profession=data.profession,
            seniority_level=data.seniority_level,
            summary=data.summary,
            work_history=[entry.model_dump() for entry in data.work_history],
            education=[entry.model_dump() for entry in data.education],
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
            field_confidence=data.field_confidence.model_dump(),
        )

    @staticmethod
    def _fallback_response() -> dict:
        """Return a safe default when Claude fails or returns invalid JSON.

        This is a static method so it can be called from anywhere in the class
        without needing an instance.

        Returns:
            dict: Default response structure with null/empty values.
        """
        return LLMExtractionResult()

    def _parse_response(self, claude_response: str) -> dict:
        """Parse Claude's response, handling multiple formats.

        Handles:
        1. JSON wrapped in code fences: ```json {...} ```
        2. Plain JSON: {...}
        3. Malformed responses

        Args:
            claude_response (str): Raw response text from Claude.

        Returns:
            dict: Parsed response dict, or fallback response if parsing fails.
        """
        if not claude_response or not claude_response.strip():
            return self._fallback_response()

        cleaned_response = claude_response.strip()

        # Try 1: Look for JSON in code fences
        dict_match = re.search(
            r"```(?:json)?\s*(\{.*?\})\s*```", cleaned_response, re.DOTALL
        )

        if dict_match:
            # Found JSON in code fences
            json_str = dict_match.group(1)
            json_str = json_str.replace("```json", "").replace("```", "").strip()

            try:
                result = json.loads(json_str)

                # Validate it is a dictionary
                if not isinstance(result, dict):
                    logger.error(
                        f"Warning: Expected dict, got {type(result)} - returning fallback"
                    )
                    return self._fallback_response()

                return result

            except json.JSONDecodeError as e:
                logger.error(f"Error parsing JSON from code fence: {e}")
                logger.error(f"Attempted to parse: {json_str[:200]}...")
                # Fall through to try plain JSON

        # Try 2: Parse as plain JSON (no code fences)
        try:
            result = json.loads(cleaned_response)

            # Validate it is a dictionary
            if not isinstance(result, dict):
                logger.error(
                    f"Warning: Expected dict, got {type(result)} - returning fallback"
                )
                return self._fallback_response()

            return result

        except json.JSONDecodeError as e:
            logger.error(f"Error parsing plain JSON: {e}")
            logger.error(f"Raw response: {cleaned_response[:200]}...")
            return self._fallback_response()

    async def generate_fit_reasoning(
        self,
        candidate_context: str,
        job_context: str,
        model: str | None = None,
    ) -> "FitReasoningResult":
        """Generate fit score, strengths/weaknesses and summary via Claude.

        `model` defaults to the fast tiering model — pass
        `settings.anthropic_model` explicitly to force the deep model
        (e.g. when re-running a fit-reasoning call the fast model flagged
        as important enough to double-check).
        """
        from app.modules.ai.prompts.fit_reasoning import (
            FIT_REASONING_SYSTEM_PROMPT,
            build_fit_reasoning_prompt,
        )
        from app.modules.ai.schema import FitReasoningResult

        model = model or settings.anthropic_model_fast

        user_prompt = build_fit_reasoning_prompt(
            candidate_context=candidate_context,
            job_context=job_context,
        )

        try:
            response = await self._client.messages.create(
                model=model,
                # 1024 was close to the size of a long answer; a reply cut off at
                # the limit is incomplete JSON and used to be saved as a score of 0.
                max_tokens=2048,
                system=FIT_REASONING_SYSTEM_PROMPT,
                messages=[{"role": "user", "content": user_prompt}],
            )
        except Exception as e:
            # The API itself failed: no reply, so no score and no tokens. Only
            # sizes are logged, never the candidate's or the job's text.
            logger.error(
                "LLM fit reasoning failed: %s (model=%s, prompt_length=%d)",
                e,
                model,
                len(user_prompt),
            )
            report_if_credit_exhausted(e, where="fit_scoring")
            return FitReasoningResult(model=model, failed=True)

        # A reply arrived, so it cost money whatever it says.
        spent = {
            "input_tokens": response.usage.input_tokens,
            "output_tokens": response.usage.output_tokens,
            "model": model,
        }

        if response.stop_reason == "max_tokens":
            logger.error(
                "LLM fit reasoning cut off at max_tokens (model=%s, stop_reason=%s)",
                model,
                response.stop_reason,
            )
            return FitReasoningResult(failed=True, **spent)

        try:
            data = self._parse_response(response.content[0].text)
            # The fallback parser returns a dataclass, not a dict, for unusable
            # text; a missing or non-numeric score is not a score either.
            score = int(data["score"]) if isinstance(data, dict) else None
        except (IndexError, KeyError, TypeError, ValueError, AttributeError):
            score = None

        if score is None:
            logger.error(
                "LLM fit reasoning returned no usable score (model=%s, stop_reason=%s)",
                model,
                response.stop_reason,
            )
            return FitReasoningResult(failed=True, **spent)

        return FitReasoningResult(
            score=max(0, min(100, score)),
            strengths=data.get("strengths") or [],
            weaknesses=data.get("weaknesses") or [],
            fit_summary=data.get("fit_summary") or "",
            **spent,
        )

    async def score_interview_transcript(
        self,
        interview_brief: str,
        transcript: str,
        job_context: str = "",
        interview_conditions: str = "",
        scoring_profile: dict | None = None,
        question_tags: list[dict] | None = None,
        practical_question: dict | None = None,
    ) -> "InterviewScoringResult":
        """Score an interview transcript against the employer's brief via Claude.

        With a ``practical_question`` (``{"number", "text"}``, the interview's practical case) the
        model also rates it on the five practical criteria, and the result carries that report in
        ``practical``, apart from the score.

        With a ``scoring_profile`` (``{"competencies", "bands", "key_min_rating"}``, a job's
        weighted competencies) the model rates exactly those competencies and the weighted
        total, the band and the key flags are worked out here from its ratings (see
        ``interviews/scoring_profile.py``); the result carries them in ``weighted``."""
        from app.modules.ai.interview_scorecard import (
            clean_competencies,
            clean_list,
            clean_recommendation,
            clean_text,
            score_from_competencies,
        )
        from app.modules.ai.prompts.interview_scoring import (
            SCORECARD_RUBRIC,
            build_interview_scoring_prompt,
        )
        from app.modules.ai.schema import InterviewScoringResult
        from app.modules.interviews.practical_case import report as practical_report
        from app.modules.interviews.scoring_profile import normalise, weighted_report

        system_prompt, user_prompt = build_interview_scoring_prompt(
            interview_brief=interview_brief,
            transcript=transcript,
            scoring_rubric=SCORECARD_RUBRIC,
            job_context=job_context,
            interview_conditions=interview_conditions,
            scoring_profile=scoring_profile["competencies"] if scoring_profile else None,
            question_tags=question_tags,
            practical_question=practical_question,
        )

        raw = ""
        input_tokens = 0
        output_tokens = 0

        try:
            response = await self._client.messages.create(
                model=settings.anthropic_model,
                # The scorecard report (competencies, claims, follow-ups) is longer than the
                # old summary, so it gets more room before being cut off.
                max_tokens=6000,
                system=system_prompt,
                messages=[{"role": "user", "content": user_prompt}],
            )
            # A response that arrived was billed even if we can't use it.
            input_tokens = response.usage.input_tokens
            output_tokens = response.usage.output_tokens

            if response.stop_reason == "max_tokens":
                raise ValueError("response was cut off at max_tokens")

            raw = response.content[0].text
            data = self._parse_response(raw)

            # _parse_response returns a non-dict fallback when the JSON is
            # unusable, and a dict without "score" is just as unusable. Both
            # must read as a failure, never as a score of 0.
            if not isinstance(data, dict):
                raise ValueError("response contained no usable score")

            competencies = clean_competencies(data.get("competencies"))
            weighted = None
            if scoring_profile:
                # A scoring profile fixes the competencies, so the model's own overall score is
                # not used at all: the weighted total comes from its ratings, and a competency it
                # did not rate is not assessed (never a zero). Ratings are needed, a score is not.
                if not isinstance(data.get("competencies"), list):
                    raise ValueError("response contained no competency ratings")
                rows = normalise(competencies, scoring_profile["competencies"])
                weighted = weighted_report(
                    rows, scoring_profile["bands"], scoring_profile["key_min_rating"]
                )
                competencies = rows
                score = weighted["score"] if weighted["complete"] else 0
            else:
                if data.get("score") is None:
                    raise ValueError("response contained no usable score")
                # The overall score is the average of the assessed competencies on the scorecard
                # (1 to 5) times 20, as the prompt says. It is worked out here from the model's
                # own ratings so the number always agrees with the table the employer reads; with
                # no usable ratings the model's own overall score stands.
                score = score_from_competencies(competencies)
                if score is None:
                    score = max(0, min(100, int(data["score"])))

            return InterviewScoringResult(
                score=score,
                summary=data.get("summary", ""),
                strengths=data.get("strengths", []),
                weaknesses=data.get("weaknesses", []),
                missing_evidence=data.get("missing_evidence", []),
                contradictions=data.get("contradictions", []),
                role_assessed=clean_text(data.get("role_assessed")),
                competencies=[
                    {**row, "score": row["rating"]} if "rating" in row else row for row in competencies
                ],
                weighted=weighted,
                practical=(
                    practical_report(data.get("practical_case"), practical_question["number"])
                    if practical_question
                    else None
                ),
                recommendation=clean_recommendation(data.get("recommendation")),
                claims_to_verify=clean_list(data.get("claims_to_verify")),
                reference_check_questions=clean_list(data.get("reference_check_questions")),
                technical_flags=clean_list(data.get("technical_flags")),
                candidate_reported=clean_list(data.get("candidate_reported")),
                follow_up_questions=clean_list(data.get("follow_up_questions")),
                input_tokens=input_tokens,
                output_tokens=output_tokens,
            )
        except Exception as e:
            logger.error(
                "LLM Interview Scoring failed: %s | prompt_length=%d | interview_brief=%s",
                e,
                len(user_prompt),
                interview_brief[:300],
            )
            report_if_credit_exhausted(e, where="interview_scoring")
            return InterviewScoringResult(
                failed=True, input_tokens=input_tokens, output_tokens=output_tokens
            )

    async def generate_embedding(self, text: str) -> list[float]:
        """Generate a 1536-dim embedding vector for the given text."""
        raise NotImplementedError()

    async def compute_similarity_score(
        self,
        candidate_embedding: list[float],
        job_embedding: list[float],
    ) -> int:
        """Compute cosine similarity between two embeddings, scaled to 0-100."""
        raise NotImplementedError()

    async def generate_job_description_text(
        self,
        mode: str,
        field: str,
        current_text: str | None,
        job_context,
    ) -> str:
        """Generate or improve a job description field via Claude."""
        from app.modules.ai.enums import JobDescriptionField, JobDescriptionMode
        from app.modules.ai.prompts.job_description import (
            JOB_DESCRIPTION_SYSTEM_PROMPT,
            build_job_description_prompt,
        )

        user_prompt = build_job_description_prompt(
            mode=JobDescriptionMode(mode),
            field=JobDescriptionField(field),
            current_text=current_text,
            job_context=job_context,
        )

        try:
            response = await self._client.messages.create(
                model=settings.anthropic_model,
                max_tokens=1024,
                system=JOB_DESCRIPTION_SYSTEM_PROMPT,
                messages=[{"role": "user", "content": user_prompt}],
            )
            raw = response.content[0].text.strip()
            # Strip any accidental code fences the model may add
            raw = re.sub(r"^```[a-z]*\n?", "", raw)
            raw = re.sub(r"\n?```$", "", raw)
            return raw.strip()
        except Exception as e:
            logger.error(
                "LLM job description generation failed", extra={"error": str(e)}
            )
            report_if_credit_exhausted(e, where="job_description")
            raise


class EmbeddingAIService(AIService):
    """Embedding-based scoring service backed by the OpenAI embedding API."""

    def __init__(self) -> None:
        """Initialise the service; the OpenAI client is created lazily."""
        self._client: AsyncOpenAI | None = None

    async def close(self) -> None:
        """Close the underlying httpx client, if one was created.

        Callers (Celery tasks run via asyncio.run()) must call this before
        their event loop is torn down — otherwise the client's connections
        are only closed later by garbage collection, on a loop that no
        longer exists, which surfaces as a noisy but real resource leak
        ("Event loop is closed") on every embedding task run.
        """
        if self._client is not None:
            await self._client.close()

    def _get_client(self) -> AsyncOpenAI:
        """Lazily construct the OpenAI client so callers that never generate
        embeddings (e.g. cosine-similarity scoring given precomputed
        vectors) don't require OPENAI_API_KEY to be set."""
        if self._client is None:
            self._client = AsyncOpenAI(api_key=settings.openai_api_key)
        return self._client

    async def generate_embedding(self, text: str) -> list[float]:
        """Call OpenAI text-embedding-3-small and return the 1536-dim vector."""
        response = await self._get_client().embeddings.create(
            input=text,
            model="text-embedding-3-small",
        )
        return response.data[0].embedding

    async def compute_similarity_score(
        self, candidate_embedding: list[float], job_embedding: list[float]
    ) -> int:
        """Cosine similarity scaled to 0-100."""
        a = np.array(candidate_embedding)
        b = np.array(job_embedding)

        similarity = np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b))
        return max(0, min(100, round((similarity + 1) / 2 * 100)))

    async def compute_match_score(
        self,
        candidate_skills,
        job_description,
        job_title,
        required_skills=None,
        candidate_embedding=None,
        job_embedding=None,
    ):
        """Embedding-based match score — the same formula Talent Pool and
        Candidate Search already use (cosine similarity, scaled 0-100,
        modulated 0.5-1.0 by skill overlap — see
        talent_pool/service.py::get_top_matches_for_job), so a score means
        the same thing everywhere in the app instead of Applications being
        structurally weaker than the other two surfaces.

        Falls back to keyword matching when either embedding is missing
        (e.g. a candidate profile or job that hasn't been embedded yet) —
        the same fallback behavior this always had, just narrower now that
        the embedding path actually works.
        """
        if candidate_embedding is None or job_embedding is None:
            return await KeywordAIService().compute_match_score(
                candidate_skills, job_description, job_title, required_skills
            )

        from app.modules.ai.scoring_service import compute_skill_overlap_modulator

        a = np.array(candidate_embedding)
        b = np.array(job_embedding)
        cosine_similarity = float(np.dot(a, b) / (np.linalg.norm(a) * np.linalg.norm(b)))
        embedding_score = max(0, min(100, round(cosine_similarity * 100)))

        modulator = compute_skill_overlap_modulator(candidate_skills, required_skills)
        final_score = max(0, min(100, round(embedding_score * modulator)))

        required_lower = {s.lower() for s in (required_skills or [])}
        matched = [s for s in (candidate_skills or []) if s.lower() in required_lower][:3]

        return MatchResult(
            score=final_score,
            matched_keywords=matched,
            total_job_keywords=len(required_skills or []),
            computed_at=datetime.now(UTC),
        )

    async def extract_cv_data(self, already_extracted, model=None, full_text=""):
        """Not implemented — EmbeddingAIService does not extract CV data."""
        raise NotImplementedError("EmbeddingAIService does not extract CV data.")

    async def generate_fit_reasoning(
        self, candidate_context: str, job_context: str, model: str | None = None
    ) -> "FitReasoningResult":
        """Not implemented — EmbeddingAIService does not generate fit reasoning."""
        raise NotImplementedError("EmbeddingAIService does not generate fit reasoning.")

    async def generate_job_description_text(
        self,
        mode: str,
        field: str,
        current_text: str | None,
        job_context,
    ) -> str:
        """Delegate to AnthropicCVExtractionService for job description generation."""
        return await AnthropicCVExtractionService().generate_job_description_text(
            mode, field, current_text, job_context
        )


def get_ai_service() -> AIService:
    """FastAPI dependency — returns EmbeddingAIService when an OpenAI key is configured.

    Falls back to KeywordAIService when the key is absent (CI, local dev without key).
    """
    if settings.openai_api_key:
        return EmbeddingAIService()
    return KeywordAIService()


# Alias used in Phase 12 tests — MockAIService already implements the full interface
MockEmbeddingAIService = MockAIService
