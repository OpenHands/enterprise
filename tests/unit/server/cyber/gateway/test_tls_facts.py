"""What the gateway reports about a certificate (``server.cyber.gateway.tls_facts``)."""

from datetime import datetime, timedelta, timezone

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from server.cyber.gateway.tls_facts import describe_certificate

NOW = datetime(2027, 1, 2, tzinfo=timezone.utc)


def _self_signed(hostname: str, *, valid_days: int) -> bytes:
    """A made-up certificate, created for this test only."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, hostname)])
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(NOW - timedelta(days=30))
        .not_valid_after(NOW + timedelta(days=valid_days))
        .add_extension(
            x509.SubjectAlternativeName([x509.DNSName(hostname)]), critical=False
        )
        .sign(key, hashes.SHA256())
    )
    return certificate.public_bytes(serialization.Encoding.DER)


def test_a_certificate_is_described_in_the_terms_an_owner_needs():
    # Arrange
    der = _self_signed('app.example.com', valid_days=12)

    # Act
    facts = describe_certificate(der, NOW)

    # Assert
    assert facts['names'] == ['app.example.com']
    assert facts['days_left'] == 12
    assert facts['self_signed'] is True
    assert facts['key'] == 'EC secp256r1'
    assert facts['signature'] == 'sha256'
