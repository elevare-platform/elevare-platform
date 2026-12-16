"""Layer 7 — LLM extraction result dataclass.

Defines the structured output expected from the LLM extraction step
(Claude). The actual API call is made in the AI service layer.
"""

from dataclasses import dataclass, field

# Saved as a submission's ``error_message`` when the model could not be reached. It marks a CV
# that was never read (as opposed to one that cannot be read), so it can be found and read again.
CV_READ_FAILED_MESSAGE = "The CV could not be read because the reading service was unavailable"


class CVReadFailed(Exception):
    """The model could not be reached (no credit, rate limit, network), so the CV was not read.

    The other layers may still have matched a few skills. Saving those as the result used to
    make an unread CV look like a read one, so this fails the whole read instead.
    ``r2_key`` is where the file is stored, set once it is, so a retry need not carry the file.
    """

    def __init__(self, message: str = CV_READ_FAILED_MESSAGE) -> None:
        super().__init__(message)
        self.r2_key: str | None = None


@dataclass
class LLMExtractionResult:
    """Structured output from the LLM CV extraction step."""

    model: str = ""
    # True when a usable reply came back, so a missing name means "the CV has none", not "not read".
    answered: bool = False
    full_name: str | None = None
    skills: list[str] = field(default_factory=list)
    years_experience: int | None = None
    current_title: str | None = None
    profession: str | None = None
    seniority_level: str | None = None
    summary: str | None = None
    work_history: list[dict] = field(default_factory=list)
    education: list[dict] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    field_confidence: dict[str, str] = field(
        default_factory=lambda: {
            "skills": "low",
            "years_experience": "low",
            "current_title": "low",
            "profession": "low",
            "seniority_level": "low",
            "summary": "low",
            "work_history": "low",
            "education": "low",
        }
    )
