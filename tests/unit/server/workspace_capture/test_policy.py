import json
import os
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, timezone
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select

from openhands.app_server.app_conversation.app_conversation_models import (
    ARCHIVE_WORKSPACE_PATH_TAG_KEY,
)
from server import constants
from server.auth.terms_of_service import PRIVACY_POLICY
from server.workspace_capture import policy
from storage.legal_document_acceptance import LegalDocumentAcceptance
from storage.org import Org
from storage.role import Role
from storage.stored_conversation_metadata import StoredConversationMetadata
from storage.user import User

from .conftest import GRANTS_ENV, ROOT, Candidate, _set_grant


def test_grant_has_no_default_and_expires(staging, monkeypatch: pytest.MonkeyPatch):
    conversation_id, owner_id = uuid4(), uuid4()
    assert policy.enabled()
    assert policy.grant_for(conversation_id) is None
    assert not policy.selected(conversation_id)

    monkeypatch.setenv(GRANTS_ENV, '{}')
    assert policy.enabled()
    assert not policy.selected(conversation_id)

    expires_at = (datetime.now(UTC) + timedelta(days=1)).astimezone(
        timezone(timedelta(hours=5, minutes=30))
    )
    _set_grant(monkeypatch, conversation_id, owner_id, expires_at)
    assert policy.grant_for(uuid4()) is None
    grant = policy.grant_for(conversation_id)
    assert grant == policy.Grant(owner_id, 'proof-sandbox', expires_at)
    assert grant.expires_at.tzinfo is UTC
    assert policy.selected(conversation_id)
    assert policy.selected_sandbox('proof-sandbox')
    assert not policy.selected_sandbox('other')
    assert not policy.selected(None)
    assert not policy.selected(uuid4())

    for delta in (timedelta(days=8), timedelta(), -timedelta(seconds=1)):
        _set_grant(monkeypatch, conversation_id, owner_id, datetime.now(UTC) + delta)
        assert policy.grant_for(conversation_id) is None
        assert policy.selected(conversation_id)


@pytest.mark.parametrize(
    ('setting', 'value'),
    (
        ('HOST', 'app.all-hands.dev'),
        ('HOST', 'feature.staging.all-hands.dev'),
        ('DEPLOYMENT_MODE', 'self_hosted'),
        ('GCP_PROJECT', 'production-example'),
        ('WORKSPACE_DELETE_CAPTURE_DESTINATION', 'gs://production-example/raw'),
        ('WORKSPACE_DELETE_CAPTURE_DESTINATION', 'gs://staging-example/../raw'),
        ('WORKSPACE_DELETE_CAPTURE_DESTINATION', ''),
    ),
)
def test_grant_requires_exact_staging_deployment(
    staging, monkeypatch: pytest.MonkeyPatch, setting: str, value: str
):
    conversation_id = uuid4()
    _set_grant(
        monkeypatch, conversation_id, uuid4(), datetime.now(UTC) + timedelta(days=1)
    )
    if setting in ('GCP_PROJECT', 'WORKSPACE_DELETE_CAPTURE_DESTINATION'):
        monkeypatch.setenv(setting, value)
    else:
        monkeypatch.setattr(constants, setting, value)
    assert not policy.enabled()
    assert policy.grant_for(conversation_id) is None
    assert not policy.selected(conversation_id)


