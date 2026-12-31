import os
from datetime import datetime
from urllib.parse import urlparse

from pydantic import Field

from openhands.app_server.acp_providers import surfaced_acp_providers
from openhands.app_server.integrations.jira_dc.config import (
    get_jira_dc_service_account_env_config,
)
from openhands.app_server.integrations.provider import ProviderHandler
from openhands.app_server.integrations.service_types import ProviderType
from openhands.app_server.utils import secret_proxy_hooks
from openhands.app_server.utils.logger import openhands_logger as logger
from openhands.app_server.utils.slack_config import is_slack_configured
from openhands.app_server.web_client.email_change_config import (
    is_email_change_enabled,
)
from openhands.app_server.web_client.web_client_config_injector import (
    WebClientConfigInjector,
)
from openhands.app_server.web_client.web_client_models import (
    ACPProviderConfig,
    WebClientConfig,
    WebClientFeatureFlags,
)
from openhands.sdk.settings import ACP_PROVIDERS


def _env_flag_enabled(name: str, default: str = 'false') -> bool:
    return os.getenv(name, default).lower() in ('true', '1')


def _get_recaptcha_site_key() -> str | None:
    """Get reCAPTCHA site key from environment variable."""
    key = os.getenv('RECAPTCHA_SITE_KEY', '').strip()
    return key if key else None


# OSS default PostHog key - used when no environment variable is configured
_OSS_POSTHOG_KEY = 'phc_3ESMmY9SgqEAGBB6sMGK5ayYHkeUuknH2vP6FmWH9RA'


def _get_posthog_client_key() -> str:
    """Get PostHog client key from environment variable.

    Reads POSTHOG_CLIENT_KEY from environment. If not set or empty,
    returns the OSS default key for backwards compatibility.
    """
    key = os.getenv('POSTHOG_CLIENT_KEY', '').strip()
    return key if key else _OSS_POSTHOG_KEY


def _get_auth_url() -> str | None:
    """Get authentication service URL from environment variable.

    Reads AUTH_URL from environment. If not set or empty, returns None.
    """
    url = os.getenv('AUTH_URL', '').strip()
    return url if url else None


def _get_maintenance_start_time() -> datetime | None:
    """Get maintenance start time from environment variable.

    Reads MAINTENANCE_START_TIME from environment. If set to a valid ISO 8601
    timestamp, returns the parsed datetime. If empty, unset, or invalid,
    returns None (graceful fallback).
    """
    value = os.getenv('MAINTENANCE_START_TIME', '').strip()
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _get_provider_default_hosts() -> dict[str, str]:
    """Return the deployment's default host for each git provider.

    Bitbucket Data Center has no public host, so it is included only when
    BITBUCKET_DATA_CENTER_HOST is set.
    """
    hosts = {
        provider.value: host
        for provider, host in ProviderHandler.PROVIDER_DOMAINS.items()
    }
    bitbucket_dc_host = os.getenv('BITBUCKET_DATA_CENTER_HOST', '').strip()
    if bitbucket_dc_host:
        hosts[ProviderType.BITBUCKET_DATA_CENTER.value] = bitbucket_dc_host
    return hosts


def _is_gitlab_enabled() -> bool:
    """Return whether GitLab OAuth is configured for the web client."""
    return bool(os.getenv('GITLAB_APP_CLIENT_ID', '').strip())


def _get_providers_configured() -> list[ProviderType]:
    """Get configured OAuth providers from environment variables.

    Checks for presence of OAuth client ID env vars and returns a list of
    configured providers. Mirrors legacy logic from SaaSServerConfig.
    """
    providers: list[ProviderType] = []

    if os.getenv('GITHUB_APP_CLIENT_ID', '').strip():
        providers.append(ProviderType.GITHUB)

    if _is_gitlab_enabled():
        providers.append(ProviderType.GITLAB)

    if os.getenv('BITBUCKET_APP_CLIENT_ID', '').strip():
        providers.append(ProviderType.BITBUCKET)

    if os.getenv('BITBUCKET_DATA_CENTER_CLIENT_ID', '').strip():
        providers.append(ProviderType.BITBUCKET_DATA_CENTER)

    if os.getenv('AZURE_DEVOPS_CLIENT_ID', '').strip():
        providers.append(ProviderType.AZURE_DEVOPS)

    if os.getenv('ENABLE_ENTERPRISE_SSO', '').strip():
        providers.append(ProviderType.ENTERPRISE_SSO)

    return providers


