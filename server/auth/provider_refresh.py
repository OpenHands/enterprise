"""Failure handling for git OAuth token exchanges (not browser login)."""

import asyncio
import random
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any
from urllib.parse import parse_qs

import httpx

from server.auth.auth_error import TokenRefreshError


class RefreshTokenRejectedError(ValueError):
    """The provider explicitly rejected the refresh grant."""


class ProviderRefreshUnavailable(TokenRefreshError):
    """A linked provider could not refresh its credentials."""


UNAVAILABLE_MESSAGE = 'Git provider token refresh is temporarily unavailable.'
RECONNECT_MESSAGE = 'Git provider must be reconnected.'


def refresh_error_code(response: httpx.Response) -> str | None:
    try:
        if 'application/json' in response.headers.get('content-type', ''):
            body = response.json()
            code = body.get('error') if isinstance(body, dict) else None
        else:
            code = parse_qs(response.text).get('error', [None])[0]
    except ValueError:
        return None
    return code if isinstance(code, str) else None


def _retry_delay(response: httpx.Response) -> float | None:
    retry_after = response.headers.get('Retry-After')
    if retry_after is None:
        return random.uniform(0.25, 0.5)
    try:
        delay = int(retry_after)
    except ValueError:
        try:
            when = parsedate_to_datetime(retry_after)
            if when.tzinfo is None:
                return None
            delay = (when - datetime.now(timezone.utc)).total_seconds()
        except (TypeError, ValueError, OverflowError):
            return None
    # Don't hold the database refresh lock through a long provider cooldown.
    return max(0, delay) if delay <= 1 else None


async def post_git_token_refresh(
    client: httpx.AsyncClient, url: str, **kwargs: Any
) -> httpx.Response:
    """Retry one explicit 503; never replay an exchange after a lost response."""
    try:
        response = await client.post(url, **kwargs)
        if response.status_code == 503:
            delay = _retry_delay(response)
            if delay is not None:
                await asyncio.sleep(delay)
                response = await client.post(url, **kwargs)
    except httpx.RequestError as exc:
        raise ProviderRefreshUnavailable(UNAVAILABLE_MESSAGE) from exc

    if response.status_code == 429 or response.status_code >= 500:
        raise ProviderRefreshUnavailable(UNAVAILABLE_MESSAGE)
    if refresh_error_code(response) in {'invalid_grant', 'bad_refresh_token'}:
        raise RefreshTokenRejectedError(RECONNECT_MESSAGE)
    return response
