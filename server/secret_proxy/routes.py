"""Route mounted only when SECRET_PROXY_ENABLED=true (see saas_server.py).

``POST /api/secret-proxy/api/v1/proxy/sync`` is the control-plane sync call of
an Iron Proxy in managed mode whose ``IRON_CONTROL_PLANE_URL`` is
``<app>/api/secret-proxy``. It is the only route that returns the value of a
proxy-delivered secret, and it accepts only the proxy's own bearer token."""

import hmac
from json import JSONDecodeError

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import JSONResponse

from server.secret_proxy.config import get_settings
from server.secret_proxy.service import sync_config

# The response carries secret values: no cache may store it.
NO_STORE = {'Cache-Control': 'no-store, private', 'Pragma': 'no-cache'}


def build_router() -> APIRouter:
    router = APIRouter(prefix='/api/secret-proxy', include_in_schema=False)

    @router.post('/api/v1/proxy/sync')
    async def sync(request: Request) -> JSONResponse:
        settings = get_settings()
        presented = request.headers.get('Authorization') or ''
        if settings is None or not hmac.compare_digest(
            presented.encode(), f'Bearer {settings.control_token}'.encode()
        ):
            raise HTTPException(status.HTTP_401_UNAUTHORIZED)
        try:
            body = await request.json()
        except JSONDecodeError:
            body = None
        known_hash = body.get('config_hash') if isinstance(body, dict) else None

        config = await sync_config()
        # The proxy already applied this config: confirm the hash only.
        if known_hash == config['config_hash']:
            config = {'config_hash': config['config_hash']}
        return JSONResponse(config, headers=NO_STORE)

    return router
