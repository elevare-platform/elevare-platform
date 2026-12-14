"""The one rule for flagging a CV read (core/cv_pipeline/flags.py), for fresh and cached reads."""

from app.core.cv_pipeline.flags import (
    LOW_CONFIDENCE_REASON,
    NOT_ENGLISH_REASON,
    SCANNED_REASON,
    flag_reasons,
    flag_reasons_for_parsed,
)
from app.core.cv_pipeline.usability import UNREADABLE_REASON

CLEAN = {
    "skills": ["Excel"],
    "usable": True,
    "is_english": True,
    "is_scanned": False,
    "overall_confidence": 0.9,
}


def test_a_clean_read_is_not_flagged():
    assert flag_reasons_for_parsed(CLEAN) == []


def test_every_reason_in_a_fixed_order():
    assert flag_reasons(usable=False, is_english=False, is_scanned=True, confidence=0.2) == [
        UNREADABLE_REASON,
        NOT_ENGLISH_REASON,
        SCANNED_REASON,
        LOW_CONFIDENCE_REASON,
    ]


def test_a_stored_read_is_judged_by_its_own_facts():
    assert flag_reasons_for_parsed({**CLEAN, "is_english": False}) == [NOT_ENGLISH_REASON]
    assert flag_reasons_for_parsed({**CLEAN, "is_scanned": True}) == [SCANNED_REASON]
    assert flag_reasons_for_parsed({**CLEAN, "overall_confidence": 0.59}) == [LOW_CONFIDENCE_REASON]
    assert flag_reasons_for_parsed({**CLEAN, "overall_confidence": 0.6}) == []


def test_an_older_read_without_the_facts_is_only_judged_on_its_content():
    assert flag_reasons_for_parsed({"skills": ["Excel"]}) == []
    assert flag_reasons_for_parsed({"skills": [], "work_history": []}) == [UNREADABLE_REASON]
