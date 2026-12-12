from fastapi import APIRouter

from openhands.app_server.app_conversation import app_conversation_router
from openhands.app_server.config_api.config_router import router as config_router
from openhands.app_server.epic_poem_router import router as epic_poem_router
from openhands.app_server.event import event_router
from openhands.app_server.event_callback import (
    trajectory_router,
    webhook_router,
)

try:
    from openhands.app_server.event_callback.child_conversation_router import (
        router as child_conversation_router,
    )
except ImportError:
    # The pinned openhands-sdk predates the child-launch contract; the
    # launcher route is left out until the pin moves.
    child_conversation_router = None  # type: ignore[assignment]
from openhands.app_server.git.git_router import router as git_router
from openhands.app_server.mcp.mcp_oauth_router import (
    callback_router as mcp_oauth_callback_router,
)
from openhands.app_server.mcp.mcp_oauth_router import (
    router as mcp_oauth_router,
)
from openhands.app_server.mcp.mcp_test_router import router as mcp_test_router
from openhands.app_server.mcp.mcp_tool_call_router import (
    router as mcp_tool_call_router,
)
from openhands.app_server.pending_messages.pending_message_router import (
    router as pending_message_router,
)
from openhands.app_server.sandbox import sandbox_router, sandbox_spec_router
from openhands.app_server.secrets.secrets_router import (
    router as secrets_router,
)
from openhands.app_server.settings.settings_router import (
    router as settings_router,
)
from openhands.app_server.status import release_router
from openhands.app_server.user import skills_router, user_router
from openhands.app_server.web_client import web_client_router

# Include routers
router = APIRouter(prefix='/api/v1')
router.include_router(event_router.router)
router.include_router(app_conversation_router.router)
router.include_router(pending_message_router)
router.include_router(sandbox_router.router)
router.include_router(sandbox_spec_router.router)
router.include_router(settings_router)
router.include_router(secrets_router)
router.include_router(release_router.router)
router.include_router(user_router.router)
router.include_router(skills_router.router)
router.include_router(webhook_router.router)
router.include_router(trajectory_router.router)
if child_conversation_router is not None:
    router.include_router(child_conversation_router)
router.include_router(web_client_router.router)
router.include_router(git_router)
router.include_router(mcp_test_router)
router.include_router(mcp_tool_call_router)
router.include_router(mcp_oauth_router)
router.include_router(mcp_oauth_callback_router)
router.include_router(config_router)
router.include_router(epic_poem_router)
