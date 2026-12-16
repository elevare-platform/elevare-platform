"""One rule for "is this CV already in the talent pool?", used by manual upload and mail import.

A CV used to be checked three different ways: by hand against (same content, same job); from
mail against "the newest submission with this content that was stored and parsed", ignoring the
job; and neither looked at whose pool it was. So the same CV could be in the pool twice, a
duplicate upload left a submission with no profile behind it, and an upload could be answered
with ANOTHER employer's profile.

The rule, in short:
  * Only profiles the uploader can already see count (their own, and those an admin added to the
    platform pool). Another employer's private profile never does: it is not shown, not linked, and
    the uploader gets a profile of their own.
  * The same CV for the same job (or both without a job) is a duplicate.
  * A CV with no job, when it is already in the pool for a job, is a duplicate too.
  * A CV already in the pool, uploaded again for a job it is not on, joins that job (it is not
    copied) when it is the uploader's own profile, or both are Elevare's, whichever admin added
    it: one CV can be on several jobs, with a score and a status for each (plan 16.5).
  * A DIFFERENT CV of the same person for another job gets its own profile: each job keeps the CV
    that was sent for it. (When the person's earlier CV is on no job yet, that one joins instead.)
  * An archived profile never counts: uploading the CV again is a request to add it again.
It does not matter whether the earlier copy has finished parsing or been stored yet.

Two uploads of the same CV at the same moment take turns (``lock_cv``).

The same PERSON, not only the same file (docs/08_DECISIONS.md, "Duplicates are stopped per person,
on every entry path"): a CV is also matched by the email written at its top (``email_from_cv_text``),
which is free to read before the paid model read. On top of the rules above:
  * Someone who already applied for the job a CV is uploaded for is not added: their application
    and its score are already on the job (``already_applied``). Any uploader.
  * For the shared pool only (an admin's upload, the mail import), a CV of someone with their own
    active candidate account is not added: their own profile is what is shown (``registered``). An
    employer's own upload is never told this, or any employer could find out who has an account
    here by uploading a CV; it gets the employer's own copy, as before.
  * The email in a CV matches another CV with the same email in the uploader's view, exactly as an
    identical file does.
Name and phone never count. A mail sender's address counts only against accounts, and only when
the CV itself has no email (the email in the CV wins).
"""

import re
import uuid
from dataclasses import dataclass
from typing import Literal

from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cv_pipeline.layer4_deterministic import EMAIL_PATTERN
from app.modules.ai.models import ParsedCVSubmission
from app.modules.talent_pool.models import TalentPoolProfiles
from app.modules.users.enums import AccountStatus, UserRole
from app.modules.users.models import User

# Where in a CV its owner's email is looked for: the top, where contact details go. A referee's or
# a former employer's address further down must not make two different people one.
EMAIL_SEARCH_CHARS = 2000
_EMAIL = re.compile(EMAIL_PATTERN, re.VERBOSE)
# Addresses that are not one person's: template placeholders, and shared office or agency
# mailboxes that many CVs can carry. Matching on them would make strangers one person.
_NOT_A_PERSON_DOMAINS = {"example.com", "example.org", "example.net", "domain.com", "yourdomain.com"}
_NOT_A_PERSON_NAMES = {
    "email", "youremail", "your.email", "yourname", "your.name", "name", "example", "johndoe",
    "john.doe", "info", "hello", "contact", "admin", "hr", "careers", "jobs", "recruitment",
    "noreply", "no-reply",
}  # fmt: skip


def normalise_email(raw: str | None) -> str | None:
    """An email as it is stored and compared (lower case, trimmed), or None when it is not one
    person's address."""
    if not raw:
        return None
    email = raw.strip().strip(".").lower()
    if len(email) > 320 or not _EMAIL.fullmatch(email):
        return None
    name, _, domain = email.rpartition("@")
    if domain in _NOT_A_PERSON_DOMAINS or name in _NOT_A_PERSON_NAMES:
        return None
    return email