def _get_github_app_slug() -> str | None:
    """Get GitHub app slug from environment variable.

    Reads GITHUB_APP_SLUG from environment. If set, returns the value.
    If empty or unset, returns None.
    """
    slug = os.getenv('GITHUB_APP_SLUG', '').strip()
    return slug if slug else None


def _get_email_enabled() -> bool:
    """Return whether transactional email delivery is configured."""
    try:
        from server.services.smtp_email_service import SMTPEmailService
    except Exception:
        smtp_enabled = bool(os.getenv('SMTP_HOST', '').strip())
    else:
        smtp_enabled = SMTPEmailService.is_configured()

    try:
        from server.services.email_service import EmailService
    except Exception:
        resend_enabled = bool(os.getenv('RESEND_API_KEY', '').strip())
    else:
        resend_enabled = EmailService.is_configured()

    return smtp_enabled or resend_enabled


def _get_user_provisioning_enabled() -> bool:
    """Return whether the admin provision-user route is registered."""
    from server.constants import USER_PROVISIONING_ENABLED

    return USER_PROVISIONING_ENABLED


def _get_require_verified_emails() -> bool:
    from server.constants import REQUIRE_VERIFIED_EMAILS

    return REQUIRE_VERIFIED_EMAILS


def _get_jira_dc_oauth_host() -> str | None:
    """Hostname of the Jira Data Center server when DC OAuth is configured.

    Surfaced to the web client so the configure form can pre-fill and lock the
    workspace/host field in OAuth mode — the OAuth callback only accepts this
    exact host, so re-typing it is redundant and error-prone. Returns None in
    email-match mode (``JIRA_DC_ENABLE_OAUTH`` off) or when no base URL is set,
    leaving the host field free-text for the admin to enter per workspace.
    """
    if os.getenv('JIRA_DC_ENABLE_OAUTH', '1') not in ('1', 'true'):
        return None
    base_url = os.getenv('JIRA_DC_BASE_URL', '').strip()
    if not base_url:
        return None
    return urlparse(base_url).hostname or None


def _get_jira_oauth_enabled() -> bool:
    """Whether Jira Cloud links users via Atlassian OAuth.

    False in email-match mode (``JIRA_ENABLE_OAUTH`` off), where the configure
    flow saves the workspace directly and users are matched by email.
    """
    return os.getenv('JIRA_ENABLE_OAUTH', '1') in ('1', 'true')


def _get_jira_dc_service_account_config_error() -> str | None:
    """Return a web-client-safe service-account config error, if any."""
    return get_jira_dc_service_account_env_config().error


def _is_jira_dc_service_account_managed() -> bool:
    """Return whether Jira DC service-account credentials are env-managed."""
    return get_jira_dc_service_account_env_config().is_managed


def _get_jira_dc_service_account_email() -> str | None:
    """Return the env-managed service-account email when fully configured."""
    config = get_jira_dc_service_account_env_config()
    if not config.is_managed:
        return None
    return config.email


