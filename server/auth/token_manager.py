import asyncio
import base64
import json
import time
from urllib.parse import parse_qs

import httpx
import jwt
from jwt.exceptions import DecodeError
from keycloak.exceptions import (
    KeycloakAuthenticationError,
    KeycloakConnectionError,
    KeycloakDeleteError,
    KeycloakError,
    KeycloakPostError,
)
from pydantic import BaseModel
from sqlalchemy import String as SQLString
from sqlalchemy import select, type_coerce
from tenacity import RetryCallState, retry, retry_if_exception_type, stop_after_attempt

from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.types import SessionExpiredError
from openhands.app_server.utils.http_session import httpx_verify_option
from server.auth.auth_error import TokenRefreshError
from server.auth.constants import (
    AZURE_DEVOPS_CLIENT_ID,
    AZURE_DEVOPS_CLIENT_SECRET,
    AZURE_DEVOPS_SCOPE,
    AZURE_DEVOPS_TENANT_ID,
    AZURE_DEVOPS_TOKEN_URL,
    BITBUCKET_APP_CLIENT_ID,
    BITBUCKET_APP_CLIENT_SECRET,
    BITBUCKET_DATA_CENTER_CLIENT_ID,
    BITBUCKET_DATA_CENTER_CLIENT_SECRET,
    BITBUCKET_DATA_CENTER_HOST,
    BITBUCKET_DATA_CENTER_TOKEN_URL,
    DUPLICATE_EMAIL_CHECK,
    GITHUB_APP_CLIENT_ID,
    GITHUB_APP_CLIENT_SECRET,
    GITLAB_APP_CLIENT_ID,
    GITLAB_APP_CLIENT_SECRET,
    GITLAB_TOKEN_URL,
    KEYCLOAK_REALM_NAME,
    KEYCLOAK_SERVER_URL,
    KEYCLOAK_SERVER_URL_EXT,
    is_oauth_v2_login_enabled,
)
from server.auth.email_validation import (
    extract_base_email,
    get_base_email_regex_pattern,
    matches_base_email,
)
from server.auth.keycloak_manager import get_keycloak_admin, get_keycloak_openid
from server.auth.oauth_v2_refresh import get_oauth_v2_git_token
from server.auth.provider_refresh import (
    RECONNECT_MESSAGE,
    UNAVAILABLE_MESSAGE,
    RefreshTokenRejectedError,
    post_git_token_refresh,
)
from server.logger import logger
from storage.auth_provider_details import GIT_PROVIDER_TYPES
from storage.auth_provider_user_store import AuthProviderUserStore
from storage.auth_token_store import AuthTokenStore
from storage.database import a_session_maker
from storage.github_app_installation import GithubAppInstallation
from storage.offline_token_store import OfflineTokenStore
from storage.user import User


class KeycloakUserInfo(BaseModel):
    """Pydantic model for Keycloak UserInfo endpoint response.

    Based on OIDC standard claims. 'sub' is always required per OIDC spec.
    Additional fields from Keycloak are captured via model_config extra='allow'.
    """

    model_config = {'extra': 'allow'}

    sub: str
    name: str | None = None
    given_name: str | None = None
    family_name: str | None = None
    preferred_username: str | None = None
    email: str | None = None
    email_verified: bool | None = None
    picture: str | None = None
    attributes: dict[str, list[str]] | None = None
    identity_provider: str | None = None
    company: str | None = None
    roles: list[str] | None = None


# HTTP timeout for external IDP calls (in seconds)
# This prevents indefinite blocking if an IDP is slow or unresponsive
IDP_HTTP_TIMEOUT = 15.0


def _before_sleep_callback(retry_state: RetryCallState) -> None:
    logger.info(
        'Retry attempt for Keycloak operation',
        extra={'attempt_number': retry_state.attempt_number},
    )


