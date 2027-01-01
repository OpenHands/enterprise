import os

from openhands.app_server.integrations.gitlab.constants import GITLAB_HOST

GITHUB_APP_CLIENT_ID = os.getenv('GITHUB_APP_CLIENT_ID', '').strip()
GITHUB_APP_CLIENT_SECRET = os.getenv('GITHUB_APP_CLIENT_SECRET', '').strip()
GITHUB_APP_WEBHOOK_SECRET = os.getenv('GITHUB_APP_WEBHOOK_SECRET', '')
GITHUB_APP_PRIVATE_KEY = os.getenv('GITHUB_APP_PRIVATE_KEY', '').replace('\\n', '\n')
KEYCLOAK_SERVER_URL = os.getenv('KEYCLOAK_SERVER_URL', '').rstrip('/')
KEYCLOAK_REALM_NAME = os.getenv('KEYCLOAK_REALM_NAME', '')
KEYCLOAK_CLIENT_ID = os.getenv('KEYCLOAK_CLIENT_ID', '')
KEYCLOAK_CLIENT_SECRET = os.getenv('KEYCLOAK_CLIENT_SECRET', '')
KEYCLOAK_SERVER_URL_EXT = os.getenv(
    'KEYCLOAK_SERVER_URL_EXT', f'https://{os.getenv("AUTH_WEB_HOST", "")}'
).rstrip('/')
KEYCLOAK_ADMIN_PASSWORD = os.getenv('KEYCLOAK_ADMIN_PASSWORD', '')
KEYCLOAK_ADMIN_CLIENT_ID = os.getenv('KEYCLOAK_ADMIN_CLIENT_ID', '').strip()
KEYCLOAK_ADMIN_CLIENT_SECRET = os.getenv('KEYCLOAK_ADMIN_CLIENT_SECRET', '')
KEYCLOAK_REQUEST_TIMEOUT = int(os.getenv('KEYCLOAK_REQUEST_TIMEOUT', '10'))
KEYCLOAK_MAX_RETRIES = int(os.getenv('KEYCLOAK_MAX_RETRIES', '0'))
GITLAB_APP_CLIENT_ID = os.getenv('GITLAB_APP_CLIENT_ID', '').strip()
GITLAB_APP_CLIENT_SECRET = os.getenv('GITLAB_APP_CLIENT_SECRET', '').strip()
GITLAB_TOKEN_URL = f'https://{GITLAB_HOST}/oauth/token'
BITBUCKET_APP_CLIENT_ID = os.getenv('BITBUCKET_APP_CLIENT_ID', '').strip()
BITBUCKET_APP_CLIENT_SECRET = os.getenv('BITBUCKET_APP_CLIENT_SECRET', '').strip()
AZURE_DEVOPS_CLIENT_ID = os.getenv('AZURE_DEVOPS_CLIENT_ID', '').strip()
AZURE_DEVOPS_CLIENT_SECRET = os.getenv('AZURE_DEVOPS_CLIENT_SECRET', '').strip()
AZURE_DEVOPS_TENANT_ID = os.getenv('AZURE_DEVOPS_TENANT_ID', '').strip()
AZURE_DEVOPS_WEBHOOK_SECRET = os.getenv('AZURE_DEVOPS_WEBHOOK_SECRET', '').strip()
AZURE_DEVOPS_SCOPE = os.getenv(
    'AZURE_DEVOPS_SCOPE', 'https://app.vssps.visualstudio.com/.default'
).strip()
AZURE_DEVOPS_TOKEN_URL = (
    f'https://login.microsoftonline.com/{AZURE_DEVOPS_TENANT_ID}/oauth2/v2.0/token'
    if AZURE_DEVOPS_TENANT_ID
    else ''
)
ENABLE_ENTERPRISE_SSO = os.getenv('ENABLE_ENTERPRISE_SSO', '').strip()
ENABLE_JIRA = os.environ.get('ENABLE_JIRA', 'false') == 'true'
ENABLE_JIRA_DC = os.environ.get('ENABLE_JIRA_DC', 'false') == 'true'
ENABLE_LINEAR = os.environ.get('ENABLE_LINEAR', 'false') == 'true'
ENABLE_AUTOMATIONS = os.environ.get('ENABLE_AUTOMATIONS', 'true') == 'true'
# Super Admin dashboard (instance-level org/user admin UI). Defaults off until
# ENABLE_SUPER_ADMIN=true (or 1); entry points, /super-admin routes and the
# /api/admin directory APIs stay hidden when unset.
ENABLE_SUPER_ADMIN = os.environ.get('ENABLE_SUPER_ADMIN', 'false').lower() in (
    'true',
    '1',
)
# Super-admin escape hatch: a comma-separated list of email addresses that
# should always hold the instance-level super-admin role, independent of the
# normal "first user in an empty database" designation
# (``UserStore.create_user``). When set, it replaces that designation: the
# first user is a super admin only if listed. Lets an operator recover or
# guarantee admin access without a database console. Matched
# case-insensitively and granted (if not already held) at account creation
# and on every login path (``UserStore.grant_super_admin_if_listed``). Empty
# by default: unset, the first user in an empty database is a super admin.
SUPER_ADMIN_EMAILS = frozenset(
    email.strip().lower()
    for email in os.environ.get('SUPER_ADMIN_EMAILS', '').split(',')
    if email.strip()
)
JIRA_CLIENT_ID = os.getenv('JIRA_CLIENT_ID', '').strip()
JIRA_CLIENT_SECRET = os.getenv('JIRA_CLIENT_SECRET', '').strip()
JIRA_ENABLE_OAUTH = os.getenv('JIRA_ENABLE_OAUTH', '1') in ('1', 'true')
# Timeout (s) for server-side calls to Jira Cloud; configurable, mirrors Jira DC.
JIRA_HTTP_TIMEOUT = float(os.getenv('JIRA_HTTP_TIMEOUT', '30'))
LINEAR_CLIENT_ID = os.getenv('LINEAR_CLIENT_ID', '').strip()
LINEAR_CLIENT_SECRET = os.getenv('LINEAR_CLIENT_SECRET', '').strip()
JIRA_DC_CLIENT_ID = os.getenv('JIRA_DC_CLIENT_ID', '').strip()
JIRA_DC_CLIENT_SECRET = os.getenv('JIRA_DC_CLIENT_SECRET', '').strip()
JIRA_DC_BASE_URL = os.getenv('JIRA_DC_BASE_URL', '').strip()
JIRA_DC_ENABLE_OAUTH = os.getenv('JIRA_DC_ENABLE_OAUTH', '1') in ('1', 'true')
# Jira email domains that are aliases of the domain on users' OpenHands
# accounts, as comma-separated alias=primary pairs
# (one.example.com=example.com). A Jira email that matches no account is
# looked up again at the primary domain. Empty by default: addresses must
# match exactly.
JIRA_DC_EMAIL_DOMAIN_ALIASES = {
    alias.strip().lstrip('@').lower(): primary.strip().lstrip('@').lower()
    for alias, _, primary in (
        pair.partition('=')
        for pair in os.getenv('JIRA_DC_EMAIL_DOMAIN_ALIASES', '').split(',')
    )
    if alias.strip() and primary.strip()
}
JIRA_DC_SERVICE_ACCOUNT_EMAIL = os.getenv('JIRA_DC_SERVICE_ACCOUNT_EMAIL', '').strip()
JIRA_DC_SERVICE_ACCOUNT_PAT = os.getenv('JIRA_DC_SERVICE_ACCOUNT_PAT', '').strip()
# Timeout (s) for server-side calls to Jira DC; configurable for slow on-prem.
JIRA_DC_HTTP_TIMEOUT = float(os.getenv('JIRA_DC_HTTP_TIMEOUT', '30'))
AUTH_URL = os.getenv('AUTH_URL', '').rstrip('/')
ROLE_CHECK_ENABLED = os.getenv('ROLE_CHECK_ENABLED', 'false').lower() in (
    '1',
    'true',
    't',
    'yes',
    'y',
    'on',
)

