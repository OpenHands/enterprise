"""Which hostnames can be added for verification (``server.cyber.safety.hostnames``)."""

import pytest

from server.cyber.safety.hostnames import InvalidHostname, normalize_hostname


@pytest.mark.parametrize(
    ('entered', 'hostname'),
    [
        ('app.example.com', 'app.example.com'),
        ('  App.Example.COM. ', 'app.example.com'),
        ('xn--bcher-kva.example', 'xn--bcher-kva.example'),
    ],
)
def test_a_hostname_is_kept_exactly_in_lower_case(entered, hostname):
    # Act
    result = normalize_hostname(entered)

    # Assert
    assert result == hostname


@pytest.mark.parametrize(
    'entered',
    [
        '',
        'https://app.example.com',
        'app.example.com/login',
        'app.example.com:8443',
        '*.example.com',
        'localhost',
        '192.0.2.10',
        'app_1.example.com',
        '-app.example.com',
        'bücher.example',
        f'{"a" * 64}.example.com',
        f'{"a." * 127}example',
    ],
)
def test_anything_but_one_exact_hostname_is_refused(entered):
    # Act
    with pytest.raises(InvalidHostname):
        normalize_hostname(entered)