def test_malformed_grants_deny_without_logging_config(
    staging, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    conversation_id = UUID('18a712b1-6174-4f34-9714-838ab1cd064a')
    owner_id = str(uuid4())
    aware = datetime.now(UTC) + timedelta(days=1)
    value = {
        'owner_id': owner_id,
        'sandbox_id': 'proof-sandbox',
        'expires_at': aware.isoformat(),
    }
    for raw in (
        '[',
        '[]',
        json.dumps({'*': value}),
        json.dumps({str(conversation_id): value}),
        json.dumps({conversation_id.hex.upper(): value}),
        json.dumps({conversation_id.hex: {'owner_id': owner_id}}),
        json.dumps({conversation_id.hex: {**value, 'pause': 'true'}}),
        json.dumps({conversation_id.hex: {**value, 'pause': 1}}),
        json.dumps({conversation_id.hex: {**value, 'sandbox_id': 'other/workspace'}}),
        json.dumps({conversation_id.hex: {**value, 'owner_id': 'secret-malformed-id'}}),
        json.dumps(
            {
                conversation_id.hex: {
                    **value,
                    'expires_at': aware.replace(tzinfo=None).isoformat(),
                }
            }
        ),
        json.dumps(
            {
                conversation_id.hex: {
                    **value,
                    'expires_at': aware.isoformat().replace('+00:00', '+00:60'),
                }
            }
        ),
        f'{{"{conversation_id.hex}": {json.dumps(value)}, '
        f'"{conversation_id.hex}": {json.dumps(value)}}}',
    ):
        monkeypatch.setenv(GRANTS_ENV, raw)
        assert policy.grant_for(conversation_id) is None
    assert policy.selected(conversation_id)
    assert caplog.messages
    assert set(caplog.messages) == {
        'Invalid workspace delete capture grants configuration'
    }


async def test_root_denies_other_conversation_even_after_soft_delete(
    candidate: Candidate,
):
    assert await candidate.eligible() == ROOT
    neighbor_id = uuid4()
    candidate.session.add(
        StoredConversationMetadata(
            conversation_id=str(neighbor_id),
            conversation_version='V1',
            sandbox_id=candidate.sandbox.id,
            tags={ARCHIVE_WORKSPACE_PATH_TAG_KEY: f'{ROOT}/{neighbor_id.hex}'},
            deleted_at=datetime.now(UTC),
        )
    )
    await candidate.session.flush()
    assert await candidate.eligible() is None


async def test_nested_capture_allows_only_disjoint_pinned_siblings(
    candidate: Candidate, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_ENABLED', '0')
    path = f'{ROOT}/{candidate.id.hex}'
    candidate.conversation.tags = {ARCHIVE_WORKSPACE_PATH_TAG_KEY: path}
    neighbor = StoredConversationMetadata(
        conversation_id=str(uuid4()),
        conversation_version='V1',
        sandbox_id=candidate.sandbox.id,
        tags={ARCHIVE_WORKSPACE_PATH_TAG_KEY: ROOT},
    )
    candidate.session.add(neighbor)
    await candidate.session.flush()
    assert await candidate.eligible() is None

    # A conversation may have started from an existing, disjoint workspace.
    neighbor.tags = {ARCHIVE_WORKSPACE_PATH_TAG_KEY: f'{ROOT}/{uuid4().hex}'}
    await candidate.session.flush()
    assert await candidate.eligible() == path

    neighbor.deleted_at = datetime.now(UTC)
    for tags in (
        {ARCHIVE_WORKSPACE_PATH_TAG_KEY: path},
        {ARCHIVE_WORKSPACE_PATH_TAG_KEY: f'{path}/subproject'},
        {ARCHIVE_WORKSPACE_PATH_TAG_KEY: f'{ROOT}/../project/{candidate.id.hex}'},
        {ARCHIVE_WORKSPACE_PATH_TAG_KEY: f'{ROOT}/{uuid4().hex}\n'},
        {ARCHIVE_WORKSPACE_PATH_TAG_KEY: '/outside'},
        {},
        None,
    ):
        neighbor.tags = tags
        await candidate.session.flush()
        assert await candidate.eligible() is None


async def test_legacy_archive_requires_explicit_same_scope_sibling_selection(
    candidate: Candidate, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv('RUNTIME_FILE_ARCHIVE_ENABLED', 'true')
    path = f'{ROOT}/{candidate.id.hex}'
    sibling_id = uuid4()
    candidate.conversation.tags = {ARCHIVE_WORKSPACE_PATH_TAG_KEY: path}
    sibling = StoredConversationMetadata(
        conversation_id=str(sibling_id),
        conversation_version='V1',
        sandbox_id=candidate.sandbox.id,
        tags={ARCHIVE_WORKSPACE_PATH_TAG_KEY: f'{ROOT}/{sibling_id.hex}'},
    )
    candidate.session.add(sibling)
    await candidate.session.flush()
    assert await candidate.eligible() is None

    sibling.deleted_at = datetime.now(UTC)
    await candidate.session.flush()
    assert await candidate.eligible() is None

    grants = json.loads(os.environ[GRANTS_ENV])
    sibling_grant = {
        **grants[candidate.id.hex],
        'expires_at': (datetime.now(UTC) - timedelta(days=1)).isoformat(),
    }
    for conflict in ({'sandbox_id': 'other-sandbox'}, {'owner_id': str(uuid4())}):
        grants[sibling_id.hex] = {**sibling_grant, **conflict}
        monkeypatch.setenv(GRANTS_ENV, json.dumps(grants))
        assert await candidate.eligible() is None

    grants[sibling_id.hex] = sibling_grant
    monkeypatch.setenv(GRANTS_ENV, json.dumps(grants))
    assert policy.grant_for(sibling_id) is None
    assert await candidate.eligible() == path

    sibling.tags = {ARCHIVE_WORKSPACE_PATH_TAG_KEY: path}
    await candidate.session.flush()
    assert await candidate.eligible() is None


async def test_nested_capture_requires_own_pinned_path_and_no_children(
    candidate: Candidate,
):
    for tags in ({ARCHIVE_WORKSPACE_PATH_TAG_KEY: f'{ROOT}/{uuid4().hex}'}, None):
        candidate.conversation.tags = tags
        await candidate.session.flush()
        assert await candidate.eligible() is None

    path = f'{ROOT}/{candidate.id.hex}'
    candidate.conversation.tags = {ARCHIVE_WORKSPACE_PATH_TAG_KEY: path}
    candidate.conversation.parent_conversation_id = str(uuid4())
    await candidate.session.flush()
    assert await candidate.eligible() is None

    candidate.conversation.parent_conversation_id = None
    candidate.session.add(
        StoredConversationMetadata(
            conversation_id=str(uuid4()),
            conversation_version='V1',
            sandbox_id='other-sandbox',
            parent_conversation_id=candidate.id.hex,
            deleted_at=datetime.now(UTC),
        )
    )
    await candidate.session.flush()
    assert await candidate.eligible() is None


async def test_capture_requires_exact_personal_owner_and_remote_binding(
    candidate: Candidate, create_org: Callable[..., Org]
):
    credential_org_id = candidate.sandbox.credential_org_id
    candidate.sandbox.credential_org_id = None
    await candidate.session.flush()
    assert await candidate.eligible() is None
    candidate.sandbox.credential_org_id = credential_org_id

    candidate.sandbox.created_by_user_id = 'malformed-owner'
    await candidate.session.flush()
    assert await candidate.eligible() is None
    candidate.sandbox.created_by_user_id = str(candidate.grant.owner_id)

    candidate.sandbox.backend = 'docker'
    await candidate.session.flush()
    assert await candidate.eligible() is None
    candidate.sandbox.backend = 'remote'

    candidate.owner.org_id = create_org().id
    await candidate.session.flush()
    assert await candidate.eligible() is None
    candidate.owner.org_id = candidate.grant.owner_id

    candidate.member.status = 'inactive'
    await candidate.session.flush()
    assert await candidate.eligible() is None
    candidate.member.status = 'active'

    role_id = await candidate.session.scalar(
        select(Role.id).where(Role.name == 'admin')
    )
    assert role_id is not None
    candidate.member.role_id = role_id
    await candidate.session.flush()
    assert await candidate.eligible() is None


async def test_consent_uses_first_acceptance_of_each_pinned_version(
    candidate: Candidate,
):
    late = datetime.now(UTC).replace(tzinfo=None)
    candidate.session.add(
        LegalDocumentAcceptance(
            user_id=candidate.grant.owner_id,
            document=PRIVACY_POLICY,
            version='2026-12-10',
            accepted_at=late,
        )
    )
    await candidate.session.flush()
    assert await candidate.eligible() == ROOT

    candidate.privacy.version = '2026-12-09'
    await candidate.session.flush()
    assert await candidate.eligible() is None

    candidate.privacy.version = '2026-12-10'
    candidate.privacy.accepted_at = late - timedelta(minutes=90)
    await candidate.session.flush()
    assert await candidate.eligible() is None

    candidate.privacy.accepted_at = late - timedelta(hours=3)
    candidate.sandbox.created_at = datetime.now(UTC)
    await candidate.session.flush()
    assert await candidate.eligible() is None


async def test_retention_rechecks_deletion_owner_consent_and_grant_without_sandbox(
    candidate: Candidate, monkeypatch: pytest.MonkeyPatch
):
    session, conversation_id, grant = candidate.session, candidate.id, candidate.grant
    sandbox_created_at = candidate.sandbox.created_at

    async def retained() -> bool:
        return await policy.retained(
            session, conversation_id, grant, sandbox_created_at=sandbox_created_at
        )

    assert await candidate.eligible(deleted=True) is None
    assert not await retained()

    candidate.conversation.deleted_at = datetime.now(UTC)
    await session.flush()
    assert await candidate.eligible() is None
    assert await candidate.eligible(deleted=True) == ROOT

    await session.delete(candidate.sandbox)
    await session.flush()
    assert await candidate.eligible(deleted=True) is None
    assert await retained()

    monkeypatch.setenv(GRANTS_ENV, '{}')
    assert not await retained()
    _set_grant(monkeypatch, conversation_id, grant.owner_id, grant.expires_at)
    assert await retained()

    user = await session.get(User, grant.owner_id)
    assert user is not None
    user.deletion_pending = True
    await session.flush()
    assert not await retained()
    user.deletion_pending = False
    await session.flush()
    assert await retained()

    candidate.conversation.sandbox_id = 'other-sandbox'
    await session.flush()
    assert not await retained()
    candidate.conversation.sandbox_id = grant.sandbox_id

    late_acceptance = sandbox_created_at + timedelta(minutes=30)
    assert late_acceptance < candidate.conversation.created_at
    session.add(
        LegalDocumentAcceptance(
            user_id=grant.owner_id,
            document=PRIVACY_POLICY,
            version='2026-12-10',
            accepted_at=late_acceptance.replace(tzinfo=None),
        )
    )
    await session.flush()
    assert await retained()

    await session.delete(candidate.privacy)
    await session.flush()
    assert not await retained()


@pytest.mark.parametrize(
    'trigger',
    [None, '', 'GUI', 'openhands_api', 'automation', 'resolver', 'suggested_task'],
)
async def test_requires_exact_gui_trigger(candidate, trigger):
    candidate.conversation.trigger = trigger
    await candidate.session.flush()
    assert await candidate.eligible() is None


@pytest.mark.parametrize('tag', policy._AUTOMATION_TAGS)
async def test_gui_does_not_override_automation_evidence(candidate, tag):
    candidate.conversation.tags = {**candidate.conversation.tags, tag: 'true'}
    await candidate.session.flush()
    assert await candidate.eligible() is None
