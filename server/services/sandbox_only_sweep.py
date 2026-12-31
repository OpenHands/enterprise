"""Restricts users who have used up their personal credits to sandbox-only keys.

Only a Stripe payment lifts the restriction (``server/routes/billing.py``).
"""

from sqlalchemy import select

from server.logger import logger
from storage.database import a_session_maker
from storage.lite_llm_manager import (
    LiteLlmManager,
    _is_billing_enabled,
    is_litellm_enabled,
)
from storage.user import User


def _is_exhausted(team: dict) -> bool:
    max_budget = team.get('max_budget')
    return max_budget is not None and (team.get('spend') or 0) >= max_budget


async def flag_exhausted_personal_workspaces() -> None:
    if not await is_litellm_enabled() or not await _is_billing_enabled():
        return

    exhausted = {
        team['team_id']
        for team in await LiteLlmManager.list_teams()
        if _is_exhausted(team)
    }
    async with a_session_maker() as session:
        # A personal workspace's team id is its user's id.
        result = await session.execute(select(User.id))
        user_ids = exhausted & {str(user_id) for user_id in result.scalars()}

    for user_id in sorted(user_ids):
        try:
            if not await LiteLlmManager.set_sandbox_only(user_id, True):
                continue
            # A payment may have landed since the team was listed. It raises the
            # budget before clearing the flag, so reading the budget after setting
            # the flag cannot leave a paying user restricted.
            team = await LiteLlmManager.get_team(user_id)
            if not _is_exhausted(team['team_info']):
                await LiteLlmManager.set_sandbox_only(user_id, False)
        except Exception:
            logger.exception(
                'flag_exhausted_personal_workspace_failed',
                extra={'user_id': user_id},
            )
