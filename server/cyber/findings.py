"""Findings of a security test: what is accepted, how it is ordered and shown.

Findings are sensitive. They are stored for their organization only, they are
never written to a log, and values that look like secrets are masked before a
finding is stored. Every text of a finding came from a site that was tested,
through an agent: it is shown as plain text and never followed.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

from storage.cyber import CyberFinding, CyberRun

SEVERITIES = ('critical', 'high', 'medium', 'low', 'info')
CONFIDENCES = ('confirmed', 'likely', 'needs_review')
PHASES = ('discover', 'check', 'report')

MAX_TITLE = 200
MAX_LOCATION = 500
MAX_TEXT = 4000
MAX_FINDINGS_PER_RUN = 200

MASK = '••••••••'

# A name that says its value is a secret, then the value.
_NAMED_SECRET = re.compile(
    r'(?i)(?P<name>[\w.-]*(?:passw(?:or)?d|passwd|pwd|secret|token|api[_-]?key|'
    r'access[_-]?key|private[_-]?key|credential|authorization|session|cookie)'
    r'[\w.-]*)'
    r'(?P<separator>"?\s*[:=]\s*"?)'
    r'(?P<value>[^\s"\',;&]+)'
)
# Values that are secrets whatever their name.
_SECRET_VALUES = (
    # A private key block.
    re.compile(
        r'-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----'
    ),
    # A JSON web token.
    re.compile(r'\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}\b'),
    # Credentials inside a URL: scheme://user:password@host.
    re.compile(r'(?<=://)[^\s/:@]+:[^\s/@]+(?=@)'),
    # An Authorization header's credential.
    re.compile(r'(?i)(?<=\bbearer )[\w.~+/=-]{8,}|(?<=\bbasic )[\w+/=]{8,}'),
    # Long keys of well-known shapes.
    re.compile(r'\b(?:AKIA|ASIA)[0-9A-Z]{16}\b'),
    re.compile(r'\b(?:gh[pousr]|glpat|xox[baprs]|sk|pk|rk)[-_][\w-]{16,}\b'),
)


def mask_secrets(text: str) -> str:
    """Replace values that look like secrets with dots. The names stay."""
    for pattern in _SECRET_VALUES:
        text = pattern.sub(MASK, text)
    return _NAMED_SECRET.sub(
        lambda match: f'{match["name"]}{match["separator"]}{MASK}', text
    )


class InvalidFinding(ValueError):
    """A finding that cannot be stored as it was given."""


def clean_finding(
    *,
    title: str,
    severity: str,
    confidence: str,
    location: str,
    summary: str,
    evidence: str = '',
    impact: str = '',
    remediation: str = '',
    confidence_note: str = '',
) -> dict[str, str]:
    """The fields of a finding as they are stored: checked, cut, and masked."""
    severity, confidence = severity.strip().lower(), confidence.strip().lower()
    if severity not in SEVERITIES:
        raise InvalidFinding(f'severity must be one of: {", ".join(SEVERITIES)}')
    if confidence not in CONFIDENCES:
        raise InvalidFinding(f'confidence must be one of: {", ".join(CONFIDENCES)}')
    if not title.strip() or not location.strip() or not summary.strip():
        raise InvalidFinding('title, location and summary are required')

    def text(value: str, limit: int) -> str:
        return mask_secrets(value.strip())[:limit]

    return {
        'title': text(title, MAX_TITLE),
        'severity': severity,
        'confidence': confidence,
        'location': text(location, MAX_LOCATION),
        'summary': text(summary, MAX_TEXT),
        'evidence': text(evidence, MAX_TEXT),
        'impact': text(impact, MAX_TEXT),
        'remediation': text(remediation, MAX_TEXT),
        'confidence_note': text(confidence_note, MAX_TEXT),
    }


def sort_findings(findings: Iterable[CyberFinding]) -> list[CyberFinding]:
    """Most serious first, then the most certain, then the oldest."""
    return sorted(
        findings,
        key=lambda finding: (
            SEVERITIES.index(finding.severity),
            CONFIDENCES.index(finding.confidence),
            finding.created_at,
        ),
    )


_SEVERITY_LABELS = {
    'critical': 'Critical',
    'high': 'High',
    'medium': 'Medium',
    'low': 'Low',
    'info': 'Note',
}
_CONFIDENCE_LABELS = {
    'confirmed': 'Confirmed',
    'likely': 'Likely',
    'needs_review': 'Needs review',
}


def report_markdown(run: CyberRun, findings: Iterable[CyberFinding]) -> str:
    """The findings of one security test as a Markdown report."""
    ordered = sort_findings(
        finding for finding in findings if finding.status != 'dismissed'
    )
    started = run.started_at or run.created_at
    lines = [
        f'# Security test of {run.hostname}',
        '',
        f'- Started: {started:%Y-%m-%d %H:%M} UTC',
        f'- Status: {run.status}',
        f'- Findings: {len(ordered)}',
        '',
        'This was a read-only test of one hostname. A test that finds nothing '
        'does not prove that a site is secure.',
    ]
    for number, finding in enumerate(ordered, start=1):
        lines += [
            '',
            f'## {number}. {finding.title}',
            '',
            f'- Severity: {_SEVERITY_LABELS[finding.severity]}',
            f'- How sure: {_CONFIDENCE_LABELS[finding.confidence]}',
            f'- Where: {finding.location}',
            '',
            finding.summary,
        ]
        for heading, body in (
            ('Evidence', f'```\n{finding.evidence}\n```' if finding.evidence else ''),
            ('Why it matters', finding.impact),
            ('How to fix', finding.remediation),
            ('How sure', finding.confidence_note),
        ):
            if body:
                lines += ['', f'### {heading}', '', body]
    return '\n'.join(lines) + '\n'
