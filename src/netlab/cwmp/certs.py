"""Private-CA-signed TLS 1.2/1.3 certificate generation via CommandRunner."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Sequence

from netlab.config.models import preserve_sudo_owner
from netlab.runner import CommandRunner, DryRunRunner

DEFAULT_CA_CN = "Netlab CWMP Lab CA"
DEFAULT_CA_DAYS = 3650
DEFAULT_SERVER_DAYS = 180


def _chmod_preserve(path: Path, mode: int) -> None:
    if not path.is_file():
        return
    try:
        os.chmod(path, mode)
        preserve_sudo_owner(path)
    except OSError:
        pass


def _cert_covers_sans(
    cert_path: Path,
    dns_sans: Sequence[str],
    ip_sans: Sequence[str],
    runner: CommandRunner,
) -> bool:
    """Return False when an existing certificate is missing any required SAN entry."""
    if isinstance(runner, DryRunRunner):
        return True
    result = runner.run(
        ["openssl", "x509", "-in", str(cert_path), "-noout", "-ext", "subjectAltName"],
        check=False,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return True
    san_text = result.stdout
    for dns_name in dns_sans:
        if f"DNS:{dns_name}" not in san_text:
            return False
    for ip_val in ip_sans:
        if f"IP Address:{ip_val}" not in san_text:
            return False
    return True


def _cert_verifies_against_ca(
    cert_path: Path,
    ca_cert_path: Path,
    runner: CommandRunner,
) -> bool:
    """Return True when server cert validates against the local Private CA."""
    if isinstance(runner, DryRunRunner):
        return True
    result = runner.run(
        ["openssl", "verify", "-CAfile", str(ca_cert_path), str(cert_path)],
        check=False,
    )
    return result.returncode == 0


def ensure_tls_certificate(
    cert_dir: Path,
    runner: CommandRunner,
    *,
    server_ip: str = "10.10.0.10",
    extra_ips: Sequence[str] = (),
    dns_domain: str = "netlab.test",
    dns_hosts: Sequence[str] = ("acs", "prov", "file", "stun"),
    ca_cn: str = DEFAULT_CA_CN,
    ca_days: int = DEFAULT_CA_DAYS,
    server_days: int = DEFAULT_SERVER_DAYS,
    force: bool = False,
) -> tuple[Path, Path]:
    """Ensure a local Private CA and CA-signed server.crt/server.key exist.

    Workflow:
      1. Generate Private CA (ca.key, ca.crt) if missing or forced.
      2. Generate server private key (server.key) and CSR (server.csr).
      3. Write X.509 v3 extensions file (server.ext) with CA:FALSE, serverAuth, and SANs.
      4. Sign server.crt with ca.crt/ca.key using server.ext (creates ca.srl).

    Existing ca.crt/ca.key are reused when rotating server.crt for new SANs so
    DUTs trusting ca.crt do not require re-uploading their trust anchor.
    """
    ca_key_path = cert_dir / "ca.key"
    ca_cert_path = cert_dir / "ca.crt"
    ca_srl_path = cert_dir / "ca.srl"
    key_path = cert_dir / "server.key"
    csr_path = cert_dir / "server.csr"
    ext_path = cert_dir / "server.ext"
    cert_path = cert_dir / "server.crt"

    dns_sans = [f"{host}.{dns_domain}" for host in dns_hosts]
    ip_sans: list[str] = []
    for ip_val in (server_ip, *extra_ips, "127.0.0.1"):
        if ip_val and ip_val not in ip_sans:
            ip_sans.append(ip_val)

    ca_exists = ca_key_path.is_file() and ca_cert_path.is_file()
    server_exists = key_path.is_file() and cert_path.is_file()

    if (
        not force
        and ca_exists
        and server_exists
        and _cert_verifies_against_ca(cert_path, ca_cert_path, runner)
        and _cert_covers_sans(cert_path, dns_sans, ip_sans, runner)
    ):
        return cert_path, key_path

    is_dry = isinstance(runner, DryRunRunner)
    if not is_dry:
        cert_dir.mkdir(parents=True, exist_ok=True)
        preserve_sudo_owner(cert_dir)

    # Step 1: Generate Private CA (reuse existing CA on SAN-only server rotation).
    if force or not ca_exists:
        runner.run(
            ["openssl", "genrsa", "-out", str(ca_key_path), "2048"],
            check=True,
        )
        runner.run(
            [
                "openssl",
                "req",
                "-new",
                "-x509",
                "-key",
                str(ca_key_path),
                "-sha256",
                "-days",
                str(ca_days),
                "-out",
                str(ca_cert_path),
                "-subj",
                f"/CN={ca_cn}",
                "-addext",
                "basicConstraints=critical,CA:TRUE",
                "-addext",
                "keyUsage=critical,keyCertSign,cRLSign",
            ],
            check=True,
        )

    # Step 2: Generate server private key and CSR.
    runner.run(
        ["openssl", "genrsa", "-out", str(key_path), "2048"],
        check=True,
    )
    runner.run(
        [
            "openssl",
            "req",
            "-new",
            "-key",
            str(key_path),
            "-out",
            str(csr_path),
            "-subj",
            f"/CN=*.{dns_domain}",
        ],
        check=True,
    )

    # Step 3: Write X.509 v3 leaf extensions (CA:FALSE, serverAuth, SANs).
    san_items = [f"DNS:{dns_name}" for dns_name in dns_sans]
    san_items.extend(f"IP:{ip_val}" for ip_val in ip_sans)
    ext_content = "\n".join(
        [
            "basicConstraints=critical,CA:FALSE",
            "keyUsage=critical,digitalSignature,keyEncipherment",
            "extendedKeyUsage=serverAuth",
            f"subjectAltName={','.join(san_items)}",
            "",
        ]
    )
    if not is_dry:
        ext_path.write_text(ext_content, encoding="utf-8")

    # Step 4: Sign server certificate with Private CA.
    runner.run(
        [
            "openssl",
            "x509",
            "-req",
            "-in",
            str(csr_path),
            "-CA",
            str(ca_cert_path),
            "-CAkey",
            str(ca_key_path),
            "-CAcreateserial",
            "-out",
            str(cert_path),
            "-days",
            str(server_days),
            "-sha256",
            "-extfile",
            str(ext_path),
        ],
        check=True,
    )

    if not is_dry:
        for private_path in (ca_key_path, key_path):
            _chmod_preserve(private_path, 0o600)
        for public_path in (ca_cert_path, cert_path, csr_path, ext_path, ca_srl_path):
            _chmod_preserve(public_path, 0o644)

    return cert_path, key_path