class TokenManager:
    def __init__(self, external: bool = False):
        self.external = external
        from storage.encrypt_utils import get_jwt_service

        self._jwt_svc = get_jwt_service()

    def encrypt_text(self, text: str) -> str:
        encrypted = self._jwt_svc.encrypt_value(text)
        return encrypted

    def decrypt_text(self, encrypted_text: str) -> str:
        return self._jwt_svc.decrypt_value(encrypted_text)

    def encrypt_payload(self, payload: dict) -> str:
        return self.encrypt_text(json.dumps(payload))

    def decrypt_payload(self, encrypted_text: str) -> dict:
        return json.loads(self.decrypt_text(encrypted_text))

    async def get_keycloak_tokens(
        self, code: str, redirect_uri: str
    ) -> tuple[str | None, str | None]:
        try:
            token_response = await get_keycloak_openid(self.external).a_token(
                grant_type='authorization_code',
                code=code,
                redirect_uri=redirect_uri,
            )

            logger.debug(
                f'token_response: {token_response}'
            )  # log-hygiene: ignore - holds OAuth tokens

            if (
                'access_token' not in token_response
                or 'refresh_token' not in token_response
            ):
                logger.error('Missing either access or refresh token in response')
                return None, None

            return token_response['access_token'], token_response['refresh_token']
        except KeycloakConnectionError:
            logger.warning(
                'Keycloak unavailable when getting tokens',
                exc_info=True,
                stack_info=True,
            )
            raise
        except Exception:
            logger.exception('Exception when getting Keycloak tokens', stack_info=True)
            return None, None

    async def verify_keycloak_token(
        self, keycloak_token: str, refresh_token: str
    ) -> tuple[str, str]:
        try:
            await get_keycloak_openid(self.external).a_userinfo(keycloak_token)
            return keycloak_token, refresh_token
        except KeycloakAuthenticationError:
            logger.debug('attempting to refresh keycloak access token')
            new_keycloak_tokens = await get_keycloak_openid(
                self.external
            ).a_refresh_token(refresh_token)
            logger.info('Refreshed keycloak access token')
            return (
                new_keycloak_tokens['access_token'],
                new_keycloak_tokens['refresh_token'],
            )

    async def get_user_info(self, access_token: str) -> KeycloakUserInfo:
        """Get user info from Keycloak userinfo endpoint.

        Args:
            access_token: A valid Keycloak access token

        Returns:
            KeycloakUserInfo with user claims. 'sub' is always present per OIDC spec.

        Raises:
            KeycloakAuthenticationError: If the token is invalid
            ValidationError: If the response is missing the required 'sub' field
        """
        user_info = await get_keycloak_openid(self.external).a_userinfo(access_token)
        # Pydantic validation will raise ValidationError if 'sub' is missing
        return KeycloakUserInfo.model_validate(user_info)

    @retry(
        stop=stop_after_attempt(2),
        retry=retry_if_exception_type(KeycloakConnectionError),
        before_sleep=_before_sleep_callback,
    )
    async def store_idp_tokens(
        self,
        idp: ProviderType,
        user_id: str,
        keycloak_access_token: str,
    ):
        if idp not in GIT_PROVIDER_TYPES:
            # Login-only IdP: its broker tokens are not git provider tokens
            # and have no consumers. Storing them creates auth_tokens rows
            # that surface enterprise_sso as a phantom git provider (see
            # SaasUserAuth.get_provider_tokens).
            return
        data = await self.get_idp_tokens_from_keycloak(keycloak_access_token, idp)
        if data:
            await self._store_idp_tokens(
                user_id,
                idp,
                str(data['access_token']),
                str(data['refresh_token']),
                int(data['access_token_expires_at']),
                int(data['refresh_token_expires_at']),
            )

    async def _store_idp_tokens(
        self,
        user_id: str,
        identity_provider: ProviderType,
        access_token: str,
        refresh_token: str,
        access_token_expires_at: int,
        refresh_token_expires_at: int,
    ):
        token_store = await AuthTokenStore.get_instance(
            keycloak_user_id=user_id, idp=identity_provider
        )
        encrypted_access_token = self.encrypt_text(access_token)
        encrypted_refresh_token = self.encrypt_text(refresh_token)
        await token_store.store_tokens(
            encrypted_access_token,
            encrypted_refresh_token,
            access_token_expires_at,
            refresh_token_expires_at,
        )

    async def get_idp_tokens_from_keycloak(
        self,
        access_token: str,
        idp: ProviderType,
    ) -> dict[str, str | int]:
        async with httpx.AsyncClient(
            verify=httpx_verify_option(), timeout=IDP_HTTP_TIMEOUT
        ) as client:
            base_url = KEYCLOAK_SERVER_URL_EXT if self.external else KEYCLOAK_SERVER_URL
            url = f'{base_url}/realms/{KEYCLOAK_REALM_NAME}/broker/{idp.value}/token'
            headers = {
                'Authorization': f'Bearer {access_token}',
            }

            data: dict[str, str | int] = {}
            response = await client.get(url, headers=headers)
            content_str = response.content.decode('utf-8')
            if (
                f'Identity Provider [{idp.value}] does not support this operation.'
                in content_str
                # The user has no (or no longer any) link to this IdP, e.g. after
                # disconnecting it from Settings > Integrations while the Keycloak
                # ``identity_provider`` user attribute still names it.
                or f'is not associated with identity provider [{idp.value}]'
                in content_str
            ):
                return data
            response.raise_for_status()
            try:
                # Try parsing as JSON
                data = json.loads(response.text)
            except json.JSONDecodeError:
                # If it's not JSON, try parsing as a URL-encoded string
                parsed = parse_qs(response.text)
                # Convert lists to strings and specific keys to integers
                data = {
                    key: int(value[0])
                    if key
                    in {'expires_in', 'refresh_token_expires_in', 'refresh_expires_in'}
                    else value[0]
                    for key, value in parsed.items()
                }

            current_time = int(time.time())
            expires_in = int(data.get('expires_in', 0))
            refresh_expires_in = int(
                data.get('refresh_token_expires_in', data.get('refresh_expires_in', 0))
            )
            # Broker responses may contain the original, already-aged expires_in.
            access_token_expires_at = int(data.get('accessTokenExpiration', 0)) or (
                0 if expires_in == 0 else current_time + expires_in
            )
            refresh_token_expires_at = (
                0 if refresh_expires_in == 0 else current_time + refresh_expires_in
            )

            return {
                'access_token': data['access_token'],
                'refresh_token': data['refresh_token'],
                'access_token_expires_at': access_token_expires_at,
                'refresh_token_expires_at': refresh_token_expires_at,
            }

    @retry(
        stop=stop_after_attempt(2),
        retry=retry_if_exception_type(KeycloakConnectionError),
        before_sleep=_before_sleep_callback,
    )
    async def get_idp_token(
        self,
        access_token: str,
        idp: ProviderType,
    ) -> str:
        # Get user info to determine user_id and idp
        user_info = await self.get_user_info(access_token=access_token)
        return await self.get_idp_token_by_user_id(user_info.sub, idp)

    async def get_idp_token_by_user_id(
        self,
        user_id: str,
        idp: ProviderType,
    ) -> str:
        """Load (and refresh if needed) a provider IDP token using only the user_id.

        This path is independent of the user's Keycloak *offline session*: the
        encrypted provider tokens are read from the ``auth_tokens`` table and
        refreshed via the provider's own OAuth endpoint (see
        ``_check_expiration_and_refresh``). No Keycloak round-trip is required,
        so it keeps working after the offline session is revoked or expires.
        """
        logger.info(
            'Getting token for user and IDP',
            extra={'user_id': user_id, 'idp': idp.value},
        )
        token_store = await AuthTokenStore.get_instance(
            keycloak_user_id=user_id, idp=idp
        )

        try:
            token_info = await token_store.load_tokens(
                self._check_expiration_and_refresh
            )
            if not token_info:
                logger.info(
                    'No tokens for user and identity provider',
                    extra={'user_id': user_id, 'idp': idp.value},
                )
                raise ValueError(
                    f'No tokens for user: {user_id}, identity provider: {idp}'
                )
            access_token = self.decrypt_text(str(token_info['access_token']))
            logger.info(
                f'Got {idp} token: {access_token[0:5]}'
            )  # log-hygiene: ignore - token prefix
            return access_token
        except httpx.HTTPStatusError as e:
            # Log the full response details including the body
            logger.exception(  # log-hygiene: ignore - response body
                f'Failed to get tokens for user {user_id}, identity provider {idp} from URL {e.response.url}. '
                f'Status code: {e.response.status_code}, '
                f'Response body: {e.response.text}',
                stack_info=True,
            )
            raise ValueError(
                f'Failed to get token for user: {user_id}, identity provider: {idp}. '
                f'Status code: {e.response.status_code}, '
                f'Response body: {e.response.text}'
            ) from e

    async def _check_expiration_and_refresh(
        self,
        identity_provider: ProviderType,
        encrypted_refresh_token: str,
        access_token_expires_at: int,
        refresh_token_expires_at: int,
    ) -> dict[str, str | int] | None:
        current_time = int(time.time())
        # Refresh access tokens before expiration to ensure validity on resume.
        # Azure DevOps uses a shorter buffer because Entra access tokens are
        # short-lived; other providers keep the existing 4-hour buffer.
        access_token_refresh_buffer_seconds = (
            300 if identity_provider == ProviderType.AZURE_DEVOPS else 14400
        )
        access_expired = (
            False
            if access_token_expires_at == 0
            else access_token_expires_at
            < current_time + access_token_refresh_buffer_seconds
        )
        refresh_expired = (
            False
            if refresh_token_expires_at == 0
            else refresh_token_expires_at < current_time
        )

        if not access_expired:
            return None
        if access_expired and refresh_expired:
            logger.error('Both Access and Refresh Tokens expired.')
            raise RefreshTokenRejectedError(RECONNECT_MESSAGE)

        logger.info(
            'Access token expired. Refreshing token.',
            extra={'idp': identity_provider.value},
        )
        refresh_token = self.decrypt_text(encrypted_refresh_token)
        token_data = await self._refresh_token(identity_provider, refresh_token)
        access_token = str(token_data['access_token'])
        refresh_token = str(token_data['refresh_token'])
        access_expiration = token_data['access_token_expires_at']
        refresh_expiration = token_data['refresh_token_expires_at']

        return {
            'access_token': self.encrypt_text(access_token),
            'refresh_token': self.encrypt_text(refresh_token),
            'access_token_expires_at': access_expiration,
            'refresh_token_expires_at': refresh_expiration,
        }

    async def _refresh_token(
        self, idp: ProviderType, refresh_token: str
    ) -> dict[str, str | int]:
        logger.info('Refreshing token', extra={'idp': idp.value})
        if idp == ProviderType.GITHUB:
            return await self._refresh_github_token(refresh_token)
        elif idp == ProviderType.GITLAB:
            return await self._refresh_gitlab_token(refresh_token)
        elif idp == ProviderType.BITBUCKET:
            return await self._refresh_bitbucket_token(refresh_token)
        elif idp == ProviderType.BITBUCKET_DATA_CENTER:
            return await self._refresh_bitbucket_data_center_token(refresh_token)
        elif idp == ProviderType.AZURE_DEVOPS:
            return await self._refresh_azure_devops_token(refresh_token)
        else:
            raise ValueError(f'Unsupported IDP: {idp}')

    async def _refresh_github_token(self, refresh_token: str) -> dict[str, str | int]:
        url = 'https://github.com/login/oauth/access_token'
        logger.info('Refreshing GitHub token', extra={'url': url})

        payload = {
            'client_id': GITHUB_APP_CLIENT_ID,
            'client_secret': GITHUB_APP_CLIENT_SECRET,
            'refresh_token': refresh_token,
            'grant_type': 'refresh_token',
        }
        async with httpx.AsyncClient(
            verify=httpx_verify_option(), timeout=IDP_HTTP_TIMEOUT
        ) as client:
            response = await post_git_token_refresh(client, url, data=payload)
            response.raise_for_status()
            logger.info('Successfully refreshed GitHub token')
            parsed = parse_qs(response.text)

            # Convert lists to strings and specific keys to integers
            data = {
                key: int(value[0])
                if key
                in {'expires_in', 'refresh_token_expires_in', 'refresh_expires_in'}
                else value[0]
                for key, value in parsed.items()
            }
            return await self._parse_refresh_response(data)

    async def _refresh_gitlab_token(self, refresh_token: str) -> dict[str, str | int]:
        url = GITLAB_TOKEN_URL
        logger.info('Refreshing GitLab token', extra={'url': url})

        payload = {
            'client_id': GITLAB_APP_CLIENT_ID,
            'client_secret': GITLAB_APP_CLIENT_SECRET,
            'refresh_token': refresh_token,
            'grant_type': 'refresh_token',
        }
        async with httpx.AsyncClient(
            verify=httpx_verify_option(), timeout=IDP_HTTP_TIMEOUT
        ) as client:
            response = await post_git_token_refresh(client, url, data=payload)
            response.raise_for_status()
            logger.info('Successfully refreshed GitLab token')

            data = response.json()
            return await self._parse_refresh_response(data)

    async def _refresh_bitbucket_token(
        self, refresh_token: str
    ) -> dict[str, str | int]:
        url = 'https://bitbucket.org/site/oauth2/access_token'
        logger.info('Refreshing Bitbucket token', extra={'url': url})

        auth = base64.b64encode(
            f'{BITBUCKET_APP_CLIENT_ID}:{BITBUCKET_APP_CLIENT_SECRET}'.encode()
        ).decode()

        headers = {
            'Authorization': f'Basic {auth}',
            'Content-Type': 'application/x-www-form-urlencoded',
        }

        data = {
            'grant_type': 'refresh_token',
            'refresh_token': refresh_token,
        }

        async with httpx.AsyncClient(
            verify=httpx_verify_option(), timeout=IDP_HTTP_TIMEOUT
        ) as client:
            response = await post_git_token_refresh(
                client, url, data=data, headers=headers
            )
            response.raise_for_status()
            logger.info('Successfully refreshed Bitbucket token')

            data = response.json()
            return await self._parse_refresh_response(data)

    async def _refresh_bitbucket_data_center_token(
        self, refresh_token: str
    ) -> dict[str, str | int]:
        if not BITBUCKET_DATA_CENTER_HOST:
            raise ValueError(
                'BITBUCKET_DATA_CENTER_HOST is not configured. '
                'Set the BITBUCKET_DATA_CENTER_HOST environment variable.'
            )
        url = BITBUCKET_DATA_CENTER_TOKEN_URL
        logger.info('Refreshing Bitbucket Data Center token', extra={'url': url})

        payload = {
            'client_id': BITBUCKET_DATA_CENTER_CLIENT_ID,
            'client_secret': BITBUCKET_DATA_CENTER_CLIENT_SECRET,
            'refresh_token': refresh_token,
            'grant_type': 'refresh_token',
        }
        async with httpx.AsyncClient(
            verify=httpx_verify_option(), timeout=IDP_HTTP_TIMEOUT
        ) as client:
            response = await post_git_token_refresh(client, url, data=payload)
            response.raise_for_status()
            logger.info('Successfully refreshed Bitbucket Data Center token')

            data = response.json()
            return await self._parse_refresh_response(data)

    async def _refresh_azure_devops_token(
        self, refresh_token: str
    ) -> dict[str, str | int]:
        if (
            not AZURE_DEVOPS_TENANT_ID
            or not AZURE_DEVOPS_CLIENT_ID
            or not AZURE_DEVOPS_CLIENT_SECRET
        ):
            raise ValueError(
                'Azure DevOps OAuth is not configured. Set AZURE_DEVOPS_TENANT_ID, '
                'AZURE_DEVOPS_CLIENT_ID, and AZURE_DEVOPS_CLIENT_SECRET.'
            )

        logger.info(
            'Refreshing Azure DevOps token', extra={'url': AZURE_DEVOPS_TOKEN_URL}
        )
        payload = {
            'client_id': AZURE_DEVOPS_CLIENT_ID,
            'client_secret': AZURE_DEVOPS_CLIENT_SECRET,
            'refresh_token': refresh_token,
            'grant_type': 'refresh_token',
            'scope': AZURE_DEVOPS_SCOPE,
        }
        async with httpx.AsyncClient(
            verify=httpx_verify_option(), timeout=IDP_HTTP_TIMEOUT
        ) as client:
            response = await post_git_token_refresh(
                client, AZURE_DEVOPS_TOKEN_URL, data=payload
            )
            response.raise_for_status()
            logger.info('Successfully refreshed Azure DevOps token')

            data = response.json()
            data.setdefault('refresh_token', refresh_token)
            return await self._parse_refresh_response(data)

    async def _parse_refresh_response(self, data: dict) -> dict[str, str | int]:
        access_token = data.get('access_token')
        refresh_token = data.get('refresh_token')
        if not access_token or not refresh_token:
            if data.get('error') in {'invalid_grant', 'bad_refresh_token'}:
                raise RefreshTokenRejectedError(RECONNECT_MESSAGE)
            raise ValueError(
                'Failed to refresh token: missing access_token or refresh_token in response.'
            )

        expires_in = int(data.get('expires_in', 0))
        refresh_expires_in = int(
            data.get('refresh_token_expires_in', data.get('refresh_expires_in', 0))
        )
        current_time = int(time.time())
        access_token_expires_at = 0 if expires_in == 0 else current_time + expires_in
        refresh_token_expires_at = (
            0 if refresh_expires_in == 0 else current_time + refresh_expires_in
        )

        logger.info(
            'Token refresh successful',
            extra={
                'access_token_expires_at': access_token_expires_at,
                'refresh_token_expires_at': refresh_token_expires_at,
            },
        )
        return {
            'access_token': access_token,
            'refresh_token': refresh_token,
            'access_token_expires_at': access_token_expires_at,
            'refresh_token_expires_at': refresh_token_expires_at,
        }

    @retry(
        stop=stop_after_attempt(2),
        retry=retry_if_exception_type(KeycloakConnectionError),
        before_sleep=_before_sleep_callback,
    )
    async def get_idp_token_from_offline_token(
        self, offline_token: str, idp: ProviderType
    ) -> str:
        logger.info('Getting IDP token from offline token')

        try:
            tokens = await get_keycloak_openid(self.external).a_refresh_token(
                offline_token
            )
            return await self.get_idp_token(tokens['access_token'], idp)
        except KeycloakConnectionError:
            logger.exception(
                'KeycloakConnectionError when refreshing token', stack_info=True
            )
            raise
        except KeycloakPostError as e:
            error_message = str(e)
            if 'invalid_grant' in error_message or 'session not found' in error_message:
                logger.warning(
                    'User session expired or invalid', extra={'error': error_message}
                )
                raise SessionExpiredError(
                    'Your session has expired. Please login again.'
                ) from e
            raise

    @retry(
        stop=stop_after_attempt(2),
        retry=retry_if_exception_type(KeycloakConnectionError),
        before_sleep=_before_sleep_callback,
    )
    async def get_idp_token_from_idp_user_id(
        self, idp_user_id: str, idp: ProviderType
    ) -> str | None:
        logger.info(
            'Getting IDP token from IDP user_id', extra={'idp_user_id': idp_user_id}
        )
        user_id = await self.get_user_id_from_idp_user_id(idp_user_id, idp)
        if not user_id:
            return None

        try:
            return await self.get_idp_token_for_user(user_id, idp)
        except KeycloakConnectionError:
            logger.exception(
                'KeycloakConnectionError when getting IDP token for IDP user_id',
                extra={'idp_user_id': idp_user_id},
                stack_info=True,
            )
            raise

    async def get_idp_token_for_user(
        self,
        user_id: str,
        idp: ProviderType,
        rejected: str | None = None,
        auth_provider_id: int | None = None,
    ) -> str | None:
        """Git token for background work done without the user's session.

        With ``ENABLE_OAUTH_V2_LOGIN`` on, ``oauth_tokens`` wins over the
        Keycloak offline session. With it off, only the Keycloak offline
        session is read. Installs without Keycloak store no offline tokens, so
        the fallback returns ``None`` without a Keycloak call.

        ``rejected`` is a token the provider just refused. An ``oauth_tokens``
        token equal to it is skipped: a copy of a Keycloak grant is revoked when
        the Keycloak side refreshes, while its stored expiry is still ahead.

        ``auth_provider_id`` names the exact ``auth_providers`` row when the
        user may have linked several providers of type ``idp`` (e.g. two GitLab
        hosts). With OAuth v2 login on, that provider's token or ``None`` is
        returned: the Keycloak offline session belongs to the install's own
        IdP, not to the named provider.
        """
        if is_oauth_v2_login_enabled():
            token = await self._get_oauth_v2_git_token(
                user_id, idp, rejected, auth_provider_id
            )
            if token or auth_provider_id is not None:
                return token

        offline_token = await self.load_offline_token(user_id=user_id)
        if not offline_token:
            logger.warning(
                'No offline token found for user', extra={'user_id': user_id}
            )
            return None
        return await self.get_idp_token_from_offline_token(
            offline_token=offline_token, idp=idp
        )

    async def _get_oauth_v2_git_token(
        self,
        user_id: str,
        idp: ProviderType,
        rejected: str | None,
        auth_provider_id: int | None = None,
        *,
        report_refresh_failure: bool = False,
    ) -> str | None:
        try:
            token = await get_oauth_v2_git_token(user_id, idp, auth_provider_id)
        except (TokenRefreshError, RefreshTokenRejectedError) as exc:
            if report_refresh_failure:
                raise
            logger.warning(
                'oauth_v2_git_refresh_failed',
                extra={'provider': idp.value},
                exc_info=exc,
            )
            return None
        except ValueError as exc:
            if report_refresh_failure:
                raise TokenRefreshError(UNAVAILABLE_MESSAGE) from exc
            logger.warning('oauth_v2_git_refresh_failed', extra={'provider': idp.value})
            return None
        except Exception:
            # Unlike the signed-in path, keep the token row: the failure may be
            # transient and there is no user here to re-link.
            logger.warning(
                'oauth_v2_git_token_unavailable',
                extra={'user_id': user_id, 'provider': idp.value},
                exc_info=True,
            )
            return None
        if token and token == rejected:
            logger.warning(
                'oauth_v2_git_token_rejected',
                extra={'user_id': user_id, 'provider': idp.value},
            )
            return None
        return token

    async def _get_user_id_from_git_link(
        self, idp_user_id: str, idp: ProviderType
    ) -> str | None:
        """The user who linked this git account through OAuth v2, if exactly one."""
        # Webhook payloads can carry the id as an int; the column is text.
        user_ids = await AuthProviderUserStore().get_git_user_ids(
            idp.value, str(idp_user_id)
        )
        if len(user_ids) > 1:
            # Never pick one: the job would run with another user's token.
            logger.warning(
                'oauth_v2_git_account_linked_to_several_users',
                extra={'provider': idp.value, 'idp_user_id': str(idp_user_id)},
            )
            return None
        return str(next(iter(user_ids))) if user_ids else None

    async def get_user_id_from_idp_user_id(
        self, idp_user_id: str, idp: ProviderType
    ) -> str | None:
        if is_oauth_v2_login_enabled():
            user_id = await self._get_user_id_from_git_link(idp_user_id, idp)
            if user_id:
                return user_id
        if not KEYCLOAK_SERVER_URL:
            logger.info(
                'User with IDP ID not linked',
                extra={'idp': idp.value, 'idp_user_id': idp_user_id},
            )
            return None

        keycloak_admin = get_keycloak_admin(self.external)
        users = await keycloak_admin.a_get_users({'q': f'{idp.value}_id:{idp_user_id}'})
        if not users:
            logger.info(
                'User with IDP ID not found',
                extra={'idp': idp.value, 'idp_user_id': idp_user_id},
            )
            return None
        keycloak_user_id = users[0]['id']
        logger.info(
            'Got user ID from IDP user ID',
            extra={'keycloak_user_id': keycloak_user_id, 'idp_user_id': idp_user_id},
        )
        return keycloak_user_id

    async def _get_user_ids_from_local_email(self, email: str) -> list[str]:
        async with a_session_maker() as session:
            result = await session.execute(
                select(User.id).where(User.email == email.lower().strip())
            )
            return [str(user_id) for user_id in result.scalars()]

    async def get_user_id_from_user_email(self, email: str) -> str | None:
        if is_oauth_v2_login_enabled():
            # Users created by an OAuth v2 login have no Keycloak account.
            user_ids = await self._get_user_ids_from_local_email(email)
            if len(user_ids) > 1:
                logger.error(
                    'Multiple users with email in local database; refusing ambiguous match.',
                    extra={'email': email},
                )
                return None
            if user_ids:
                return user_ids[0]
            if not KEYCLOAK_SERVER_URL:
                logger.error(
                    'User with email not found in local database.',
                    extra={'email': email},
                )
                return None

        keycloak_admin = get_keycloak_admin(self.external)
        users = await keycloak_admin.a_get_users({'q': f'email:{email}'})
        # Keycloak's email query is a substring match, so narrow to an exact,
        # unique match -- otherwise users[0] could be a different user whose email
        # merely contains this one (e.g. bob@acme.com vs bob@acme.com.au).
        exact = [u for u in users if (u.get('email') or '').lower() == email.lower()]
        if not exact:
            logger.error(
                'User with email not found in Keycloak.', extra={'email': email}
            )
            return None
        if len(exact) > 1:
            logger.error(
                'Multiple users with email in Keycloak; refusing ambiguous match.',
                extra={'email': email},
            )
            return None
        keycloak_user_id = exact[0]['id']
        logger.info(
            'Got user ID from email',
            extra={'keycloak_user_id': keycloak_user_id, 'email': email},
        )
        return keycloak_user_id

    async def _query_users_by_wildcard_pattern(
        self, local_part: str, domain: str
    ) -> dict[str, dict]:
        """Query Keycloak for users matching a wildcard email pattern.

        Tries multiple query methods to find users with emails matching
        the pattern {local_part}*@{domain}. This catches the base email
        and all + modifier variants.

        Args:
            local_part: The local part of the email (before @)
            domain: The domain part of the email (after @)

        Returns:
            Dictionary mapping user IDs to user objects
        """
        keycloak_admin = get_keycloak_admin(self.external)
        all_users = {}

        # Query for users with emails matching the base pattern using wildcard
        # Pattern: {local_part}*@{domain} - catches base email and all + variants
        # This may also catch unintended matches (e.g., joesmith@example.com), but
        # they will be filtered out by the regex pattern check later
        # Use 'search' parameter for Keycloak 26+ (better wildcard support)
        wildcard_queries = [
            {'search': f'{local_part}*@{domain}'},  # Try 'search' parameter first
            {'q': f'email:{local_part}*@{domain}'},  # Fallback to 'q' parameter
        ]

        for query_params in wildcard_queries:
            try:
                users = await keycloak_admin.a_get_users(query_params)
                for user in users:
                    all_users[user.get('id')] = user
                break  # Success, no need to try fallback
            except Exception:
                logger.debug(
                    'Wildcard query failed',
                    extra={'query_param': list(query_params.keys())[0]},
                    exc_info=True,
                )
                continue  # Try next query method

        return all_users

    def _find_duplicate_in_users(
        self, users: dict[str, dict], base_email: str, current_user_id: str
    ) -> bool:
        """Check if any user in the provided list matches the base email pattern.

        Filters users to find duplicates that match the base email pattern,
        excluding the current user.

        Args:
            users: Dictionary mapping user IDs to user objects
            base_email: The base email to match against
            current_user_id: The user ID to exclude from the check

        Returns:
            True if a duplicate is found, False otherwise
        """
        regex_pattern = get_base_email_regex_pattern(base_email)
        if not regex_pattern:
            logger.warning(
                'Could not generate regex pattern for base email',
                extra={'base_email': base_email},
            )
            # Fallback to simple matching
            for user in users.values():
                user_email = user.get('email', '').lower()
                if (
                    user_email
                    and user.get('id') != current_user_id
                    and matches_base_email(user_email, base_email)
                ):
                    logger.info(  # log-hygiene: ignore - single result record
                        'Found duplicate email matching base email',
                        extra={'user_email': user_email, 'base_email': base_email},
                    )
                    return True
        else:
            for user in users.values():
                user_email = user.get('email', '')
                if (
                    user_email
                    and user.get('id') != current_user_id
                    and regex_pattern.match(user_email)
                ):
                    logger.info(  # log-hygiene: ignore - single result record
                        'Found duplicate email matching base email',
                        extra={'user_email': user_email, 'base_email': base_email},
                    )
                    return True

        return False

    @retry(
        stop=stop_after_attempt(2),
        retry=retry_if_exception_type(KeycloakConnectionError),
        before_sleep=_before_sleep_callback,
    )
    async def check_duplicate_base_email(
        self, email: str, current_user_id: str
    ) -> bool:
        """Check if a user with the same base email already exists.

        This method checks for duplicate signups using email + modifier.
        It checks if any user exists with the same base email, regardless of whether
        the provided email has a + modifier or not.

        Examples:
            - If email is "joe+test@example.com", it checks for existing users with
              base email "joe@example.com" (e.g., "joe@example.com", "joe+1@example.com")
            - If email is "joe@example.com", it checks for existing users with
              base email "joe@example.com" (e.g., "joe+1@example.com", "joe+test@example.com")

        Args:
            email: The email address to check (may or may not contain + modifier)
            current_user_id: The user ID of the current user (to exclude from check)

        Returns:
            True if a duplicate is found (excluding current user), False otherwise
        """
        if not email:
            return False

        # We have the option to skip the duplicate email check in test environments
        if not DUPLICATE_EMAIL_CHECK:
            return False

        base_email = extract_base_email(email)
        if not base_email:
            logger.warning('Could not extract base email', extra={'email': email})
            return False

        try:
            local_part, domain = base_email.rsplit('@', 1)
            users = await self._query_users_by_wildcard_pattern(local_part, domain)
            return self._find_duplicate_in_users(users, base_email, current_user_id)

        except KeycloakConnectionError:
            logger.exception(
                'KeycloakConnectionError when checking duplicate email', stack_info=True
            )
            raise
        except Exception:
            logger.exception(
                'Unexpected error checking duplicate email', stack_info=True
            )
            # On any error, allow signup to proceed (fail open)
            return False

    @retry(
        stop=stop_after_attempt(2),
        retry=retry_if_exception_type(KeycloakConnectionError),
        before_sleep=_before_sleep_callback,
    )
    async def delete_keycloak_user(self, user_id: str) -> bool:
        """Delete a user from Keycloak.

        This method is used to clean up user accounts that were created
        but should not exist (e.g., duplicate email signups).

        Args:
            user_id: The Keycloak user ID to delete

        Returns:
            True if deletion was successful, False otherwise
        """
        try:
            keycloak_admin = get_keycloak_admin(self.external)
            # Use the sync method (python-keycloak doesn't have async delete_user)
            # Run it in a thread executor to avoid blocking the event loop
            await asyncio.to_thread(keycloak_admin.delete_user, user_id)
            logger.info(
                'Successfully deleted Keycloak user', extra={'user_id': user_id}
            )
            return True
        except KeycloakConnectionError:
            logger.exception(
                'KeycloakConnectionError when deleting user',
                extra={'user_id': user_id},
                stack_info=True,
            )
            raise
        except KeycloakError:
            # User might not exist or already deleted
            logger.warning(
                'KeycloakError when deleting user',
                extra={'user_id': user_id},
                exc_info=True,
            )
            return False
        except Exception:
            logger.exception(
                'Unexpected error deleting Keycloak user',
                extra={'user_id': user_id},
                stack_info=True,
            )
            return False

    @retry(
        stop=stop_after_attempt(2),
        retry=retry_if_exception_type(KeycloakConnectionError),
        before_sleep=_before_sleep_callback,
    )
    async def unlink_idp(self, user_id: str, idp: ProviderType) -> None:
        """Disconnect a git provider from a user.

        Removes the Keycloak federated identity link (so the provider can be
        linked again, possibly to a different provider account) and drops the
        stored provider tokens, which ``SaasUserAuth.get_provider_tokens``
        treats as the set of connected providers.
        """
        keycloak_admin = get_keycloak_admin(self.external)
        try:
            await keycloak_admin.a_delete_user_social_login(user_id, idp.value)
        except KeycloakDeleteError as e:
            if e.response_code != 404:
                raise
            logger.info(
                'keycloak_idp_link_already_removed',
                extra={'user_id': user_id, 'idp': idp.value},
            )
        token_store = await AuthTokenStore.get_instance(
            keycloak_user_id=user_id, idp=idp
        )
        await token_store.delete_tokens()

    @retry(
        stop=stop_after_attempt(2),
        retry=retry_if_exception_type(KeycloakConnectionError),
        before_sleep=_before_sleep_callback,
    )
    async def create_keycloak_user(
        self,
        email: str,
        password: str,
        email_verified: bool = True,
    ) -> str:
        """Create a new Keycloak user in the configured realm.

        Used by the provisioning endpoint to seed accounts on behalf of an
        org admin. The password is set as a non-temporary credential so the
        provisioned user can authenticate directly with the returned
        credentials without going through Keycloak's "update password"
        flow.

        Args:
            email: Email address. Used as both ``email`` and ``username``.
            password: Initial password to set on the account.
            email_verified: Persisted to Keycloak's ``emailVerified`` flag.

        Returns:
            The Keycloak user ID (``sub``) of the newly created user.

        Raises:
            KeycloakError: If creation fails (e.g. user already exists).
        """
        keycloak_admin = get_keycloak_admin(self.external)
        # Include the password inline in the UserRepresentation's
        # ``credentials`` array so creation and password setup are a
        # single atomic Keycloak call. If the password violates the
        # realm's password policy, Keycloak rejects the whole request
        # and no user row is created — there is no orphan window
        # between an existing user and a failed password setup.
        # See https://www.keycloak.org/docs-api/26.0.0/rest-api/index.html#UserRepresentation
        payload: dict = {
            'email': email,
            'username': email,
            'enabled': True,
            'emailVerified': email_verified,
            'credentials': [
                {
                    'type': 'password',
                    'value': password,
                    'temporary': False,
                }
            ],
        }
        user_id = await keycloak_admin.a_create_user(payload, exist_ok=False)
        logger.info(
            'Created Keycloak user',
            extra={'user_id': user_id, 'email': email},
        )
        return user_id

    async def request_offline_token(self, username: str, password: str) -> str:
        """Exchange password credentials for an offline refresh token.

        Uses the Resource Owner Password Credentials (ROPC) grant with the
        ``offline_access`` scope. The returned ``refresh_token`` is an
        offline token: it persists across browser sessions and is what
        ``store_offline_token`` expects.

        Args:
            username: Keycloak username (typically the email).
            password: The user's password.

        Returns:
            The offline refresh token.

        Raises:
            KeycloakError: If the token endpoint rejects the credentials
                or the realm does not have ROPC enabled.
            ValueError: If the response is missing ``refresh_token``.
        """
        token_response = await get_keycloak_openid(self.external).a_token(
            username=username,
            password=password,
            grant_type='password',
            scope='openid offline_access',
        )
        refresh_token = token_response.get('refresh_token')
        if not refresh_token:
            raise ValueError(
                'Keycloak token response did not include a refresh_token; '
                'offline_access scope may not be granted'
            )
        return refresh_token

    async def get_user_info_from_user_id(self, user_id: str) -> dict | None:
        keycloak_admin = get_keycloak_admin(self.external)
        try:
            user = await keycloak_admin.a_get_user(user_id)
        except KeycloakError as exc:
            # User not found in Keycloak (e.g. dev IDP users whose id is a
            # uuid5 hash, not a Keycloak sub) or Keycloak is unreachable.
            # The caller (LiteLlmManager.create_entries) already handles
            # ``None`` by falling back to ``{}``.
            logger.warning(
                'token_manager:get_user_info:keycloak_error',
                extra={'user_id': user_id, 'error': str(exc)},
            )
            return None
        if not user:
            logger.error('User not found.', extra={'user_id': user_id})
            return None
        return user

    async def get_github_id_from_user_id(self, user_id: str) -> str | None:
        user_info = await self.get_user_info_from_user_id(user_id)
        if user_info is None:
            return None
        github_ids = (user_info.get('attributes') or {}).get('github_id')
        if not github_ids:
            return None
        github_id = github_ids[0]
        return github_id

    async def disable_keycloak_user(
        self, user_id: str, email: str | None = None
    ) -> None:
        """Disable a Keycloak user account.

        Args:
            user_id: The Keycloak user ID to disable
            email: Optional email address for logging purposes

        This method attempts to disable the user account but will not raise exceptions.
        Errors are logged but do not prevent the operation from completing.
        """
        try:
            keycloak_admin = get_keycloak_admin(self.external)
            # Get current user to preserve other fields
            user = await keycloak_admin.a_get_user(user_id)
            if user:
                # Update user with enabled=False to disable the account
                await keycloak_admin.a_update_user(
                    user_id=user_id,
                    payload={
                        'enabled': False,
                        'username': user.get('username', ''),
                        'email': user.get('email', ''),
                        'emailVerified': user.get('emailVerified', False),
                    },
                )
                logger.info(
                    'Disabled Keycloak account',
                    extra={'user_id': user_id, 'email': email},
                )
            else:
                logger.warning(
                    'User not found in Keycloak when attempting to disable',
                    extra={'user_id': user_id},
                )
        except Exception:
            # Log error but don't raise - the caller should handle the blocking regardless
            logger.exception(
                'Failed to disable Keycloak account',
                extra={'user_id': user_id, 'email': email},
                stack_info=True,
            )

    async def store_org_token(self, installation_id: int, installation_token: str):
        """Store a GitHub App installation token.

        Args:
            installation_id: GitHub installation ID (integer or string)
            installation_token: The token to store
        """
        async with a_session_maker() as session:
            # Ensure installation_id is a string
            str_installation_id = str(installation_id)
            # Use type_coerce to ensure SQLAlchemy treats the parameter as a string
            result = await session.execute(
                select(GithubAppInstallation).filter(
                    GithubAppInstallation.installation_id
                    == type_coerce(str_installation_id, SQLString)
                )
            )
            installation = result.scalars().first()
            if installation:
                installation.encrypted_token = self.encrypt_text(installation_token)
            else:
                session.add(
                    GithubAppInstallation(
                        installation_id=str_installation_id,  # Use the string version
                        encrypted_token=self.encrypt_text(installation_token),
                    )
                )
            await session.commit()

    async def load_org_token(self, installation_id: int) -> str | None:
        """Load a GitHub App installation token.

        Args:
            installation_id: GitHub installation ID (integer or string)

        Returns:
            The decrypted token if found, None otherwise
        """
        async with a_session_maker() as session:
            # Ensure installation_id is a string and use type_coerce
            str_installation_id = str(installation_id)
            result = await session.execute(
                select(GithubAppInstallation).filter(
                    GithubAppInstallation.installation_id
                    == type_coerce(str_installation_id, SQLString)
                )
            )
            installation = result.scalars().first()
            if not installation:
                return None
            token = self.decrypt_text(installation.encrypted_token)
            return token

    async def store_offline_token(self, user_id: str, offline_token: str):
        token_store = await OfflineTokenStore.get_instance(user_id)
        encrypted_tokens = self.encrypt_payload({'refresh_token': offline_token})
        payload = {'tokens': encrypted_tokens}
        await token_store.store_token(json.dumps(payload))

    @retry(
        stop=stop_after_attempt(2),
        retry=retry_if_exception_type(KeycloakConnectionError),
        before_sleep=_before_sleep_callback,
    )
    async def refresh(self, refresh_token: str) -> dict:
        try:
            return await get_keycloak_openid(self.external).a_refresh_token(
                refresh_token
            )
        except KeycloakError as e:
            try:
                # We can log the token payload without the signature
                refresh_token_payload = jwt.decode(
                    refresh_token, options={'verify_signature': False}
                )
                logger.info(
                    'error_with_refresh_token',
                    extra={
                        'refresh_token': refresh_token_payload,
                        'error': str(e),
                    },
                )
            except DecodeError:
                # Whatever was passed in as a refresh token was completely wrong.
                # We can log this on the basis of it not being a real secret.
                logger.info(
                    'refresh_token_was_not_a_jwt',
                    extra={'refresh_token': refresh_token},
                )
            raise

    async def validate_offline_token(self, user_id: str) -> bool:
        offline_token = await self.load_offline_token(user_id=user_id)
        if not offline_token:
            return False

        validated = False
        try:
            await get_keycloak_openid(self.external).a_refresh_token(offline_token)
            validated = True
        except KeycloakError:
            pass

        return validated

    async def check_offline_token_is_active(self, user_id: str) -> bool:
        offline_token = await self.load_offline_token(user_id=user_id)
        if not offline_token:
            return False

        active = False
        try:
            token_info = await get_keycloak_openid(self.external).a_introspect(
                offline_token
            )
            if token_info.get('active'):
                active = True
        except KeycloakError:
            pass

        return active

    async def load_offline_token(self, user_id: str) -> str | None:
        token_store = await OfflineTokenStore.get_instance(user_id)
        payload = await token_store.load_token()
        if not payload:
            return None
        cred = json.loads(payload)
        encrypted_tokens = cred['tokens']
        tokens = self.decrypt_payload(encrypted_tokens)
        return tokens['refresh_token']

    async def logout(self, refresh_token: str):
        try:
            await get_keycloak_openid(self.external).a_logout(
                refresh_token=refresh_token
            )
        except Exception:
            logger.exception('Exception when logging out of keycloak', stack_info=True)
            raise
