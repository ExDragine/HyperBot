"""Create a private, one-pair mTLS trust domain for an ACP deployment."""

import argparse
import ipaddress
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def issue(root: Path, hostname: str):
    root.mkdir(parents=True, exist_ok=False)
    now = datetime.now(UTC)
    authority = ec.generate_private_key(ec.SECP256R1())

    def name(value):
        return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, value)])

    def certificate(subject, public_key):
        return (
            x509.CertificateBuilder().subject_name(name(subject)).issuer_name(name("HyperBot ACP"))
            .public_key(public_key).serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=365))
        )

    ca = certificate("HyperBot ACP", authority.public_key()).add_extension(
        x509.BasicConstraints(ca=True, path_length=0), critical=True,
    ).add_extension(
        x509.KeyUsage(False, False, False, False, False, True, True, False, False), critical=True,
    ).add_extension(x509.SubjectKeyIdentifier.from_public_key(authority.public_key()), critical=False)
    ca_cert = ca.sign(authority, hashes.SHA256()).public_bytes(serialization.Encoding.PEM)
    for role, usage in (("bot", ExtendedKeyUsageOID.CLIENT_AUTH), ("harness", ExtendedKeyUsageOID.SERVER_AUTH)):
        directory = root / role
        directory.mkdir(mode=0o700)
        key = ec.generate_private_key(ec.SECP256R1())
        cert = certificate(role, key.public_key()).add_extension(
            x509.BasicConstraints(ca=False, path_length=None), critical=True,
        ).add_extension(x509.ExtendedKeyUsage([usage]), critical=False).add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(authority.public_key()), critical=False,
        )
        if role == "harness":
            try:
                identity = x509.IPAddress(ipaddress.ip_address(hostname))
            except ValueError:
                identity = x509.DNSName(hostname)
            cert = cert.add_extension(x509.SubjectAlternativeName([identity]), critical=False)
        signed = cert.sign(authority, hashes.SHA256())
        (directory / "ca.pem").write_bytes(ca_cert)
        (directory / f"{role}.pem").write_bytes(signed.public_bytes(serialization.Encoding.PEM))
        fd = os.open(directory / f"{role}.key", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
            ))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--hostname", default="harness")
    args = parser.parse_args()
    issue(args.directory, args.hostname)
