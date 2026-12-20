"""OpenHands-issued OAuth grants for the external MCP endpoint.

Any registered MCP client (ChatGPT, an IDE, another agent tool) signs the user
in through the normal OpenHands browser login and receives a short-lived,
org-bound grant that is only valid on this endpoint.
"""

import hashlib
import json
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from fastmcp.server.auth import AccessToken, OAuthProvider
from mcp.server.auth.provider import (
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    TokenError,
)
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import (
    InvalidRedirectUriError,
    OAuthClientInformationFull,
    OAuthToken,
)
from pydantic import AnyUrl
from redis.asyncio import Redis

from server.auth.org_access import OrgNotUsableError, assert_org_usable_for_product
from server.auth.terms_of_service import has_accepted_current_tos
from server.constants import REQUIRE_VERIFIED_EMAILS
from server.services.feature_flag_service import feature_flag_service
from storage import external_mcp_grant_store
from storage.database import a_session_maker
from storage.org_member_store import OrgMemberStore
from storage.user_store import UserStore

FEATURE_FLAG = 'ENABLE_EXTERNAL_MCP'
READ_SCOPE = 'tasks:read'
# Starting tasks and sending follow-ups runs agents with the user's access.
WRITE_SCOPE = 'tasks:write'
SCOPES = (READ_SCOPE, WRITE_SCOPE)
SCOPE = READ_SCOPE
CODE_TTL = 300
# Account creation, terms acceptance and onboarding can outlast a code exchange.
REQUEST_TTL = 900
ACCESS_TTL = 900
REFRESH_TTL = 30 * 86400
_LOOPBACK_HOSTS = {'127.0.0.1', 'localhost', '::1'}


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _key(kind: str, value: str) -> str:
    return f'external-mcp-oauth:{kind}:{_digest(value)}'


async def feature_enabled(
    user_id: str, org_id: str, client_id: str | None = None
) -> bool:
    """Whether this user may use the endpoint in this org, with this client.

    Two switches must be on: the instance flag a Super Admin sets, and the
    org's own setting, which an Org Admin sets and which starts off. With a
    ``client_id`` the org must also allow that agent. A custom client from
    ``OPENHANDS_EXTERNAL_MCP_CLIENTS`` is the operator's choice, so the org's
    agent list does not apply to it. A personal workspace (its id is its
    owner's id) has no admin to ask: the instance switch and the owner's own
    consent are its only gates.
    """
    if not await feature_flag_service.resolve(
        FEATURE_FLAG, user_id=user_id, org_id=org_id
    ):
        return False
    if org_id == user_id:
        return True
    async with a_session_maker() as session:
        policy = await external_mcp_grant_store.get_policy(session, UUID(org_id))
    if not policy.enabled:
        return False
    return (
        client_id is None
        or policy.clients is None
        or client_id in policy.clients
        or client_id not in PRESET_CLIENTS
    )


async def revoke_grants_in_redis(redis: Redis, grant_ids: list[str]) -> None:
    """End the tokens of grants an admin revoked; they cannot be listed in Redis."""
    async with redis.pipeline(transaction=False) as pipe:
        for grant_id in grant_ids:
            pipe.set(_key('revoked', grant_id), '1', ex=REFRESH_TTL)
        await pipe.execute()


@dataclass(frozen=True)
class RegisteredClient:
    """An MCP client an administrator has registered for this endpoint.

    A client without a secret is a public client (a desktop or CLI tool); it
    is protected by PKCE and its exact redirect URIs.
    """

    client_id: str
    name: str
    redirect_uris: tuple[str, ...]
    client_secret: str | None = None
    # What the administrator lets this client ask users for.
    scopes: tuple[str, ...] = (READ_SCOPE,)
    # A desktop or CLI tool listens on a free local port, so its redirect URI
    # cannot be registered exactly. Any port is accepted on a loopback host
    # for these paths, as RFC 8252 section 7.3 requires of authorization servers.
    loopback_paths: tuple[str, ...] = ()
    # A hosted client whose redirect URI carries an id the client chooses.
    redirect_prefixes: tuple[str, ...] = ()


def _valid_redirect_uri(uri: object) -> bool:
    if not isinstance(uri, str):
        return False
    parts = urlsplit(uri)
    if not parts.hostname or parts.fragment:
        return False
    if parts.scheme == 'https':
        return True
    return parts.scheme == 'http' and parts.hostname in _LOOPBACK_HOSTS


