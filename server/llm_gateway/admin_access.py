"""Who may call the LLM gateway admin API (ADR D11 and open question 2).

An org owner or admin, signed in, or using an API key whose access level grants
``org:llm_gateway:admin``. Every other credential is refused, even an admin's:

* a full-access API key, because each sandbox holds its owner's
  (``OPENHANDS_API_KEY``, ``MCP_API_KEY``);
* a key with any other access level;
* a sandbox session key, or auth derived from a sandbox.

``POST /api/keys`` mints a key that grants ``org:llm_gateway:admin`` only for a
signed-in session, so a full-access key cannot obtain one either. So an agent can
never change the gateway or read member keys. Instance admins get no access here;
the deployment default is theirs.
"""

from fastapi import Depends, HTTPException, Request, status

from openhands.app_server.user_auth import get_user_auth
from openhands.app_server.user_auth.user_auth import AuthType, UserAuth
from server.auth.access_levels import LLM_GATEWAY_ADMIN, has_scope
from server.auth.authorization import Permission, require_permission


def _credential(user_auth: UserAuth) -> str | None:
    """How the caller signed in, for the audit trail, or None if it may not administer."""
    if user_auth.get_auth_type() == AuthType.COOKIE:
        return 'session'
    key_id = getattr(user_auth, 'api_key_id', None)
    level = getattr(user_auth, 'api_key_token_role', None)
    # has_scope treats a key with no level as full access, so check the level first.
    if key_id is not None and level is not None and has_scope(level, LLM_GATEWAY_ADMIN):
        return f'api-key:{key_id}'
    return None


async def require_llm_gateway_admin(
    request: Request,
    user_id: str = Depends(require_permission(Permission.MANAGE_LLM_GATEWAY)),
) -> str:
    """Route dependency for every gateway admin endpoint. Returns the actor to record."""
    credential = _credential(await get_user_auth(request))
    if credential is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                'The LLM gateway admin API needs a signed-in session or an API key '
                'with the org_admin access level'
            ),
        )
    return f'user:{user_id} via {credential}'