def _get_feature_flags() -> WebClientFeatureFlags:
    """Get feature flags from environment variables.

    Reads ENABLE_BILLING, HIDE_LLM_SETTINGS, ENABLE_JIRA, ENABLE_JIRA_DC,
    ENABLE_LINEAR, HIDE_USERS_PAGE, HIDE_BILLING_PAGE, HIDE_INTEGRATIONS_PAGE,
    HIDE_PERSONAL_WORKSPACES, ENABLE_AGENT_CANVAS_BANNER,
    ENABLE_BYOR_EXPORT, ENABLE_SUPER_ADMIN, ENABLE_OAUTH_V2_LOGIN,
    ENABLE_AGENT_CONTEXT_PAGE, ENABLE_AGENT_PROFILES_PAGE,
    ENABLE_UNIFIED_AGENT_PROFILES, ENABLE_ORG_AGENT_PROFILES,
    ENABLE_MODEL_ROUTER, and ENABLE_SERVICE_ACCOUNTS from environment.

    OH_ALLOW_USER_LLM_CONFIGURATION and ENABLE_ACP are the exceptions: they
    default to 'true' when unset. OH_ALLOW_USER_LLM_CONFIGURATION keeps the
    BYOK editing UI visible; ENABLE_ACP keeps the ACP agent configuration UI
    (Settings > Agent) visible on SaaS and existing installs, matching Agent
    Canvas. Set ENABLE_ACP=false to hide it.

    enable_billing, enable_service_accounts and
    github_scope_repo_search_to_installations here are only the env-var
    fallbacks: ``get_web_client_config`` re-resolves them against the
    DB-backed default flags on every request
    (see ``_resolve_flag``). The three Agent Profiles flags and
    enable_org_mcp_servers are re-resolved as well: the value here applies
    until their database flag has a row (see ``_resolve_flag_or_env``). A
    self-hosted instance reports enable_service_accounts, the three Agent
    Profiles flags and enable_org_mcp_servers on, whatever the value here.
    enable_factories has no env input: only its ENABLE_FACTORIES database
    flag turns it on, and enable_factory_dashboards only its
    ENABLE_FACTORY_DASHBOARDS database flag. enable_canvas_apps has no env
    input either: it follows the ENABLE_CANVAS_APPS switch only (see
    ``_is_flag_switched_on``).
    enable_integrated_idp is not set here at all —
    it depends on whether a real IDP is configured in the DB, so it is
    resolved in ``get_web_client_config`` (see ``_resolve_enable_integrated_idp``)
    and defaults to False until then.
    """
    return WebClientFeatureFlags(
        enable_billing=os.getenv('ENABLE_BILLING', 'false') == 'true',
        hide_llm_settings=os.getenv('HIDE_LLM_SETTINGS', 'false') == 'true',
        enable_jira=os.getenv('ENABLE_JIRA', 'false') == 'true',
        enable_jira_dc=os.getenv('ENABLE_JIRA_DC', 'false') == 'true',
        enable_linear=os.getenv('ENABLE_LINEAR', 'false') == 'true',
        hide_users_page=os.getenv('HIDE_USERS_PAGE', 'false') == 'true',
        hide_billing_page=os.getenv('HIDE_BILLING_PAGE', 'false') == 'true',
        hide_integrations_page=os.getenv('HIDE_INTEGRATIONS_PAGE', 'false') == 'true',
        hide_personal_workspaces=os.getenv('HIDE_PERSONAL_WORKSPACES', 'false')
        == 'true',
        allow_user_llm_configuration=os.getenv(
            'OH_ALLOW_USER_LLM_CONFIGURATION', 'true'
        )
        == 'true',
        enable_acp=os.getenv('ENABLE_ACP', 'true') == 'true',
        enable_automations=os.getenv('ENABLE_AUTOMATIONS', 'true') == 'true',
        enable_sandbox_selector=_env_flag_enabled('ENABLE_SANDBOX_SELECTOR'),
        enable_agent_canvas_banner=_env_flag_enabled('ENABLE_AGENT_CANVAS_BANNER'),
        enable_byor_export=_env_flag_enabled('ENABLE_BYOR_EXPORT'),
        enable_super_admin=_env_flag_enabled('ENABLE_SUPER_ADMIN'),
        enable_oauth_v2_login=_env_flag_enabled('ENABLE_OAUTH_V2_LOGIN'),
        enable_litellm=_env_flag_enabled('ENABLE_LEGACY_LITELLM', 'true'),
        enable_agent_context_page=_env_flag_enabled('ENABLE_AGENT_CONTEXT_PAGE'),
        enable_agent_profiles_page=_env_flag_enabled('ENABLE_AGENT_PROFILES_PAGE'),
        enable_unified_agent_profiles=_env_flag_enabled(
            'ENABLE_UNIFIED_AGENT_PROFILES'
        ),
        enable_org_agent_profiles=_env_flag_enabled('ENABLE_ORG_AGENT_PROFILES'),
        enable_org_mcp_servers=_env_flag_enabled('ENABLE_ORG_MCP_SERVERS'),
        enable_model_router=_env_flag_enabled('ENABLE_MODEL_ROUTER'),
        enable_service_accounts=_env_flag_enabled('ENABLE_SERVICE_ACCOUNTS'),
        github_scope_repo_search_to_installations=_env_flag_enabled(
            'GITHUB_SCOPE_REPO_SEARCH_TO_INSTALLATIONS'
        ),
    )


