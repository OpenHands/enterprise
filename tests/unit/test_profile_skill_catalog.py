import json
import re
from pathlib import Path
from unittest.mock import AsyncMock, Mock

import pytest

from openhands.app_server.settings.agent_profiles import (
    AgentProfiles,
    validate_cloud_agent_profile,
)
from openhands.app_server.settings.marketplace_composition import compose_marketplaces
from openhands.app_server.settings.profile_skill_catalog import (
    agent_profile_skill_allowlist_enabled,
    marketplace_skill_registration_id,
)
from openhands.app_server.settings.settings_models import MarketplaceRegistration
from openhands.app_server.user import skills_router
from openhands.app_server.user.user_models import UserInfo
from openhands.sdk.skills import Skill


@pytest.mark.parametrize(
    'flag, enabled', [(None, False), ('false', False), ('true', True), ('1', True)]
)
def test_feature_flag(monkeypatch, flag, enabled):
    monkeypatch.delenv('ENABLE_AGENT_PROFILE_SKILL_ALLOWLIST', raising=False)
    if flag is not None:
        monkeypatch.setenv('ENABLE_AGENT_PROFILE_SKILL_ALLOWLIST', flag)
    assert agent_profile_skill_allowlist_enabled() is enabled


def test_registration_id_covers_only_normalized_identity():
    registration = MarketplaceRegistration(
        scope='org',
        name='acme',
        source='https://github.com/acme/skills',
        ref='main',
        repo_path='catalog',
    )
    registration_id = marketplace_skill_registration_id(registration)
    assert re.fullmatch('[0-9a-f]{64}', registration_id)
    normalized = MarketplaceRegistration(
        scope='org',
        name=' acme ',
        source=' github.com/acme/skills ',
        ref='main',
        repo_path='catalog/',
        auto_load=True,
    )
    assert marketplace_skill_registration_id(normalized) == registration_id
    for field, value in (
        ('scope', 'personal'),
        ('name', 'other'),
        ('ref', 'next'),
        ('source', 'https://github.com/acme/other'),
        ('repo_path', 'elsewhere'),
    ):
        updated = registration.model_copy(update={field: value})
        assert marketplace_skill_registration_id(updated) != registration_id


def _write_skill(folder: Path, name: str) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'SKILL.md').write_text(
        f'---\nname: {name}\ndescription: About {name}\n---\nNot returned in metadata.\n'
    )


@pytest.mark.parametrize('refs', [None, [], ['public:review']])
def test_cloud_profile_round_trips_skill_refs(refs):
    profile = validate_cloud_agent_profile(
        {'name': 'reviewer', 'llm_profile_ref': 'default', 'skill_refs': refs}
    )
    profiles = AgentProfiles()
    profiles.save(profile)
    dumped = profiles.model_dump(mode='json')
    payload = dumped['profiles'][str(profile.id)]
    if refs is None:
        assert 'skill_refs' not in payload
    else:
        assert payload['skill_refs'] == refs
    restored = AgentProfiles.model_validate(dumped).load('reviewer')
    assert getattr(restored, 'skill_refs', None) == refs


async def test_enterprise_seeds_only_the_selected_source(monkeypatch, tmp_path):
    repo = tmp_path / 'catalog'
    _write_skill(repo / 'skills' / 'review', 'review')
    registration = MarketplaceRegistration(
        scope='org', name='team', source='github:acme/skills', auto_load=False
    )
    reference = f'marketplace:{marketplace_skill_registration_id(registration)}::review'
    context = Mock()
    clone = AsyncMock(return_value=(repo, None))
    monkeypatch.setattr(skills_router, '_clone_marketplace_repo', clone)
    monkeypatch.setattr(
        skills_router,
        '_load_instance_public_skills',
        AsyncMock(return_value=[Skill(name='review', content='Public version')]),
    )

    assert (
        await skills_router.resolve_profile_skills([], context, [registration], [])
        == []
    )
    assert (
        await skills_router.resolve_profile_skills([reference], context, [], []) == []
    )
    clone.assert_not_awaited()

    [seed] = await skills_router.resolve_profile_skills(
        [reference, 'public:review'], context, [registration], []
    )
    assert seed.name == 'review'
    assert 'Not returned in metadata.' in seed.content
    assert seed.source is None and seed.resources is None and seed.mcp_tools is None
    clone.assert_awaited_once_with(registration, context)


