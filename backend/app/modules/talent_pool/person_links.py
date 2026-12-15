"""One person, one record: an imported CV of someone who has their own account is linked to it.

Decision of 2026-12-11 in docs/08_DECISIONS.md ("A CV we already hold of someone who signs up is
offered to them, then linked"). A CV in Elevare's shared pool (the mail import, an admin's upload)
can be of a person who signs up later. Without this they were two people: the copy kept showing
in Talent Matches and Candidate Search, even when the person chose not to share their CV, and
next to their application on the same job.

  * Linking: the copies in the shared pool whose CV email is the candidate's VERIFIED account
    email are linked to their candidate profile. An email written inside a CV the person uploads
    never counts: otherwise anyone could upload a CV with someone else's email and be handed
    their CV. Linked copies are hidden from Talent Matches, Candidate Search, the shortlist and
    employers' pool browsing (``repository.not_linked_to_candidate``); one already in a job's
    pipeline stays there, with nothing on the row to say so (that would tell an employer the
    person has an account). Linked at email verification, whenever the candidate's own screens
    ask for the offers (so at the next login for older accounts), and by the backfill script.
  * The offer: the candidate is shown the linked copies and adds the ones they want to their
    CVs. A copy they decline, or never answer, stays linked and hidden.
  * An employer's own uploads are never linked (they would learn who has an account here). On a
    job the person APPLIED to, both rows are shown as one person ("also applied" on the pipeline
    row, "also in your pipeline" on the application): applying already revealed them to that
    employer.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.ai.models import ParsedCVSubmission
from app.modules.talent_pool.dedupe import normalise_email
from app.modules.talent_pool.job_entries import on_job
from app.modules.talent_pool.models import TalentPoolProfiles
from app.modules.users.enums import AccountStatus, UserRole
from app.modules.users.models import User


def in_shared_pool():
    """SQL: the CV is in Elevare's shared pool: added by an admin, with no company, and not
    someone's own row."""
    added_by_admin = (
        select(User.id)
        .where(User.id == TalentPoolProfiles.added_by, User.role == UserRole.ADMIN.value)
        .correlate(TalentPoolProfiles)
        .exists()
    )
    return (
        TalentPoolProfiles.candidate_profile_id.is_(None)
        & TalentPoolProfiles.organization_id.is_(None)
        & added_by_admin
    )


def _verified_email(user: User) -> str | None:
    """The candidate's account email when it may be matched: a verified, active candidate."""
    if (
        user.role != UserRole.CANDIDATE.value
        or not user.email_verified
        or user.account_status != AccountStatus.ACTIVE.value
    ):
        return None
    return normalise_email(user.email)


async def link_for_candidate(
    db: AsyncSession, user: User, candidate_profile_id: uuid.UUID
) -> int:
    """Link the shared pool's copies of this candidate to their profile. Returns how many were
    newly linked. Safe to repeat and to run twice at once: a copy is linked only while unlinked.
    The caller commits."""
    email = _verified_email(user)
    if email is None:
        return 0
    copies = select(ParsedCVSubmission.id).where(ParsedCVSubmission.contact_email == email)
    result = await db.execute(
        update(TalentPoolProfiles)
        .where(
            TalentPoolProfiles.linked_candidate_profile_id.is_(None),
            TalentPoolProfiles.parsed_submission_id.in_(copies),
            in_shared_pool(),
        )
        .values(linked_candidate_profile_id=candidate_profile_id, linked_at=datetime.now(UTC))
        .execution_options(synchronize_session=False)
    )
    return result.rowcount or 0


async def open_offers(
    db: AsyncSession, candidate_profile_id: uuid.UUID
) -> list[tuple[TalentPoolProfiles, ParsedCVSubmission]]:
    """The linked copies still waiting for the candidate's answer, newest first. Only PDFs with a
    stored file are offered, since a candidate's own CVs are PDFs; any other copy stays linked
    and hidden all the same."""
    result = await db.execute(
        select(TalentPoolProfiles, ParsedCVSubmission)
        .join(ParsedCVSubmission, ParsedCVSubmission.id == TalentPoolProfiles.parsed_submission_id)
        .where(
            TalentPoolProfiles.linked_candidate_profile_id == candidate_profile_id,
            TalentPoolProfiles.offer_answered_at.is_(None),
            ParsedCVSubmission.r2_key.is_not(None),
            func.lower(ParsedCVSubmission.filename).like("%.pdf"),
        )
        .order_by(TalentPoolProfiles.created_at.desc(), TalentPoolProfiles.id)
    )
    return [tuple(row) for row in result.all()]


async def lock_offer(
    db: AsyncSession, candidate_profile_id: uuid.UUID, profile_id: uuid.UUID
) -> tuple[TalentPoolProfiles, ParsedCVSubmission] | None:
    """One open offer of this candidate, its row locked until the transaction ends (a double
    click must not add the CV twice), or None when it is not theirs or already answered."""
    result = await db.execute(
        select(TalentPoolProfiles, ParsedCVSubmission)
        .join(ParsedCVSubmission, ParsedCVSubmission.id == TalentPoolProfiles.parsed_submission_id)
        .where(
            TalentPoolProfiles.id == profile_id,
            TalentPoolProfiles.linked_candidate_profile_id == candidate_profile_id,
        )
        .with_for_update(of=TalentPoolProfiles)
    )
    row = result.first()
    if row is None or row[0].offer_answered_at is not None:
        return None
    return row[0], row[1]


def _same_person_applied(job_id: uuid.UUID):
    """The SQL pieces joining a pool CV to an application for ``job_id`` by the same person: the
    email in the CV is the applicant's account email."""
    from app.modules.applications.models import Application

    return (
        select(TalentPoolProfiles.id, Application.id)
        .join(ParsedCVSubmission, ParsedCVSubmission.id == TalentPoolProfiles.parsed_submission_id)
        .join(User, func.lower(User.email) == ParsedCVSubmission.contact_email)
        .join(
            Application,
            (Application.candidate_id == User.id) & (Application.job_id == job_id),
        )
        .where(
            TalentPoolProfiles.candidate_profile_id.is_(None),
            on_job(job_id),
            User.role == UserRole.CANDIDATE.value,
        )
    )


async def applied_profile_ids(
    db: AsyncSession, job_id: uuid.UUID, profile_ids: list[uuid.UUID]
) -> set[uuid.UUID]:
    """Of these CVs in ``job_id``'s pipeline, the ones whose person also applied for the job."""
    if not profile_ids:
        return set()
    rows = await db.execute(
        _same_person_applied(job_id).where(TalentPoolProfiles.id.in_(profile_ids))
    )
    return {profile_id for profile_id, _ in rows.all()}


async def application_ids_in_pipeline(
    db: AsyncSession, job_id: uuid.UUID, application_ids: list[uuid.UUID]
) -> set[uuid.UUID]:
    """Of these applications for ``job_id``, the ones whose person is also a CV in its
    pipeline."""
    from app.modules.applications.models import Application

    if not application_ids:
        return set()
    rows = await db.execute(
        _same_person_applied(job_id).where(Application.id.in_(application_ids))
    )
    return {application_id for _, application_id in rows.all()}
