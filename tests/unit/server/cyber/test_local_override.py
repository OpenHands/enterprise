"""The local-development stand-in for DNS verification (``server.cyber.safety.local_override``)."""

import pytest

from server.cyber.safety.local_override import (
    LocalOverrideRefused,
    local_test_hostnames,
    resolves_only_to_local_addresses,
)

SETTING = {'CYBER_LOCAL_TEST_HOSTNAMES': 'shop.test, Target.localhost'}


def test_it_is_off_unless_it_is_set():
    # Act
    names = local_test_hostnames({}, web_host='app.example.com')

    # Assert
    assert names == frozenset()


@pytest.mark.parametrize('web_host', ['localhost:3000', '127.0.0.1', 'app.localhost'])
def test_it_lists_the_local_test_names_when_the_app_itself_is_local(web_host):
    # Act
    names = local_test_hostnames(SETTING, web_host=web_host)

    # Assert
    assert names == frozenset({'shop.test', 'target.localhost'})


@pytest.mark.parametrize(
    'web_host', ['app.example.com', 'staging.example.com', 'localhost.example.com']
)
def test_a_server_at_a_real_address_refuses_the_setting(web_host):
    # Act
    with pytest.raises(LocalOverrideRefused):
        local_test_hostnames(SETTING, web_host=web_host)


@pytest.mark.parametrize('name', ['app.example.com', 'test', 'shop.test.example.com'])
def test_a_name_that_could_be_a_public_host_is_refused(name):
    # Act
    with pytest.raises(LocalOverrideRefused):
        local_test_hostnames(
            {'CYBER_LOCAL_TEST_HOSTNAMES': name}, web_host='localhost:3000'
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ('addresses', 'only_local'),
    [
        (['127.0.0.1'], True),
        (['172.18.0.5', '::1'], True),
        # One public address is enough to refuse.
        (['10.0.0.8', '203.0.113.7'], False),
        ([], False),
    ],
)
async def test_a_local_test_name_must_resolve_to_this_machine_or_a_private_network(
    addresses, only_local
):
    # Arrange
    async def resolve(hostname: str) -> list[str]:
        return addresses

    # Act
    result = await resolves_only_to_local_addresses('shop.test', resolve)

    # Assert
    assert result is only_local


@pytest.mark.asyncio
async def test_a_local_test_name_that_cannot_be_resolved_is_refused():
    # Arrange
    async def resolve(hostname: str) -> list[str]:
        raise OSError('name not known')

    # Act
    result = await resolves_only_to_local_addresses('shop.test', resolve)

    # Assert
    assert result is False
