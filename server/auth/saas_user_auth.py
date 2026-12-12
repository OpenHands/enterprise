import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import NoReturn
from uuid import UUID

import httpx
import jwt
from fastapi import HTTPException, Request
from keycloak.exceptions import KeycloakConnectionError
from pydantic import SecretStr
from sqlalchemy import delete, select
from tenacity import (
    RetryError,
)

from openhands.app_server.integrations.provider import (
    PROVIDER_TOKEN_TYPE,
    CustomSecret,
    ProviderToken,
    ProviderType,
)
from openhands.app_server.sandbox.sandbox_models import SandboxInfo
from openhands.app_server.secrets.secrets_models import Secrets
from openhands.app_server.services.jwt_service import JwtAudience
from openhands.app_server.settings.provider_connections import ProviderConnections
from openhands.app_server.settings.settings_models import Settings
from openhands.app_server.settings.settings_store import SettingsStore
from openhands.app_server.user.user_models import NamedOAuthSecret, NamedOAuthSecrets
from openhands.app_server.user_auth.user_auth import (
    AuthType,
    GitProviderSelection,
    UserAuth,
)
from server.auth.access_levels import (
    SANDBOXES_CONNECT,
    enforce_access_level,
    has_scope,
    narrow_permissions,
)
from server.auth.auth_error import (
    AuthError,
    BearerTokenError,
    CookieError,
    ExpiredError,
    NoCredentialsError,
    TokenRefreshError,
)
from server.auth.authorization import (
    get_role_permissions,
    get_user_org_role,
    get_user_super_role,
)
from server.auth.constants import (
    BITBUCKET_DATA_CENTER_HOST,
    GITLAB_HOST,
    is_oauth_v2_login_enabled,
)
from server.auth.cookie_chunking import read_chunked_cookie
from server.auth.terms_of_service import session_predates_current_tos
from server.auth.token_manager import TokenManager
from server.logger import logger
from server.rate_limit import RateLimiter, create_redis_rate_limiter
from server.utils.rate_limit_utils import RATE_LIMIT_AUTH_WINDOWS
from storage.api_key_store import ApiKeyStore
from storage.auth_provider import AuthProvider
from storage.auth_provider_details import GIT_PROVIDER_TYPES
from storage.auth_tokens import AuthTokens
from storage.database import a_session_maker
from storage.org import Org
from storage.org_member import OrgMember
from storage.org_store import OrgStore
from storage.saas_secrets_store import SaasSecretsStore
from storage.saas_settings_store import SaasSettingsStore
from storage.user import ACCOUNT_TYPE_SERVICE, User
from storage.user_authorization import UserAuthorizationType
from storage.user_authorization_store import UserAuthorizationStore
from storage.user_store import UserStore

token_manager = TokenManager()


rate_limiter: RateLimiter | None = create_redis_rate_limiter(RATE_LIMIT_AUTH_WINDOWS)


def _is_transient_refresh_error(exc: BaseException) -> bool:
    """Whether a provider token refresh failed because the provider was
    unavailable (network error, 429, 5xx) rather than because it rejected the
    grant. ``TokenManager`` wraps HTTP errors in ``ValueError``, so follow
    ``__cause__``."""
    cur: BaseException | None = exc
    while cur is not None:
        if isinstance(cur, httpx.TransportError):
            return True
        if isinstance(cur, httpx.HTTPStatusError):
            code = cur.response.status_code
            return code == 429 or code >= 500
        cur = cur.__cause__
    return False


def _is_transient_keycloak_error(exc: BaseException) -> bool:
    while isinstance(exc, RetryError):
        retry_exc = exc.last_attempt.exception()
        if retry_exc is None:
            return False
        exc = retry_exc
    return isinstance(exc, KeycloakConnectionError)


GITHUB_COM_HOST = 'github.com'


def _idp_token_host(
    idp_type: ProviderType, host: str | None, provider_host: str | None = None
) -> str | None:
    """The host an IdP-sourced git token belongs to.

    A host the user stored with their own token wins. Otherwise a GitLab token
    belongs to the host of the provider it came from (``provider_host``), since
    an install can configure several GitLab hosts. A GitHub token on a
    self-managed server (GitHub Enterprise Server) does too; ``github.com`` needs
    no host. Any other provider gets the install's deployment-wide host, so the
    frontend addresses repositories on it.
    GitLab always gets one (``gitlab.com`` included): the same provider name
    covers the hosted service and self-managed instances, so a missing host
    would read as the hosted service.
    """
    if host:
        return host
    if idp_type == ProviderType.BITBUCKET_DATA_CENTER:
        return BITBUCKET_DATA_CENTER_HOST or None
    if idp_type == ProviderType.GITLAB:
        return provider_host or GITLAB_HOST or None
    if idp_type == ProviderType.GITHUB and provider_host != GITHUB_COM_HOST:
        return provider_host
    return None


