"""Real-DB tests for SaasSandboxSpecAccess, the org a launch is scoped to."""

import logging
from dataclasses import dataclass
from uuid import UUID

import pytest

from openhands.app_server.errors import SandboxError
from openhands.app_server.sandbox.preset_sandbox_spec_service import (
    PresetSandboxSpecService,
)
from openhands.app_server.sandbox.sandbox_spec_models import (
    AgentProfileSandboxSpec,
    SandboxSpecInfo,
)
from openhands.app_server.sandbox.sandbox_spec_service import (
    agent_profile_spec_lookup,
    resolve_sandbox_spec,
)
from openhands.app_server.sandbox.scoped_sandbox_spec_service import (
    ScopedSandboxSpecService,
)
from openhands.app_server.user.specifiy_user_context import ADMIN
from server.utils.saas_sandbox_spec_access import SaasSandboxSpecAccess
from storage import sandbox_spec_access_store as store
from storage.org import Org


@dataclass
class UserInOrg:
    org_id: UUID | None

    async def get_effective_org_id(self) -> UUID | None:
        return self.org_id


@dataclass
class ResolverRun:
    """An integration launch: the resolver org wins over the user's own org."""

    resolver_org_id: UUID
    user_org_id: UUID

    async def get_effective_org_id(self) -> UUID:
        return self.user_org_id


async def _grant(async_session_maker, name, *org_ids):
    async with async_session_maker() as session:
        await store.set_rule(session, name, True, org_ids)
        await session.commit()


async def _filter(async_session_maker, user_context, names):
    async with async_session_maker() as session:
        access = SaasSandboxSpecAccess(db_session=session, user_context=user_context)
        return await access.filter_accessible(names)


async def test_user_sees_public_specs_and_their_orgs_private_ones(
    async_session_maker, create_org
):
    mine, theirs = create_org(), create_org()
    await _grant(async_session_maker, 'mine-only', mine.id)
    await _grant(async_session_maker, 'theirs-only', theirs.id)

    visible = await _filter(
        async_session_maker,
        UserInOrg(mine.id),
        ['public', 'mine-only', 'theirs-only'],
    )

    assert visible == {'public', 'mine-only'}


async def test_resolver_launches_are_scoped_to_the_resolver_org(
    async_session_maker, create_org
):
    resolver_org, user_org = create_org(), create_org()
    await _grant(async_session_maker, 'resolver-only', resolver_org.id)
    await _grant(async_session_maker, 'user-only', user_org.id)

    visible = await _filter(
        async_session_maker,
        ResolverRun(resolver_org.id, user_org.id),
        ['resolver-only', 'user-only'],
    )

    assert visible == {'resolver-only'}


async def test_caller_without_an_org_sees_only_public_specs(
    async_session_maker, create_org
):
    org = create_org()
    await _grant(async_session_maker, 'private', org.id)

    visible = await _filter(async_session_maker, UserInOrg(None), ['private', 'public'])

    assert visible == {'public'}


async def test_admin_context_is_unscoped(async_session_maker, create_org):
    await _grant(async_session_maker, 'private', create_org().id)

    visible = await _filter(async_session_maker, ADMIN, ['private', 'public'])

    assert visible == {'private', 'public'}


async def test_default_spec_is_the_orgs_default(
    async_session_maker, session_maker, create_org
):
    org = create_org()
    with session_maker() as session:
        session.get(Org, org.id).default_sandbox_spec_name = 'large'  # type: ignore[union-attr]
        session.commit()

    async with async_session_maker() as session:
        with_org = SaasSandboxSpecAccess(
            db_session=session, user_context=UserInOrg(org.id)
        )
        without_org = SaasSandboxSpecAccess(
            db_session=session, user_context=UserInOrg(None)
        )
        admin = SaasSandboxSpecAccess(db_session=session, user_context=ADMIN)

        assert await with_org.get_default_spec_id() == 'large'
        assert await without_org.get_default_spec_id() is None
        assert await admin.get_default_spec_id() is None


# One shared policy for every launch path (OHE-4441). The spec service is the
# one the app builds (``ScopedSandboxSpecService`` over the deployment's), with
# the real access check against the test database.

CATALOG = ['standard', 'build-tools', 'data-science', 'theirs']
_logger = logging.getLogger(__name__)


def _spec(name: str) -> SandboxSpecInfo:
    return SandboxSpecInfo(id=name, name=name, command=None)


async def _save_policy(async_session_maker, org_id, allowed, default):
    async with async_session_maker() as session:
        await store.save_org_spec_policy(session, org_id, allowed, default, CATALOG)
        await session.commit()


