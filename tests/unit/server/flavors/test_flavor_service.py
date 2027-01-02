"""Which flavors a caller may use (``server.flavors.service``)."""

from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException

from server.flavors import service as flavor_service

CALLER = {'user_id': 'user-1', 'org_id': 'org-1', 'email': 'sam@example.com'}


class _UserContext:
    async def get_user_id(self):
        return CALLER['user_id']

    async def get_effective_org_id(self):
        return CALLER['org_id']

    async def get_user_email(self):
        return CALLER['email']


@contextmanager
def _deployment(invited_flags=(), deployment_mode='cloud', lookup_error=None):
    """A deployment whose flags invite the caller to ``invited_flags``."""
    flags = MagicMock()
    flags.feature_flag_service.is_invited = AsyncMock(
        side_effect=lookup_error or (lambda key, **_: key in invited_flags)
    )
    with (
        patch.object(flavor_service, 'flags', flags),
        patch.object(flavor_service, 'DEPLOYMENT_MODE', deployment_mode),
    ):
        yield flags


async def test_enabled_flavors_lists_what_the_caller_is_invited_to():
    # Arrange
    with _deployment(invited_flags=('ENABLE_FLAVOR_CYBER',)) as flags:
        # Act
        flavors = await flavor_service.enabled_flavors(**CALLER)

    # Assert
    assert [flavor.id for flavor in flavors] == ['cyber']
    flags.feature_flag_service.is_invited.assert_any_await(
        'ENABLE_FLAVOR_CYBER', **CALLER
    )


async def test_enabled_flavors_is_empty_outside_the_cloud_deployment():
    # Arrange
    with _deployment(
        invited_flags=('ENABLE_FLAVOR_CYBER',), deployment_mode='self_hosted'
    ):
        # Act
        flavors = await flavor_service.enabled_flavors(**CALLER)

    # Assert
    assert flavors == []


async def test_enabled_flavors_is_empty_when_the_flags_cannot_be_read():
    # Arrange
    with _deployment(lookup_error=RuntimeError('database unavailable')):
        # Act
        flavors = await flavor_service.enabled_flavors(**CALLER)

    # Assert
    assert flavors == []


async def test_a_conversation_may_use_a_flavor_the_caller_is_invited_to():
    # Arrange
    with _deployment(invited_flags=('ENABLE_FLAVOR_FINANCE',)):
        # Act / Assert: no refusal
        await flavor_service.require_conversation_flavor('finance', _UserContext())


async def test_a_conversation_is_refused_a_flavor_the_caller_is_not_invited_to():
    # Arrange
    with _deployment(invited_flags=('ENABLE_FLAVOR_CYBER',)):
        # Act
        with pytest.raises(HTTPException) as refused:
            await flavor_service.require_conversation_flavor('finance', _UserContext())

    # Assert
    assert refused.value.status_code == 403


async def test_a_conversation_is_refused_every_flavor_outside_the_cloud_deployment():
    # Arrange
    with _deployment(
        invited_flags=('ENABLE_FLAVOR_FINANCE',), deployment_mode='self_hosted'
    ):
        # Act
        with pytest.raises(HTTPException) as refused:
            await flavor_service.require_conversation_flavor('finance', _UserContext())

    # Assert
    assert refused.value.status_code == 403


async def test_a_cyber_conversation_cannot_be_started_directly_even_when_invited():
    """A security test may only start against a verified target, and the flow
    that checks one does not exist yet."""
    # Arrange
    with _deployment(invited_flags=('ENABLE_FLAVOR_CYBER',)):
        # Act
        with pytest.raises(HTTPException) as refused:
            await flavor_service.require_conversation_flavor('cyber', _UserContext())

    # Assert
    assert refused.value.status_code == 403


@pytest.mark.parametrize('flavor', ['code', 'unknown'])
async def test_a_conversation_is_refused_a_name_that_is_not_a_conversation_flavor(
    flavor,
):
    """'code' is the plain app at another path; its conversations carry no flavor."""
    # Arrange
    with _deployment(invited_flags=('ENABLE_FLAVOR_CODE',)):
        # Act
        with pytest.raises(HTTPException) as refused:
            await flavor_service.require_conversation_flavor(flavor, _UserContext())

    # Assert
    assert refused.value.status_code == 400