@dataclass
class SaasUserAuth(UserAuth):
    refresh_token: SecretStr
    user_id: str
    email: str | None = None
    email_verified: bool | None = None
    access_token: SecretStr | None = None
    provider_tokens: PROVIDER_TOKEN_TYPE | None = None
    refreshed: bool = False
    settings_store: SaasSettingsStore | None = None
    secrets_store: SaasSecretsStore | None = None
    _settings: Settings | None = None
    _resolved_settings: Settings | None = None
    _secrets: Secrets | None = None
    accepted_tos: bool | None = None
    auth_type: AuthType = AuthType.COOKIE
    # ``user.account_type`` (``human`` or ``service``), read when the API key
    # was validated. Cookie sessions are always human.
    account_type: str = 'human'
    _active_user_validated: bool = field(default=False, repr=False)
    # OAuth v2 (Phase 2) cookie session. When True, the instance was minted
    # from the small ``openhands_auth`` JWT cookie and resolves tokens via the
    # new ``oauth_tokens`` table / ``OAuthTokenStore`` instead of the legacy
    # Keycloak-coupled path. The dual-cookie middleware tries this cookie
    # before falling back to the old ``keycloak_auth`` chunked cookie.
    oauth_v2_cookie: bool = False
    # IDP access-token expiry as carried in the v2 cookie payload. Used by
    # ``get_access_token`` to decide whether a refresh is needed, and by the
    # middleware to re-mint the cookie after a refresh.
    access_token_expires_at: datetime | None = field(default=None, repr=False)
    # IDP refresh-token expiry, read from ``oauth_tokens`` after the first
    # IDP token resolution. The middleware uses it to compute the re-minted
    # cookie's ``Max-Age`` (30-day cap).
    idp_refresh_token_expires_at: datetime | None = field(default=None, repr=False)
    # ``auth_providers.id`` of the IDP this v2 cookie session authenticated
    # against, carried in the cookie at mint time (``oauth_v2.py`` /
    # ``idp.py``). Lets ``_v2_get_idp_access_token`` look the provider up
    # directly instead of probing every currently-configured IDP and
    # guessing from unrelated global state -- see that method's docstring.
    # Every row-backed IDP (including the integrated/password one, since
    # migration 179) has a real id here; ``None`` only ever means a legacy
    # cookie minted before this field existed.
    idp_provider_id: int | None = None
    # Set when decoding a cookie minted before ``idp_provider_id`` existed.
    # Such a cookie carries no information about which IDP (if any) backs
    # it, so refresh falls back to the old probe-every-IDP behavior until it
    # naturally expires (cookies are capped at 30 days) or is re-minted
    # (which upgrades it to carry a real ``idp_provider_id`` going forward).
    legacy_oauth_v2_cookie: bool = False
    # API key context fields - populated when authenticated via API key
    api_key_org_id: UUID | None = None  # Org bound to the API key used for auth
    api_key_id: int | None = None
    api_key_name: str | None = None
    # Access level of the API key; None means full access.
    api_key_token_role: str | None = None
    # Organization context fields - populated lazily via get_org_info()
    _org_id: str | None = None
    _org_name: str | None = None
    _role: str | None = None
    _permissions: list[str] | None = None
    _org_info_loaded: bool = False
    # Per-request `X-Org-Id` header (raw, unvalidated); see
    # `server/auth/org_context.py` for resolution rules.
    _x_org_id_header: str | None = None
    # Trusted server-side override used by background resolver contexts after
    # they have already resolved and membership-checked the target org.
    effective_org_id_override: UUID | None = None
    # Cached result of `get_effective_org_id()`. The `_resolved` flag is
    # needed to distinguish "not yet computed" from "computed and None".
    _effective_org_id: UUID | None = None
    _effective_org_id_resolved: bool = False
    # Cached result of `get_provider_connections()`; org-scoped.
    _provider_connections: ProviderConnections | None = None
    # `get_provider_tokens(git_provider_id)` results, by id; org-scoped like
    # `provider_tokens`.
    _scoped_provider_tokens: dict[int, PROVIDER_TOKEN_TYPE] = field(
        default_factory=dict, repr=False
    )

    def is_service_account(self) -> bool:
        return self.account_type == ACCOUNT_TYPE_SERVICE

    def allows_sandbox_credentials(self) -> bool:
        return has_scope(self.api_key_token_role, SANDBOXES_CONNECT)

    def get_api_key_org_id(self) -> UUID | None:
        """Get the organization ID bound to the API key used for authentication.

        Returns:
            The org_id if authenticated via an API key with an explicit org
            binding; ``None`` for cookie auth or for *unbound* API keys (in
            which case the request's effective org is resolved per-request
            via the ``X-Org-Id`` header or, as a fallback, the caller's
            ``user.current_org_id`` -- see :meth:`_resolve_org_id`).
        """
        return self.api_key_org_id

    def set_effective_org_id_override(self, org_id: UUID | None) -> None:
        """Set a trusted server-side org override and clear org-scoped caches."""
        self.effective_org_id_override = org_id
        self._clear_org_scoped_caches()

    def _clear_org_scoped_caches(self) -> None:
        """Clear cached data that depends on the effective organization."""
        self._effective_org_id = None
        self._effective_org_id_resolved = False
        self.settings_store = None
        self.secrets_store = None
        self._settings = None
        # Org-scoped like _settings: the resolved launch view carries the
        # referenced LLM key + ref-filtered mcp_config of *this* org's active
        # profile, so it must not survive a re-scope to another org.
        self._resolved_settings = None
        self._secrets = None
        self.provider_tokens = None
        self._scoped_provider_tokens = {}
        self._org_id = None
        self._org_name = None
        self._role = None
        self._permissions = None
        self._org_info_loaded = False
        self._provider_connections = None
        # The v2 access token is org-independent but the memoized token must
        # not survive a re-scope that clears provider_tokens.
        self.access_token = None if self.oauth_v2_cookie else self.access_token

    async def _resolve_and_verify_override_org(self) -> UUID | None:
        """Verify and return the trusted resolver org override, if present."""
        if self.effective_org_id_override is None:
            return None

        # Import locally to avoid a circular import via authorization.py.
        from fastapi import status

        from storage.org_member_store import OrgMemberStore

        override_org_id = self.effective_org_id_override
        if self.api_key_org_id is not None and self.api_key_org_id != override_org_id:
            logger.warning(
                'effective_org_id_override_api_key_mismatch',
                extra={
                    'user_id': self.user_id,
                    'api_key_org_id': str(self.api_key_org_id),
                    'effective_org_id_override': str(override_org_id),
                },
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail='API key is not authorized for this organization',
            )
        try:
            user_uuid = UUID(self.user_id)
        except ValueError as exc:
            logger.exception(
                'effective_org_id_override_invalid_user_id',
                extra={'user_id': self.user_id},
                stack_info=True,
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail='User is not a member of the requested organization',
            ) from exc

        member = await OrgMemberStore.get_org_member(override_org_id, user_uuid)
        if member is None:
            logger.warning(
                'effective_org_id_override_not_a_member',
                extra={
                    'user_id': self.user_id,
                    'effective_org_id_override': str(override_org_id),
                },
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail='User is not a member of the requested organization',
            )

        from server.auth.org_access import (
            OrgNotUsableError,
            assert_org_usable_for_product,
        )

        try:
            await assert_org_usable_for_product(override_org_id, user_id=self.user_id)
        except OrgNotUsableError as exc:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=exc.detail,
            ) from exc

        return override_org_id

    async def _resolve_org_id(self, *, verify_membership: bool) -> UUID | None:
        """Shared resolver for effective-org and permission-check org targeting.

        Used by :meth:`get_effective_org_id` and
        :meth:`get_target_org_id_for_permission_check`.

        Precedence (highest first):

        1. ``effective_org_id_override`` (trusted server-side resolver
           context; always membership-checked by
           :meth:`_resolve_and_verify_override_org`). The membership
           check is intentional defense-in-depth for resolver code that
           sets the override; it is not relaxed for super-role users.
        2. ``api_key_org_id`` if the request authenticated with an
           org-bound API key. An ``X-Org-Id`` header that disagrees with
           the API key org raises 403.
        3. ``X-Org-Id`` header. Validated as a UUID; the API-key/header
           conflict above takes precedence. When ``verify_membership``
           is ``True`` the user must be a member of the requested org,
           **or** have a "super" role assigned via ``user.role_id``
           (403 otherwise). When ``False`` the org id is returned
           verbatim -- the caller is responsible for the access check
           (used by ``require_permission`` to allow "super" roles to
           target non-member orgs).
        4. ``user.current_org_id`` as a default.

        Note on the super-role bypass in case 3: routes that declare
        both ``Depends(require_permission(...))`` and ``EFFECTIVE_ORG_ID``
        would otherwise be inconsistent for non-member super users --
        ``require_permission`` would grant access via the super-role
        fallback but ``EFFECTIVE_ORG_ID`` would 403 the same request at
        the membership check here. This resolver only relaxes the
        coarse "must be a member" gate when a super role is present;
        the route's ``require_permission`` dependency is still the
        authoritative check for the specific permission needed.

        Raises:
            HTTPException: 400 for a malformed ``X-Org-Id`` header,
                403 for API-key / membership conflicts or suspended
                org / membership when ``verify_membership`` is True.
        """
        from fastapi import status

        from server.auth.org_access import (
            OrgNotUsableError,
            assert_org_usable_for_product,
        )

        async def _finalize(resolved: UUID | None) -> UUID | None:
            """Apply product-lifecycle gates for effective-org resolution."""
            if resolved is None or not verify_membership:
                return resolved
            try:
                await assert_org_usable_for_product(resolved, user_id=self.user_id)
            except OrgNotUsableError as exc:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=exc.detail,
                ) from exc
            return resolved

        override_org_id = await self._resolve_and_verify_override_org()
        if override_org_id is not None:
            # Override path already ran assert_org_usable_for_product.
            return override_org_id

        header_value = self._x_org_id_header
        requested: UUID | None = None
        if header_value:
            try:
                requested = UUID(header_value)
            except ValueError as exc:
                logger.warning(
                    'x_org_id_invalid',
                    extra={'user_id': self.user_id, 'header': header_value},
                )
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail='Invalid X-Org-Id header (must be a UUID)',
                ) from exc

        # Case 1: API key binds the org.
        if self.api_key_org_id is not None:
            if requested is not None and requested != self.api_key_org_id:
                logger.warning(
                    'x_org_id_api_key_mismatch',
                    extra={
                        'user_id': self.user_id,
                        'api_key_org_id': str(self.api_key_org_id),
                        'x_org_id': str(requested),
                    },
                )
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail='API key is not authorized for this organization',
                )
            return await _finalize(self.api_key_org_id)

        # Case 2: X-Org-Id override.
        if requested is not None:
            if not verify_membership:
                # ``require_permission`` will run the org-role + super-role
                # fallback against this org id and decide.
                return requested

            from storage.org_member_store import OrgMemberStore

            try:
                user_uuid = UUID(self.user_id)
            except ValueError as exc:
                # Shouldn't happen, but treat as not-a-member.
                logger.exception(
                    'x_org_id_invalid_user_id',
                    extra={'user_id': self.user_id},
                    stack_info=True,
                )
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail='User is not a member of the requested organization',
                ) from exc
            member = await OrgMemberStore.get_org_member(requested, user_uuid)
            if member is None:
                # Super-role bypass: a user with a cross-org "super"
                # role (``user.role_id``) is allowed to target an org
                # they have not joined. The route's
                # ``require_permission`` dependency still gates the
                # specific permission against this org id, so this only
                # relaxes the coarse membership gate -- it does not
                # grant access by itself.
                super_role = await get_user_super_role(self.user_id)
                if super_role is not None:
                    logger.debug(
                        'x_org_id_super_role_bypass',
                        extra={
                            'user_id': self.user_id,
                            'x_org_id': str(requested),
                            'super_role': super_role.name,
                        },
                    )
                    return await _finalize(requested)

                logger.warning(
                    'x_org_id_not_a_member',
                    extra={
                        'user_id': self.user_id,
                        'x_org_id': str(requested),
                    },
                )
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail='User is not a member of the requested organization',
                )
            return await _finalize(requested)

        # Case 3: Fall back to the user's currently-selected org.
        user = await UserStore.get_user_by_id(self.user_id)
        if user is None:
            return None
        return await _finalize(user.current_org_id)

    async def get_effective_org_id(self) -> UUID | None:
        """Resolve the effective organization ID for this request.

        Delegates to :meth:`_resolve_org_id` with ``verify_membership=True``
        and caches the result on the auth instance for the rest of the
        request. See the helper for the full precedence rules.

        Raises:
            HTTPException: 400 for a malformed header, 403 for
                membership / API-key conflicts.
        """
        if self._effective_org_id_resolved:
            return self._effective_org_id

        self._effective_org_id = await self._resolve_org_id(verify_membership=True)
        self._effective_org_id_resolved = True
        return self._effective_org_id

    async def get_target_org_id_for_permission_check(self) -> UUID | None:
        """Resolve the target organization for a permission check.

        Does **not** require the authenticated user to be a member.

        Delegates to :meth:`_resolve_org_id` with ``verify_membership=False``.
        Used by ``require_permission`` on routes that lack an explicit
        ``{org_id}`` path parameter so that "super" role users (assigned
        via ``user.role_id``) can target orgs they have not joined. The
        result is **not** cached -- callers should treat it as
        request-scoped and call only once per request.

        Raises:
            HTTPException: 400 for a malformed ``X-Org-Id`` header,
                403 for API-key / header conflicts.
        """
        return await self._resolve_org_id(verify_membership=False)

    async def get_user_id(self) -> str | None:
        return self.user_id

    async def get_user_email(self) -> str | None:
        # Email lives in the local DB (User row), not only in the Keycloak
        # token. Sourcing it here lets API-key (bearer) auth — which no longer
        # refreshes against Keycloak — still resolve the email. Cookie auth
        # already has ``self.email`` set from the signed token, so the lookup
        # is skipped in that case.
        if self.email is None:
            user = await UserStore.get_user_by_id(self.user_id)
            if user:
                self.email = user.email
                self.email_verified = user.email_verified
        return self.email

    async def refresh(self):
        # API-key (bearer) auth does not carry an offline token. Load it lazily
        # here, and only when a Keycloak access token is genuinely needed, so
        # that authentication itself never depends on the offline session.
        if (
            self.auth_type == AuthType.BEARER
            and not self.refresh_token.get_secret_value()
        ):
            offline_token = await token_manager.load_offline_token(self.user_id)
            if not offline_token:
                raise ExpiredError()
            self.refresh_token = SecretStr(offline_token)

        if self._is_token_expired(self.refresh_token):
            logger.debug('saas_user_auth_refresh:expired')
            raise ExpiredError()

        tokens = await token_manager.refresh(self.refresh_token.get_secret_value())
        self.access_token = SecretStr(tokens['access_token'])
        self.refresh_token = SecretStr(tokens['refresh_token'])
        self.refreshed = True
        if not self.email or not self.email_verified or not self.user_id:
            # We don't need to verify the signature here because we just refreshed
            # this token from the IDP via token_manager.refresh()
            access_token_payload = jwt.decode(
                tokens['access_token'], options={'verify_signature': False}
            )
            self.user_id = access_token_payload['sub']
            self.email = access_token_payload['email']
            self.email_verified = access_token_payload['email_verified']

    def _is_token_expired(self, token: SecretStr):
        logger.debug('saas_user_auth_is_token_expired')
        # Decode token payload - works with both access and refresh tokens
        payload = jwt.decode(
            token.get_secret_value(), options={'verify_signature': False}
        )

        # Sanity check - make sure we refer to current user
        assert payload['sub'] == self.user_id

        # Check token expiration
        expiration = payload.get('exp')
        if expiration:
            logger.debug('saas_user_auth_is_token_expired expiration is %d', expiration)
        return expiration and expiration < time.time()

    def get_auth_type(self) -> AuthType | None:
        return self.auth_type

    async def get_user_settings(
        self,
        *,
        resolve_agent_profile: bool = False,
        override_agent_profile_id: str | None = None,
    ) -> Settings | None:
        if resolve_agent_profile or override_agent_profile_id is not None:
            # Effective launch view (active Agent Profile resolved). Memoized
            # separately from the persisted `_settings`; an explicit override
            # is a one-off and is never memoized.
            if override_agent_profile_id is None and self._resolved_settings:
                return self._resolved_settings
            settings_store = await self.get_user_settings_store()
            settings = await settings_store.load(
                resolve_agent_profile=True,
                override_agent_profile_id=override_agent_profile_id,
            )
            if settings:
                settings.email = await self.get_user_email()
                settings.email_verified = self.email_verified
                if override_agent_profile_id is None:
                    self._resolved_settings = settings
            return settings
        settings = self._settings
        if settings:
            return settings
        settings_store = await self.get_user_settings_store()
        settings = await settings_store.load()
        if settings:
            # Resolve email via get_user_email() so it is populated (from the DB)
            # for bearer auth, which no longer eagerly refreshes from Keycloak.
            settings.email = await self.get_user_email()
            settings.email_verified = self.email_verified
            self._settings = settings
        return settings

    async def get_secrets_store(self) -> SaasSecretsStore:
        logger.debug('saas_user_auth_get_secrets_store')
        secrets_store = self.secrets_store
        if secrets_store:
            return secrets_store
        # Scope secrets to the request's effective org so that callers
        # using an API key bound to org A — or supplying an X-Org-Id
        # header — read/write secrets under that org, not under whatever
        # `user.current_org_id` happens to point at.
        effective_org_id = await self.get_effective_org_id()
        secrets_store = await SaasSecretsStore.get_instance(
            self.user_id,
            effective_org_id=effective_org_id,
        )
        self.secrets_store = secrets_store
        return secrets_store

    async def get_secrets(self):
        user_secrets = self._secrets
        if user_secrets:
            return user_secrets
        secrets_store = await self.get_secrets_store()
        user_secrets = await secrets_store.load()

        # Inject OPENHANDS_API_KEY (system-level, lazily generated)
        openhands_api_key = await self._get_openhands_api_key()
        if openhands_api_key:
            custom_secrets = dict(user_secrets.custom_secrets) if user_secrets else {}
            custom_secrets['OPENHANDS_API_KEY'] = CustomSecret(
                secret=SecretStr(openhands_api_key),
                description='OpenHands Cloud API Key for automations and integrations (system-managed)',
            )
            user_secrets = Secrets(
                custom_secrets=custom_secrets,
                provider_tokens=user_secrets.provider_tokens if user_secrets else {},
            )

        self._secrets = user_secrets
        return user_secrets

    async def _v2_get_idp_access_token(self) -> SecretStr | None:
        """Resolve the IDP access token for an OAuth v2 cookie session.

        The IDP backing this session is identified by ``self.idp_provider_id``
        (carried in the ``openhands_auth`` cookie at mint time), not by
        probing every currently-configured IDP: with more than one IDP row
        active at once (e.g. a real external IDP alongside the
        integrated/password one), a global "does some IDP exist" guess
        cannot tell "this session never had IDP tokens" apart from "this
        session's token row is stale" -- the two need to be told apart
        explicitly, by id, not inferred.

        ``idp_provider_id is None`` means an IDP with no external token to
        refresh (currently just the integrated/password IDP, whose row has
        no ``token_url``) -- not "no IDP", since migration 179 every IDP a
        session can authenticate against, including the integrated one, is a
        real row with a real id; ``None`` only occurs for a *legacy* cookie
        minted before this field existed, handled separately below.
        """
        from server.auth.oauth_v2_refresh import (
            get_permitted_drift_seconds,
            get_token_url,
        )
        from storage.auth_provider_store import AuthProviderStore
        from storage.oauth_token_store import OAuthTokenStore

        try:
            user_uuid = UUID(self.user_id)
        except ValueError as exc:
            logger.warning('oauth_v2_invalid_user_id', extra={'user_id': self.user_id})
            raise AuthError('Invalid user identity') from exc

        if self.legacy_oauth_v2_cookie:
            return await self._v2_get_idp_access_token_legacy(user_uuid)

        if self.idp_provider_id is None:
            return None

        provider = await AuthProviderStore().get_by_id(self.idp_provider_id)
        if provider is None:
            # The provider was deleted/reconfigured since this cookie was
            # minted -- the cookie is stale, the caller should clear it.
            raise ExpiredError()
        if not get_token_url(provider):
            # No external IDP to refresh against (the integrated/password
            # IDP never has one).
            return None

        store = OAuthTokenStore(user_id=user_uuid, oauth_provider_id=provider.id)
        refreshed: list[bool] = []

        async def _refresh_cb(
            refresh_token: str,
            _access_expires_at: datetime | None,
            _refresh_expires_at: datetime | None,
        ) -> dict | None:
            from server.auth.oauth_v2_refresh import refresh_oauth_token

            result = await refresh_oauth_token(provider, refresh_token)
            refreshed.append(True)
            return result

        token = await store.get_valid_access_token(
            permitted_drift_seconds=get_permitted_drift_seconds(provider),
            refresh=_refresh_cb,
        )
        if token is None:
            # No token row for this user at the IDP the cookie says
            # authenticated it -- the cookie is stale.
            raise ExpiredError()

        # Re-read the row to capture the (possibly refreshed) expiry so the
        # middleware can re-mint the cookie with accurate claims.
        raw_after = await store.get_raw()
        self.access_token_expires_at = (
            raw_after.access_token_expires_at if raw_after else None
        )
        self.idp_refresh_token_expires_at = (
            raw_after.refresh_token_expires_at if raw_after else None
        )
        if refreshed:
            self.refreshed = True
        return SecretStr(token)

    async def _v2_get_idp_access_token_legacy(
        self, user_uuid: UUID
    ) -> SecretStr | None:
        """Pre-``idp_provider_id`` fallback: probe every configured IDP.

        Only reached for a cookie minted before ``idp_provider_id`` existed
        (``legacy_oauth_v2_cookie``). Such cookies naturally disappear within
        30 days (the cookie ``Max-Age`` cap); on a successful refresh here,
        ``idp_provider_id`` is set so the next re-mint upgrades the cookie to
        the direct-lookup path above.
        """
        from server.auth.oauth_v2_refresh import get_permitted_drift_seconds
        from storage.auth_provider_store import AuthProviderStore
        from storage.oauth_token_store import OAuthTokenStore

        # ``enabled_only=False``: this path resolves tokens for a cookie that
        # predates ``idp_provider_id``, i.e. an already-established session.
        # Disabling a provider must not expire those.
        idp_providers = await AuthProviderStore().get_idp_providers(enabled_only=False)
        for provider in idp_providers:
            store = OAuthTokenStore(user_id=user_uuid, oauth_provider_id=provider.id)
            raw = await store.get_raw()
            if raw is None:
                continue

            refreshed: list[bool] = []

            async def _refresh_cb(
                refresh_token: str,
                _access_expires_at: datetime | None,
                _refresh_expires_at: datetime | None,
                *,
                _provider=provider,
                _refreshed=refreshed,
            ) -> dict | None:
                from server.auth.oauth_v2_refresh import refresh_oauth_token

                result = await refresh_oauth_token(_provider, refresh_token)
                _refreshed.append(True)
                return result

            token = await store.get_valid_access_token(
                permitted_drift_seconds=get_permitted_drift_seconds(provider),
                refresh=_refresh_cb,
            )
            if token is None:
                continue

            raw_after = await store.get_raw()
            self.access_token_expires_at = (
                raw_after.access_token_expires_at if raw_after else None
            )
            self.idp_refresh_token_expires_at = (
                raw_after.refresh_token_expires_at if raw_after else None
            )
            self.idp_provider_id = provider.id
            if refreshed:
                self.refreshed = True
            return SecretStr(token)

        # No IDP token row for this user. In dev IDP mode (no real IDP
        # configured), there are no IDP tokens to resolve — the session is
        # authenticated by the cookie JWT alone, so return None instead of
        # raising ExpiredError. For real IDP sessions, a missing token row
        # means the cookie is stale and the caller should clear it.
        if not await AuthProviderStore()._has_real_idp():
            return None
        raise ExpiredError()

    def _v2_idp_token_needs_refresh(self) -> bool:
        """Whether the v2 cookie's IDP access token is within the drift margin.

        ``access_token_expires_at`` is ``None`` when the token never expires;
        otherwise the refresh trigger is ``now + permitted_drift_seconds >=
        access_token_expires_at``. The drift margin is read from the provider
        at refresh time (see ``_v2_get_idp_access_token``); here we use the
        default 60s so the trigger fires early enough.
        """
        from storage.auth_provider_details import DEFAULT_PERMITTED_DRIFT_SECONDS

        if self.access_token_expires_at is None:
            return False
        exp = self.access_token_expires_at
        if exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        return (
            datetime.now(timezone.utc)
            + timedelta(seconds=DEFAULT_PERMITTED_DRIFT_SECONDS)
            >= exp
        )

    async def get_access_token(self) -> SecretStr | None:
        logger.debug('saas_user_auth_get_access_token')
        # OAuth v2 cookie sessions resolve the IDP access token from the
        # ``oauth_tokens`` table instead of the Keycloak offline session.
        if self.oauth_v2_cookie:
            try:
                if self.access_token is None or self._v2_idp_token_needs_refresh():
                    token = await self._v2_get_idp_access_token()
                    self.access_token = token
                return self.access_token
            except AuthError:
                if self.auth_type == AuthType.BEARER:
                    return None
                raise
            except Exception as e:
                if self.auth_type == AuthType.BEARER:
                    logger.warning('bearer_get_access_token_failed', exc_info=True)
                    return None
                if _is_transient_keycloak_error(e):
                    raise TokenRefreshError(
                        'Authentication service temporarily unavailable'
                    ) from e
                raise AuthError() from e
        try:
            if self.access_token is None or self._is_token_expired(self.access_token):
                await self.refresh()
            return self.access_token
        except AuthError:
            # A Keycloak access token requires the user's offline session. For
            # API-key (bearer) auth that session is optional: provider tokens
            # and the rest of the request context resolve independently, so a
            # missing/revoked offline session must not turn a valid key into a
            # 401. Degrade to None instead of raising.
            if self.auth_type == AuthType.BEARER:
                logger.warning('bearer_get_access_token_refresh_failed', exc_info=True)
                return None
            raise
        except Exception as e:
            if self.auth_type == AuthType.BEARER:
                logger.warning('bearer_get_access_token_failed', exc_info=True)
                return None
            if _is_transient_keycloak_error(e):
                raise TokenRefreshError(
                    'Authentication service temporarily unavailable'
                ) from e
            raise AuthError() from e

    async def _v2_get_provider_tokens(self) -> PROVIDER_TOKEN_TYPE | None:
        """Resolve git-provider tokens for an OAuth v2 cookie session.

        Queries ``oauth_tokens`` for this user's git providers (see
        ``AuthProviderStore.get_git_providers``) and builds ``ProviderToken``
        objects via ``OAuthTokenStore.get_valid_access_token`` with a
        provider-specific refresh callback. The interface to ``ProviderHandler`` / ``GitService``
        is unchanged: callers still receive a ``{ProviderType: ProviderToken}``
        mapping.
        """
        from server.auth.oauth_v2_refresh import (
            RefreshTokenRejectedError,
            get_permitted_drift_seconds,
            get_provider_host,
            make_refresh_callback,
        )
        from storage.auth_provider_details import OAuthProviderDetails
        from storage.auth_provider_store import AuthProviderStore
        from storage.oauth_token_store import OAuthTokenStore

        provider_tokens: dict[ProviderType, ProviderToken] = {}
        user_secrets = await self.get_secrets()
        try:
            user_uuid = UUID(self.user_id)
        except ValueError as exc:
            raise AuthError('Invalid user identity') from exc

        try:
            # ``enabled_only=False``: tokens the user linked while the row was
            # enabled must keep working after an admin disables it.
            git_providers = await AuthProviderStore().get_git_providers(
                enabled_only=False
            )
            for provider in git_providers:
                store = OAuthTokenStore(
                    user_id=user_uuid, oauth_provider_id=provider.id
                )
                raw = await store.get_raw()
                if raw is None:
                    continue
                assert isinstance(provider.details, OAuthProviderDetails)
                try:
                    idp_type = provider.details.provider_type

                    host = None
                    if user_secrets and idp_type in user_secrets.provider_tokens:
                        host = user_secrets.provider_tokens[idp_type].host
                    host = _idp_token_host(idp_type, host, get_provider_host(provider))

                    token = await store.get_valid_access_token(
                        permitted_drift_seconds=get_permitted_drift_seconds(provider),
                        refresh=make_refresh_callback(provider),
                    )
                    if token is None:
                        continue
                    provider_tokens[idp_type] = ProviderToken(
                        token=SecretStr(token), user_id=None, host=host
                    )
                except TokenRefreshError:
                    # Lock timeout: another request or a background job is
                    # refreshing this row. Deleting it would discard their result.
                    logger.warning(
                        'v2 provider token refresh lock timeout',
                        extra={
                            'user_id': self.user_id,
                            'provider': provider.details.provider_type.value,
                        },
                    )
                    raise
                except RefreshTokenRejectedError:
                    logger.exception(
                        'Error refreshing v2 provider token',
                        extra={
                            'user_id': self.user_id,
                            'provider': provider.details.provider_type.value,
                        },
                        stack_info=True,
                    )
                    # The provider says the grant is dead: drop the row so the
                    # user can re-link.
                    await store.delete_tokens()
                    raise
                except Exception:
                    # Short of a rejected grant (5xx, timeout, network, config)
                    # the refresh token may still be good: keep the row for the
                    # next request and serve the user's other providers now.
                    logger.warning(
                        'v2 provider token refresh unavailable',
                        extra={
                            'user_id': self.user_id,
                            'provider': provider.details.provider_type.value,
                        },
                        exc_info=True,
                    )
                    continue

            self.provider_tokens = MappingProxyType(provider_tokens)
            return self.provider_tokens
        except Exception as e:
            raise AuthError() from e

    async def _oauth_v2_git_tokens(
        self, user_secrets: Secrets | None
    ) -> dict[ProviderType, ProviderToken]:
        """Git tokens the user linked through OAuth v2, read from ``oauth_tokens``
        only. A provider whose read fails is left to the ``auth_tokens`` loop, so
        this path never needs the Keycloak offline session.
        """
        from server.auth.oauth_v2_refresh import get_provider_host
        from storage.auth_provider_details import OAuthProviderDetails
        from storage.auth_provider_store import AuthProviderStore
        from storage.oauth_token_store import OAuthTokenStore

        try:
            user_uuid = UUID(self.user_id)
        except ValueError:
            return {}
        provider_tokens: dict[ProviderType, ProviderToken] = {}
        # ``enabled_only=False``: see ``_v2_get_provider_tokens``.
        for provider in await AuthProviderStore().get_git_providers(enabled_only=False):
            if not isinstance(provider.details, OAuthProviderDetails):
                continue
            idp_type = provider.details.provider_type
            if idp_type in provider_tokens:
                continue
            store = OAuthTokenStore(user_id=user_uuid, oauth_provider_id=provider.id)
            if await store.get_raw() is None:
                continue
            token = await token_manager._get_oauth_v2_git_token(
                self.user_id, idp_type, None
            )
            if not token:
                continue
            host = None
            if user_secrets and idp_type in user_secrets.provider_tokens:
                host = user_secrets.provider_tokens[idp_type].host
            host = _idp_token_host(idp_type, host, get_provider_host(provider))
            provider_tokens[idp_type] = ProviderToken(
                token=SecretStr(token), user_id=None, host=host
            )
        return provider_tokens

    async def get_named_oauth_secrets(
        self, git_provider_id: int | None = None
    ) -> NamedOAuthSecrets | None:
        """Secrets named by ``OAuthProviderDetails.named_secret`` for the
        providers this user linked. ``None`` unless OAuth v2 login is enabled.

        When several linked rows share a name, the first in
        ``AuthProviderStore.get_linked_oauth_providers`` order wins, except that
        the row ``git_provider_id`` names (a conversation's git provider) comes
        first.
        """
        if not is_oauth_v2_login_enabled():
            return None
        from storage.auth_provider_details import (
            GIT_PROVIDER_TYPES,
            OAuthProviderDetails,
        )
        from storage.auth_provider_store import AuthProviderStore

        result = NamedOAuthSecrets()
        try:
            user_uuid = UUID(self.user_id)
        except ValueError:
            return result
        seen_names: set[str] = set()
        linked = await AuthProviderStore().get_linked_oauth_providers(user_uuid)
        linked.sort(key=lambda provider: provider.id != git_provider_id)
        for provider in linked:
            details = provider.details
            if not isinstance(details, OAuthProviderDetails):
                continue
            if details.provider_type in GIT_PROVIDER_TYPES:
                result.linked_provider_types.add(details.provider_type)
            name = details.named_secret
            if (
                not name
                or details.legacy_keycloak_git_provider_id is not None
                or name in seen_names
            ):
                continue
            seen_names.add(name)
            result.secrets.append(
                NamedOAuthSecret(
                    secret_name=name,
                    oauth_provider_id=provider.id,
                    description=f'{provider.title} OAuth access token',
                )
            )
        return result

    async def get_named_oauth_secret_value(self, oauth_provider_id: int) -> str | None:
        """The user's access token for ``oauth_provider_id``, refreshed if due.

        ``None`` when the row no longer names a secret or the token is
        unavailable. A failed refresh keeps the token row, since there may be
        no user present to re-link.
        """
        from server.auth.oauth_v2_refresh import (
            get_permitted_drift_seconds,
            make_refresh_callback,
        )
        from storage.auth_provider_details import OAuthProviderDetails
        from storage.auth_provider_store import AuthProviderStore
        from storage.oauth_token_store import OAuthTokenStore

        provider = await AuthProviderStore().get_by_id(oauth_provider_id)
        if provider is None:
            return None
        details = provider.details
        if (
            not isinstance(details, OAuthProviderDetails)
            or not details.named_secret
            or details.legacy_keycloak_git_provider_id is not None
        ):
            return None
        try:
            return await OAuthTokenStore(
                user_id=UUID(self.user_id), oauth_provider_id=provider.id
            ).get_valid_access_token(
                permitted_drift_seconds=get_permitted_drift_seconds(provider),
                refresh=make_refresh_callback(provider),
            )
        except Exception:
            logger.warning(
                'named_oauth_secret_unavailable',
                extra={'user_id': self.user_id, 'oauth_provider_id': provider.id},
                exc_info=True,
            )
            return None

    async def _get_linked_git_provider(
        self, git_provider_id: int
    ) -> tuple[AuthProvider, ProviderType]:
        """The git provider row ``git_provider_id`` names and its type, if this
        user linked it.

        An unknown row, a row that is not a git provider and a row this user
        has no ``oauth_tokens`` for all answer 404, so ids cannot be probed.
        """
        from storage.auth_provider_details import OAuthProviderDetails
        from storage.auth_provider_store import AuthProviderStore
        from storage.oauth_token_store import OAuthTokenStore

        try:
            user_uuid = UUID(self.user_id)
        except ValueError as exc:
            raise AuthError('Invalid user identity') from exc
        provider = await AuthProviderStore().get_by_id(git_provider_id)
        details = provider.details if provider else None
        if (
            provider is None
            or not isinstance(details, OAuthProviderDetails)
            or details.provider_type not in GIT_PROVIDER_TYPES
            or await OAuthTokenStore(
                user_id=user_uuid, oauth_provider_id=provider.id
            ).get_raw()
            is None
        ):
            raise HTTPException(
                status_code=404, detail=f'Unknown git provider {git_provider_id}'
            )
        return provider, details.provider_type

    async def select_git_provider(
        self, git_provider: ProviderType | None, git_provider_id: int | None
    ) -> GitProviderSelection:
        """Resolve the git provider a request names.

        With OAuth v2 login on and an id, the id must name a git provider this
        user linked, and ``git_provider`` must be its type when given; the type
        is taken from the row otherwise. Without the flag the id is ignored.
        """
        if git_provider_id is None or not is_oauth_v2_login_enabled():
            return GitProviderSelection(git_provider=git_provider)
        provider, provider_type = await self._get_linked_git_provider(git_provider_id)
        if git_provider is not None and git_provider != provider_type:
            raise HTTPException(
                status_code=400,
                detail=(
                    f'Git provider {git_provider_id} is a {provider_type.value} '
                    f'provider, not {git_provider.value}'
                ),
            )
        return GitProviderSelection(
            git_provider=provider_type, git_provider_id=provider.id
        )

    async def get_git_access_error(
        self, repository: str, git_provider: ProviderType | None
    ) -> str | None:
        if not self.is_service_account():
            return None
        from server.services.service_account_git_connection_service import (
            ServiceAccountGitConnectionService,
        )

        connected = next(iter(await self._get_all_provider_tokens() or {}), None)
        return ServiceAccountGitConnectionService.access_error(
            repository, git_provider, connected
        )

    async def get_provider_tokens(
        self, git_provider_id: int | None = None
    ) -> PROVIDER_TOKEN_TYPE | None:
        """The user's provider tokens.

        With OAuth v2 login on and ``git_provider_id``, the token and host of
        that linked provider replace the entry of its type; every other entry
        is as without the id. Without the flag the id is ignored.
        """
        if git_provider_id is None or not is_oauth_v2_login_enabled():
            return await self._get_all_provider_tokens()
        scoped = self._scoped_provider_tokens.get(git_provider_id)
        if scoped is not None:
            return scoped
        from server.auth.oauth_v2_refresh import (
            get_permitted_drift_seconds,
            get_provider_host,
            make_refresh_callback,
        )
        from storage.oauth_token_store import OAuthTokenStore

        provider, provider_type = await self._get_linked_git_provider(git_provider_id)
        tokens = dict(await self._get_all_provider_tokens() or {})
        try:
            token = await OAuthTokenStore(
                user_id=UUID(self.user_id), oauth_provider_id=provider.id
            ).get_valid_access_token(
                permitted_drift_seconds=get_permitted_drift_seconds(provider),
                refresh=make_refresh_callback(provider),
            )
        except TokenRefreshError:
            raise
        except Exception:
            logger.warning(
                'git_provider_token_unavailable',
                extra={'user_id': self.user_id, 'git_provider_id': provider.id},
                exc_info=True,
            )
            token = None
        if not token:
            raise HTTPException(
                status_code=403,
                detail=f'Git provider {git_provider_id} must be reconnected',
            )
        tokens[provider_type] = ProviderToken(
            token=SecretStr(token),
            user_id=None,
            host=_idp_token_host(provider_type, None, get_provider_host(provider)),
        )
        self._scoped_provider_tokens[git_provider_id] = MappingProxyType(tokens)
        return self._scoped_provider_tokens[git_provider_id]

    async def _get_all_provider_tokens(self) -> PROVIDER_TOKEN_TYPE | None:
        logger.debug('saas_user_auth_get_provider_tokens')
        if self.provider_tokens is not None:
            return self.provider_tokens
        if self.is_service_account():
            from server.services.service_account_git_connection_service import (
                ServiceAccountGitConnectionError,
                ServiceAccountGitConnectionService,
            )

            org_id = await self.get_effective_org_id()
            try:
                managed = (
                    await ServiceAccountGitConnectionService().get_provider_token(
                        org_id, UUID(self.user_id)
                    )
                    if org_id is not None
                    else None
                )
            except ServiceAccountGitConnectionError as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            managed_tokens = {managed[0]: managed[1]} if managed else {}
            self.provider_tokens = MappingProxyType(managed_tokens)
            return self.provider_tokens
        if self.oauth_v2_cookie:
            return await self._v2_get_provider_tokens()
        provider_tokens: dict[ProviderType, ProviderToken] = {}

        user_secrets = await self.get_secrets()

        try:
            # Background jobs and Keycloak sessions: with the flag on, an OAuth v2
            # git token wins, and auth_tokens covers the providers it doesn't.
            if is_oauth_v2_login_enabled():
                provider_tokens.update(await self._oauth_v2_git_tokens(user_secrets))

            # TODO: I think we can do this in a single request if we refactor
            async with a_session_maker() as session:
                result = await session.execute(
                    select(AuthTokens).where(
                        AuthTokens.keycloak_user_id == self.user_id
                    )
                )
                tokens = result.scalars().all()

            for token in tokens:
                idp_type = ProviderType(token.identity_provider)
                if idp_type in provider_tokens:
                    continue
                if idp_type not in GIT_PROVIDER_TYPES:
                    # Login-only IdPs (enterprise_sso, jira, ...) are not git providers:
                    # ProviderHandler has no service for it and its tokens
                    # cannot be refreshed (the row would be deleted and the
                    # request 401'd). Skip rows minted by older logins.
                    continue
                try:
                    host = None
                    if user_secrets and idp_type in user_secrets.provider_tokens:
                        host = user_secrets.provider_tokens[idp_type].host

                    host = _idp_token_host(idp_type, host)

                    # Resolve the provider token by user_id directly. This reads
                    # the encrypted token from the auth_tokens table and refreshes
                    # via the provider's OAuth endpoint — no Keycloak access
                    # token / offline session required.
                    provider_token = await token_manager.get_idp_token_by_user_id(
                        self.user_id,
                        idp=idp_type,
                    )
                    # TODO: Currently we don't store the IDP user id in our refresh table. We should.
                    provider_tokens[idp_type] = ProviderToken(
                        token=SecretStr(provider_token), user_id=None, host=host
                    )
                except Exception as e:
                    if _is_transient_refresh_error(e):
                        logger.warning(
                            'provider_token refresh unavailable',
                            extra={
                                'user_id': self.user_id,
                                'idp_type': token.identity_provider,
                            },
                            exc_info=True,
                        )
                        continue
                    # If there was a problem with a refresh token we log and delete it
                    logger.exception(
                        'Error refreshing provider_token token',
                        extra={
                            'user_id': self.user_id,
                            'idp_type': token.identity_provider,
                        },
                        stack_info=True,
                    )
                    async with a_session_maker() as session:
                        await session.execute(
                            delete(AuthTokens).where(AuthTokens.id == token.id)
                        )
                        await session.commit()
                    raise

            self.provider_tokens = MappingProxyType(provider_tokens)
            return self.provider_tokens
        except Exception as e:
            # Any error refreshing tokens means we need to log in again
            raise AuthError() from e

    async def get_user_settings_store(self) -> SettingsStore:
        settings_store = self.settings_store
        if settings_store:
            return settings_store
        # Scope settings to the request's effective org. See
        # `get_secrets_store` for the same rationale: the store mutates
        # the resolved Org row (and per-member overrides), so the
        # effective org must flow through here rather than letting the
        # store fall back to `user.current_org_id`.
        effective_org_id = await self.get_effective_org_id()
        settings_store = SaasSettingsStore(
            self.user_id, effective_org_id=effective_org_id
        )
        self.settings_store = settings_store
        return settings_store

    async def get_mcp_api_key(self) -> str:
        api_key_store = ApiKeyStore.get_instance()
        # Scope MCP_API_KEY to the request's effective org so that an
        # X-Org-Id override or API-key binding produces an MCP key in
        # the correct org context. Falls back to user.current_org_id
        # when no SAAS auth or effective org can be resolved.
        effective_org_id = await self.get_effective_org_id()
        mcp_api_key = await api_key_store.retrieve_mcp_api_key(
            self.user_id, org_id=effective_org_id
        )
        if not mcp_api_key:
            mcp_api_key = await api_key_store.create_api_key(
                self.user_id,
                'MCP_API_KEY',
                None,
                org_id=effective_org_id,
            )
        return mcp_api_key

    async def _get_openhands_api_key(self) -> str:
        """Get or create the user's OPENHANDS_API_KEY (system-level, non-deletable).

        This key is automatically generated on first access and stored as a system
        key that users cannot delete or modify. It is used for automations and
        integrations.

        The key is scoped to the request's *effective* organization (honoring
        an ``X-Org-Id`` override or API-key binding) rather than the user's
        persisted ``current_org_id``.
        """
        effective_org_id = await self.get_effective_org_id()
        if effective_org_id is None:
            raise ValueError(f'User {self.user_id} has no current organization')

        api_key_store = ApiKeyStore.get_instance()
        openhands_api_key = await api_key_store.get_or_create_system_api_key(
            user_id=self.user_id,
            org_id=effective_org_id,
            name='OPENHANDS_API_KEY',
        )
        return openhands_api_key

    async def get_provider_connections(self) -> ProviderConnections:
        """The provider connections of the effective org, for a member of it.

        Same rule as ``SaasSettingsStore.load``, which supplies the profiles
        these connections apply to: no member row, no connections. So a super
        admin acting in an org they did not join gets no connection keys.
        """
        if self._provider_connections is not None:
            return self._provider_connections
        # Imported locally to avoid a circular import, as above.
        from storage.agent_profile_resolution import load_provider_connections
        from storage.org_member_store import OrgMemberStore

        connections = ProviderConnections()
        org_id = await self.get_effective_org_id()
        if org_id is not None and await OrgMemberStore.get_org_member(
            org_id, UUID(self.user_id)
        ):
            org = await OrgStore.get_org_by_id(org_id)
            if org is not None:
                connections = load_provider_connections(org)
        self._provider_connections = connections
        return connections

    async def get_org_info(self) -> dict | None:
        """Get organization info for the current user.

        Lazily loads and caches organization data including:
        - org_id: Current organization ID
        - org_name: Current organization name
        - role: User's role in the organization
        - permissions: List of permission names for the role

        Returns:
            dict with org_id, org_name, role, permissions or None if not available
        """
        if self._org_info_loaded:
            if self._org_id is None:
                return None
            return {
                'org_id': self._org_id,
                'org_name': self._org_name,
                'role': self._role,
                'permissions': self._permissions,
            }

        # Mark as loaded to avoid repeated attempts on failure
        self._org_info_loaded = True

        try:
            # Use the effective org id so that requests carrying an
            # X-Org-Id override (or an org-bound API key) see info for
            # the org they're actually operating in, not the user's
            # persisted current_org_id.
            effective_org_id = await self.get_effective_org_id()
            if effective_org_id is None:
                logger.warning(
                    f'No effective org for user {self.user_id} in get_org_info'
                )
                return None

            org = await OrgStore.get_org_by_id(effective_org_id)
            if not org:
                logger.warning(
                    f'Organization {effective_org_id} not found for user {self.user_id}'
                )
                return None

            # Get user's role in that org
            role = await get_user_org_role(self.user_id, effective_org_id)
            role_name = role.name if role else None

            # Get permissions for the role
            permissions: list[str] = []
            if role_name:
                role_permissions = get_role_permissions(role_name)
                permissions = [p.value for p in role_permissions]
            if self.api_key_token_role is not None:
                permissions = narrow_permissions(self.api_key_token_role, permissions)

            # Cache the results
            self._org_id = str(effective_org_id)
            self._org_name = org.name
            self._role = role_name
            self._permissions = permissions

            return {
                'org_id': self._org_id,
                'org_name': self._org_name,
                'role': self._role,
                'permissions': self._permissions,
            }
        except HTTPException:
            # Propagate validation errors raised by get_effective_org_id().
            raise
        except Exception:
            logger.exception(
                f'Error fetching org info for user {self.user_id}', stack_info=True
            )
            return None

    @classmethod
    async def get_instance(cls, request: Request) -> UserAuth:
        logger.debug('saas_user_auth_get_instance')
        # First we check for for an API Key...
        logger.debug('saas_user_auth_get_instance:check_bearer')
        instance = await saas_user_auth_from_bearer(request)
        if instance is None:
            logger.debug('saas_user_auth_get_instance:check_cookie')
            instance = await saas_user_auth_from_cookie(request)
        if instance is None:
            logger.debug('saas_user_auth_get_instance:no_credentials')
            raise NoCredentialsError('failed to authenticate')

        user_id = await instance.get_user_id()
        if user_id is None:
            raise AuthError('Missing user identity')
        if getattr(instance, '_active_user_validated', False) is not True:
            await _require_active_user(user_id)
            instance._active_user_validated = True

        # Capture the raw X-Org-Id header (if any) so it can be validated
        # lazily by `get_effective_org_id()` the first time the request
        # needs an org context. See `server.auth.org_context`.
        instance._x_org_id_header = request.headers.get('X-Org-Id')
        if not getattr(request.state, 'user_rate_limit_processed', False):
            if user_id:
                # Ensure requests are only counted once
                request.state.user_rate_limit_processed = True
                # Will raise if rate limit is reached.
                if rate_limiter is not None:
                    await rate_limiter.hit('auth_uid', user_id)
        return instance

    @classmethod
    async def get_for_sandbox(cls, sandbox: SandboxInfo) -> UserAuth:
        """Authorize each lookup against the persisted launch principal and org.

        Do not use get_user_by_id here: it can provision a missing user. Legacy
        sandboxes with no trustworthy org binding must be recreated.
        """

        def deny(reason: str) -> NoReturn:
            logger.warning(
                'sandbox_credential_access_denied',
                extra={
                    'sandbox_id': sandbox.id,
                    'user_id': sandbox.created_by_user_id,
                    'org_id': str(sandbox.credential_org_id)
                    if sandbox.credential_org_id
                    else None,
                    'reason': reason,
                },
            )
            raise HTTPException(403, detail='Sandbox credential access denied')

        if sandbox.credential_org_id is None:
            deny('unbound')
        if not sandbox.created_by_user_id:
            deny('unknown_owner')
        try:
            user_id = UUID(sandbox.created_by_user_id)
        except ValueError:
            deny('invalid_owner')
        async with a_session_maker() as session:
            result = await session.execute(
                select(User, OrgMember, Org)
                .outerjoin(
                    OrgMember,
                    (OrgMember.user_id == User.id)
                    & (OrgMember.org_id == sandbox.credential_org_id),
                )
                .outerjoin(Org, Org.id == OrgMember.org_id)
                .where(User.id == user_id)
            )
            row = result.one_or_none()
            if row is None:
                deny('unknown_owner')
            user, member, org = row
            if user.is_disabled:
                deny('disabled')
            if member is None or org is None:
                deny('not_a_member')
            if member.status == 'inactive':
                deny('inactive')
            if org.status == 'suspended':
                deny('suspended')
        instance = cls(
            user_id=str(user_id),
            refresh_token=SecretStr(''),
            auth_type=AuthType.BEARER,
            account_type=user.account_type,
        )
        instance.set_effective_org_id_override(sandbox.credential_org_id)
        # Validate now, before any credential (including provider tokens) is read.
        await instance.get_effective_org_id()
        return instance

    @classmethod
    async def get_for_user(cls, user_id: str) -> UserAuth:
        # Background / integration resolver contexts must not depend on the
        # user's Keycloak offline session either. The offline token (if any) is
        # loaded lazily by refresh() only when a Keycloak access token is
        # actually required; provider tokens resolve by user_id directly.
        user = await _require_active_user(user_id)
        return SaasUserAuth(
            user_id=user_id,
            refresh_token=SecretStr(''),
            auth_type=AuthType.BEARER,
            account_type=user.account_type,
            _active_user_validated=True,
        )


