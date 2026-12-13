"""Who employers can find: a registered candidate whose profile is Public.

Decision of 2026-12-13 in docs/08_DECISIONS.md, matching the Privacy Policy ("Data Sharing"): a
candidate is shown in Talent Matches and Candidate Search, counted as a match, and shown by name
and CV on a client share link only while their profile visibility is PUBLIC (the default; the
candidate can choose Applied only or Private on their profile page). The signup box
``cv_sharing_consent`` is kept as history and decides nothing.

Applied only still lets the employers a candidate applied to see their profile and application
(``CandidateService`` and the applicant screens); it does not put them in anyone's search.
"""

from app.modules.candidates.enums import VisibilityStatus
from app.modules.candidates.models import CandidateProfile


def findable_by_employers():
    """SQL: the candidate profile is Public (needs ``CandidateProfile`` in the query)."""
    return CandidateProfile.visibility == VisibilityStatus.PUBLIC.value


def is_findable_by_employers(profile: CandidateProfile | None) -> bool:
    """The same rule for a loaded profile."""
    return profile is not None and profile.visibility == VisibilityStatus.PUBLIC.value
