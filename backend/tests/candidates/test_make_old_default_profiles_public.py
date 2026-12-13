"""The one-time move to Public of profiles that are Applied only because of the old default
(decision of 2026-12-13 in docs/08_DECISIONS.md)."""

from datetime import UTC, datetime

import pytest

from scripts import make_old_default_profiles_public as script
from tests.interviews.conftest import make_candidate_profile, make_candidate_user

BEFORE = datetime(2026, 9, 1, tzinfo=UTC)
AFTER = datetime(2026, 11, 1, tzinfo=UTC)


async def profile(db_session, *, visibility, consent, created_at):
    user = make_candidate_user()
    db_session.add(user)
    await db_session.flush()
    return await make_candidate_profile(
        db_session,
        user,
        visibility=visibility,
        cv_sharing_consent=consent,
        created_at=created_at,
    )


@pytest.mark.asyncio
async def test_only_old_default_profiles_that_ticked_the_box_are_made_public(db_session):
    moved = await profile(db_session, visibility="APPLIED_ONLY", consent=True, created_at=BEFORE)
    chose_it = await profile(db_session, visibility="APPLIED_ONLY", consent=True, created_at=AFTER)
    no_box = await profile(db_session, visibility="APPLIED_ONLY", consent=False, created_at=BEFORE)
    private = await profile(db_session, visibility="PRIVATE", consent=True, created_at=BEFORE)

    dry = await script.make_public(db_session, apply=False)
    assert dry >= 1
    await db_session.refresh(moved)
    assert moved.visibility == "APPLIED_ONLY"  # the dry run changes nothing

    changed = await script.make_public(db_session, apply=True)
    assert moved.id in changed
    assert {chose_it.id, no_box.id, private.id}.isdisjoint(changed)
    assert len(changed) == dry
    for p in (moved, chose_it, no_box, private):
        await db_session.refresh(p)
    assert moved.visibility == "PUBLIC"
    assert chose_it.visibility == "APPLIED_ONLY"
    assert no_box.visibility == "APPLIED_ONLY"
    assert private.visibility == "PRIVATE"

    assert await script.make_public(db_session, apply=True) == []  # safe to run again


def test_apply_needs_yes(capsys):
    assert script.main(["--apply"]) == 2
    assert "--yes" in capsys.readouterr().out