async def _require_active_user(
    user_id: str,
    issued_at: object = None,
    *,
    cookie: bool = False,
) -> User:
    try:
        UUID(user_id)
    except (ValueError, TypeError, AttributeError) as exc:
        raise AuthError('Invalid user identity') from exc
    user = await UserStore.get_user_auth_state(user_id)
    if user is None or user.is_disabled or user.deletion_pending:
        raise AuthError('User is disabled or no longer exists')
    if cookie and user.credentials_revoked_at is not None:
        if (
            not isinstance(issued_at, (int, float))
            or issued_at <= user.credentials_revoked_at.timestamp()
        ):
            raise AuthError('Session has been revoked; sign in again')
    if cookie and session_predates_current_tos(issued_at):
        raise AuthError('The terms of service changed; sign in again')
    return user


def get_api_key_from_header(request: Request):
    auth_header = request.headers.get('Authorization')
    if auth_header and auth_header.startswith('Bearer '):
        return auth_header.replace('Bearer ', '')

    # This is a temp hack
    # Streamable HTTP MCP Client works via redirect requests, but drops the Authorization header for reason
    # We include `X-Session-API-Key` header by default due to nested runtimes, so it used as a drop in replacement here
    session_api_key = request.headers.get('X-Session-API-Key')
    if session_api_key:
        return session_api_key

    # Fallback to X-Access-Token header as an additional option
    x_access_token = request.headers.get('X-Access-Token')
    if x_access_token:
        return x_access_token

    # Fallback to the `api_key` cookie, which mirrors the X-Access-Token header
    # Security note: This cookie MUST be marked `Secure; HttpOnly; SameSite=Strict`
    # (or `Lax`) to mitigate CSRF and XSS risks.
    return request.cookies.get('api_key')