DUPLICATE_EMAIL_CHECK = os.getenv('DUPLICATE_EMAIL_CHECK', 'true') in ('1', 'true')
BITBUCKET_DATA_CENTER_CLIENT_ID = os.getenv(
    'BITBUCKET_DATA_CENTER_CLIENT_ID', ''
).strip()
BITBUCKET_DATA_CENTER_CLIENT_SECRET = os.getenv(
    'BITBUCKET_DATA_CENTER_CLIENT_SECRET', ''
).strip()
BITBUCKET_DATA_CENTER_HOST = os.getenv('BITBUCKET_DATA_CENTER_HOST', '').strip()
BITBUCKET_DC_CONNECT_TIMEOUT = float(os.getenv('BITBUCKET_DC_CONNECT_TIMEOUT', '5'))
BITBUCKET_DC_USERINFO_TIMEOUT = float(os.getenv('BITBUCKET_DC_USERINFO_TIMEOUT', '10'))
# Optional HTTP access token for a dedicated bot service account. When set,
# OpenHands posts all Bitbucket Data Center comments/reactions as this bot
# (mirroring the GitHub App's openhands[bot] identity) instead of as the
# per-repo webhook installer or the @-mentioning user. Only the posting
# identity changes -- the resolver job still runs with the invoking user's
# own token.
BITBUCKET_DATA_CENTER_BOT_TOKEN = os.getenv(
    'BITBUCKET_DATA_CENTER_BOT_TOKEN', ''
).strip()
# Username (slug) of the bot account whose PAT is set above. Lets us skip
# webhook events the bot itself authored, so the agent's reply (posted via the
# bot PAT) can't re-trigger a job. BBDC's stable author id is the slug, not email.
BITBUCKET_DATA_CENTER_BOT_USERNAME = os.getenv(
    'BITBUCKET_DATA_CENTER_BOT_USERNAME', ''
).strip()
BITBUCKET_DATA_CENTER_TOKEN_URL = (
    f'https://{BITBUCKET_DATA_CENTER_HOST}/rest/oauth2/latest/token'
)

