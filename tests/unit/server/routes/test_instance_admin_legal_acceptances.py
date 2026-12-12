"""``GET /api/admin/legal_acceptances`` lists users who accepted a legal document.

Run against a real database, like the rest of the instance-admin directory
tests. The mass-bump-credits workflow calls this endpoint to grant $100 to
exactly the users who accepted the current free-credits promotion terms.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from openhands.app_server.user_auth import get_user_id
from server.auth.terms_of_service import (
    CLOUD_LEGAL_DOCUMENT_VERSIONS,
    FREE_CREDITS_PROMOTION_TERMS,
    PRIVACY_POLICY,
    TERMS_OF_SERVICE,
)
from server.routes.instance_admin import instance_admin_router
from storage.legal_document_acceptance import LegalDocumentAcceptance
from storage.org import Org
from storage.user import User

CALLER_USER_ID = str(uuid.uuid4())

NOW = datetime.now(UTC).replace(tzinfo=None)
PROMOTION_VERSION = CLOUD_LEGAL_DOCUMENT_VERSIONS[FREE_CREDITS_PROMOTION_TERMS]


@pytest.fixture
def app():
    app = FastAPI()
    app.include_router(instance_admin_router)
    app.dependency_overrides[get_user_id] = lambda: CALLER_USER_ID
    return app


@pytest.fixture(autouse=True)
def as_super_admin(async_session_maker):
    superadmin = MagicMock()
    superadmin.name = 'admin'
    with (
        patch(
            'server.auth.authorization.get_user_org_role',
            AsyncMock(return_value=None),
        ),
        patch(
            'server.auth.authorization.get_user_super_role',
            AsyncMock(return_value=superadmin),
        ),
        patch('server.routes.instance_admin.a_session_maker', async_session_maker),
    ):
        yield


async def _get(app: FastAPI, url: str, **params):
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url='http://test'
    ) as client:
        return await client.get(url, params=params)


async def _add_org(async_session_maker, name: str) -> Org:
    org = Org(id=uuid.uuid4(), name=name)
    async with async_session_maker() as session:
        session.add(org)
        await session.commit()
    return org


async def _add_user(async_session_maker, email: str, home_org: Org) -> User:
    user = User(id=uuid.uuid4(), email=email, current_org_id=home_org.id)
    async with async_session_maker() as session:
        session.add(user)
        await session.commit()
    return user


async def _accept(
    async_session_maker,
    user: User,
    document: str,
    version: str,
    *,
    accepted_at: datetime = NOW,
) -> None:
    async with async_session_maker() as session:
        session.add(
            LegalDocumentAcceptance(
                user_id=user.id,
                document=document,
                version=version,
                accepted_at=accepted_at,
            )
        )
        await session.commit()


@pytest.mark.asyncio
async def test_defaults_to_current_promotion_terms_version(
    app, async_session_maker
):
    home = await _add_org(async_session_maker, 'home')
    alice = await _add_user(async_session_maker, 'alice@x.example', home)
    bob = await _add_user(async_session_maker, 'bob@x.example', home)
    await _accept(async_session_maker, alice, FREE_CREDITS_PROMOTION_TERMS, PROMOTION_VERSION)
    await _accept(async_session_maker, bob, FREE_CREDITS_PROMOTION_TERMS, PROMOTION_VERSION)

    body = (await _get(app, '/api/admin/legal_acceptances')).json()

    assert body['document'] == FREE_CREDITS_PROMOTION_TERMS
    assert body['version'] == PROMOTION_VERSION
    assert {item['email'] for item in body['items']} == {
        'alice@x.example',
        'bob@x.example',
    }
    assert body['total'] == 2
    assert {item['user_id'] for item in body['items']} == {str(alice.id), str(bob.id)}
    assert all(item['document'] == FREE_CREDITS_PROMOTION_TERMS for item in body['items'])
    assert all(item['version'] == PROMOTION_VERSION for item in body['items'])


@pytest.mark.asyncio
async def test_filters_by_document_and_version(app, async_session_maker):
    home = await _add_org(async_session_maker, 'home')
    alice = await _add_user(async_session_maker, 'alice@x.example', home)
    bob = await _add_user(async_session_maker, 'bob@x.example', home)

    # Alice accepted the current promotion terms; Bob accepted an older version.
    await _accept(async_session_maker, alice, FREE_CREDITS_PROMOTION_TERMS, PROMOTION_VERSION)
    await _accept(
        async_session_maker, bob, FREE_CREDITS_PROMOTION_TERMS, '2025-01-01'
    )
    # Both accepted the ToS at the current version — those must not appear.
    await _accept(async_session_maker, alice, TERMS_OF_SERVICE, CLOUD_LEGAL_DOCUMENT_VERSIONS[TERMS_OF_SERVICE])
    await _accept(async_session_maker, bob, PRIVACY_POLICY, CLOUD_LEGAL_DOCUMENT_VERSIONS[PRIVACY_POLICY])

    body = (
        await _get(
            app,
            '/api/admin/legal_acceptances',
            document=FREE_CREDITS_PROMOTION_TERMS,
            version=PROMOTION_VERSION,
        )
    ).json()

    assert [item['email'] for item in body['items']] == ['alice@x.example']
    assert body['total'] == 1


@pytest.mark.asyncio
async def test_an_unknown_document_is_rejected(app):
    resp = await _get(app, '/api/admin/legal_acceptances', document='not_a_real_doc')

    assert resp.status_code == 400


@pytest.mark.asyncio
async def test_a_user_with_no_acceptance_is_absent(app, async_session_maker):
    home = await _add_org(async_session_maker, 'home')
    await _add_user(async_session_maker, 'nobody@x.example', home)

    body = (await _get(app, '/api/admin/legal_acceptances')).json()

    assert body['items'] == []
    assert body['total'] == 0


@pytest.mark.asyncio
async def test_results_are_ordered_by_accepted_at_then_email(
    app, async_session_maker
):
    home = await _add_org(async_session_maker, 'home')
    first = await _add_user(async_session_maker, 'first@x.example', home)
    middle = await _add_user(async_session_maker, 'middle@x.example', home)
    last = await _add_user(async_session_maker, 'last@x.example', home)
    # Same timestamp: tie broken by email.
    await _accept(async_session_maker, last, FREE_CREDITS_PROMOTION_TERMS, PROMOTION_VERSION, accepted_at=NOW)
    await _accept(async_session_maker, first, FREE_CREDITS_PROMOTION_TERMS, PROMOTION_VERSION, accepted_at=NOW)
    await _accept(
        async_session_maker,
        middle,
        FREE_CREDITS_PROMOTION_TERMS,
        PROMOTION_VERSION,
        accepted_at=NOW - timedelta(minutes=5),
    )

    body = (await _get(app, '/api/admin/legal_acceptances')).json()

    assert [item['email'] for item in body['items']] == [
        'middle@x.example',
        'first@x.example',
        'last@x.example',
    ]


@pytest.mark.asyncio
async def test_requires_super_admin(app):
    with patch(
        'server.auth.authorization.get_user_super_role',
        AsyncMock(return_value=None),
    ):
        resp = await _get(app, '/api/admin/legal_acceptances')

    assert resp.status_code == 403
