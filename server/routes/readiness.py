from fastapi import APIRouter, HTTPException, status

from openhands.app_server.utils.logger import openhands_logger as logger
from server import dependency_checks

readiness_router = APIRouter()


@readiness_router.get('/ready')
async def is_ready():
    try:
        await dependency_checks.check_database()
    except Exception as e:
        logger.exception('Database check failed', stack_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f'Database is not accessible: {str(e)}',
        ) from e

    try:
        await dependency_checks.check_redis()
    except Exception as e:
        logger.exception('Redis check failed', stack_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f'Redis cache is not accessible: {str(e)}',
        ) from e

    return 'OK'
