import asyncio
import contextlib
import os
import warnings

from fastapi.routing import Mount

with warnings.catch_warnings():
    warnings.simplefilter('ignore')

from fastapi import (
    FastAPI,
    Request,
)
from fastapi.responses import JSONResponse

from openhands.app_server import v1_router
from openhands.app_server.config import get_app_lifespan_service
from openhands.app_server.integrations.service_types import AuthenticationError
from openhands.app_server.mcp.mcp_router import init_tavily_proxy, mcp_server
from openhands.app_server.middleware import (
    CacheControlMiddleware,
    InMemoryRateLimiter,
    LocalhostCORSMiddleware,
    RateLimitMiddleware,
    SecurityHeadersMiddleware,
)
from openhands.app_server.static import SPAStaticFiles
from openhands.app_server.status.status_router import router as health_router
from openhands.app_server.version import get_version

# Initialize the Tavily MCP proxy before creating the app
init_tavily_proxy()

mcp_app = mcp_server.http_app(path='/mcp', stateless_http=True)


def combine_lifespans(*lifespans):
    # Create a combined lifespan to manage multiple session managers
    @contextlib.asynccontextmanager
    async def combined_lifespan(app):
        async with contextlib.AsyncExitStack() as stack:
            for lifespan in lifespans:
                await stack.enter_async_context(lifespan(app))
            yield

    return combined_lifespan


@contextlib.asynccontextmanager
async def trajectory_ingress_lifespan(app: FastAPI):
    from sqlalchemy.exc import SQLAlchemyError

    from openhands.app_server.event_callback.trajectory_ingress_outbox import (
        has_trajectory_backlog,
        publish_ingress_outbox,
    )
    from openhands.app_server.event_callback.trajectory_lifecycle import (
        enrolled_conversations,
    )
    from openhands.app_server.event_callback.trajectory_router import (
        publish_ingress,
        publish_lifecycle_deletion,
    )

    async def publish_when_enrolled() -> None:
        while True:
            try:
                active = (
                    bool(enrolled_conversations()) or await has_trajectory_backlog()
                )
            except (SQLAlchemyError, OSError):
                active = False
            if active:
                await publish_ingress_outbox(
                    publish_ingress, publish_lifecycle_deletion
                )
            await asyncio.sleep(60)

    task = asyncio.create_task(publish_when_enrolled())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


lifespans = [
    mcp_app.lifespan,
    get_app_lifespan_service().lifespan,
    trajectory_ingress_lifespan,
]


app = FastAPI(
    title='OpenHands',
    description='OpenHands: Code Less, Make More',
    version=get_version(),
    lifespan=combine_lifespans(*lifespans),
    routes=[Mount(path='/mcp', app=mcp_app)],
)


@app.exception_handler(AuthenticationError)
async def authentication_error_handler(request: Request, exc: AuthenticationError):
    return JSONResponse(
        status_code=401,
        content=str(exc),
    )


app.include_router(v1_router.router)
app.include_router(health_router)

# Middleware and static file setup (merged from listen.py)
if os.getenv('SERVE_FRONTEND', 'true').lower() == 'true':
    # The Agent Canvas SPA is built into frontend/build/canvas (see
    # scripts/build-agent-canvas.sh) and mounted at /canvas. Cloud serves this
    # path from a separate service behind an ingress rule; locally there is no
    # ingress, so it is served from the same app. Must be mounted before the '/'
    # catch-all below.
    if os.path.isdir('./frontend/build/canvas'):
        app.mount(
            '/canvas',
            SPAStaticFiles(directory='./frontend/build/canvas', html=True),
            name='canvas',
        )
    if os.path.isdir('./frontend/build'):
        app.mount(
            '/', SPAStaticFiles(directory='./frontend/build', html=True), name='dist'
        )

app.add_middleware(LocalhostCORSMiddleware)
app.add_middleware(CacheControlMiddleware)
app.add_middleware(
    RateLimitMiddleware,
    rate_limiter=InMemoryRateLimiter(
        requests=int(
            os.getenv('RATE_LIMIT_APP_SERVER_PER_IP_REQUESTS_PER_SECOND', '10')
        ),
        seconds=1,
    ),
)
# OHE-2815: must be added last so the header is applied to every response,
# including the SPA static mount and the CSP report endpoint itself.
app.add_middleware(SecurityHeadersMiddleware)
