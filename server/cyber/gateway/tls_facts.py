"""What the tested site's TLS looks like, read by the gateway itself.

A security test's sandbox cannot look at the site's certificate: every HTTPS
connection it opens ends at the gateway. So the gateway makes a few TLS
handshakes with the site (no request is sent) and reports what it saw.
"""

from __future__ import annotations

import asyncio
import socket
import ssl
from datetime import datetime, timezone
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives.asymmetric import ec, rsa

_TIMEOUT_SECONDS = 8.0
_VERSIONS = {
    'TLS 1.0': ssl.TLSVersion.TLSv1,
    'TLS 1.1': ssl.TLSVersion.TLSv1_1,
    'TLS 1.2': ssl.TLSVersion.TLSv1_2,
    'TLS 1.3': ssl.TLSVersion.TLSv1_3,
}


def describe_certificate(der: bytes, now: datetime) -> dict[str, Any]:
    """The facts of a certificate that matter to the owner of a site."""
    certificate = x509.load_der_x509_certificate(der)
    try:
        names = certificate.extensions.get_extension_for_class(
            x509.SubjectAlternativeName
        ).value.get_values_for_type(x509.DNSName)
    except x509.ExtensionNotFound:
        names = []
    key = certificate.public_key()
    if isinstance(key, rsa.RSAPublicKey):
        key_text = f'RSA {key.key_size}'
    elif isinstance(key, ec.EllipticCurvePublicKey):
        key_text = f'EC {key.curve.name}'
    else:
        key_text = type(key).__name__
    expires = certificate.not_valid_after_utc
    return {
        'subject': certificate.subject.rfc4514_string(),
        'issuer': certificate.issuer.rfc4514_string(),
        'names': names,
        'valid_from': certificate.not_valid_before_utc.isoformat(),
        'valid_until': expires.isoformat(),
        'days_left': (expires - now).days,
        'self_signed': certificate.subject == certificate.issuer,
        'key': key_text,
        'signature': (
            certificate.signature_hash_algorithm.name
            if certificate.signature_hash_algorithm
            else None
        ),
    }


def _handshake(address: str, hostname: str, context: ssl.SSLContext) -> ssl.SSLSocket:
    raw = socket.create_connection((address, 443), timeout=_TIMEOUT_SECONDS)
    try:
        return context.wrap_socket(raw, server_hostname=hostname)
    except Exception:
        raw.close()
        raise


def _unverified(version: ssl.TLSVersion | None = None) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    if version is not None:
        # Old versions are only offered to see whether the site accepts them.
        context.set_ciphers('DEFAULT:@SECLEVEL=0')
        context.minimum_version = version
        context.maximum_version = version
    return context


def _read(address: str, hostname: str) -> dict[str, Any]:
    facts: dict[str, Any] = {'hostname': hostname}
    try:
        with _handshake(address, hostname, _unverified()) as connection:
            facts['negotiated_version'] = connection.version()
            cipher = connection.cipher()
            facts['negotiated_cipher'] = cipher[0] if cipher else None
            der = connection.getpeercert(binary_form=True)
        if der:
            facts['certificate'] = describe_certificate(der, datetime.now(timezone.utc))
    except (OSError, ssl.SSLError) as error:
        facts['error'] = type(error).__name__
        return facts

    try:
        with _handshake(address, hostname, ssl.create_default_context()):
            facts['trusted'] = True
    except ssl.SSLCertVerificationError as error:
        facts['trusted'] = False
        facts['trust_problem'] = error.verify_message
    except (OSError, ssl.SSLError) as error:
        facts['trusted'] = None
        facts['trust_problem'] = type(error).__name__

    accepted = []
    for name, version in _VERSIONS.items():
        try:
            with _handshake(address, hostname, _unverified(version)):
                accepted.append(name)
        except (OSError, ssl.SSLError, ValueError):
            continue
    facts['accepted_versions'] = accepted
    return facts


async def read_tls_facts(address: str, hostname: str) -> dict[str, Any]:
    """Handshake with ``hostname`` at ``address`` and report what was seen."""
    return await asyncio.to_thread(_read, address, hostname)
