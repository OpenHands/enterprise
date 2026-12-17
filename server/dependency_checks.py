import asyncio

from sqlalchemy.sql import text

from storage.database import a_session_maker
from storage.redis import get_redis_client


async def check_database() -> None:
    async with a_session_maker() as session:
        await session.execute(text('SELECT 1'))


async def check_redis() -> None:
    await asyncio.to_thread(get_redis_client().ping)
