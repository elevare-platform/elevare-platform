"""Talent Matches ranks every possible match exactly, and skills only order it
(talent_pool/service.py ``get_top_matches_for_job``).

Production, 2026-12-10: the approximate vector index looked at only part of the pool, and a floor
of 40 (with CVs whose skills share none of the job's halved) left a handful of matches out of
thousands. The rules of who may be matched are unchanged."""

import random

import pytest

from app.modules.talent_pool.repository import TalentPoolRepository
from app.modules.talent_pool.service import get_top_matches_for_job
from tests.conftest import make_admin
from tests.interviews.conftest import (
    make_candidate_profile,
    make_candidate_user,
    make_talent_pool_profile,
)
from tests.talent_pool.test_job_shortlist import (
    DIMS,
    USABLE,
    close,
    company,
    cv,
    direction,
    job_of,
    user,
)


@pytest.fixture
def axis():
    """Each test ranks around its own axis, so rows other tests left behind never come close."""
    return random.randrange(DIMS)


async def matches(db_session, job, viewer, limit=20, exclude=None):
    return await get_top_matches_for_job(
        db_session, job, viewer.id, limit=limit, exclude_user_ids=exclude
    )


async def registered(db_session, axis, match=90, visibility="PUBLIC", consent=False, **profile):
    """A self-registered candidate with a pool row ``match`` close to the job on ``axis``. The
    signup box decides nothing since 2026-12-13; the profile's visibility does."""
    person = await user(db_session, make_candidate_user)
    candidate = await make_candidate_profile(
        db_session, person, visibility=visibility, cv_sharing_consent=consent, **profile
    )
    row = await make_talent_pool_profile(
        db_session,
        person.id,
        candidate_profile_id=candidate.id,
        profile_embedding=direction(axis, close(match)),
    )
    return person, row


async def test_a_far_match_is_still_listed_last_with_no_floor(db_session, axis):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    near = await cv(db_session, owner, axis, 80)
    far = await cv(db_session, owner, axis, 25)

    found = await matches(db_session, job, owner)

    ours = [p.id for p, _, _ in found if p.id in {near.id, far.id}]
    assert ours == [near.id, far.id]


async def test_a_cv_removed_from_the_pool_is_not_matched_or_found_by_search(db_session, axis):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    kept = await cv(db_session, owner, axis, 80)
    removed = await cv(db_session, owner, axis, 90)
    removed.status = "archived"
    # Cannot be removed by anyone, so an old "archived" must not hide them for good.
    _, candidate = await registered(db_session, axis, 70)
    candidate.status = "archived"
    await db_session.flush()
    ours = {kept.id, removed.id, candidate.id}

    async def offered():
        matched = {p.id for p, _, _ in await matches(db_session, job, owner, limit=1000)} & ours
        searched = await TalentPoolRepository(db_session).find_candidates_for_search(
            owner.id, limit=1000, organization_id=owner.organization_id
        )
        return matched, {p.id for p, _ in searched} & ours

    assert await offered() == ({kept.id, candidate.id}, {kept.id, candidate.id})

    removed.status = "new"  # returned to the pool
    await db_session.flush()
    assert await offered() == (ours, ours)


async def test_skills_order_the_matches_and_show_which_ones_matched(db_session, axis):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    job.required_skills = ["FMCG", "Sales Analysis"]
    await db_session.flush()
    closer_other_skills = await cv(
        db_session, owner, axis, 70, parsed={**USABLE, "skills": ["Payroll"]}
    )
    matching = await cv(db_session, owner, axis, 60, parsed={**USABLE, "skills": ["fmcg", "Excel"]})

    found = {p.id: (score, matched) for p, score, matched in await matches(db_session, job, owner)}

    assert found[matching.id] == (45, ["fmcg"])  # half the skills: 60 * 0.75
    assert found[closer_other_skills.id] == (35, [])  # halved, but listed
    assert list(found).index(matching.id) < list(found).index(closer_other_skills.id)


async def test_the_best_are_found_in_the_whole_pool(db_session, axis):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    job.required_skills = ["Costing"]
    await db_session.flush()
    for _ in range(5):
        await cv(db_session, owner, axis, 80, parsed={**USABLE, "skills": ["Payroll"]})  # -> 40
    skilled = await cv(db_session, owner, axis, 50)  # USABLE lists Costing: stays 50

    found = await matches(db_session, job, owner, limit=1)

    assert [p.id for p, _, _ in found] == [skilled.id]


async def test_who_may_be_matched_is_unchanged(db_session, axis):
    owner, _ = await company(db_session)
    other_company, _ = await company(db_session)
    admin = await user(db_session, make_admin)
    job = await job_of(db_session, owner, axis)
    own = await cv(db_session, owner, axis)
    elevares = await cv(db_session, admin, axis)
    strangers = await cv(db_session, other_company, axis)
    unread = await cv(db_session, owner, axis, parse_status="failed")
    _, public = await registered(db_session, axis)  # signup box unticked
    _, private = await registered(db_session, axis, visibility="PRIVATE", consent=True)
    _, applied_only = await registered(db_session, axis, visibility="APPLIED_ONLY", consent=True)
    applicant, applied = await registered(db_session, axis)

    found = {p.id for p, _, _ in await matches(db_session, job, owner, limit=100, exclude=[applicant.id])}

    assert {own.id, elevares.id, public.id} <= found
    assert not {strangers.id, unread.id, private.id, applied_only.id, applied.id} & found


async def test_candidate_search_finds_a_registered_candidate_only_while_public(db_session, axis):
    """Decision of 2026-12-13: the profile's visibility decides, not the signup box."""
    owner, _ = await company(db_session)
    _, public = await registered(db_session, axis)  # signup box unticked
    _, applied_only = await registered(db_session, axis, visibility="APPLIED_ONLY", consent=True)
    _, private = await registered(db_session, axis, visibility="PRIVATE", consent=True)

    searched = await TalentPoolRepository(db_session).find_candidates_for_search(
        owner.id, limit=1000, organization_id=owner.organization_id
    )
    found = {p.id for p, _ in searched}

    assert public.id in found
    assert not {applied_only.id, private.id} & found


async def test_a_registered_candidates_own_skills_are_used(db_session, axis):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    job.required_skills = ["Costing"]
    await db_session.flush()
    _, row = await registered(db_session, axis, 80, skills=["Costing"])

    found = {p.id: (score, matched) for p, score, matched in await matches(db_session, job, owner)}

    assert found[row.id] == (80, ["Costing"])


@pytest.mark.parametrize("limit", [1, 3])
async def test_no_more_than_asked_for(db_session, axis, limit):
    owner, _ = await company(db_session)
    job = await job_of(db_session, owner, axis)
    for match in (90, 80, 70, 60):
        await cv(db_session, owner, axis, match)

    assert len(await matches(db_session, job, owner, limit=limit)) == limit
