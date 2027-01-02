import os

from dotenv import load_dotenv

load_dotenv()

# Ensure SAAS configuration is used
if not os.getenv('OPENHANDS_CONFIG_CLS'):
    os.environ['OPENHANDS_CONFIG_CLS'] = 'server.config.SaaSServerConfig'

# SaaS registers enterprise routes below, then mounts the frontend last. Avoid
# the base app's import-time SPA mount from shadowing those routes.
os.environ['SERVE_FRONTEND'] = 'false'

from fastapi import Request, status  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402

from openhands.app_server.app import app as base_app  # noqa: E402
from openhands.app_server.middleware import (  # noqa: E402
    CacheControlMiddleware,
)
from openhands.app_server.static import SPAStaticFiles  # noqa: E402
from server.auth.auth_error import ExpiredError, NoCredentialsError  # noqa: E402
from server.auth.constants import (  # noqa: E402
    AZURE_DEVOPS_CLIENT_ID,
    BITBUCKET_APP_CLIENT_ID,
    BITBUCKET_DATA_CENTER_HOST,
    ENABLE_JIRA,
    ENABLE_JIRA_DC,
    ENABLE_SUPER_ADMIN,
    GITHUB_APP_CLIENT_ID,
    GITLAB_APP_CLIENT_ID,
    is_oauth_v2_login_enabled,
)
from server.auth.external_mcp import mount_external_mcp  # noqa: E402
from server.constants import (  # noqa: E402
    PERMITTED_CORS_ORIGINS,
    USER_PROVISIONING_ENABLED,
)
from server.customer_gateway.config import (  # noqa: E402
    get_settings as customer_gateway_settings,
)
from server.logger import logger  # noqa: E402
from server.middleware import (  # noqa: E402
    ApiKeyAwareCORSMiddleware,
    CrossOriginWriteGuardMiddleware,
    RequestIdMiddleware,
    SetAuthCookieMiddleware,
    cross_origin_write_guard_mode,
)
from server.rate_limit import setup_rate_limit_handler  # noqa: E402
from server.routes.admin_users import admin_user_router  # noqa: E402
from server.routes.agent_profiles import router as agent_profiles_router  # noqa: E402
from server.routes.all_hands import all_hands_router  # noqa: E402
from server.routes.analytics_events import analytics_events_router  # noqa: E402
from server.routes.api_keys import api_router as api_keys_router  # noqa: E402
from server.routes.audit_events import (  # noqa: E402
    admin_audit_events_router,
    audit_events_router,
    audit_log_retention_router,
)
from server.routes.auth import api_router, oauth_router  # noqa: E402
from server.routes.billing import billing_router  # noqa: E402
from server.routes.cyber import cyber_router  # noqa: E402
from server.routes.email import api_router as email_router  # noqa: E402
from server.routes.feature_flags import (  # noqa: E402
    feature_flag_router,
)
from server.routes.flavors import flavors_router  # noqa: E402
from server.routes.github_proxy import add_github_proxy_routes  # noqa: E402
from server.routes.gitlab_relay_admin import (  # noqa: E402
    gitlab_relay_admin_router,
)
from server.routes.gitlab_relay_capability import (  # noqa: E402
    gitlab_relay_capability_router,
)
from server.routes.idp import (  # noqa: E402
    idp_invite_router,
    idp_password_router,
    idp_router,
    idp_status_router,
)
from server.routes.instance_admin import instance_admin_router  # noqa: E402
from server.routes.integration.jira import jira_integration_router  # noqa: E402
from server.routes.integration.jira_dc import jira_dc_integration_router  # noqa: E402
from server.routes.integration.slack import slack_router  # noqa: E402
from server.routes.license import license_router  # noqa: E402
from server.routes.oauth_device import oauth_device_router  # noqa: E402
from server.routes.oauth_providers_admin import (  # noqa: E402
    oauth_provider_admin_router,
)
from server.routes.oauth_v2 import oauth_v2_router  # noqa: E402
from server.routes.org_canvas_apps import org_canvas_apps_router  # noqa: E402
from server.routes.org_invitations import (  # noqa: E402
    accept_router as invitation_accept_router,
)
from server.routes.org_invitations import (  # noqa: E402
    invitation_router,
)
from server.routes.org_mcp_servers import org_mcp_servers_router  # noqa: E402
from server.routes.org_meta_profiles import (  # noqa: E402
    router as org_meta_profiles_router,
)
from server.routes.org_profiles import router as org_profiles_router  # noqa: E402
from server.routes.org_provider_connections import (  # noqa: E402
    router as org_provider_connections_router,
)
from server.routes.org_sandbox_access import (  # noqa: E402
    org_sandbox_access_router,
)
from server.routes.org_secrets import org_secrets_router  # noqa: E402
from server.routes.orgs import org_router  # noqa: E402
from server.routes.proxy_allowlist_admin import (  # noqa: E402
    proxy_allowlist_admin_router,
)
from server.routes.quota import quota_admin_router, quota_router  # noqa: E402
from server.routes.readiness import readiness_router  # noqa: E402
from server.routes.saml import saml_router  # noqa: E402
from server.routes.service import service_router  # noqa: E402
from server.routes.service_accounts import service_accounts_router  # noqa: E402
from server.routes.super_admins import (  # noqa: E402
    admin_users_router,
    super_admin_router,
)
from server.routes.tool_catalog import router as tool_catalog_router  # noqa: E402
from server.routes.user_app_settings import user_app_settings_router  # noqa: E402
from server.routes.user_provisioning import (  # noqa: E402
    user_provisioning_router,
)
from server.routes.users_v1 import (  # noqa: E402
    override_users_me_endpoint,
)
from server.routes.warm_runtimes import warm_runtime_admin_router  # noqa: E402
from server.routes.worklogs import (  # noqa: E402
    worklog_run_router,
    worklog_summaries_router,
    worklogs_router,
)
from server.secret_proxy.config import (  # noqa: E402
    get_settings as secret_proxy_settings,
)
from server.sharing.shared_conversation_router import (  # noqa: E402
    router as shared_conversation_router,
)
from server.sharing.shared_event_router import (  # noqa: E402
    router as shared_event_router,
)
from server.utils.litellm_interactive_login_guard import (  # noqa: E402
    install_litellm_interactive_login_guard,
)
from server.verified_models.verified_model_router import (  # noqa: E402
    api_router as model_catalog_router,
)
from server.verified_models.verified_model_router import (  # noqa: E402
    legacy_api_router as legacy_model_catalog_router,
)