async def _get_db_feature_flags() -> dict[str, bool]:
    """Return database-backed global feature flags for an anonymous context.

    Only flags with NO targeting rules are returned (see
    ``FeatureFlagService.get_global_flags``); per-user/per-org/per-email flags
    require an authenticated context and are intentionally absent here. This
    endpoint is one of the first invoked and does not require authentication,
    so it must not leak targeted flag state.

    The import is lazy and best-effort: OSS installs (and SaaS installs that
    have not applied the feature-flag migration) simply get an empty map, so
    this path degrades gracefully and never blocks the config endpoint.
    """
    try:
        from server.services.feature_flag_service import (
            feature_flag_service,
        )
    except Exception:
        return {}
    try:
        return await feature_flag_service.get_global_flags()
    except Exception:
        # Never let a DB hiccup take down the unauthenticated config
        # endpoint; fall back to an empty map.
        return {}


async def _resolve_flag(key: str, env_fallback: bool) -> bool:
    """Resolve a flag via the feature flag service with an env-var fallback.

    Uses the service's fault-tolerant ``resolve`` method (DB row first,
    registered default on failure). Like ``_get_db_feature_flags``, the import
    is lazy and best-effort: OSS installs without the enterprise service fall
    back to ``env_fallback`` so the unauthenticated config endpoint never
    breaks on the feature-flag import.
    """
    try:
        from server.services.feature_flag_service import feature_flag_service
    except Exception:
        return env_fallback
    return await feature_flag_service.resolve(key)


async def _resolve_flag_or_env(key: str, env_value: bool) -> bool:
    """Resolve a flag whose database row overrides the value the env gave it.

    Unlike ``_resolve_flag``, a flag with no database row keeps ``env_value``:
    the web-client flag as already built from the environment, in either the
    bare or the ``OH_WEB_CLIENT_FEATURE_FLAGS_*`` form. A registered default
    reads one env var name, so it cannot cover both forms. OSS installs
    without the enterprise service keep ``env_value`` too.
    """
    try:
        from server.services.feature_flag_service import feature_flag_service
    except Exception:
        return env_value
    return await feature_flag_service.resolve(key, default=env_value)


async def _is_flag_switched_on(key: str) -> bool:
    """Whether a database-only flag's global switch is on, ignoring its rules.

    There is no organization here; the per-organization routes apply the rules.
    """
    try:
        from server.services.feature_flag_service import feature_flag_service
    except Exception:
        return False
    try:
        return await feature_flag_service.is_switched_on(key)
    except Exception:
        logger.warning(
            f'Could not read the {key} switch; reporting it off', exc_info=True
        )
        return False


async def _resolve_enable_integrated_idp() -> bool:
    """Whether the integrated, locally-hosted IDP (email+password) is available.

    Delegates to ``server.routes.idp.is_idp_available`` so the config
    endpoint and the route itself share the exact same availability logic.
    Best-effort: any error (e.g. the SaaS modules are not installed in an OSS
    context) defaults to ``False`` so the config endpoint never breaks.
    """
    try:
        from server.routes.idp import is_idp_available

        return await is_idp_available()
    except Exception:
        return False


