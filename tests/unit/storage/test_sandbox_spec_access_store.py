"""Real-DB tests for private sandbox spec access."""

import uuid

import pytest
from sqlalchemy import select

from storage import sandbox_spec_access_store as store
from storage.org import Org
from storage.sandbox_spec_access import (
    StoredSandboxSpecAccess,
    StoredSandboxSpecOrgGrant,
)


@pytest.fixture
def orgs(create_org):
    return create_org(), create_org(), create_org()


async def _rule(async_session_maker, name):
    async with async_session_maker() as session:
        return next(
            (r for r in await store.list_rules(session) if r.sandbox_name == name),
            None,
        )


async def test_specs_without_a_rule_are_public(async_session_maker, orgs):
    async with async_session_maker() as session:
        accessible = await store.filter_accessible(session, ['a', 'b'], orgs[0].id)

    assert accessible == {'a', 'b'}


async def test_private_spec_is_limited_to_granted_orgs(async_session_maker, orgs):
    granted, other, _ = orgs
    async with async_session_maker() as session:
        await store.set_rule(session, 'private', True, [granted.id])
        await session.commit()

    async with async_session_maker() as session:
        names = ['private', 'public']
        assert await store.filter_accessible(session, names, granted.id) == set(names)
        assert await store.filter_accessible(session, names, other.id) == {'public'}
        assert await store.filter_accessible(session, names, None) == {'public'}


async def test_private_spec_with_no_grants_is_usable_by_nobody(
    async_session_maker, orgs
):
    async with async_session_maker() as session:
        await store.set_rule(session, 'private', True, [])
        await session.commit()

    async with async_session_maker() as session:
        assert await store.filter_accessible(session, ['private'], orgs[0].id) == set()


async def test_set_rule_replaces_grants(async_session_maker, orgs):
    first, second, _ = orgs
    async with async_session_maker() as session:
        await store.set_rule(session, 'private', True, [first.id])
        await store.set_rule(session, 'private', True, [second.id])
        await session.commit()

    rule = await _rule(async_session_maker, 'private')
    assert rule is not None
    assert rule.org_ids == (second.id,)


async def test_making_a_spec_public_drops_its_rule_and_grants(
    async_session_maker, orgs
):
    async with async_session_maker() as session:
        await store.set_rule(session, 'private', True, [orgs[0].id])
        await store.set_rule(session, 'private', False, [orgs[0].id])
        await session.commit()

    assert await _rule(async_session_maker, 'private') is None
    async with async_session_maker() as session:
        grants = (await session.execute(select(StoredSandboxSpecOrgGrant))).all()
    assert grants == []


async def test_losing_access_clears_that_orgs_default(
    async_session_maker, session_maker, orgs
):
    keeps, loses, unrelated = orgs
    with session_maker() as session:
        for org in (keeps, loses):
            session.get(Org, org.id).default_sandbox_spec_name = 'private'  # type: ignore[union-attr]
        session.get(Org, unrelated.id).default_sandbox_spec_name = 'other'  # type: ignore[union-attr]
        session.commit()

    async with async_session_maker() as session:
        await store.set_rule(session, 'private', True, [keeps.id])
        await session.commit()

    async with async_session_maker() as session:
        assert await store.get_org_default_spec_name(session, keeps.id) == 'private'
        assert await store.get_org_default_spec_name(session, loses.id) is None
        assert await store.get_org_default_spec_name(session, unrelated.id) == 'other'


async def test_deleting_a_rule_removes_its_grants(async_session_maker, orgs):
    async with async_session_maker() as session:
        await store.set_rule(session, 'private', True, [orgs[0].id, orgs[1].id])
        await session.commit()

    async with async_session_maker() as session:
        await store.delete_rule(session, 'private')
        await session.commit()

    assert await _rule(async_session_maker, 'private') is None
    async with async_session_maker() as session:
        assert (await session.execute(select(StoredSandboxSpecOrgGrant))).all() == []


async def test_get_org_names_ignores_unknown_orgs(async_session_maker, orgs):
    async with async_session_maker() as session:
        names = await store.get_org_names(session, [orgs[0].id, uuid.uuid4()])

    assert names == {orgs[0].id: orgs[0].name}


async def test_deleting_an_org_removes_its_grants(
    async_session_maker, session_maker, orgs
):
    async with async_session_maker() as session:
        await store.set_rule(session, 'private', True, [orgs[0].id])
        await session.commit()

    with session_maker() as session:
        session.delete(session.get(Org, orgs[0].id))
        session.commit()

    rule = await _rule(async_session_maker, 'private')
    assert rule is not None
    assert rule.org_ids == ()


async def test_deleting_an_org_keeps_the_spec_it_owned_private(
    async_session_maker, session_maker, orgs
):
    # A spec an org created under OHE-4265; no API creates one any more.
    owner, other, _ = orgs
    async with async_session_maker() as session:
        session.add(
            StoredSandboxSpecAccess(
                sandbox_name='owned', is_private=True, owner_org_id=owner.id
            )
        )
        await session.flush()
        session.add(StoredSandboxSpecOrgGrant(sandbox_name='owned', org_id=owner.id))
        await session.commit()

    with session_maker() as session:
        session.delete(session.get(Org, owner.id))
        session.commit()

    async with async_session_maker() as session:
        assert await store.filter_accessible(session, ['owned'], other.id) == set()


# Org allowlist and default (OHE-4441).

OFFERED = ['standard', 'build-tools', 'data-science', 'theirs']


async def _save(async_session_maker, org_id, allowed, default, offered=OFFERED):
    async with async_session_maker() as session:
        policy = await store.save_org_spec_policy(
            session, org_id, allowed, default, offered
        )
        await session.commit()
        return policy


