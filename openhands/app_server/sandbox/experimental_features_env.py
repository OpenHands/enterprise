"""The user's Experimental switches, handed to a sandbox's agent server.

A sandbox starts with empty agent-server settings, so the host passes the
switches in ``OH_RUNTIME_EXPERIMENTAL_FEATURES`` and the agent server picks the
tools of each conversation from them.
"""

import json

from openhands.agent_server.experimental_features import (
    RUNTIME_EXPERIMENTAL_FEATURES_ENV,
)
from openhands.app_server.user.user_context import UserContext


async def with_experimental_features_env(
    user_context: UserContext, extra_env: dict[str, str] | None
) -> dict[str, str]:
    """``extra_env`` plus the user's switches; an explicit entry wins."""
    user_info = await user_context.get_user_info()
    return {
        RUNTIME_EXPERIMENTAL_FEATURES_ENV: json.dumps(user_info.experimental_features),
        **(extra_env or {}),
    }
