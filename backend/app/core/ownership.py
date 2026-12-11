"""Shared ownership rules.

Decision D2: jobs, applications and the lists hanging off them belong to the
organization, not to the one user who created them. New code asks the helpers
here instead of writing ``job.employer_id == current_user.id``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import uuid

    from app.modules.jobs.models import Job
    from app.modules.talent_pool.models import TalentPoolProfiles
    from app.modules.users.models import User


def can_manage_job(user: User, job: Job) -> bool:
    """Whether ``user`` may act on ``job`` on behalf of its owner.

    True for the job's creator, and for anyone in the same organization as the
    creator. A user with no organization (for example an Elevare admin) can
    only manage the jobs they created themselves, and being an admin grants
    nothing extra here.

    ``job.employer`` must be loaded; ``JobRepository.get_by_id`` does that.
    """
    if job.employer_id == user.id:
        return True
    employer = job.employer
    return (
        user.organization_id is not None
        and employer is not None
        and employer.organization_id == user.organization_id
    )


def pool_cv_company(user: User) -> uuid.UUID | None:
    """The company to stamp on a talent pool CV ``user`` uploads: an employer's company, and
    None for anyone else (an admin's CV is Elevare's, even if a role change left the admin with
    a company)."""
    from app.modules.users.enums import UserRole

    if user.role != UserRole.EMPLOYER.value:
        return None
    return user.organization_id


def owns_pool_cv(user: User, profile: TalentPoolProfiles) -> bool:
    """Whether a talent pool CV is ``user``'s company's own upload (decision of 2026-12-10, D2
    extended to talent pool CVs).

    A CV stamped with a company belongs to that company only: every member has it, and the
    member who uploaded it loses it when removed from the company. An unstamped CV (Elevare's,
    or older rows) belongs to whoever uploaded it. The SQL twin is
    ``talent_pool.repository.owned_by``; keep the two the same.
    """
    if profile.organization_id is not None:
        return user.organization_id is not None and profile.organization_id == user.organization_id
    return profile.added_by == user.id
