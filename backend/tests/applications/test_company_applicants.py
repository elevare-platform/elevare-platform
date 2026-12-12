"""A job's applicants belong to the company that posted it, not only to the person who posted it
(docs/08_DECISIONS.md D2, ``can_manage_job``). Before, a colleague in the same company was refused
the applicant list, its "new" count and marking an applicant seen."""

import pytest

from app.modules.auth.jwt_handler import create_token_pair
from tests.conftest import make_admin, make_employer, make_job, make_organization_for
from tests.interviews.conftest import make_application, make_candidate_user


def headers(user) -> dict:
    return {"Authorization": f"Bearer {create_token_pair(user.id, user.role)['access_token']}"}


async def saved(db_session, row):
    db_session.add(row)
    await db_session.flush()
    return row


async def setup(db_session):
    poster = await saved(db_session, make_employer())
    org = await make_organization_for(db_session, poster)
    colleague = await saved(db_session, make_employer(organization_id=org.id))
    stranger = await saved(db_session, make_employer())
    await make_organization_for(db_session, stranger)
    job = await saved(db_session, make_job(poster.id))
    applicant = await saved(db_session, make_candidate_user())
    application = await make_application(db_session, applicant.id, job.id)
    return poster, colleague, stranger, job, application


@pytest.mark.asyncio
async def test_a_colleague_sees_the_applicants_of_a_job_their_company_posted(client, db_session):
    _, colleague, _, job, application = await setup(db_session)

    listed = await client.get(f"/api/v1/applications/job/{job.id}", headers=headers(colleague))
    count = await client.get(f"/api/v1/applications/job/{job.id}/new-count", headers=headers(colleague))
    seen = await client.post(f"/api/v1/applications/{application.id}/seen", headers=headers(colleague))

    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()["items"]] == [str(application.id)]
    assert count.status_code == 200
    assert seen.status_code == 200


@pytest.mark.asyncio
async def test_another_company_is_still_refused(client, db_session):
    _, _, stranger, job, application = await setup(db_session)

    listed = await client.get(f"/api/v1/applications/job/{job.id}", headers=headers(stranger))
    count = await client.get(f"/api/v1/applications/job/{job.id}/new-count", headers=headers(stranger))
    seen = await client.post(f"/api/v1/applications/{application.id}/seen", headers=headers(stranger))

    assert listed.status_code == 403
    assert count.status_code == 403
    assert seen.status_code == 404  # never reveals that the application exists


@pytest.mark.asyncio
async def test_only_the_posting_company_or_an_admin_can_change_an_applicants_status(
    client, db_session
):
    """Before, any employer could move any application and email the candidate about it."""
    poster, colleague, stranger, job, application = await setup(db_session)
    admin = await saved(db_session, make_admin())
    url = f"/api/v1/applications/{application.id}/status"

    refused = await client.patch(url, json={"new_status": "REVIEWING"}, headers=headers(stranger))
    assert refused.status_code == 404  # never reveals that the application exists
    await db_session.refresh(application)
    assert application.status == "SUBMITTED"

    by_colleague = await client.patch(
        url, json={"new_status": "REVIEWING"}, headers=headers(colleague)
    )
    assert by_colleague.status_code == 200
    assert by_colleague.json()["status"] == "REVIEWING"

    by_admin = await client.patch(url, json={"new_status": "SHORTLISTED"}, headers=headers(admin))
    assert by_admin.status_code == 200
    assert by_admin.json()["status"] == "SHORTLISTED"


@pytest.mark.asyncio
async def test_the_poster_and_an_admin_still_see_them(client, db_session):
    poster, _, _, job, _ = await setup(db_session)
    admin = await saved(db_session, make_admin())

    for viewer in (poster, admin):
        resp = await client.get(f"/api/v1/applications/job/{job.id}", headers=headers(viewer))
        assert resp.status_code == 200