# reCAPTCHA Enterprise
RECAPTCHA_PROJECT_ID = os.getenv('RECAPTCHA_PROJECT_ID', '').strip()
RECAPTCHA_SITE_KEY = os.getenv('RECAPTCHA_SITE_KEY', '').strip()
RECAPTCHA_HMAC_SECRET = os.getenv('RECAPTCHA_HMAC_SECRET', '').strip()
RECAPTCHA_BLOCK_THRESHOLD = float(os.getenv('RECAPTCHA_BLOCK_THRESHOLD', '0.3'))

# Automation Service
AUTOMATION_SERVICE_URL = os.getenv('AUTOMATION_SERVICE_URL', '').strip()
if AUTOMATION_SERVICE_URL and not AUTOMATION_SERVICE_URL.startswith(
    ('http://', 'https://')
):
    raise ValueError(
        f'AUTOMATION_SERVICE_URL must start with http:// or https://, '
        f'got: {AUTOMATION_SERVICE_URL}'
    )
AUTOMATION_EVENT_FORWARDING_ENABLED = os.getenv(
    'AUTOMATION_EVENT_FORWARDING_ENABLED', 'false'
) in ('1', 'true')
# Shared secret for signing payloads sent to automation service (separate from GitHub webhook secret)
AUTOMATION_WEBHOOK_SECRET = os.getenv('AUTOMATION_WEBHOOK_SECRET', '').strip()
# Default HTTP timeout for automation service requests (seconds)
AUTOMATION_SERVICE_TIMEOUT = int(os.getenv('AUTOMATION_SERVICE_TIMEOUT', '30'))

# Account Defender labels that indicate suspicious activity
SUSPICIOUS_LABELS = {
    'SUSPICIOUS_LOGIN_ACTIVITY',
    'SUSPICIOUS_ACCOUNT_CREATION',
    'RELATED_ACCOUNTS_NUMBER_HIGH',
}


def is_oauth_v2_login_enabled() -> bool:
    """Whether OAuth v2 login is on, matching the web client's flag.

    ``OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_OAUTH_V2_LOGIN`` wins when set, since
    the web client then reads it in place of ``ENABLE_OAUTH_V2_LOGIN``
    (OHE-3762). Read on each call, not at import, so the server and its tests
    see the current value.
    """
    value = os.getenv('OH_WEB_CLIENT_FEATURE_FLAGS_ENABLE_OAUTH_V2_LOGIN')
    if value is None:
        value = os.getenv('ENABLE_OAUTH_V2_LOGIN', 'false')
    return value.lower() in ('true', '1')
