import os
import re
from typing import Any
from urllib.parse import urlparse

from pydantic import SecretStr

from openhands.sdk.llm.utils.openhands_provider import is_openhands_proxy_base_url

HOST = os.getenv('WEB_HOST', 'app.all-hands.dev').strip()

# Feature environments have a host format like {some-text}.staging.all-hands.dev
# or {some-text}.staging.openhands.dev (the domain the staging/feature stack is
# migrating to), or {some-text}.ohe-staging.platform-team.all-hands.dev (for the
# platform-team sandbox). The bare staging host (staging.all-hands.dev /
# staging.openhands.dev) does not count as a feature environment.
STAGING_BASE_HOSTS = ('staging.all-hands.dev', 'staging.openhands.dev')
IS_STAGING_ENV = bool(
    re.match(r'^.+\.staging\.(?:all-hands|openhands)\.dev$', HOST)
    or re.match(r'^.+\.ohe-staging\.platform-team\.all-hands\.dev$', HOST)
    or HOST in STAGING_BASE_HOSTS
)  # Includes the staging deployment + feature deployments
IS_FEATURE_ENV = (
    IS_STAGING_ENV and HOST not in STAGING_BASE_HOSTS
)  # Does not include the staging deployment
IS_LOCAL_ENV = bool(HOST == 'localhost')

# Pattern for byor keys. Making this an environment variable allows different patterns so multiple environments can use
# the same litellm instance in development
BYOR_KEY_ALIAS_PATTERN = os.getenv(
    'BYOR_KEY_ALIAS_PATTERN', 'BYOR Key - user {user_id}, org {org_id}'
)

# When true, LLM API key export (BYOR) is enabled for every org regardless of
# billing/credits. Used by self-hosted/enterprise deployments that don't run
# the Stripe billing flow but still want to expose the managed LLM key.
# Accepts both 'true' and '1' (older Helm charts default to '1').
ENABLE_BYOR_EXPORT = os.getenv('ENABLE_BYOR_EXPORT', 'false').lower() in ('true', '1')

# When true, ``SetAuthCookieMiddleware`` blocks any authenticated request
# (outside the email/settings/logout/authenticate allow-list) whose user has
# not verified their email, raising ``EmailNotVerifiedError``. Defaults to
# false because not every login IDP's userinfo response reliably asserts
# ``email_verified`` (see ``server.auth.provider_identity.resolve_or_create_user``),
# which otherwise locks newly created OAuth v2 users out of the app with no
# clear recovery path. Accepts both 'true' and '1' (older Helm charts default
# to '1').
REQUIRE_VERIFIED_EMAILS = os.getenv('REQUIRE_VERIFIED_EMAILS', 'false').lower() in (
    'true',
    '1',
)

# NOTE: the integrated IDP (email+password login without Keycloak,
# ``server.routes.idp``) is no longer gated by an env var read here.
# Migration 179 seeds its ``oauth_providers`` row from ``ENABLE_INTEGRATED_IDP``
# once, at migration time; availability is whether that row exists
# (``server.routes.idp.is_idp_available``), not a live env var read.


# Explicit OH_DEPLOYMENT_MODE wins; _is_all_hands_managed_domain() is the host fallback.
def _is_all_hands_managed_domain(host: str) -> bool:
    """Check if the host is an All-Hands managed domain."""
    return (
        host == 'app.all-hands.dev'
        or host == 'app.openhands.ai'
        or host.endswith('.all-hands.dev')
        or host.endswith('.openhands.ai')
        or host.endswith('.openhands.dev')
    )


def _get_deployment_mode() -> str:
    """Determine deployment mode.

    Honors an explicit OH_DEPLOYMENT_MODE ('cloud' | 'self_hosted'); otherwise
    infers from WEB_HOST (managed domain -> 'cloud', else 'self_hosted').
    """
    explicit = os.getenv('OH_DEPLOYMENT_MODE', '').strip().lower()
    if explicit in ('cloud', 'self_hosted'):
        return explicit
    if _is_all_hands_managed_domain(HOST):
        return 'cloud'
    return 'self_hosted'


DEPLOYMENT_MODE = _get_deployment_mode()

