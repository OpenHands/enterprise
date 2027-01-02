"""``GET /api/v1/flavors``: the flavors the signed-in caller may open."""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from server.flavors.registry import FLAVORS
from server.routes.flavors import list_flavors


async def test_list_flavors_returns_the_flavors_enabled_for_the_caller():
    # Arrange
    org_id = uuid4()
    user_auth = MagicMock()
    user_auth.get_user_email = AsyncMock(return_value='sam@example.com')

    # Act
    with (
        patch('server.routes.flavors.get_user_auth', AsyncMock(return_value=user_auth)),
        patch(
            'server.routes.flavors.enabled_flavors',
            AsyncMock(return_value=[FLAVORS['code'], FLAVORS['finance']]),
        ) as enabled,
    ):
        result = await list_flavors(
            request=MagicMock(), user_id='user-1', org_id=org_id
        )

    # Assert
    assert [item.id for item in result.items] == ['code', 'finance']
    enabled.assert_awaited_once_with(
        user_id='user-1', org_id=str(org_id), email='sam@example.com'
    )