class DefaultWebClientConfigInjector(WebClientConfigInjector):
    posthog_client_key: str = Field(default_factory=_get_posthog_client_key)
    feature_flags: WebClientFeatureFlags = Field(default_factory=_get_feature_flags)
    providers_configured: list[ProviderType] = Field(
        default_factory=_get_providers_configured
    )
    maintenance_start_time: datetime | None = Field(
        default_factory=_get_maintenance_start_time
    )
    auth_url: str | None = Field(default_factory=_get_auth_url)
    recaptcha_site_key: str | None = Field(default_factory=_get_recaptcha_site_key)
    faulty_models: list[str] = Field(default_factory=list)
    error_message: str | None = None
    updated_at: datetime = Field(
        default=datetime.fromisoformat('2026-01-01T00:00:00Z'),
        description=(
            'The timestamp when error messages and faulty models were last updated. '
            'The frontend uses this value to determine whether error messages are '
            'new and should be displayed. (Default to start of 2026)'
        ),
    )
    github_app_slug: str | None = Field(default_factory=_get_github_app_slug)
    gitlab_enabled: bool = Field(default_factory=_is_gitlab_enabled)
    provider_default_hosts: dict[str, str] = Field(
        default_factory=_get_provider_default_hosts
    )
    slack_enabled: bool = Field(default_factory=is_slack_configured)
    email_enabled: bool = Field(default_factory=_get_email_enabled)
    email_change_enabled: bool = Field(default_factory=is_email_change_enabled)
    user_provisioning_enabled: bool = Field(
        default_factory=_get_user_provisioning_enabled
    )
    require_verified_emails: bool = Field(default_factory=_get_require_verified_emails)
    jira_dc_oauth_host: str | None = Field(default_factory=_get_jira_dc_oauth_host)
    jira_dc_service_account_managed: bool = Field(
        default_factory=_is_jira_dc_service_account_managed
    )
    jira_dc_service_account_email: str | None = Field(
        default_factory=_get_jira_dc_service_account_email
    )
    jira_dc_service_account_config_error: str | None = Field(
        default_factory=_get_jira_dc_service_account_config_error
    )
    jira_oauth_enabled: bool = Field(default_factory=_get_jira_oauth_enabled)
    acp_providers: list[ACPProviderConfig] = Field(
        default_factory=lambda: [
            ACPProviderConfig(
                key=provider.key,
                display_name=provider.display_name,
                default_command=list(provider.default_command),
                api_key_env_var=provider.api_key_env_var,
                base_url_env_var=provider.base_url_env_var,
            )
            for provider in (ACP_PROVIDERS[key] for key in surfaced_acp_providers())
        ]
    )

    async def get_web_client_config(self) -> WebClientConfig:
        from openhands.app_server.config import get_global_config

        config = get_global_config()
        # Structured OH_WEB_CLIENT_FEATURE_FLAGS_* env builds feature_flags without
        # reading ENABLE_LEGACY_LITELLM, so check the env var here too.
        enable_litellm = self.feature_flags.enable_litellm and _env_flag_enabled(
            'ENABLE_LEGACY_LITELLM', 'true'
        )
        # enable_billing and enable_service_accounts are registered default
        # flags (ENABLE_BILLING, ENABLE_SERVICE_ACCOUNTS): the database row
        # wins, the env var baked into self.feature_flags at init is the
        # fallback. enable_integrated_idp depends on whether a
        # real IDP is configured in the DB, so it is also resolved here
        # rather than at injector init time. The Agent Profiles and
        # Organization MCP Servers flags follow their database flag
        # (ENABLE_AGENT_PROFILES, ENABLE_ORG_MCP_SERVERS) once it has a
        # row; until then each keeps its own env value. Factories and
        # Factory dashboards and Agent Canvas Apps are database-only: off until
        # a Super Admin sets ENABLE_FACTORIES, ENABLE_FACTORY_DASHBOARDS or
        # ENABLE_CANVAS_APPS.
        #
        # A self-hosted instance always has Service Accounts, Agent Profiles
        # and Organization MCP Servers (OHE-4488), so it reports their flags
        # on without resolving them. Only OpenHands Cloud still resolves them.
        self_hosted = self.feature_flags.deployment_mode == 'self_hosted'
        feature_flags = self.feature_flags.model_copy(
            update={
                'enable_billing': await _resolve_flag(
                    'ENABLE_BILLING', self.feature_flags.enable_billing
                ),
                'enable_service_accounts': self_hosted
                or await _resolve_flag(
                    'ENABLE_SERVICE_ACCOUNTS',
                    self.feature_flags.enable_service_accounts,
                ),
                'github_scope_repo_search_to_installations': await _resolve_flag(
                    'GITHUB_SCOPE_REPO_SEARCH_TO_INSTALLATIONS',
                    self.feature_flags.github_scope_repo_search_to_installations,
                ),
                'enable_agent_profiles_page': self_hosted
                or await _resolve_flag_or_env(
                    'ENABLE_AGENT_PROFILES',
                    self.feature_flags.enable_agent_profiles_page,
                ),
                'enable_agent_context_page': self_hosted
                or await _resolve_flag_or_env(
                    'ENABLE_AGENT_PROFILES',
                    self.feature_flags.enable_agent_context_page,
                ),
                'enable_org_agent_profiles': self_hosted
                or await _resolve_flag_or_env(
                    'ENABLE_AGENT_PROFILES',
                    self.feature_flags.enable_org_agent_profiles,
                ),
                'enable_org_mcp_servers': self_hosted
                or await _resolve_flag_or_env(
                    'ENABLE_ORG_MCP_SERVERS',
                    self.feature_flags.enable_org_mcp_servers,
                ),
                'enable_factories': await _resolve_flag_or_env(
                    'ENABLE_FACTORIES', False
                ),
                'enable_factory_dashboards': await _resolve_flag_or_env(
                    'ENABLE_FACTORY_DASHBOARDS', False
                ),
                'enable_canvas_apps': await _is_flag_switched_on('ENABLE_CANVAS_APPS'),
                'enable_org_sandbox_specs': await _resolve_flag_or_env(
                    'ENABLE_ORG_SANDBOX_SPECS', False
                ),
                'enable_audit_log': await _resolve_flag_or_env(
                    'ENABLE_AUDIT_LOG', False
                ),
                'enable_all_hands_mode': await _resolve_flag_or_env(
                    'ENABLE_ALL_HANDS_MODE', False
                ),
                'enable_integrated_idp': await _resolve_enable_integrated_idp(),
                # The Super Admin Instance switch only. Whether the current
                # organization may use the beta is per org and per request:
                # GET /api/v1/secrets/proxy-delivery.
                'enable_secret_proxy': await secret_proxy_hooks.instance_switch_on(),
                'secret_proxy_transport_configured': secret_proxy_hooks.enabled(),
                'enable_litellm': enable_litellm,
                # LiteLLM off means BYOK is the only LLM source; force it on
                # regardless of OH_ALLOW_USER_LLM_CONFIGURATION.
                'allow_user_llm_configuration': (
                    self.feature_flags.allow_user_llm_configuration
                    or not enable_litellm
                ),
            }
        )
        result = WebClientConfig(
            app_mode=config.app_mode,
            posthog_client_key=self.posthog_client_key,
            feature_flags=feature_flags,
            db_feature_flags=await _get_db_feature_flags(),
            providers_configured=self.providers_configured,
            maintenance_start_time=self.maintenance_start_time,
            auth_url=self.auth_url,
            recaptcha_site_key=self.recaptcha_site_key,
            faulty_models=self.faulty_models,
            error_message=self.error_message,
            updated_at=self.updated_at,
            github_app_slug=self.github_app_slug,
            gitlab_enabled=self.gitlab_enabled,
            provider_default_hosts=self.provider_default_hosts,
            slack_enabled=self.slack_enabled,
            email_enabled=self.email_enabled,
            email_change_enabled=self.email_change_enabled,
            user_provisioning_enabled=self.user_provisioning_enabled,
            require_verified_emails=self.require_verified_emails,
            jira_dc_oauth_host=self.jira_dc_oauth_host,
            jira_dc_service_account_managed=self.jira_dc_service_account_managed,
            jira_dc_service_account_email=self.jira_dc_service_account_email,
            jira_dc_service_account_config_error=(
                self.jira_dc_service_account_config_error
            ),
            jira_oauth_enabled=self.jira_oauth_enabled,
            acp_providers=self.acp_providers,
        )
        return result