directory = os.getenv('FRONTEND_DIRECTORY', './frontend/build')
# Agent Canvas SPA, built into the frontend output by scripts/build-agent-canvas.sh.
# Cloud serves /canvas from a separate service behind an ingress rule; locally it
# is served from this app so `make run-saas` exercises the same URLs.
canvas_directory = os.getenv(
    'AGENT_CANVAS_DIRECTORY', os.path.join(directory, 'canvas')
)


# A server must never launch LiteLLM's interactive device login (chatgpt/
# github_copilot). Any request that validates agent settings referencing such a
# model would otherwise block the worker for ~15 min (OpenHands/enterprise#565).
install_litellm_interactive_login_guard()


@base_app.get('/saas')
def is_saas():
    return {'saas': True}


base_app.include_router(readiness_router)  # Add routes for readiness checks
base_app.include_router(gitlab_relay_capability_router)  # Brokered GitLab offer
base_app.include_router(gitlab_relay_admin_router)  # Brokered GitLab org list
if customer_gateway_settings() is not None:
    from server.customer_gateway.routes import (
        build_router as build_customer_gateway_router,
    )
    from server.llm_gateway.admin_routes import (
        build_router as build_llm_gateway_admin_router,
    )

    base_app.include_router(build_customer_gateway_router())
    base_app.include_router(build_llm_gateway_admin_router())
if secret_proxy_settings() is not None:
    from server.secret_proxy.routes import (
        build_router as build_secret_proxy_router,
    )

    base_app.include_router(build_secret_proxy_router())
base_app.include_router(api_router)  # Add additional route for github auth
base_app.include_router(oauth_router)  # Add additional route for oauth callback
base_app.include_router(oauth_device_router)  # Add OAuth 2.0 Device Flow routes
base_app.include_router(idp_router)  # Integrated password IDP (self-hosted)
base_app.include_router(idp_status_router)  # Integrated IDP status endpoint
base_app.include_router(
    idp_password_router
)  # Authenticated self-service set/change password
base_app.include_router(idp_invite_router)  # Super-admin-issued, expiring sign-up links
base_app.include_router(oauth_v2_router)  # Phase 1 OAuth v2 routes (additive)
base_app.include_router(saml_router)  # SAML SP login/ACS/metadata routes
base_app.include_router(user_app_settings_router)  # Add routes for user app settings
base_app.include_router(
    billing_router
)  # Add routes for credit management and Stripe payment integration
base_app.include_router(shared_conversation_router)
base_app.include_router(shared_event_router)

# Add GitHub integration router only if GITHUB_APP_CLIENT_ID is set
if GITHUB_APP_CLIENT_ID:
    # Make sure that the callback processor is loaded here so we don't get an error when deserializing
    from integrations.github.github_v1_callback_processor import (  # noqa: E402
        GithubV1CallbackProcessor,
    )
    from server.routes.integration.github import github_integration_router  # noqa: E402

    # Bludgeon mypy into not deleting my import
    logger.debug(f'Loaded {GithubV1CallbackProcessor.__name__}')

    base_app.include_router(
        github_integration_router
    )  # Add additional route for integration webhook events

