"""A real ``JwtService`` for tests, keyed by the ``JWT_SECRET`` the root conftest sets."""

from pathlib import Path

from openhands.app_server.services.jwt_service import JwtService
from openhands.app_server.utils.encryption_key import get_default_encryption_keys


def make_jwt_service() -> JwtService:
    return JwtService(keys=get_default_encryption_keys(Path('/nonexistent')))