# Role name constants
ROLE_OWNER = 'owner'
ROLE_ADMIN = 'admin'
ROLE_MEMBER = 'member'
# Non-human org members. Not assignable through member, invitation or
# instance-admin role changes; service accounts get their own API.
ROLE_SERVICE_ACCOUNT = 'service_account'

# Deprecated - billing margins are now handled internally in litellm
DEFAULT_BILLING_MARGIN = float(os.environ.get('DEFAULT_BILLING_MARGIN', '1.0'))

# Map of user settings versions to their corresponding default LLM models
# This ensures that PERSONAL_WORKSPACE_VERSION_TO_MODEL and LITELLM_DEFAULT_MODEL stay in sync
PERSONAL_WORKSPACE_VERSION_TO_MODEL = {
    1: 'claude-3-5-sonnet-20241022',
    2: 'claude-3-7-sonnet-20250219',
    3: 'claude-sonnet-4-20250514',
    4: 'claude-sonnet-4-20250514',
    5: 'minimax-m2.5',
    6: 'minimax-m2.7',
    7: 'glm-5.2',
    8: 'kimi-k3',
    9: 'deepseek-v4-flash',
    # 9 -> 10 keeps the same default model and exists only to drive a
    # one-time org-version upgrade that repairs stale LiteLLM free-tier team
    # ``models`` allowlists (see OrgStore._validate_org_version). It must stay
    # the *same* model as 9 so the lazy bump never rewrites the default.
    10: 'deepseek-v4-flash',
}

LITELLM_DEFAULT_MODEL = os.getenv('LITELLM_DEFAULT_MODEL')
OPENHANDS_LLM_PROVIDER_ROUTE = os.getenv('OPENHANDS_LLM_PROVIDER_ROUTE')
OPENHANDS_DEFAULT_LLM_MODEL = os.getenv('OPENHANDS_DEFAULT_LLM_MODEL') or os.getenv(
    'LLM_MODEL'
)
OPENHANDS_DEFAULT_LLM_BASE_URL = os.getenv(
    'OPENHANDS_DEFAULT_LLM_BASE_URL'
) or os.getenv('LLM_BASE_URL')
OPENHANDS_DEFAULT_LLM_API_KEY = os.getenv('OPENHANDS_DEFAULT_LLM_API_KEY') or os.getenv(
    'LLM_API_KEY'
)

# Current user settings version - this should be the latest key in USER_SETTINGS_VERSION_TO_MODEL
ORG_SETTINGS_VERSION = max(PERSONAL_WORKSPACE_VERSION_TO_MODEL.keys())
PERSONAL_WORKSPACE_VERSION = max(PERSONAL_WORKSPACE_VERSION_TO_MODEL.keys())

LITE_LLM_API_URL = os.environ.get(
    'LITE_LLM_API_URL', 'https://llm-proxy.app.all-hands.dev'
)
LITE_LLM_TEAM_ID = os.environ.get('LITE_LLM_TEAM_ID', None)
LITE_LLM_API_KEY = os.environ.get('LITE_LLM_API_KEY', None)

# Deployment-wide LiteLLM gateway switch; default true keeps existing installs unchanged.
ENABLE_LEGACY_LITELLM = os.environ.get('ENABLE_LEGACY_LITELLM', 'true').lower() in (
    'true',
    '1',
)

# Timeout in seconds for BYOR key verification requests to LiteLLM
BYOR_KEY_VERIFICATION_TIMEOUT = 5.0
SUBSCRIPTION_PRICE_DATA = {
    'MONTHLY_SUBSCRIPTION': {
        'unit_amount': 2000,
        'currency': 'usd',
        'product_data': {
            'name': 'OpenHands Monthly',
            'tax_code': 'txcd_10000000',
        },
        'tax_behavior': 'exclusive',
        'recurring': {'interval': 'month', 'interval_count': 1},
    },
}

STRIPE_API_KEY = os.environ.get('STRIPE_API_KEY', None)
REQUIRE_PAYMENT = os.environ.get('REQUIRE_PAYMENT', '0') in ('1', 'true')