# With OAuth v2 a super admin adds git providers at runtime (Auth Providers), so
# their env vars may be unset while the frontend still renders webhook managers.
OAUTH_V2_LOGIN_ENABLED = is_oauth_v2_login_enabled()

# Add GitLab integration router only if GitLab is configured.
if GITLAB_APP_CLIENT_ID or OAUTH_V2_LOGIN_ENABLED:
    # Make sure that the callback processor is loaded here so we don't get an error when deserializing
    from integrations.gitlab.gitlab_v1_callback_processor import (  # noqa: E402
        GitlabV1CallbackProcessor,
    )
    from server.routes.integration.gitlab import gitlab_integration_router  # noqa: E402

    # Bludgeon mypy into not deleting my import
    logger.debug(f'Loaded {GitlabV1CallbackProcessor.__name__}')

    base_app.include_router(gitlab_integration_router)

# Add Bitbucket Cloud integration router only if BITBUCKET_APP_CLIENT_ID is set
if BITBUCKET_APP_CLIENT_ID:
    from integrations.bitbucket.bitbucket_v1_callback_processor import (  # noqa: E402
        BitbucketV1CallbackProcessor,
    )
    from server.routes.integration.bitbucket import (  # noqa: E402
        bitbucket_integration_router,
    )

    logger.debug(f'Loaded {BitbucketV1CallbackProcessor.__name__}')

    base_app.include_router(bitbucket_integration_router)

# Add Azure DevOps integration router only if Azure DevOps OAuth is configured.
if AZURE_DEVOPS_CLIENT_ID or OAUTH_V2_LOGIN_ENABLED:
    from integrations.azure_devops.azure_devops_v1_callback_processor import (  # noqa: E402
        AzureDevOpsV1CallbackProcessor,
    )
    from server.routes.integration.azure_devops import (  # noqa: E402
        azure_devops_integration_router,
    )

    logger.debug(f'Loaded {AzureDevOpsV1CallbackProcessor.__name__}')

    base_app.include_router(azure_devops_integration_router)

base_app.include_router(api_keys_router)  # Add routes for API key management
base_app.include_router(service_router)  # Add routes for internal service API
base_app.include_router(worklog_run_router)  # Worklogs for automation runs (run token)
base_app.include_router(worklogs_router)  # Worklogs for organization members
base_app.include_router(worklog_summaries_router)
base_app.include_router(invitation_router)  # Static member paths precede /{user_id}.
base_app.include_router(org_router)  # Add routes for organization management
base_app.include_router(org_secrets_router)  # Org-shared secrets CRUD
base_app.include_router(audit_events_router)  # Organization audit log
base_app.include_router(admin_audit_events_router)  # Instance audit log (super admin)
base_app.include_router(audit_log_retention_router)  # How long events are kept
base_app.include_router(org_mcp_servers_router)  # Org-scoped MCP server listings
base_app.include_router(org_canvas_apps_router)  # Org-approved Agent Canvas Apps
base_app.include_router(flavors_router)  # Flavors the caller may open
base_app.include_router(cyber_router)  # Cyber: domains, security tests, findings
base_app.include_router(service_accounts_router)  # Service account admin
base_app.include_router(all_hands_router)  # Follow-ups on service account conversations
base_app.include_router(admin_user_router)
base_app.include_router(
    super_admin_router
)  # Add routes for instance-level super-admin management
if ENABLE_SUPER_ADMIN:
    base_app.include_router(
        instance_admin_router
    )  # Add routes for Super Admin org/user directory
base_app.include_router(
    admin_users_router
)  # Add routes for the instance-wide user directory (super-admin-only)
base_app.include_router(
    feature_flag_router
)  # Add routes for database-driven feature flags
base_app.include_router(
    oauth_provider_admin_router
)  # Add routes for oauth_providers CRUD (super-admin-only)
base_app.include_router(
    proxy_allowlist_admin_router
)  # Add routes for the proxy allowlist CRUD (super-admin-only)
base_app.include_router(
    warm_runtime_admin_router
)  # Add routes for runtime-api warm runtime configs CRUD (super-admin-only)
base_app.include_router(
    org_sandbox_access_router
)  # Which granted sandbox specs an org allows, and its default (OHE-4441)
if USER_PROVISIONING_ENABLED:
    # Privileged admin route — registered only when the
    # USER_PROVISIONING_ENABLED env var (driven by Helm value
    # ``userProvisioning.enabled``) is truthy. Off by default in
    # staging and production; enabled per-environment via Helm.
    base_app.include_router(user_provisioning_router)
    logger.info('user_provisioning_router:enabled')
