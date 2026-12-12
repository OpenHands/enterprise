from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

BUDGET_LOCK_NAMESPACE = 178


async def lock_team_budget(session: AsyncSession, team_id: str) -> None:
    """Hold the team's credit-cap lock until the session's transaction ends."""
    await session.execute(
        text('SELECT pg_advisory_xact_lock(:namespace, hashtext(:team_id))'),
        {'namespace': BUDGET_LOCK_NAMESPACE, 'team_id': team_id},
    )