async def saas_user_auth_from_bearer(request: Request) -> SaasUserAuth | None:
    try:
        api_key = get_api_key_from_header(request)
        if not api_key:
            return None

        api_key_store = ApiKeyStore.get_instance()
        validation_result = await api_key_store.validate_api_key(api_key)
        if not validation_result:
            return None
        user = await _require_active_user(validation_result.user_id)
        # A key bound to an org the user is not a member of (e.g. removed
        # since the key was minted) does not authenticate. Super roles are
        # exempt: they may bind keys to orgs they have not joined (see
        # ``create_api_key`` in ``server/routes/api_keys.py``).
        if (
            validation_result.org_id is not None
            and not validation_result.org_member_exists
            and await get_user_super_role(validation_result.user_id) is None
        ):
            logger.warning(
                'api_key_org_membership_missing',
                extra={
                    'user_id': validation_result.user_id,
                    'api_key_org_id': str(validation_result.org_id),
                    'api_key_id': validation_result.key_id,
                },
            )
            return None
        if validation_result.token_role is not None:
            enforce_access_level(
                request, validation_result.token_role, validation_result.key_id
            )
        # API-key auth is intentionally decoupled from the Keycloak offline
        # session: we do NOT load an offline token or refresh here. A valid API
        # key alone authenticates the request. Any provider/access token needed
        # downstream is resolved independently (see get_provider_tokens /
        # get_access_token), so a missing or revoked offline session no longer
        # turns a valid key into a 401 BearerTokenError.
        return SaasUserAuth(
            user_id=validation_result.user_id,
            refresh_token=SecretStr(''),
            auth_type=AuthType.BEARER,
            account_type=user.account_type,
            api_key_org_id=validation_result.org_id,
            api_key_id=validation_result.key_id,
            api_key_name=validation_result.key_name,
            api_key_token_role=validation_result.token_role,
            _active_user_validated=True,
        )
    except HTTPException:
        # The key is valid but its access level refuses this route.
        raise
    except Exception as exc:
        raise BearerTokenError from exc