base_app.include_router(
    org_profiles_router, prefix='/api/organizations'
)  # Add routes for org LLM profiles
base_app.include_router(
    org_meta_profiles_router, prefix='/api/organizations'
)  # Add routes for org Model Routers (meta-profiles)
base_app.include_router(
    org_provider_connections_router, prefix='/api/organizations'
)  # Add routes for org LLM provider connections
base_app.include_router(
    agent_profiles_router
)  # Add flat /api/agent-profiles routes for org Agent Profiles
base_app.include_router(model_catalog_router)  # Add routes for model catalog management
base_app.include_router(
    tool_catalog_router
)  # Add /api/tools/catalog for the agent-profile tool picker
base_app.include_router(
    legacy_model_catalog_router
)  # Deprecated alias at the legacy /api/admin/verified-models path

# Override the /api/v1/users/me endpoint to include organization info
# This replaces the OSS endpoint with a SAAS version that adds org_id, org_name, role, permissions
override_users_me_endpoint(base_app)

base_app.include_router(invitation_accept_router)  # Add route for accepting invitations
add_github_proxy_routes(base_app)
base_app.include_router(slack_router)
if ENABLE_JIRA:
    base_app.include_router(jira_integration_router)
if ENABLE_JIRA_DC:
    base_app.include_router(jira_dc_integration_router)
if BITBUCKET_DATA_CENTER_HOST:
    from server.routes.bitbucket_dc_proxy import (
        router as bitbucket_dc_proxy_router,  # noqa: E402
    )

    base_app.include_router(bitbucket_dc_proxy_router)

if BITBUCKET_DATA_CENTER_HOST or OAUTH_V2_LOGIN_ENABLED:
    # Bitbucket Data Center resolver webhook (PR comment trigger).
    from integrations.bitbucket_data_center.bitbucket_dc_v1_callback_processor import (  # noqa: E402
        BitbucketDCV1CallbackProcessor,
    )
    from server.routes.integration.bitbucket_dc import (  # noqa: E402
        bitbucket_dc_integration_router,
    )

    logger.debug(f'Loaded {BitbucketDCV1CallbackProcessor.__name__}')

    base_app.include_router(bitbucket_dc_integration_router)
base_app.include_router(email_router)  # Add routes for email management
base_app.include_router(
    analytics_events_router
)  # Add routes for client-initiated analytics events
base_app.include_router(quota_router)  # Add routes for quota status
base_app.include_router(license_router)  # License status for the license banner
base_app.include_router(
    quota_admin_router
)  # Add admin routes for quota (org-level + increase requests)

mount_external_mcp(base_app)

base_app.add_middleware(
    ApiKeyAwareCORSMiddleware,
    allow_origins=PERMITTED_CORS_ORIGINS,
)
base_app.add_middleware(CacheControlMiddleware)
base_app.middleware('http')(SetAuthCookieMiddleware())
# Refuse a cookie-authenticated write from an origin this deployment does not
# serve. Sandboxes live on a sibling subdomain of the API, which is same-site,
# so SameSite does not keep their pages away from these routes. Added after
# SetAuthCookieMiddleware so a rejected write never costs a token refresh.
# The mode is read here rather than inside the middleware: Starlette builds the
# stack lazily, so a typo in the variable would otherwise 500 the first request
# instead of stopping the process.
base_app.add_middleware(
    CrossOriginWriteGuardMiddleware,
    mode=cross_origin_write_guard_mode(),
)
# Keep this last: the last middleware added is the outermost, so every log
# line of a request carries its ID.
base_app.add_middleware(RequestIdMiddleware)

if os.path.isdir(canvas_directory):
    # Mounted before the '/' catch-all so /canvas is matched first.
    base_app.mount(
        '/canvas',
        SPAStaticFiles(directory=canvas_directory, html=True),
        name='canvas',
    )
base_app.mount('/', SPAStaticFiles(directory=directory, html=True), name='dist')

setup_rate_limit_handler(base_app)


@base_app.exception_handler(NoCredentialsError)
async def no_credentials_exception_handler(request: Request, exc: NoCredentialsError):
    logger.info(exc.__class__.__name__)
    return JSONResponse(
        {'error': NoCredentialsError.__name__}, status.HTTP_401_UNAUTHORIZED
    )


@base_app.exception_handler(ExpiredError)
async def expired_exception_handler(request: Request, exc: ExpiredError):
    logger.info(exc.__class__.__name__)
    return JSONResponse({'error': ExpiredError.__name__}, status.HTTP_401_UNAUTHORIZED)


# Note: socketio is no longer used for communication. The base FastAPI app is used directly.
app = base_app
