"""What a finding may contain and how findings are ordered (``server.cyber.findings``)."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from server.cyber.findings import (
    MASK,
    InvalidFinding,
    clean_finding,
    mask_secrets,
    report_markdown,
    sort_findings,
)

NOW = datetime(2027, 1, 2, 9, 41, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ('text', 'hidden'),
    [
        ('DB_PASSWORD=example-password-1', 'example-password-1'),
        ('PAYMENT_API_KEY: "example-key-000000"', 'example-key-000000'),
        ('Authorization: Bearer example.bearer.token-1', 'example.bearer.token-1'),
        ('postgres://admin:example-pass@db.internal/app', 'admin:example-pass'),
        ('Set-Cookie: session=abc123example; Path=/', 'abc123example'),
        (
            'key: -----BEGIN RSA PRIVATE KEY-----\nMIIexample\n-----END RSA PRIVATE KEY-----',
            'MIIexample',
        ),
    ],
)
def test_a_value_that_looks_like_a_secret_is_hidden(text, hidden):
    # Act
    masked = mask_secrets(text)

    # Assert
    assert hidden not in masked
    assert MASK in masked


def test_what_is_not_a_secret_stays_readable():
    # Arrange
    text = 'GET /.env  ->  200 OK  (312 bytes)\nDB_HOST=db.internal'

    # Act
    masked = mask_secrets(text)

    # Assert
    assert masked == text


def test_a_finding_is_stored_with_its_secrets_hidden():
    # Act
    finding = clean_finding(
        title=' Environment file is publicly readable ',
        severity='Critical',
        confidence='confirmed',
        location='https://app.example.com/.env',
        summary='Anyone can download a settings file.',
        evidence='DB_HOST=db.internal\nDB_PASSWORD=example-password-1',
    )

    # Assert
    assert finding['title'] == 'Environment file is publicly readable'
    assert finding['severity'] == 'critical'
    assert 'example-password-1' not in finding['evidence']
    assert 'DB_HOST=db.internal' in finding['evidence']


@pytest.mark.parametrize(
    'change',
    [{'severity': 'catastrophic'}, {'confidence': 'maybe'}, {'title': '  '}],
)
def test_a_finding_without_a_known_severity_confidence_or_a_title_is_refused(change):
    # Arrange
    fields = {
        'title': 'Backup folder lists its files',
        'severity': 'high',
        'confidence': 'confirmed',
        'location': 'https://app.example.com/backups/',
        'summary': 'The folder shows every file in it.',
        **change,
    }

    # Act
    with pytest.raises(InvalidFinding):
        clean_finding(**fields)


def _finding(title, severity, confidence, minutes=0, status='open'):
    return SimpleNamespace(
        title=title,
        severity=severity,
        confidence=confidence,
        created_at=NOW + timedelta(minutes=minutes),
        status=status,
        location='https://app.example.com/',
        summary=f'{title}.',
        evidence='',
        impact='',
        remediation='',
        confidence_note='',
    )


def test_findings_are_listed_most_serious_first_then_most_certain():
    # Arrange
    findings = [
        _finding('Old TLS versions', 'low', 'confirmed'),
        _finding('Admin page opens', 'high', 'likely', minutes=1),
        _finding('Environment file', 'critical', 'confirmed', minutes=2),
        _finding('Backup folder', 'high', 'confirmed', minutes=3),
    ]

    # Act
    ordered = [finding.title for finding in sort_findings(findings)]

    # Assert
    assert ordered == [
        'Environment file',
        'Backup folder',
        'Admin page opens',
        'Old TLS versions',
    ]


def test_the_report_lists_open_findings_in_order_and_leaves_dismissed_ones_out():
    # Arrange
    run = SimpleNamespace(
        hostname='app.example.com', started_at=NOW, created_at=NOW, status='finished'
    )
    findings = [
        _finding('Old TLS versions', 'low', 'confirmed'),
        _finding('Environment file', 'critical', 'confirmed'),
        _finding('Server version shown', 'info', 'confirmed', status='dismissed'),
    ]

    # Act
    report = report_markdown(run, findings)

    # Assert
    assert report.startswith('# Security test of app.example.com')
    assert report.index('## 1. Environment file') < report.index(
        '## 2. Old TLS versions'
    )
    assert 'Server version shown' not in report