def parse_registered_clients(raw: str) -> dict[str, RegisteredClient]:
    """Parse the configured client list, a JSON array of objects.

    Each object has ``client_id``, ``name``, ``redirect_uris`` and an optional
    ``client_secret``. Redirect URIs must be HTTPS, or HTTP on a loopback
    host for tools that listen locally. ``scopes`` defaults to read-only;
    add ``tasks:write`` to let a client start tasks and send follow-ups.
    """
    try:
        entries = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError('Registered MCP clients must be a JSON array') from exc
    if not isinstance(entries, list):
        raise ValueError('Registered MCP clients must be a JSON array')
    clients: dict[str, RegisteredClient] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            raise ValueError('Each registered MCP client must be an object')
        client_id = entry.get('client_id')
        name = entry.get('name')
        redirect_uris = entry.get('redirect_uris')
        secret = entry.get('client_secret')
        if not isinstance(client_id, str) or not client_id.strip():
            raise ValueError('A registered MCP client needs a client_id')
        if client_id in clients:
            raise ValueError(f'Duplicate MCP client_id: {client_id}')
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f'MCP client {client_id} needs a name')
        if (
            not isinstance(redirect_uris, list)
            or not redirect_uris
            or not all(_valid_redirect_uri(uri) for uri in redirect_uris)
        ):
            raise ValueError(
                f'MCP client {client_id} needs HTTPS or loopback redirect_uris'
            )
        if secret is not None and (not isinstance(secret, str) or not secret):
            raise ValueError(f'MCP client {client_id} has an invalid client_secret')
        scopes = entry.get('scopes', [READ_SCOPE])
        if (
            not isinstance(scopes, list)
            or READ_SCOPE not in scopes
            or not set(scopes) <= set(SCOPES)
        ):
            raise ValueError(
                f'MCP client {client_id} scopes must include {READ_SCOPE} and '
                f'only use {", ".join(SCOPES)}'
            )
        clients[client_id] = RegisteredClient(
            client_id=client_id,
            name=name.strip(),
            redirect_uris=tuple(redirect_uris),
            client_secret=secret,
            scopes=tuple(scope for scope in SCOPES if scope in scopes),
        )
    return clients


# The agents an Org Admin can allow. Nobody registers them by hand: the clients
# are public (PKCE, no secret), so the ids here are what a user passes to the
# agent's own command (see ``frontend`` ``external-agent-clients.ts``).
PRESET_CLIENTS: dict[str, RegisteredClient] = {
    'claude-code': RegisteredClient(
        client_id='claude-code',
        name='Claude Code',
        redirect_uris=('http://localhost/callback',),
        scopes=SCOPES,
        loopback_paths=('/callback',),
    ),
    'codex': RegisteredClient(
        client_id='codex',
        name='Codex',
        redirect_uris=('http://127.0.0.1/callback',),
        scopes=SCOPES,
        loopback_paths=('/callback',),
    ),
    'chatgpt': RegisteredClient(
        client_id='chatgpt',
        name='ChatGPT',
        redirect_uris=('https://chatgpt.com/connector_platform_oauth_redirect',),
        scopes=SCOPES,
        redirect_prefixes=('https://chatgpt.com/connector/oauth/',),
    ),
}


class _RegisteredClientInfo(OAuthClientInformationFull):
    """Client information that also accepts a loopback port or a hosted prefix."""

    loopback_paths: tuple[str, ...] = ()
    redirect_prefixes: tuple[str, ...] = ()

    def _matches_pattern(self, uri: str) -> bool:
        parts = urlsplit(uri)
        if parts.fragment or parts.username or parts.password:
            return False
        if (
            parts.scheme == 'http'
            and parts.hostname in _LOOPBACK_HOSTS
            and any(
                parts.path == path or parts.path.startswith(f'{path}/')
                for path in self.loopback_paths
            )
        ):
            return True
        return any(uri.startswith(prefix) for prefix in self.redirect_prefixes)

    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        if self.loopback_paths or self.redirect_prefixes:
            if redirect_uri is None:
                raise InvalidRedirectUriError('redirect_uri must be specified')
            if self._matches_pattern(str(redirect_uri)):
                return redirect_uri
        return super().validate_redirect_uri(redirect_uri)


def granted_scopes(record: dict) -> list[str]:
    """Scopes of a stored grant; grants from before scopes were stored are read-only."""
    return list(record.get('scopes') or [READ_SCOPE])