async def saas_user_auth_from_cookie(request: Request) -> SaasUserAuth | None:
    # Dual-cookie (Phase 2): prefer the new small ``openhands_auth`` JWT
    # cookie, then fall back to the legacy ``keycloak_auth`` chunked cookie so
    # existing sessions keep working until their cookies naturally expire.
    v2_signed = request.cookies.get('openhands_auth')
    if v2_signed:
        try:
            return await saas_user_auth_from_oauth_v2_cookie(v2_signed)
        except Exception as exc:
            raise CookieError from exc
    try:
        signed_token = read_chunked_cookie(request, 'keycloak_auth')
        if not signed_token:
            return None
        return await saas_user_auth_from_signed_token(signed_token)
    except Exception as exc:
        raise CookieError from exc


def _is_unscoped_oauth_v2_cookie(payload: dict) -> bool:
    # Every cookie create_oauth_v2_cookie_payload has ever minted carries both
    # keys; the other tokens this service used to sign without an audience
    # (git-token lookups, credential helpers, quota emails) carry neither.
    return 'accepted_tos' in payload and 'access_token_expires_at' in payload


def _is_unscoped_keycloak_auth_cookie(payload: dict) -> bool:
    return 'access_token' in payload and 'refresh_token' in payload


def decode_oauth_v2_cookie(signed_token: str) -> dict:
    """Verify an ``openhands_auth`` cookie and return its claims."""
    from storage.encrypt_utils import get_jwt_service

    return get_jwt_service().verify_jws_token(
        signed_token,
        audience=JwtAudience.SESSION,
        # TODO(OHE-3812): remove after 2026-12-15, see JwtService.verify_jws_token.
        accept_unscoped=_is_unscoped_oauth_v2_cookie,
    )