async def test_catalog_keeps_exact_scope_and_plugin_identity(monkeypatch, tmp_path):
    clone = tmp_path / 'org-clone'
    org_repo = clone / 'nested' / 'catalog'
    manifest = org_repo / '.plugin' / 'marketplace.json'
    manifest.parent.mkdir(parents=True)
    manifest.write_text(
        json.dumps(
            {
                'name': 'catalog',
                'owner': {'name': 'acme'},
                'skills': [
                    {'name': 'review', 'source': './standalone'},
                    {'name': 'wrong-name', 'source': './standalone'},
                    {'name': 'wrong-path', 'source': '../../outside'},
                    {'name': 'remote-skill', 'source': 'https://git.example/acme/repo'},
                ],
                'plugins': [
                    {'name': 'bundle', 'source': './bundles/local'},
                    {'name': 'single', 'source': './bundles/single'},
                    {
                        'name': 'remote',
                        'source': {'source': 'github', 'repo': 'acme/remote'},
                    },
                    {'name': 'duplicate', 'source': './bundles/local'},
                    {'name': 'duplicate', 'source': './bundles/single'},
                ],
            }
        )
    )
    _write_skill(org_repo / 'standalone', 'review')
    _write_skill(org_repo / 'bundles/local/skills/alias', 'review')
    _write_skill(org_repo / 'bundles/single', 'triage')
    _write_skill(clone / 'outside', 'wrong-path')
    instance_repo = tmp_path / 'instance-clone'
    _write_skill(instance_repo / 'skills/not-the-name', 'review')
    personal_repo = tmp_path / 'personal-clone'
    _write_skill(personal_repo / '.skills/personal', 'review')

    registrations = compose_marketplaces(
        [{'name': 'instance', 'source': 'github:acme/instance'}],
        [
            {'name': 'org', 'source': 'github:acme/org', 'repo_path': 'nested/catalog'},
            {'name': 'private', 'source': 'github:acme/private'},
        ],
        [
            {'name': 'org', 'source': 'github:acme/shadow'},
            {'name': 'personal', 'source': 'github:acme/personal'},
            {'name': 'sandbox', 'source': 'sandbox/local'},
        ],
    ).all
    context = Mock(get_user_info=AsyncMock(return_value=UserInfo()))
    resolve = AsyncMock(return_value=registrations)
    monkeypatch.setattr(skills_router, 'resolve_registered_marketplaces', resolve)

    # Only external IO is substituted: the returned folders represent the
    # manifest/skill files staged by the bounded, authenticated preview fetch.
    async def fetch(registration, user_context):
        assert user_context is context
        return {
            'instance': (instance_repo, ''),
            'org': (org_repo, ''),
            'personal': (personal_repo, ''),
            'private': (None, 'Could not open repository with connected account'),
        }[registration.name]

    preview = AsyncMock(side_effect=fetch)
    monkeypatch.setattr(skills_router, '_clone_marketplace_repo', preview)
    monkeypatch.setattr(
        skills_router, 'instance_public_skills_enabled', AsyncMock(return_value=True)
    )
    monkeypatch.setattr(
        skills_router,
        'load_public_skills',
        lambda: [
            Skill(name='review', content='Not returned', description='Public review')
        ],
    )

    options = await skills_router.list_profile_skill_options(context)
    resolve.assert_awaited_once_with(context, context.get_user_info.return_value)
    assert [call.args[0].name for call in preview.await_args_list] == [
        'instance',
        'org',
        'private',
        'personal',
    ]
    assert not clone.exists(), 'repo_path preview must clean up the entire clone'

    ids = {reg.name: marketplace_skill_registration_id(reg) for reg in registrations}
    assert {
        item.id: (item.name, item.source, item.scope, item.description)
        for item in options
    } == {
        'public:review': ('review', 'public', 'instance', 'Public review'),
        f'marketplace:{ids["instance"]}::review': (
            'review',
            'marketplace:instance',
            'instance',
            'About review',
        ),
        f'marketplace:{ids["org"]}::review': (
            'review',
            'marketplace:org',
            'org',
            'About review',
        ),
        f'marketplace:{ids["org"]}:bundle:review': (
            'review',
            'marketplace:org',
            'org',
            'About review',
        ),
        f'marketplace:{ids["org"]}:single:triage': (
            'triage',
            'marketplace:org',
            'org',
            'About triage',
        ),
        f'marketplace:{ids["personal"]}::review': (
            'review',
            'marketplace:personal',
            'personal',
            'About review',
        ),
    }


async def test_public_policy_blocks_public_metadata_lookup(monkeypatch):
    context = Mock(get_user_info=AsyncMock(return_value=UserInfo()))
    monkeypatch.setattr(
        skills_router, 'resolve_registered_marketplaces', AsyncMock(return_value=None)
    )
    monkeypatch.setattr(
        skills_router, 'instance_public_skills_enabled', AsyncMock(return_value=False)
    )
    load = Mock()
    monkeypatch.setattr(skills_router, 'load_public_skills', load)
    assert await skills_router.list_profile_skill_options(context) == []
    load.assert_not_called()