async def _policy(async_session_maker, org_id):
    async with async_session_maker() as session:
        return await store.get_org_spec_policy(session, org_id)


async def _allowed(async_session_maker, names, org_id):
    async with async_session_maker() as session:
        return await store.filter_allowed(session, names, org_id)


async def test_an_org_without_a_saved_allowlist_may_use_every_granted_spec(
    async_session_maker, orgs
):
    mine, theirs, _ = orgs
    await store_grant(async_session_maker, 'theirs', theirs.id)

    policy = await _policy(async_session_maker, mine.id)
    allowed = await _allowed(async_session_maker, OFFERED, mine.id)

    assert policy == store.OrgSandboxSpecPolicy(allowed=None, default=None)
    assert allowed == {'standard', 'build-tools', 'data-science'}


async def test_saved_allowlist_narrows_the_granted_specs(async_session_maker, orgs):
    mine, _, _ = orgs

    await _save(async_session_maker, mine.id, ['standard', 'build-tools'], 'standard')

    assert await _allowed(async_session_maker, OFFERED, mine.id) == {
        'standard',
        'build-tools',
    }
    assert await _policy(async_session_maker, mine.id) == store.OrgSandboxSpecPolicy(
        allowed=frozenset({'standard', 'build-tools'}), default='standard'
    )


async def test_allowlist_never_reaches_a_spec_the_org_lost_its_grant_to(
    async_session_maker, orgs
):
    mine, _, _ = orgs
    await store_grant(async_session_maker, 'build-tools', mine.id)
    await _save(async_session_maker, mine.id, ['standard', 'build-tools'], 'standard')

    await store_grant(async_session_maker, 'build-tools')  # revoked

    assert await _allowed(async_session_maker, OFFERED, mine.id) == {'standard'}
    await store_grant(async_session_maker, 'build-tools', mine.id)
    assert await _allowed(async_session_maker, OFFERED, mine.id) == {'standard'}


async def test_revoking_the_default_clears_it_but_keeps_the_allowlist(
    async_session_maker, orgs
):
    mine, _, _ = orgs
    await store_grant(async_session_maker, 'build-tools', mine.id)
    await _save(
        async_session_maker, mine.id, ['standard', 'build-tools'], 'build-tools'
    )

    await store_grant(async_session_maker, 'build-tools')  # revoked

    policy = await _policy(async_session_maker, mine.id)
    assert policy.default is None
    assert policy.allowed == {'standard'}


async def test_deleting_last_allowed_spec_stays_restricted_after_name_reuse(
    async_session_maker, orgs
):
    mine, other, _ = orgs
    await _save(async_session_maker, mine.id, ['build-tools'], 'build-tools')
    await _save(async_session_maker, other.id, None, 'build-tools')

    async with async_session_maker() as session:
        await store.delete_rule(session, 'build-tools')
        await session.commit()

    assert (await _policy(async_session_maker, mine.id)) == store.OrgSandboxSpecPolicy(
        allowed=frozenset(), default=None
    )
    assert (await _policy(async_session_maker, other.id)) == store.OrgSandboxSpecPolicy(
        allowed=None, default=None
    )
    assert await _allowed(async_session_maker, OFFERED, mine.id) == set()
    assert await _allowed(async_session_maker, OFFERED, other.id) == set(OFFERED)


@pytest.mark.parametrize(
    'allowed,default,message',
    [
        ([], None, 'at least one'),
        (['standard'], None, 'Choose a default'),
        (['standard'], 'build-tools', 'must be allowed'),
        (['standard', 'theirs'], 'standard', 'theirs'),
        (['standard', 'unknown'], 'standard', 'unknown'),
        (None, 'theirs', 'theirs'),
    ],
)
async def test_invalid_policies_are_refused_and_nothing_is_saved(
    async_session_maker, orgs, allowed, default, message
):
    mine, theirs, _ = orgs
    await store_grant(async_session_maker, 'theirs', theirs.id)
    await _save(async_session_maker, mine.id, ['standard'], 'standard')

    with pytest.raises(store.SandboxSpecPolicyError, match=message):
        await _save(async_session_maker, mine.id, allowed, default)

    assert await _policy(async_session_maker, mine.id) == store.OrgSandboxSpecPolicy(
        allowed=frozenset({'standard'}), default='standard'
    )


async def test_removing_the_allowlist_restores_unrestricted_use(
    async_session_maker, orgs
):
    mine, _, _ = orgs
    await _save(async_session_maker, mine.id, ['standard'], 'standard')

    await _save(async_session_maker, mine.id, None, None)

    assert await _policy(async_session_maker, mine.id) == store.OrgSandboxSpecPolicy(
        allowed=None, default=None
    )
    assert 'data-science' in await _allowed(async_session_maker, OFFERED, mine.id)


@pytest.mark.parametrize('saved_then_removed', [False, True])
async def test_unrestricted_is_stored_as_sql_null(
    async_session_maker, session_maker, orgs, saved_then_removed
):
    mine, _, _ = orgs
    if saved_then_removed:
        await _save(async_session_maker, mine.id, ['standard'], 'standard')
        await _save(async_session_maker, mine.id, None, None)
    with session_maker() as session:
        is_null = session.execute(
            select(Org.allowed_sandbox_spec_names.is_(None)).where(Org.id == mine.id)
        ).scalar_one()
    assert is_null


async def store_grant(async_session_maker, name, *org_ids):
    """Make ``name`` private to ``org_ids``; with none, private to nobody."""
    async with async_session_maker() as session:
        await store.set_rule(session, name, True, org_ids)
        await session.commit()