def decode_keycloak_auth_cookie(signed_token: str) -> dict:
    """Verify a legacy ``keycloak_auth`` cookie and return its claims."""
    from storage.encrypt_utils import get_jwt_service

    return get_jwt_service().verify_jws_token(
        signed_token,
        audience=JwtAudience.KEYCLOAK_SESSION,
        # TODO(OHE-3812): remove after 2026-12-15, see JwtService.verify_jws_token.
        accept_unscoped=_is_unscoped_keycloak_auth_cookie,
    )


async def saas_user_auth_from_oauth_v2_cookie(signed_token: str) -> SaasUserAuth:
    """Build a ``SaasUserAuth`` from the small OAuth v2 JWT cookie.

    The cookie payload is ``{user_id, access_token_expires_at, accepted_tos}``.
    Tokens are NOT carried in the cookie; they are resolved lazily from the
    ``oauth_tokens`` table by ``get_access_token`` / ``get_provider_tokens``.
    """
    decoded = decode_oauth_v2_cookie(signed_token)
    user_id = decoded.get('user_id')
    if not user_id:
        raise AuthError('OAuth v2 cookie missing user_id')

    accepted_tos = decoded.get('accepted_tos')

    # access_token_expires_at may be None (never expires) or an epoch int.
    ate = decoded.get('access_token_expires_at')
    access_token_expires_at: datetime | None = None
    if ate is not None:
        try:
            access_token_expires_at = datetime.fromtimestamp(int(ate), tz=timezone.utc)
        except (TypeError, ValueError, OSError):
            access_token_expires_at = None

    # The claim key is always present on cookies minted after this field was
    # introduced (even when its value is None -- see
    # create_oauth_v2_cookie_payload). Its absence means a cookie minted
    # before that, which carries no information about which IDP (if any)
    # backs it.
    legacy_oauth_v2_cookie = 'idp_provider_id' not in decoded
    idp_provider_id = decoded.get('idp_provider_id')

    # Email is sourced from the local User row (set lazily by get_user_email),
    # so we do not need it in the cookie payload.
    user = await _require_active_user(user_id, decoded.get('iat'), cookie=True)
    email = user.email if user else None
    email_verified = user.email_verified if user else None

    if email:
        authz_type = await UserAuthorizationStore.get_authorization_type(email, None)
        if authz_type == UserAuthorizationType.BLACKLIST:
            logger.warning(
                f'Blocked authentication attempt for existing user with email: {email}'
            )
            raise AuthError(
                'Access denied: Your email domain is not allowed to access this service'
            )

    return SaasUserAuth(
        user_id=user_id,
        refresh_token=SecretStr(''),
        email=email,
        email_verified=email_verified,
        accepted_tos=accepted_tos,
        auth_type=AuthType.COOKIE,
        oauth_v2_cookie=True,
        access_token_expires_at=access_token_expires_at,
        _active_user_validated=True,
        idp_provider_id=idp_provider_id,
        legacy_oauth_v2_cookie=legacy_oauth_v2_cookie,
    )


