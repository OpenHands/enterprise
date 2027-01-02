"""Proving control of a hostname with a DNS record (``server.cyber.safety.verification``)."""

import pytest

from server.cyber.safety.verification import (
    CheckOutcome,
    check_record,
    new_token,
    record_name,
    record_value,
)

TOKEN = '7f3c9a21d84e4b0fa6c2e95d1b7730aa'


class _Dns:
    """A stand-in for DNS: the TXT records it holds, or a failure to answer."""

    def __init__(self, records: dict[str, list[str]], failure: Exception | None = None):
        self.records = records
        self.failure = failure
        self.asked: list[str] = []

    async def txt(self, name: str) -> list[str]:
        self.asked.append(name)
        if self.failure:
            raise self.failure
        return self.records.get(name, [])


def test_the_record_to_add_names_the_exact_hostname():
    # Act
    name = record_name('shop.example.com')
    value = record_value(TOKEN)

    # Assert
    assert name == '_openhands-challenge.shop.example.com'
    assert value == f'openhands-verify={TOKEN}'


def test_each_domain_gets_its_own_unguessable_token():
    # Act
    first, second = new_token(), new_token()

    # Assert
    assert first != second
    assert len(first) == 32


@pytest.mark.asyncio
async def test_the_record_is_found_among_other_records_at_that_name():
    # Arrange
    dns = _Dns(
        {
            '_openhands-challenge.shop.example.com': [
                'v=spf1 -all',
                f' openhands-verify={TOKEN} ',
            ]
        }
    )

    # Act
    outcome = await check_record('shop.example.com', TOKEN, dns)

    # Assert
    assert outcome is CheckOutcome.FOUND
    assert dns.asked == ['_openhands-challenge.shop.example.com']


@pytest.mark.asyncio
@pytest.mark.parametrize(
    'records',
    [
        {},
        {'_openhands-challenge.shop.example.com': ['openhands-verify=another-token']},
        # The record of a parent domain or a sibling proves nothing about this one.
        {'_openhands-challenge.example.com': [f'openhands-verify={TOKEN}']},
        {'_openhands-challenge.app.example.com': [f'openhands-verify={TOKEN}']},
    ],
)
async def test_without_the_exact_record_the_hostname_is_not_verified(records):
    # Arrange
    dns = _Dns(records)

    # Act
    outcome = await check_record('shop.example.com', TOKEN, dns)

    # Assert
    assert outcome is CheckOutcome.NOT_FOUND


@pytest.mark.asyncio
async def test_a_lookup_that_fails_verifies_nothing():
    # Arrange
    dns = _Dns({}, failure=TimeoutError('no answer'))

    # Act
    outcome = await check_record('shop.example.com', TOKEN, dns)

    # Assert
    assert outcome is CheckOutcome.ERROR