class ExternalMcpOAuth(OAuthProvider):
    """Pre-registered MCP clients; Redis-backed, revocable OAuth grants."""

    def __init__(
        self,
        *,
        base_url: str,
        clients: dict[str, RegisteredClient],
        redis: Redis,
    ) -> None:
        super().__init__(
            base_url=base_url,
            required_scopes=[READ_SCOPE],
            client_registration_options=ClientRegistrationOptions(
                enabled=False, valid_scopes=list(SCOPES), default_scopes=[READ_SCOPE]
            ),
            revocation_options=RevocationOptions(enabled=True),
        )
        self.clients = clients
        self.redis = redis
        self.resource = f'{base_url.rstrip("/")}/mcp'

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        client = self.clients.get(client_id)
        if client is None:
            return None
        return _RegisteredClientInfo(
            loopback_paths=client.loopback_paths,
            redirect_prefixes=client.redirect_prefixes,
            client_id=client.client_id,
            client_name=client.name,
            redirect_uris=[AnyUrl(uri) for uri in client.redirect_uris],
            token_endpoint_auth_method=(
                'client_secret_post' if client.client_secret else 'none'
            ),
            client_secret=client.client_secret,
            grant_types=['authorization_code', 'refresh_token'],
            response_types=['code'],
            scope=' '.join(client.scopes),
        )

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        raise ValueError('Dynamic client registration is disabled')

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        if params.resource != self.resource:
            raise AuthorizeError('invalid_request', 'Unexpected resource')
        requested = set(params.scopes or [])
        allowed = set(self.clients[str(client.client_id)].scopes)
        if READ_SCOPE not in requested or not requested <= allowed:
            raise AuthorizeError('invalid_scope')
        handle = secrets.token_urlsafe(32)
        await self.redis.set(
            _key('request', handle),
            json.dumps(
                {
                    'client_id': client.client_id,
                    'redirect_uri': str(params.redirect_uri),
                    'redirect_uri_provided_explicitly': params.redirect_uri_provided_explicitly,
                    'code_challenge': params.code_challenge,
                    'state': params.state,
                    'resource': params.resource,
                    'scopes': [scope for scope in SCOPES if scope in requested],
                }
            ),
            ex=REQUEST_TTL,
        )
        return f'{self.base_url}/consent?{urlencode({"request": handle})}'

    async def consent_request(self, handle: str) -> dict | None:
        raw = await self.redis.get(_key('request', handle))
        if not raw:
            return None
        request = json.loads(raw)
        return request if request['client_id'] in self.clients else None

    async def approve(self, handle: str, user_id: str, org_id: str) -> str | None:
        raw = await self.redis.getdel(_key('request', handle))
        if not raw:
            return None
        request = json.loads(raw)
        code = secrets.token_urlsafe(32)
        await self.redis.set(
            _key('code', code),
            json.dumps(
                {
                    **request,
                    'user_id': user_id,
                    'org_id': org_id,
                    'issued_at': time.time(),
                    'grant_id': secrets.token_urlsafe(24),
                }
            ),
            ex=CODE_TTL,
        )
        query = {'code': code, 'iss': str(self.issuer_url)}
        if request['state'] is not None:
            query['state'] = request['state']
        separator = '&' if '?' in request['redirect_uri'] else '?'
        return request['redirect_uri'] + separator + urlencode(query)

    async def deny(self, handle: str) -> str | None:
        raw = await self.redis.getdel(_key('request', handle))
        if not raw:
            return None
        request = json.loads(raw)
        query = {'error': 'access_denied', 'iss': str(self.issuer_url)}
        if request['state'] is not None:
            query['state'] = request['state']
        separator = '&' if '?' in request['redirect_uri'] else '?'
        return request['redirect_uri'] + separator + urlencode(query)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        raw = await self.redis.get(_key('code', authorization_code))
        if not raw:
            return None
        record = json.loads(raw)
        if (
            record['client_id'] != client.client_id
            or record['resource'] != self.resource
        ):
            return None
        return AuthorizationCode(
            code=authorization_code,
            scopes=granted_scopes(record),
            expires_at=time.time() + CODE_TTL,
            client_id=record['client_id'],
            code_challenge=record['code_challenge'],
            redirect_uri=AnyUrl(record['redirect_uri']),
            redirect_uri_provided_explicitly=record['redirect_uri_provided_explicitly'],
            resource=self.resource,
            subject=record['user_id'],
        )

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        raw = await self.redis.getdel(_key('code', authorization_code.code))
        if not raw:
            raise TokenError('invalid_grant')
        record = json.loads(raw)
        if record['client_id'] != client.client_id:
            raise TokenError('invalid_grant')
        return await self._issue_tokens(record)

    async def _issue_tokens(self, record: dict) -> OAuthToken:
        if not await self._active_principal(record):
            raise TokenError('invalid_grant')
        async with a_session_maker() as session:
            await external_mcp_grant_store.record_grant(
                session,
                grant_id=record['grant_id'],
                user_id=UUID(record['user_id']),
                org_id=UUID(record['org_id']),
                client_id=record['client_id'],
                expires_at=datetime.now(UTC) + timedelta(seconds=REFRESH_TTL),
            )
            await session.commit()
        access = secrets.token_urlsafe(48)
        refresh = secrets.token_urlsafe(48)
        await self.redis.set(_key('access', access), json.dumps(record), ex=ACCESS_TTL)
        await self.redis.set(
            _key('refresh', refresh), json.dumps(record), ex=REFRESH_TTL
        )
        return OAuthToken(
            access_token=access,
            token_type='Bearer',
            expires_in=ACCESS_TTL,
            refresh_token=refresh,
            scope=' '.join(granted_scopes(record)),
        )

    async def _active_principal(self, record: dict) -> bool:
        try:
            # A client removed from the configuration loses its grants.
            client = self.clients.get(record['client_id'])
            if client is None or not set(granted_scopes(record)) <= set(client.scopes):
                return False
            if await self.redis.exists(_key('revoked', record['grant_id'])):
                return False
            if not await feature_enabled(
                record['user_id'], record['org_id'], record['client_id']
            ):
                return False
            user = await UserStore.get_user_auth_state(record['user_id'])
            if (
                user is None
                or user.is_disabled
                or user.deletion_pending
                or not has_accepted_current_tos(user.accepted_tos)
                or (REQUIRE_VERIFIED_EMAILS and not user.email_verified)
            ):
                return False
            revoked = user.credentials_revoked_at
            if revoked and revoked.timestamp() >= record.get('issued_at', 0):
                return False
            await assert_org_usable_for_product(
                UUID(record['org_id']), user_id=record['user_id']
            )
            member = await OrgMemberStore.get_org_member(
                UUID(record['org_id']), UUID(record['user_id'])
            )
            return member is not None and member.status != 'inactive'
        except (ValueError, KeyError, OrgNotUsableError):
            return False

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        raw = await self.redis.get(_key('refresh', refresh_token))
        if not raw:
            return None
        record = json.loads(raw)
        if record['client_id'] != client.client_id or not await self._active_principal(
            record
        ):
            return None
        return RefreshToken(
            token=refresh_token,
            client_id=record['client_id'],
            scopes=granted_scopes(record),
            subject=record['user_id'],
            expires_at=int(time.time()) + REFRESH_TTL,
        )

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshToken,
        scopes: list[str],
    ) -> OAuthToken:
        if READ_SCOPE not in scopes or not set(scopes) <= set(refresh_token.scopes):
            raise TokenError('invalid_scope')
        raw = await self.redis.getdel(_key('refresh', refresh_token.token))
        if not raw:
            raise TokenError('invalid_grant')
        record = json.loads(raw)
        if record['client_id'] != client.client_id:
            raise TokenError('invalid_grant')
        return await self._issue_tokens(record)

    async def load_access_token(self, token: str) -> AccessToken | None:
        raw = await self.redis.get(_key('access', token))
        if not raw:
            return None
        record = json.loads(raw)
        if record['resource'] != self.resource:
            return None
        if not await self._active_principal(record):
            return None
        return AccessToken(
            token=token,
            client_id=record['client_id'],
            scopes=granted_scopes(record),
            expires_at=int(time.time()) + ACCESS_TTL,
            resource=self.resource,
            subject=record['user_id'],
            claims={'org_id': record['org_id']},
        )

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        kind = 'refresh' if isinstance(token, RefreshToken) else 'access'
        raw = await self.redis.getdel(_key(kind, token.token))
        if raw:
            record = json.loads(raw)
            await revoke_grants_in_redis(self.redis, [record['grant_id']])
            async with a_session_maker() as session:
                await external_mcp_grant_store.revoke_grants(
                    session, UUID(record['org_id']), grant_id=record['grant_id']
                )
                await session.commit()
