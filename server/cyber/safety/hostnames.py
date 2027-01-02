"""The hostnames a security test can name.

Each hostname is verified on its own: the exact name, never a pattern, a
whole domain, or an address.
"""

from __future__ import annotations

import re

MAX_HOSTNAME_LENGTH = 253
_LABEL = re.compile(r'^(?!-)[a-z0-9-]{1,63}(?<!-)$')


class InvalidHostname(ValueError):
    """What was entered is not one exact hostname."""


def normalize_hostname(entered: str) -> str:
    """Return the hostname that was entered, in lower case.

    Raises:
        InvalidHostname: It is a URL, a pattern, an address, a single label,
            or not a valid DNS name. A name with other than ASCII letters must
            be entered in its ``xn--`` form.
    """
    hostname = entered.strip().lower().removesuffix('.')
    labels = hostname.split('.')
    if (
        len(hostname) > MAX_HOSTNAME_LENGTH
        or len(labels) < 2
        or not all(_LABEL.match(label) for label in labels)
        # A name that ends in a number is an address, not a hostname.
        or labels[-1].isdigit()
    ):
        raise InvalidHostname(
            'Enter one hostname, such as app.example.com, without https:// or a path.'
        )
    return hostname