SLACK_CLIENT_ID = os.environ.get('SLACK_CLIENT_ID', None)
SLACK_CLIENT_SECRET = os.environ.get('SLACK_CLIENT_SECRET', None)
SLACK_SIGNING_SECRET = os.environ.get('SLACK_SIGNING_SECRET', None)
SLACK_WEBHOOKS_ENABLED = os.environ.get('SLACK_WEBHOOKS_ENABLED', '0') in ('1', 'true')

WEB_HOST = os.getenv('WEB_HOST', 'app.all-hands.dev').strip()
PERMITTED_CORS_ORIGINS = [
    host.strip()
    for host in (os.getenv('PERMITTED_CORS_ORIGINS') or f'https://{WEB_HOST}').split(
        ','
    )
]

# Controls whether new orgs/users default to V1 API (env: DEFAULT_V1_ENABLED)
DEFAULT_V1_ENABLED = os.getenv('DEFAULT_V1_ENABLED', '1').lower() in ('1', 'true')

# Controls whether the admin POST /api/organizations/provision-user endpoint
# is registered on the SaaS app (env: USER_PROVISIONING_ENABLED). Defaults to
# off in staging and production via the Helm chart; deliberately env-gated so
# the privileged route can be rolled out per-environment via Helm values.
# Accepts both ``'true'`` and ``'1'`` because older Helm chart versions emit
# the latter and would otherwise silently keep the feature disabled.
USER_PROVISIONING_ENABLED = os.getenv('USER_PROVISIONING_ENABLED', 'false').lower() in (
    'true',
    '1',
)

# Opt-in: registers GET .../confirmation-state and POST
# .../confirmation-decisions under /api/v1/app-conversations/{id}, the App
# Server path that records which verified principal submitted an explicit
# tool-confirmation decision (env: EXPLICIT_CONFIRMATION_ATTRIBUTION_ENABLED).
# Off by default. Decisions are forwarded only to agent servers that meet the
# managed contract in server/routes/tool_confirmation_decisions.py.
EXPLICIT_CONFIRMATION_ATTRIBUTION_ENABLED = os.getenv(
    'EXPLICIT_CONFIRMATION_ATTRIBUTION_ENABLED', 'false'
).lower() in ('true', '1')

# Also launch K8s agent sandboxes in managed tool-confirmation mode, with the
# public JWKS of the App Server's attestation signer, and start explicit
# confirmation conversations on them (env:
# EXPLICIT_CONFIRMATION_MANAGED_LAUNCH_ENABLED). Off by default; needs
# EXPLICIT_CONFIRMATION_ATTRIBUTION_ENABLED, a valid signer and the K8s agent
# sandbox service. See openhands/app_server/sandbox/managed_confirmation.py.
EXPLICIT_CONFIRMATION_MANAGED_LAUNCH_ENABLED = os.getenv(
    'EXPLICIT_CONFIRMATION_MANAGED_LAUNCH_ENABLED', 'false'
).lower() in ('true', '1')

# Controls whether any authenticated user is allowed to create an organization
# via POST /api/organizations (env: OPEN_ORG_CREATION_ENABLED). When disabled
# (the default), org creation remains restricted to @openhands.dev admin users.
# Accepts both ``'true'`` and ``'1'`` because older Helm chart versions emit
# the latter and would otherwise silently keep the feature disabled.
OPEN_ORG_CREATION_ENABLED = os.getenv('OPEN_ORG_CREATION_ENABLED', 'false').lower() in (
    'true',
    '1',
)


def build_litellm_proxy_model_path(model_name: str) -> str:
    """Build the LiteLLM proxy model path based on model name.

    Args:
        model_name: The base model name (e.g., 'claude-3-7-sonnet-20250219')

    Returns:
        The full LiteLLM proxy model path (e.g., 'litellm_proxy/claude-3-7-sonnet-20250219')
    """
    if 'litellm' in model_name:
        raise ValueError("Only include model name, don't include prefix")

    return 'litellm_proxy/' + model_name


def get_default_litellm_model():
    """Construct proxy for litellm model based on user settings if not set explicitly."""
    if LITELLM_DEFAULT_MODEL:
        return LITELLM_DEFAULT_MODEL
    model = PERSONAL_WORKSPACE_VERSION_TO_MODEL[PERSONAL_WORKSPACE_VERSION]
    return build_litellm_proxy_model_path(model)


