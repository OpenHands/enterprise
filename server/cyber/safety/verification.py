"""Proving control of a hostname with a DNS TXT record.

The user adds one record at ``_openhands-challenge.<hostname>`` whose value is
``openhands-verify=<token>``. The record proves control of that exact hostname
only. It is looked up again right before every security test, and a lookup
that gives no answer verifies nothing.
"""

from __future__ import annotations

import enum
import logging
import secrets
from datetime import timedelta
from typing import Protocol

logger = logging.getLogger(__name__)

CHALLENGE_LABEL = '_openhands-challenge'
VALUE_PREFIX = 'openhands-verify='

# A verification counts for this long after the last lookup that found the
# record. A security test looks the record up again anyway.
VERIFICATION_LIFETIME = timedelta(days=90)

_LOOKUP_SECONDS = 5.0


class CheckOutcome(enum.Enum):
    FOUND = 'found'
    NOT_FOUND = 'not_found'
    # DNS gave no usable answer. Treated like "not found" everywhere a
    # decision is made; kept apart so the user can be told to try again.
    ERROR = 'error'


class TxtResolver(Protocol):
    async def txt(self, name: str) -> list[str]:
        """The TXT records at ``name``; empty when it has none.

        Raises when no answer could be obtained.
        """
        ...


def new_token() -> str:
    return secrets.token_hex(16)


def record_name(hostname: str) -> str:
    return f'{CHALLENGE_LABEL}.{hostname}'


def record_value(token: str) -> str:
    return f'{VALUE_PREFIX}{token}'


async def check_record(
    hostname: str, token: str, resolver: TxtResolver
) -> CheckOutcome:
    """Look the hostname's record up now."""
    try:
        records = await resolver.txt(record_name(hostname))
    except Exception as error:
        # Only the kind of failure: the message would name the user's domain.
        logger.warning(
            'cyber:verification_lookup_failed',
            extra={'error': type(error).__name__},
        )
        return CheckOutcome.ERROR
    expected = record_value(token)
    if any(record.strip() == expected for record in records):
        return CheckOutcome.FOUND
    return CheckOutcome.NOT_FOUND


class DnsTxtResolver:
    """The real lookup, through the server's DNS resolver."""

    async def txt(self, name: str) -> list[str]:
        import dns.asyncresolver
        import dns.resolver

        resolver = dns.asyncresolver.Resolver()
        resolver.lifetime = _LOOKUP_SECONDS
        try:
            answer = await resolver.resolve(name, 'TXT', search=False)
        except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
            return []
        return [
            b''.join(record.strings).decode('utf-8', errors='replace')
            for record in answer
        ]