def email_from_cv_text(cv_text: str | None) -> str | None:
    """The first personal email at the top of a CV's text, or None."""
    for match in _EMAIL.finditer((cv_text or "")[:EMAIL_SEARCH_CHARS]):
        email = normalise_email(match.group(0))
        if email:
            return email
    return None


async def lock_person(db: AsyncSession, email: str) -> None:
    """Like ``lock_cv``, for two different files of the same person arriving at once. Always
    taken AFTER ``lock_cv``, so two uploads never wait for each other in opposite orders."""
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
        {"key": f"person:{email}"},
    )


async def candidate_accounts(
    db: AsyncSession, email: str | None, cv_hash: str | None, *, active_only: bool
) -> list[uuid.UUID]:
    """The candidate accounts this person is: by the account's email, by the email in a CV on a
    candidate's own profile, or by the identical CV file on one."""
    from app.modules.candidates.models import CandidateCvs, CandidateProfile

    by_cv = []
    if email:
        by_cv.append(ParsedCVSubmission.contact_email == email)
    if cv_hash:
        by_cv.append(ParsedCVSubmission.cv_text_hash == cv_hash)
    if not by_cv:
        return []
    owners = (
        select(CandidateProfile.user_id)
        .join(CandidateCvs, CandidateCvs.candidate_id == CandidateProfile.id)
        .join(ParsedCVSubmission, ParsedCVSubmission.id == CandidateCvs.submission_id)
        .where(or_(*by_cv))
    )
    who = User.id.in_(owners)
    if email:
        who = or_(func.lower(User.email) == email, who)
    query = select(User.id).where(who, User.role == UserRole.CANDIDATE.value)
    if active_only:
        query = query.where(User.account_status == AccountStatus.ACTIVE.value)
    return list((await db.execute(query)).scalars().all())


async def application_for(db: AsyncSession, job_id: uuid.UUID, candidate_ids: list[uuid.UUID]):
    """The application one of these candidates made for this job, or None."""
    from app.modules.applications.models import Application

    if not candidate_ids:
        return None
    result = await db.execute(
        select(Application)
        .where(Application.job_id == job_id, Application.candidate_id.in_(candidate_ids))
        .limit(1)
    )
    return result.scalar_one_or_none()


async def own_pool_profile(
    db: AsyncSession, candidate_ids: list[uuid.UUID]
) -> TalentPoolProfiles | None:
    """A registered candidate's own talent pool profile, if they have one yet."""
    from app.modules.candidates.models import CandidateProfile

    if not candidate_ids:
        return None
    result = await db.execute(
        select(TalentPoolProfiles)
        .join(CandidateProfile, TalentPoolProfiles.candidate_profile_id == CandidateProfile.id)
        .where(CandidateProfile.user_id.in_(candidate_ids))
        .order_by(TalentPoolProfiles.created_at)
        .limit(1)
    )
    return result.scalar_one_or_none()

ARCHIVED = "archived"

Action = Literal["create", "duplicate", "attach"]


@dataclass(frozen=True)
class Found:
    """A profile already in the pool that matches an upload."""

    profile: TalentPoolProfiles
    same_file: bool  # the identical CV; otherwise another CV of the same person
    jobs: frozenset[uuid.UUID] = frozenset()  # the jobs whose pipeline it is in


@dataclass(frozen=True)
class Decision:
    action: Action
    existing: TalentPoolProfiles | None = None


async def lock_cv(db: AsyncSession, cv_hash: str) -> None:
    """Hold a lock on this CV's content until the transaction ends.

    Two people (or one double click) uploading the same CV at the same moment take turns: the
    second looks only after the first has finished, so it finds the profile the first made instead
    of making another. Different CVs do not wait for each other."""
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:cv_hash, 0))"),
        {"cv_hash": cv_hash},
    )