async def saas_user_auth_from_signed_token(signed_token: str) -> SaasUserAuth:
    logger.debug('saas_user_auth_from_signed_token')
    decoded = decode_keycloak_auth_cookie(signed_token)
    logger.debug('saas_user_auth_from_signed_token:decoded')
    access_token = decoded['access_token']
    refresh_token = decoded['refresh_token']
    logger.debug(
        'saas_user_auth_from_signed_token',
        extra={
            'access_token': access_token,
            'refresh_token': refresh_token,
        },
    )
    accepted_tos = decoded.get('accepted_tos')

    # The access token was encoded using HS256 on keycloak. Since we signed it, we can trust is was
    # created by us. So we can grab the user_id and expiration from it without going back to keycloak.
    access_token_payload = jwt.decode(access_token, options={'verify_signature': False})
    user_id = access_token_payload['sub']
    await _require_active_user(user_id, decoded.get('iat'), cookie=True)
    email = access_token_payload['email']
    email_verified = access_token_payload['email_verified']

    # Check if email is blacklisted (whitelist takes precedence)
    if email:
        auth_type = await UserAuthorizationStore.get_authorization_type(email, None)
        if auth_type == UserAuthorizationType.BLACKLIST:
            logger.warning(
                f'Blocked authentication attempt for existing user with email: {email}'
            )
            raise AuthError(
                'Access denied: Your email domain is not allowed to access this service'
            )

    logger.debug('saas_user_auth_from_signed_token:return')

    return SaasUserAuth(
        access_token=SecretStr(access_token),
        refresh_token=SecretStr(refresh_token),
        user_id=user_id,
        email=email,
        email_verified=email_verified,
        accepted_tos=accepted_tos,
        auth_type=AuthType.COOKIE,
        _active_user_validated=True,
    )


async def get_user_auth_from_keycloak_id(keycloak_user_id: str) -> UserAuth:
    user = await _require_active_user(keycloak_user_id)
    # Like get_for_user, this is a background / integration entry point that must
    # not require the offline session. Mark it BEARER so get_access_token()
    # degrades gracefully and refresh() lazily loads the offline token only if a
    # Keycloak access token is genuinely needed.
    return SaasUserAuth(
        user_id=keycloak_user_id,
        refresh_token=SecretStr(''),
        auth_type=AuthType.BEARER,
        account_type=user.account_type,
        _active_user_validated=True,
    )