def should_use_direct_llm_defaults() -> bool:
    """Whether defaults should point directly at the provider, bypassing any gateway."""
    return OPENHANDS_LLM_PROVIDER_ROUTE == 'direct' and bool(
        OPENHANDS_DEFAULT_LLM_MODEL
    )


_LITELLM_PROXY_PREFIX = 'litellm_proxy/'
_OPENHANDS_PREFIX = 'openhands/'


def to_openhands_model(model: str) -> str:
    """Translate a proxy route to the public ``openhands/`` model name.

    ``litellm_proxy/<name>`` becomes ``openhands/<name>``; an
    ``openhands/``-prefixed model is kept and a bare name is prefixed.
    """
    if model.startswith(_LITELLM_PROXY_PREFIX):
        return _OPENHANDS_PREFIX + model[len(_LITELLM_PROXY_PREFIX) :]
    if model.startswith(_OPENHANDS_PREFIX):
        return model
    return _OPENHANDS_PREFIX + model


NO_DEFAULT_MODEL_DETAIL = (
    'No default model configured: this conversation has no LLM model selected '
    'and the installation has no default model. An administrator must add a '
    'model on the Settings > LLM page (or set the installation default model) '
    'before conversations can start.'
)


def is_unconfigured_install_llm(
    model: object,
    base_url: object = None,
    api_key: object = None,
    provider_connection_id: object = None,
) -> bool:
    """Whether a launch has only the placeholder and no installation default."""
    return not has_install_default_llm_model() and is_install_llm_placeholder(
        model, base_url, api_key, provider_connection_id
    )


def is_install_llm_placeholder(
    model: object,
    base_url: object = None,
    api_key: object = None,
    provider_connection_id: object = None,
) -> bool:
    """Recognize a saved SDK placeholder even after an admin sets a default.

    A settings save may fill in the provider's normal base URL without the
    member choosing a model. A configured credential, custom endpoint, or
    provider connection distinguishes a usable saved choice.
    """
    if DEPLOYMENT_MODE != 'self_hosted':
        return False
    from openhands.sdk.settings import default_agent_settings

    placeholder_model = default_agent_settings().llm.model
    if model != placeholder_model:
        return False
    if provider_connection_id:
        return False
    if isinstance(api_key, SecretStr):
        api_key = api_key.get_secret_value()
    if api_key:
        return False
    if not base_url:
        return True

    from openhands.app_server.utils.llm import get_provider_api_base

    if not isinstance(base_url, str):
        return False
    provider_base_url = get_provider_api_base(placeholder_model)
    return bool(
        provider_base_url and base_url.rstrip('/') == provider_base_url.rstrip('/')
    )


def is_model_router_enabled() -> bool:
    """Whether the org Model Router feature is on (OHE-3508).

    Mirrors the web client's ``enable_model_router`` flag so the API, the
    conversation launch and the settings page switch together.
    ``OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_MODEL_ROUTER`` wins when set, since the
    web client then reads it in place of ``ENABLE_MODEL_ROUTER``. Read on each
    call, not at import, so the server and its tests see the current value.
    """
    value = os.getenv('OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_MODEL_ROUTER')
    if value is None:
        value = os.getenv('ENABLE_MODEL_ROUTER', 'false')
    return value.lower() in ('true', '1')


async def is_agent_profiles_enabled() -> bool:
    """Whether Agent Profiles apply to conversation launches (OHE-3934).

    OpenHands Cloud runs profiles without the ``enable_agent_profiles_page``
    flag (there it only gates the Enterprise settings pages), so a ``cloud``
    deployment always answers True. A self-hosted instance follows the same
    value the web client reports for that flag: while it is off, launches
    ignore the member's activated profile and any requested one.

    The Super Admin switch wins once set (the ``ENABLE_AGENT_PROFILES``
    database flag, OHE-4152). Until then the env value applies, read on each
    call like ``is_model_router_enabled``: the ``OH_WEB_CLIENT_FEATURE_FLAGS_``
    form wins when set.
    """
    if DEPLOYMENT_MODE != 'self_hosted':
        return True
    value = os.getenv('OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_AGENT_PROFILES_PAGE')
    if value is None:
        value = os.getenv('ENABLE_AGENT_PROFILES_PAGE', 'false')
    # Imported here: the flag service loads the storage package, which
    # imports this module.
    from server.services.feature_flag_service import feature_flag_service

    return await feature_flag_service.resolve(
        'ENABLE_AGENT_PROFILES', default=value.lower() in ('true', '1')
    )


