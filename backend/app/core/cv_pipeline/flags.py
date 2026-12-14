"""Why a CV read is flagged for review: the single rule, for a fresh read and for a read served
from the parse cache.

A flagged CV is kept out of Talent Matches and Candidate Search until an admin approves it
(docs/08_DECISIONS.md, 2026-12-14). The cache holds only the read (``parsed_data``), not its
status, so a CV uploaded again was saved as "completed" and skipped review. The facts the rule
needs are all in the read itself, so it is applied again to a cached read.
"""

from app.core.cv_pipeline.usability import UNREADABLE_REASON, parsed_data_is_usable

LOW_CONFIDENCE_BELOW = 0.6
NOT_ENGLISH_REASON = "CV is not written in English"
SCANNED_REASON = "Scanned PDF — OCR used"
LOW_CONFIDENCE_REASON = "Low confidence extraction"


def flag_reasons(
    *, usable: bool, is_english: bool, is_scanned: bool, confidence: float | None
) -> list[str]:
    """The reasons to flag a read, in a fixed order; empty means it was read cleanly."""
    reasons = []
    if not usable:
        reasons.append(UNREADABLE_REASON)
    if not is_english:
        reasons.append(NOT_ENGLISH_REASON)
    if is_scanned:
        reasons.append(SCANNED_REASON)
    if confidence is not None and confidence < LOW_CONFIDENCE_BELOW:
        reasons.append(LOW_CONFIDENCE_REASON)
    return reasons


def flag_reasons_for_parsed(parsed_data: dict) -> list[str]:
    """``flag_reasons`` for a stored read. A fact missing from an older read flags nothing."""
    usable = parsed_data.get("usable")
    return flag_reasons(
        usable=parsed_data_is_usable(parsed_data) if usable is None else bool(usable),
        is_english=parsed_data.get("is_english") is not False,
        is_scanned=parsed_data.get("is_scanned") is True,
        confidence=parsed_data.get("overall_confidence"),
    )
