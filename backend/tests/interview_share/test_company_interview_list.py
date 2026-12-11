"""A job's interview list belongs to the company that owns the job (D2, 2026-12-11): every
colleague sees, adds to and removes from the same list; nobody outside the company can read it."""

import pytest
from sqlalchemy import func, select

from app.modules.auth.jwt_handler import create_token_pair
from app.modules.interview_list.models import InterviewListEntry
from tests.conftest import make_admin, make_employer, make_job, make_organization_for
from tests.interviews.conftest import (
    make_interview_list_entry,
    make_talent_pool_profile,
)

URL = "/api/v1/interview-list"


def headers(user):
    return {"Authorization": f"Bearer {create_token_pair(user.id, user.role)['access_token']}"}


async def company(db_session):
    owner = make_employer()
    db_session.add(owner)
    await db_session.flush()
    organization = await make_organization_for(db_session, owner)
    colleague = make_employer(organization_id=organization.id)
    db_session.add(colleague)
    await db_session.flush()
    return owner, colleague


async def setup(db_session):
    owner, colleague = await company(db_session)
    stranger, _ = await company(db_session)
    job = make_job(owner.id)
    db_session.add(job)
    await db_session.flush()
    profile = await make_talent_pool_profile(db_session, owner.id, override_email="ada@example.com")
    return owner, colleague, stranger, job, profile


async def entries(db_session, job, profile):
    return (
        await db_session.execute(
            select(func.count())
            .select_from(InterviewListEntry)
            .where(
                InterviewListEntry.job_id == job.id,
                InterviewListEntry.talent_pool_profile_id == profile.id,
            )
        )
    ).scalar_one()


@pytest.mark.asyncio
async def test_a_colleague_sees_the_candidates_the_owner_added(client, db_session):
    owner, colleague, _, job, profile = await setup(db_session)
    await make_interview_list_entry(db_session, owner.id, profile.id, job.id)
    await db_session.commit()

    listed = await client.get(URL, params={"job_id": str(job.id)}, headers=headers(colleague))
    ids = await client.get(f"{URL}/ids", params={"job_id": str(job.id)}, headers=headers(colleague))

    assert listed.status_code == 200
    assert [item["talent_pool_profile_id"] for item in listed.json()["items"]] == [str(profile.id)]
    assert ids.json()["talent_pool_profile_ids"] == [str(profile.id)]


@pytest.mark.asyncio
async def test_a_colleague_may_add_and_it_is_one_list_not_two(client, db_session):
    owner, colleague, _, job, profile = await setup(db_session)
    await make_interview_list_entry(db_session, owner.id, profile.id, job.id)
    await db_session.commit()

    added = await client.post(
        URL,
        json={"job_id": str(job.id), "talent_pool_profile_id": str(profile.id)},
        headers=headers(colleague),
    )

    assert added.status_code == 201
    assert await entries(db_session, job, profile) == 1


@pytest.mark.asyncio
async def test_a_colleague_may_remove_a_candidate_the_owner_added(client, db_session):
    owner, colleague, _, job, profile = await setup(db_session)
    await make_interview_list_entry(db_session, owner.id, profile.id, job.id)
    await db_session.commit()

    removed = await client.delete(
        URL,
        params={"job_id": str(job.id), "talent_pool_profile_id": str(profile.id)},
        headers=headers(colleague),
    )

    assert removed.status_code == 200
    assert await entries(db_session, job, profile) == 0


@pytest.mark.asyncio
async def test_someone_outside_the_company_can_neither_read_nor_change_the_list(client, db_session):
    owner, _, stranger, job, profile = await setup(db_session)
    await make_interview_list_entry(db_session, owner.id, profile.id, job.id)
    await db_session.commit()
    params = {"job_id": str(job.id)}

    listed = await client.get(URL, params=params, headers=headers(stranger))
    ids = await client.get(f"{URL}/ids", params=params, headers=headers(stranger))
    added = await client.post(
        URL,
        json={"job_id": str(job.id), "talent_pool_profile_id": str(profile.id)},
        headers=headers(stranger),
    )
    removed = await client.delete(
        URL, params={**params, "talent_pool_profile_id": str(profile.id)}, headers=headers(stranger)
    )

    assert {r.status_code for r in (listed, ids, added, removed)} == {403}
    assert await entries(db_session, job, profile) == 1


@pytest.mark.asyncio
async def test_a_candidate_added_twice_before_the_list_was_shared_shows_once_and_goes_at_once(
    client, db_session
):
    owner, colleague, _, job, profile = await setup(db_session)
    await make_interview_list_entry(db_session, owner.id, profile.id, job.id)
    await make_interview_list_entry(db_session, colleague.id, profile.id, job.id)
    await db_session.commit()
    params = {"job_id": str(job.id)}

    listed = await client.get(URL, params=params, headers=headers(owner))
    ids = await client.get(f"{URL}/ids", params=params, headers=headers(owner))
    removed = await client.delete(
        URL, params={**params, "talent_pool_profile_id": str(profile.id)}, headers=headers(owner)
    )

    assert len(listed.json()["items"]) == 1
    assert ids.json()["talent_pool_profile_ids"] == [str(profile.id)]
    assert removed.status_code == 200
    assert await entries(db_session, job, profile) == 0


@pytest.mark.asyncio
async def test_an_admin_may_read_any_jobs_list(client, db_session):
    owner, _, _, job, profile = await setup(db_session)
    admin = make_admin()
    db_session.add(admin)
    await make_interview_list_entry(db_session, owner.id, profile.id, job.id)
    await db_session.commit()
    params = {"job_id": str(job.id)}

    listed = await client.get(URL, params=params, headers=headers(admin))
    ids = await client.get(f"{URL}/ids", params=params, headers=headers(admin))

    assert listed.status_code == 200 and len(listed.json()["items"]) == 1
    assert ids.json()["talent_pool_profile_ids"] == [str(profile.id)]