def uses_bundled_litellm_proxy() -> bool:
    """Whether managed models are served by a self-hosted bundled LiteLLM proxy.

    The model picker then lists the proxy's routes as ``openhands/<route>``,
    so managed defaults must use that name while keeping the proxy base_url.
    The OpenHands SaaS proxy keeps the SDK's canonicalization instead.
    """
    return (
        ENABLE_LEGACY_LITELLM
        and DEPLOYMENT_MODE == 'self_hosted'
        and not should_use_direct_llm_defaults()
        and bool(LITE_LLM_API_URL)
        and not is_openhands_proxy_base_url(LITE_LLM_API_URL)
    )


def is_bundled_proxy_base_url(base_url: object) -> bool:
    """Whether ``base_url`` points at the self-hosted bundled LiteLLM proxy."""
    return (
        isinstance(base_url, str)
        and base_url.rstrip('/') == LITE_LLM_API_URL.rstrip('/')
        and uses_bundled_litellm_proxy()
    )


def is_in_cluster_url(url: str) -> bool:
    host = urlparse(url).hostname or ''
    return '.' not in host or host.endswith(('.svc', '.cluster.local'))


def canonicalize_bundled_proxy_llm(payload: dict[str, Any]) -> dict[str, Any]:
    """Represent a stored bundled-proxy LLM as ``openhands/<route>``.

    Only ``litellm_proxy/`` models whose base_url is the bundled proxy are
    renamed; the base_url is kept so requests still reach that proxy.
    """
    model = payload.get('model')
    if (
        isinstance(model, str)
        and model.startswith(_LITELLM_PROXY_PREFIX)
        and is_bundled_proxy_base_url(payload.get('base_url'))
    ):
        return {**payload, 'model': to_openhands_model(model)}
    return payload


def has_install_default_llm_model() -> bool:
    """Whether the deployment has a usable install-level default model.

    A self-hosted install has one only when an admin configured it: a direct
    ``OPENHANDS_DEFAULT_LLM_MODEL`` route or, behind the LiteLLM gateway,
    ``LITELLM_DEFAULT_MODEL``. The built-in managed model and the SDK's
    placeholder are cloud defaults, not models a self-hosted gateway serves.
    """
    if DEPLOYMENT_MODE != 'self_hosted' or should_use_direct_llm_defaults():
        return True
    return ENABLE_LEGACY_LITELLM and bool(LITELLM_DEFAULT_MODEL)


def get_default_llm_model() -> str:
    """Return the deployment default LLM model.

    Without an install default (see ``has_install_default_llm_model``) this is
    the SDK's placeholder model: stored settings need a model, and
    ``is_unconfigured_install_llm`` recognizes the placeholder as "no model".
    """
    if should_use_direct_llm_defaults() and OPENHANDS_DEFAULT_LLM_MODEL:
        return OPENHANDS_DEFAULT_LLM_MODEL
    if not ENABLE_LEGACY_LITELLM or not has_install_default_llm_model():
        from openhands.sdk.settings import default_agent_settings

        # No install default: an admin or the member must pick a model.
        return default_agent_settings().llm.model
    if uses_bundled_litellm_proxy():
        return to_openhands_model(get_default_litellm_model())
    return get_default_litellm_model()


def get_default_llm_base_url() -> str | None:
    """Return the deployment default LLM base URL.

    ``None`` lets the SDK use the model provider's own endpoint.
    """
    if should_use_direct_llm_defaults():
        return OPENHANDS_DEFAULT_LLM_BASE_URL
    if not ENABLE_LEGACY_LITELLM or not has_install_default_llm_model():
        return None
    return LITE_LLM_API_URL


def get_default_llm_api_key() -> str | None:
    """Return the optional shared deployment default LLM API key."""
    if not should_use_direct_llm_defaults() or not OPENHANDS_DEFAULT_LLM_API_KEY:
        return None
    key = OPENHANDS_DEFAULT_LLM_API_KEY.strip()
    return key or None
