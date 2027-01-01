"""Tests for reading the JIRA_DC_EMAIL_DOMAIN_ALIASES setting."""

import importlib

import pytest

from server.auth import constants


@pytest.mark.parametrize(
    ('value', 'expected'),
    [
        ('', {}),
        ('one.example.com=example.com', {'one.example.com': 'example.com'}),
        (
            ' @One.Example.com = @Example.com , two.example.com=example.com ',
            {'one.example.com': 'example.com', 'two.example.com': 'example.com'},
        ),
        ('one.example.com, =example.com, two.example.com=', {}),
    ],
    ids=[
        'empty',
        'one pair',
        'spaces, case and a leading @ are ignored',
        'incomplete pairs are skipped',
    ],
)
def test_alias_pairs_are_read_from_the_environment(monkeypatch, value, expected):
    try:
        with monkeypatch.context() as env:
            env.setenv('JIRA_DC_EMAIL_DOMAIN_ALIASES', value)
            importlib.reload(constants)
            aliases = constants.JIRA_DC_EMAIL_DOMAIN_ALIASES
    finally:
        importlib.reload(constants)

    assert aliases == expected
