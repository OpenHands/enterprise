import json
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from openhands.app_server.app_conversation.app_conversation_models import (
    ARCHIVE_WORKSPACE_PATH_TAG_KEY,
)
from openhands.app_server.sandbox.sandbox_store import StoredSandbox
from server import constants
from server.auth.terms_of_service import PRIVACY_POLICY, TERMS_OF_SERVICE
from server.workspace_capture import policy
from storage.legal_document_acceptance import LegalDocumentAcceptance
from storage.org import Org
from storage.org_member import OrgMember
from storage.role import Role
from storage.stored_conversation_metadata import StoredConversationMetadata
from storage.stored_conversation_metadata_saas import StoredConversationMetadataSaas
from storage.user import User

GRANTS_ENV = 'WORKSPACE_DELETE_CAPTURE_GRANTS'
ROOT = '/workspace/project'
BUCKET = 'staging-example'
PROJECT = 'staging-sample'
PREFIX = 'raw/workspace-v1'
REQUESTS = f'{PREFIX}/delete-requests'


@pytest.fixture(autouse=True)
def target(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv('GCP_PROJECT', PROJECT)
    monkeypatch.setenv(
        'WORKSPACE_DELETE_CAPTURE_DESTINATION', f'gs://{BUCKET}/{PREFIX}'
    )


@pytest.fixture
def staging(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(constants, 'DEPLOYMENT_MODE', 'cloud')
    monkeypatch.setattr(constants, 'HOST', 'staging.all-hands.dev')
    monkeypatch.delenv(GRANTS_ENV, raising=False)


def _set_grant(
    monkeypatch: pytest.MonkeyPatch,
    conversation_id: UUID,
    owner_id: UUID,
    expires_at: datetime,
) -> None:
    monkeypatch.setenv(
        GRANTS_ENV,
        json.dumps(
            {
                conversation_id.hex: {
                    'owner_id': str(owner_id),
                    'sandbox_id': 'proof-sandbox',
                    'expires_at': expires_at.isoformat(),
                }
            }
        ),
    )


@dataclass
class Candidate:
    session: AsyncSession
    conversation: StoredConversationMetadata
    owner: StoredConversationMetadataSaas
    member: OrgMember
    sandbox: StoredSandbox
    privacy: LegalDocumentAcceptance
    grant: policy.Grant

    @property
    def id(self) -> UUID:
        return UUID(self.conversation.conversation_id)

    async def eligible(self, *, deleted: bool = False) -> str | None:
        return await policy.eligible(
            self.session, self.id, self.sandbox.id, self.grant, deleted=deleted
        )


@pytest.fixture
async def candidate(
    staging,
    monkeypatch: pytest.MonkeyPatch,
    async_session_maker: async_sessionmaker[AsyncSession],
    create_org: Callable[..., Org],
    create_user: Callable[..., User],
) -> AsyncIterator[Candidate]:
    conversation_id, owner_id = uuid4(), uuid4()
    org = create_org(id=owner_id)
    create_user(id=owner_id, current_org_id=org.id)
    now = datetime.now(UTC)
    _set_grant(monkeypatch, conversation_id, owner_id, now + timedelta(days=1))
    grant = policy.grant_for(conversation_id)
    assert grant is not None
    sandbox = StoredSandbox(
        id='proof-sandbox',
        sandbox_spec_id='proof-spec',
        created_by_user_id=str(owner_id),
        credential_org_id=org.id,
        created_at=now - timedelta(hours=2),
    )
    conversation = StoredConversationMetadata(
        conversation_id=str(conversation_id),
        conversation_version='V1',
        trigger='gui',
        sandbox_id=sandbox.id,
        created_at=now - timedelta(hours=1),
        tags={ARCHIVE_WORKSPACE_PATH_TAG_KEY: ROOT},
    )
    owner = StoredConversationMetadataSaas(
        conversation_id=conversation.conversation_id, user_id=owner_id, org_id=org.id
    )
    acceptance = {
        'user_id': owner_id,
        'version': '2026-12-10',
        'accepted_at': (now - timedelta(hours=3)).replace(tzinfo=None),
    }
    terms = LegalDocumentAcceptance(document=TERMS_OF_SERVICE, **acceptance)
    privacy = LegalDocumentAcceptance(document=PRIVACY_POLICY, **acceptance)

    async with async_session_maker() as session:
        role = Role(name='owner', rank=1)
        session.add_all((role, Role(name='admin', rank=2)))
        await session.flush()
        member = OrgMember(
            user_id=owner_id,
            org_id=org.id,
            role_id=role.id,
            status='active',
            _llm_api_key='unused',
        )
        session.add_all((sandbox, conversation, owner, member, terms, privacy))
        await session.commit()
        yield Candidate(session, conversation, owner, member, sandbox, privacy, grant)