@pytest.fixture
async def member_org(async_session_maker, create_org):
    """Allowed Standard and Build Tools, default Standard; Data Science
    excluded; another org's private spec, never granted."""
    mine, theirs = create_org(), create_org()
    await _grant(async_session_maker, 'theirs', theirs.id)
    await _save_policy(
        async_session_maker, mine.id, ['standard', 'build-tools'], 'standard'
    )
    return mine


async def _service(session, org_id, catalog=CATALOG) -> ScopedSandboxSpecService:
    return ScopedSandboxSpecService(
        delegate=PresetSandboxSpecService(specs=[_spec(n) for n in catalog]),
        access=SaasSandboxSpecAccess(
            db_session=session, user_context=UserInOrg(org_id)
        ),
    )


async def test_search_lists_only_allowed_specs(async_session_maker, member_org):
    async with async_session_maker() as session:
        service = await _service(session, member_org.id)
        page = await service.search_sandbox_specs()

    assert [spec.id for spec in page.items] == ['standard', 'build-tools']


async def test_explicit_excluded_spec_is_refused_without_fallback(
    async_session_maker, member_org
):
    async with async_session_maker() as session:
        service = await _service(session, member_org.id)
        assert await service.get_sandbox_spec('data-science') is None
        with pytest.raises(SandboxError, match='data-science') as exc:
            await resolve_sandbox_spec('data-science', service, _logger)

    assert exc.value.status_code == 422
    assert exc.value.detail['code'] == 'sandbox_spec_unavailable'


async def test_agent_profile_on_an_excluded_spec_is_refused(
    async_session_maker, member_org
):
    async with async_session_maker() as session:
        service = await _service(session, member_org.id)
        with pytest.raises(SandboxError) as exc:
            await resolve_sandbox_spec(
                None,
                service,
                _logger,
                agent_profile_spec_lookup(
                    None, AgentProfileSandboxSpec(spec_id='data-science')
                ),
            )

    assert exc.value.status_code == 422


async def test_launch_without_a_spec_uses_the_org_default(
    async_session_maker, member_org
):
    async with async_session_maker() as session:
        service = await _service(session, member_org.id)
        spec = await resolve_sandbox_spec(None, service, _logger)

    assert spec.id == 'standard'


async def test_stale_default_falls_back_within_the_allowlist(
    async_session_maker, create_org
):
    # The default lost its grant after it was saved; the system default
    # (first in the catalog) is excluded, so the launch must stay inside the
    # allowlist rather than widen to it.
    org = create_org()
    await _grant(async_session_maker, 'build-tools', org.id)
    await _save_policy(
        async_session_maker, org.id, ['build-tools', 'data-science'], 'build-tools'
    )
    await _grant(async_session_maker, 'build-tools')  # revoked from every org

    async with async_session_maker() as session:
        service = await _service(session, org.id)
        spec = await service.get_default_sandbox_spec()

    assert spec.id == 'data-science'


async def test_no_spec_left_is_an_error_not_a_wider_fallback(
    async_session_maker, create_org
):
    org = create_org()
    await _grant(async_session_maker, 'build-tools', org.id)
    await _save_policy(async_session_maker, org.id, ['build-tools'], 'build-tools')
    await _grant(async_session_maker, 'build-tools')  # revoked

    async with async_session_maker() as session:
        service = await _service(session, org.id)
        with pytest.raises(SandboxError, match='No sandbox specs'):
            await service.get_default_sandbox_spec()


async def test_existing_sandboxes_on_excluded_specs_are_not_reused_but_resolve(
    async_session_maker, member_org
):
    async with async_session_maker() as session:
        service = await _service(session, member_org.id)
        # Grouping only reuses a sandbox whose spec the org may still use...
        assert await service.is_sandbox_spec_accessible('build-tools')
        assert not await service.is_sandbox_spec_accessible('data-science')
        # ...but a running sandbox keeps its spec metadata and workspace.
        existing = await service.resolve_existing_sandbox_spec(
            'data-science', 'sandbox-1'
        )

    assert existing.id == 'data-science'


async def test_org_without_a_saved_policy_keeps_every_granted_spec(
    async_session_maker, create_org
):
    org, theirs = create_org(), create_org()
    await _grant(async_session_maker, 'theirs', theirs.id)

    async with async_session_maker() as session:
        service = await _service(session, org.id)
        page = await service.search_sandbox_specs()
        default = await service.get_default_sandbox_spec()

    assert [spec.id for spec in page.items] == [
        'standard',
        'build-tools',
        'data-science',
    ]
    assert default.id == 'standard'


async def test_admin_context_ignores_org_allowlists(async_session_maker, member_org):
    async with async_session_maker() as session:
        access = SaasSandboxSpecAccess(db_session=session, user_context=ADMIN)
        assert await access.filter_accessible(CATALOG) == set(CATALOG)
