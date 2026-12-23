"""Self-signed TLS 1.2 certificate generation via CommandRunner."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Sequence

from netlab.config.models import preserve_sudo_owner
from netlab.runner import CommandRunner, DryRunRunner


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


def ensure_tls_certificate(
    cert_dir: Path,
    runner: CommandRunner,
    *,
    server_ip: str = "10.10.0.10",
    extra_ips: Sequence[str] = (),
    dns_domain: str = "netlab.test",
    dns_hosts: Sequence[str] = ("acs", "prov", "file", "stun"),
    force: bool = False,
) -> tuple[Path, Path]:
    """Ensure server.crt and server.key exist and cover all requested SANs."""
    cert_path = cert_dir / "server.crt"
    key_path = cert_dir / "server.key"

    dns_sans = [f"{host}.{dns_domain}" for host in dns_hosts]
    ip_sans: list[str] = []
    for ip_val in (server_ip, *extra_ips, "127.0.0.1"):
        if ip_val and ip_val not in ip_sans:
            ip_sans.append(ip_val)

    if (
        not force
        and cert_path.is_file()
        and key_path.is_file()
        and _cert_covers_sans(cert_path, dns_sans, ip_sans, runner)
    ):
        return cert_path, key_path

    is_dry = isinstance(runner, DryRunRunner)
    if not is_dry:
        cert_dir.mkdir(parents=True, exist_ok=True)
        preserve_sudo_owner(cert_dir)

    san_items = [f"DNS:{dns_name}" for dns_name in dns_sans]
    san_items.extend(f"IP:{ip_val}" for ip_val in ip_sans)
    san = ",".join(san_items)

    runner.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key_path),
            "-out",
            str(cert_path),
            "-days",
            "3650",
            "-subj",
            f"/C=US/O=NetlabCWMP/OU=Verification/CN=*.{dns_domain}",
            "-addext",
            f"subjectAltName={san}",
        ],
        check=True,
    )

    if not is_dry:
        for file_path, mode in ((cert_path, 0o644), (key_path, 0o644)):
            if file_path.is_file():
                try:
                    os.chmod(file_path, mode)
                    preserve_sudo_owner(file_path)
                except OSError:
                    pass

    return cert_path, key_path