async def find_in_scope(
    db: AsyncSession,
    cv_hash: str,
    owner_id: uuid.UUID,
    owner_is_admin: bool,
    email: str | None = None,
    owner_org_id: uuid.UUID | None = None,
) -> list[Found]:
    """Profiles with this CV content, or of the person with this email (from the CV), that the
    uploader can already see, newest first, each with the jobs it is on.

    Same visibility as the pool listing: an employer sees their company's uploads (``owned_by``)
    and what an admin added; an admin's own pool is the platform pool (what admins added), so an
    admin upload never attaches to an employer's private profile."""
    from app.modules.talent_pool import job_entries
    from app.modules.talent_pool.repository import owned_by

    added_by_admin = (
        select(User.id)
        .where(User.id == TalentPoolProfiles.added_by)
        .where(User.role == UserRole.ADMIN.value)
        .correlate(TalentPoolProfiles)
        .exists()
    )
    visible = (
        added_by_admin
        if owner_is_admin
        else or_(owned_by(owner_id, owner_org_id), added_by_admin)
    )
    result = await db.execute(
        select(TalentPoolProfiles, ParsedCVSubmission.cv_text_hash)
        .join(
            ParsedCVSubmission,
            TalentPoolProfiles.parsed_submission_id == ParsedCVSubmission.id,
        )
        .where(
            or_(ParsedCVSubmission.cv_text_hash == cv_hash, ParsedCVSubmission.contact_email == email)
            if email
            else ParsedCVSubmission.cv_text_hash == cv_hash,
            TalentPoolProfiles.status != ARCHIVED,
            visible,
        )
        .order_by(TalentPoolProfiles.created_at.desc(), TalentPoolProfiles.id)
    )
    rows = result.all()
    jobs = await job_entries.jobs_by_cv(db, [profile.id for profile, _ in rows])
    return [
        Found(profile, found_hash == cv_hash, frozenset(jobs.get(profile.id, ())))
        for profile, found_hash in rows
    ]


def _company_owns(
    profile: TalentPoolProfiles, owner_id: uuid.UUID, owner_org_id: uuid.UUID | None
) -> bool:
    """``app.core.ownership.owns_pool_cv`` for an uploader known only by id and company."""
    if profile.organization_id is not None:
        return owner_org_id is not None and profile.organization_id == owner_org_id
    return profile.added_by == owner_id


def decide(
    candidates: list[Found],
    job_id: uuid.UUID | None,
    owner_id: uuid.UUID,
    owner_org_id: uuid.UUID | None = None,
    owner_is_admin: bool = False,
) -> Decision:
    """What to do with an upload for ``job_id``, given the profiles already in the pool. Of the
    profiles the uploader's company owns, the same CV joins the job whatever other jobs it is
    on; another CV of the person joins only when it is on no job.

    Elevare's CVs are one pool: for an admin, the same CV added by another admin joins too. A
    different CV of the person added by another admin does not, so the newer file just uploaded
    is kept."""
    if job_id is None:
        if not candidates:
            return Decision("create")
        # The one on no job when there is one, so the answer names a job only when it must.
        without_job = [found for found in candidates if not found.jobs]
        return Decision("duplicate", (without_job or candidates)[0].profile)
    for found in candidates:
        if job_id in found.jobs:
            return Decision("duplicate", found.profile)
    ours = [f for f in candidates if _company_owns(f.profile, owner_id, owner_org_id)]
    # ``find_in_scope`` gives an admin only what admins added; one stamped with a company (its
    # uploader became an admin later) is still that company's.
    elevares = [f for f in candidates if owner_is_admin and f.profile.organization_id is None]
    for joins in (
        [f for f in ours if f.same_file],
        [f for f in elevares if f.same_file],
        [f for f in ours if not f.jobs],
    ):
        if joins:
            return Decision("attach", joins[0].profile)
    return Decision("create")
