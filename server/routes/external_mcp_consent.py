"""Browser consent for a registered external MCP client."""

import secrets
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from fastapi import APIRouter, Form, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, RedirectResponse

from openhands.app_server.user_auth.user_auth import AuthType, get_user_auth
from openhands.app_server.utils.logger import openhands_logger as logger
from server.auth.auth_error import NoCredentialsError
from server.auth.external_mcp_oauth import (
    CODE_TTL,
    WRITE_SCOPE,
    ExternalMcpOAuth,
    feature_enabled,
    granted_scopes,
)
from server.auth.saas_user_auth import SaasUserAuth
from server.constants import REQUIRE_VERIFIED_EMAILS
from server.routes.external_mcp_consent_page import (
    CONSENT_STYLE_HASH,
    render_callback_handoff,
    render_consent_page,
    render_denied_handoff,
)
from server.services.audit_service import (
    CATEGORY_EXTERNAL_AGENT,
    EXTERNAL_AGENT_GRANT_CREATED,
    TARGET_EXTERNAL_AGENT_GRANT,
    record_audit_event,
)

CONSENT_PATH = '/external-mcp/consent'


async def _org_name(org_id: str) -> str | None:
    """The org's display name for the consent page, or None if it cannot be read."""
    from storage.org_store import OrgStore

    try:
        org = await OrgStore.get_org_by_id(UUID(org_id))
    except Exception:
        logger.warning('external_mcp_consent:org_name_lookup_failed', exc_info=True)
        return None
    return org.name if org else None


def create_consent_router(provider: ExternalMcpOAuth) -> APIRouter:
    router = APIRouter()

    async def principal(
        request: Request, client_id: str | None = None
    ) -> tuple[str, str]:
        """The signed-in user and org, when the feature is on for them and this agent."""
        auth = await get_user_auth(request)
        if not isinstance(auth, SaasUserAuth) or auth.auth_type != AuthType.COOKIE:
            raise HTTPException(403, 'OpenHands sign-in is required')
        user_id = await auth.get_user_id()
        if not user_id:
            raise HTTPException(403, 'OpenHands sign-in is required')
        # /external-mcp is outside SetAuthCookieMiddleware's API guards.
        # Apply the same cookie terms and configured email-verification rules
        # before rendering consent or approving a grant.
        if auth.accepted_tos is False:
            raise HTTPException(403, 'Terms of service acceptance is required')
        if REQUIRE_VERIFIED_EMAILS and not auth.email_verified:
            raise HTTPException(403, 'Email verification is required')
        org_id = await auth.get_effective_org_id()
        if org_id is None:
            raise HTTPException(403, 'Organization access is required')
        if not await feature_enabled(user_id, str(org_id), client_id):
            raise HTTPException(
                403, 'Connecting external tools is not enabled for this organization'
            )
        return user_id, str(org_id)

    @router.get(CONSENT_PATH)
    async def consent_page(
        request: Request, handle: str = Query(alias='request')
    ) -> Response:
        pending = await provider.consent_request(handle)
        if pending is None:
            raise HTTPException(400, 'Authorization request expired')
        try:
            user_id, org_id = await principal(request, pending['client_id'])
        except NoCredentialsError:
            return RedirectResponse(
                '/login?'
                + urlencode(
                    {'returnTo': f'{CONSENT_PATH}?{urlencode({"request": handle})}'}
                )
            )
        csrf = secrets.token_urlsafe(32)
        await provider.redis.set(
            f'external-mcp-oauth:csrf:{handle}:{user_id}', csrf, ex=CODE_TTL
        )
        redirect = urlsplit(pending['redirect_uri'])
        # A personal workspace shares its owner's id (see routes/external_agents).
        is_personal = org_id == user_id
        form = render_consent_page(
            provider.clients[pending['client_id']].name,
            redirect.netloc,
            handle,
            csrf,
            can_write=WRITE_SCOPE in granted_scopes(pending),
            consent_path=CONSENT_PATH,
            org_name=None if is_personal else await _org_name(org_id),
            is_personal_workspace=is_personal,
        )
        return HTMLResponse(
            form,
            headers={
                'Cache-Control': 'no-store',
                'Referrer-Policy': 'no-referrer',
                # The POST terminates on an OpenHands handoff document. The
                # client callback is then a separate navigation, not a redirect
                # chain governed by this form's CSP.
                'Content-Security-Policy': (
                    f"default-src 'none'; style-src 'sha256-{CONSENT_STYLE_HASH}'; "
                    "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
                ),
            },
        )

    @router.post(CONSENT_PATH)
    async def submit_consent(
        request: Request,
        handle: str = Form(...),
        csrf: str = Form(...),
        decision: str = Form(...),
    ) -> HTMLResponse:
        pending = await provider.consent_request(handle)
        user_id, org_id = await principal(
            request, pending['client_id'] if pending else None
        )
        expected = await provider.redis.getdel(
            f'external-mcp-oauth:csrf:{handle}:{user_id}'
        )
        if expected is None or not secrets.compare_digest(expected, csrf.encode()):
            raise HTTPException(403, 'Invalid consent request')
        if decision == 'deny':
            destination = await provider.deny(handle)
        elif decision == 'allow':
            destination = await provider.approve(handle, user_id, org_id)
        else:
            raise HTTPException(400, 'Invalid decision')
        if destination is None:
            raise HTTPException(400, 'Authorization request expired')
        if decision == 'allow' and pending:
            await record_audit_event(
                request,
                user_id=user_id,
                org_id=UUID(org_id),
                action=EXTERNAL_AGENT_GRANT_CREATED,
                category=CATEGORY_EXTERNAL_AGENT,
                target_type=TARGET_EXTERNAL_AGENT_GRANT,
                target_id=None,
                target_name=pending['client_id'],
                metadata={'scopes': granted_scopes(pending)},
            )
        page = (
            render_denied_handoff(
                destination, provider.clients[pending['client_id']].name
            )
            if decision == 'deny' and pending
            else render_callback_handoff(destination)
        )
        return HTMLResponse(
            page,
            headers={
                'Cache-Control': 'no-store',
                'Referrer-Policy': 'no-referrer',
                'Content-Security-Policy': (
                    f"default-src 'none'; style-src 'sha256-{CONSENT_STYLE_HASH}'; "
                    "base-uri 'none'; frame-ancestors 'none'; form-action 'none'"
                ),
            },
        )

    return router
