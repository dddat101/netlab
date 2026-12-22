"""Live data-plane URL Filtering scenario (HTTP, HTTPS TLS SNI, DNS, Whitelist, Teardown)."""

from __future__ import annotations

import json
import socket
import ssl
import struct
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from netlab.config import LabConfig
from netlab.infra import TopologyState
from netlab.runner import CommandRunner, DryRunRunner, NetnsRunner, ProcessSupervisor

pytestmark = [pytest.mark.scenario, pytest.mark.url_filtering]

_HTTP_SERVER_SCRIPT = """
import http.server, socketserver, sys
host, port = sys.argv[1], int(sys.argv[2])
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = f"OK:{self.headers.get('Host','')}:{self.path}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass
class Reusable(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
with Reusable((host, port), Handler) as srv:
    srv.serve_forever()
"""

_TLS_SERVER_SCRIPT = """
import http.server, socketserver, ssl, sys
host, port, cert, key = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4]
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain(certfile=cert, keyfile=key)
class Handler(http.server.BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(3.0)
        self.request = ctx.wrap_socket(self.request, server_side=True)
        super().setup()
    def do_GET(self):
        body = f"TLS_OK:{self.headers.get('Host','')}:{self.path}".encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)
    def log_message(self, *args):
        pass
class Reusable(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True
    def handle_error(self, request, client_address):
        pass
with Reusable((host, port), Handler) as srv:
    srv.serve_forever()
"""

_DNS_SERVER_SCRIPT = """
import socket, struct, sys
host, answer_ip = sys.argv[1], sys.argv[2]
sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
sock.bind((host, 53))
ip_bytes = socket.inet_aton(answer_ip)
while True:
    data, addr = sock.recvfrom(1024)
    if len(data) < 12:
        continue
    pos = 12
    while pos < len(data) and data[pos] != 0:
        pos += 1 + data[pos]
    q_end = pos + 5
    if q_end > len(data):
        continue
    tid = data[:2]
    question = data[12:q_end]
    header = tid + struct.pack("!HHHHH", 0x8180, 1, 1, 0, 0)
    answer = struct.pack("!HHHLH", 0xC00C, 1, 1, 60, 4) + ip_bytes
    sock.sendto(header + question + answer, addr)
"""

_PROBE_SCRIPT = """
import socket, ssl, struct, sys

mode = sys.argv[1]
if mode == "http":
    ip, port, host, path = sys.argv[2], int(sys.argv[3]), sys.argv[4], sys.argv[5]
    s = socket.create_connection((ip, port), timeout=2.5)
    s.settimeout(2.5)
    req = f"GET {path} HTTP/1.1\\r\\nHost: {host}\\r\\nConnection: close\\r\\n\\r\\n".encode()
    s.sendall(req)
    chunks = []
    while True:
        chunk = s.recv(4096)
        if not chunk:
            break
        chunks.append(chunk)
    data = b"".join(chunks)
    s.close()
    assert b"200 OK" in data, f"Unexpected HTTP response: {data!r}"
    print("HTTP_PASS")
elif mode == "https":
    ip, port, sni = sys.argv[2], int(sys.argv[3]), sys.argv[4]
    ctx = ssl._create_unverified_context()
    raw = socket.create_connection((ip, port), timeout=2.5)
    raw.settimeout(2.5)
    with ctx.wrap_socket(raw, server_hostname=sni) as tls:
        tls.sendall(f"GET / HTTP/1.1\\r\\nHost: {sni}\\r\\nConnection: close\\r\\n\\r\\n".encode())
        chunks = []
        while True:
            chunk = tls.recv(4096)
            if not chunk:
                break
            chunks.append(chunk)
        data = b"".join(chunks)
        assert b"TLS_OK" in data, f"Unexpected TLS response: {data!r}"
    print("HTTPS_PASS")
elif mode == "dns":
    server_ip, domain = sys.argv[2], sys.argv[3]
    qname = b"".join(bytes([len(p)]) + p.encode() for p in domain.split(".")) + b"\\x00"
    pkt = struct.pack("!HHHHHH", 0xBEEF, 0x0100, 1, 0, 0, 0) + qname + struct.pack("!HH", 1, 1)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(2.5)
    sock.sendto(pkt, (server_ip, 53))
    resp, _ = sock.recvfrom(1024)
    sock.close()
    rcode = resp[3] & 0x0F
    print(f"DNS_RCODE={rcode}")
"""


def _gwapi_exec(
    gwapi_root: Path, pc_ns: str, code: str, payload: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Run a short gwapi helper command inside pc_ns using gwapi's virtualenv and dut.local profile."""
    py_bin = gwapi_root / ".venv" / "bin" / "python"
    if not py_bin.exists():
        pytest.skip(f"gwapi virtualenv not found at {py_bin}")
    full_code = (
        "import json, sys\n"
        "from gwapi import GatewayClient\n"
        "from gwapi.core import load_runtime_config\n"
        "rt = load_runtime_config(profile='dut.local')\n"
        "payload = json.loads(sys.argv[1])\n"
        "with GatewayClient.from_runtime_config(rt) as client:\n"
        "    client.gateway.auth.login()\n"
        f"{code}\n"
    )
    proc = subprocess.run(
        ["ip", "netns", "exec", pc_ns, str(py_bin), "-c", full_code, json.dumps(payload or {})],
        cwd=str(gwapi_root),
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gwapi helper failed: {proc.stderr or proc.stdout}")
    return json.loads(proc.stdout.strip() or "{}")


def _probe_from_pc(runner: CommandRunner, pc_ns: str, args: list[str]) -> tuple[bool, str]:
    res = NetnsRunner(pc_ns, runner).run(
        [sys.executable, "-c", _PROBE_SCRIPT, *args],
        check=False,
    )
    return (res.returncode == 0), (res.stdout.strip() or res.stderr.strip())


def test_url_filtering_data_plane(
    lab_topology: TopologyState,
    lab_config: LabConfig,
    command_runner: CommandRunner,
    process_supervisor: ProcessSupervisor,
    tmp_path: Path,
) -> None:
    """[TC-UF-DP-01] Verify live HTTP, HTTPS TLS SNI, DNS, Whitelist, and teardown enforcement."""
    del lab_topology
    if isinstance(command_runner, DryRunRunner):
        pytest.skip("Data-plane URL filtering scenario requires live execution (not --dry-run)")

    gwapi_root = lab_config.paths.repo_root.parent / "gwapi"
    wan_ns = lab_config.topology.wan_ns
    pc_ns = lab_config.topology.pc_ns
    wan_ip = lab_config.wan.ipv4_ip
    wan_prefix = lab_config.wan.ipv4_prefix
    wan_dns_mock_ip = "10.10.0.2"
    dut_lan_ip = lab_config.lan.gateway_ip

    # Generate ephemeral self-signed certificate for local WAN TLS server
    cert_file = tmp_path / "wan_tls.crt"
    key_file = tmp_path / "wan_tls.key"
    gen = command_runner.run(
        [
            "openssl",
            "req",
            "-x509",
            "-newkey",
            "rsa:2048",
            "-keyout",
            str(key_file),
            "-out",
            str(cert_file),
            "-days",
            "1",
            "-nodes",
            "-subj",
            "/CN=urlfilter.test",
        ],
        check=False,
    )
    if gen.returncode != 0:
        pytest.skip(f"openssl required for TLS SNI test server: {gen.stderr}")

    # Bind secondary WAN IP for mock DNS server so it does not collide with dnsmasq-dns on wan_ip:53
    wan_runner = NetnsRunner(wan_ns, command_runner)
    wan_runner.run(["ip", "addr", "replace", f"{wan_dns_mock_ip}/{wan_prefix}", "dev", "eth0"], check=False)

    # Start HTTP (:80, :8080), HTTPS (:443), and DNS (:53) servers inside ns-wan
    process_supervisor.spawn(
        "urlf-http-80",
        [sys.executable, "-c", _HTTP_SERVER_SCRIPT, wan_ip, "80"],
        netns=wan_ns,
    )
    process_supervisor.spawn(
        "urlf-http-8080",
        [sys.executable, "-c", _HTTP_SERVER_SCRIPT, wan_ip, "8080"],
        netns=wan_ns,
    )
    process_supervisor.spawn(
        "urlf-https-443",
        [
            sys.executable,
            "-c",
            _TLS_SERVER_SCRIPT,
            wan_ip,
            "443",
            str(cert_file),
            str(key_file),
        ],
        netns=wan_ns,
    )
    process_supervisor.spawn(
        "urlf-dns-53",
        [sys.executable, "-c", _DNS_SERVER_SCRIPT, wan_dns_mock_ip, wan_ip],
        netns=wan_ns,
    )
    time.sleep(0.6)

    # Snapshot initial DUT URL filtering config via gwapi
    initial = _gwapi_exec(
        gwapi_root,
        pc_ns,
        "    st = client.security.url_filtering.fetch(validate_schema=False)\n"
        "    print(json.dumps({'active': st.active, 'mode': st.filter_mode, "
        "'rules': [{'active': r.active, 'url': r.url, 'port': r.port} for r in st.rules]}))",
    )

    try:
        # Configure Blacklist rules: domain-only, path-only, and custom port 8080
        _gwapi_exec(
            gwapi_root,
            pc_ns,
            "    client.security.url_filtering.update_policy(active=False, filter_mode='blacklist')\n"
            "    st = client.security.url_filtering.fetch(validate_schema=False)\n"
            "    for _ in range(len(st.rules)):\n"
            "        client.security.url_filtering.delete_rule(1)\n"
            "    client.security.url_filtering.create_rule(url='blocked.test', active=True, port=0)\n"
            "    client.security.url_filtering.create_rule(url='pathsite.test/secret', active=True, port=0)\n"
            "    client.security.url_filtering.create_rule(url='custom.test', active=True, port=8080)\n"
            "    client.security.url_filtering.update_policy(active=True, filter_mode='blacklist')\n"
            "    print('{}')",
        )
        time.sleep(1.0)

        # 1. Blacklist HTTP checks
        ok, out = _probe_from_pc(command_runner, pc_ns, ["http", wan_ip, "80", "blocked.test", "/"])
        assert not ok, f"Expected HTTP blocked.test to be dropped, got: {out}"

        ok, out = _probe_from_pc(command_runner, pc_ns, ["http", wan_ip, "80", "allowed.test", "/"])
        assert ok and "HTTP_PASS" in out, f"Expected HTTP allowed.test to pass: {out}"

        ok, out = _probe_from_pc(command_runner, pc_ns, ["http", wan_ip, "80", "pathsite.test", "/secret"])
        assert not ok, f"Expected HTTP pathsite.test/secret to be dropped, got: {out}"

        ok, out = _probe_from_pc(command_runner, pc_ns, ["http", wan_ip, "80", "pathsite.test", "/public"])
        assert ok and "HTTP_PASS" in out, f"Expected HTTP pathsite.test/public to pass: {out}"

        ok, out = _probe_from_pc(command_runner, pc_ns, ["http", wan_ip, "8080", "custom.test", "/"])
        assert not ok, f"Expected custom port 8080 custom.test to be dropped, got: {out}"

        ok, out = _probe_from_pc(command_runner, pc_ns, ["http", wan_ip, "80", "custom.test", "/"])
        assert ok and "HTTP_PASS" in out, f"Expected custom.test on port 80 to pass: {out}"

        # 2. Blacklist HTTPS TLS SNI checks
        ok, out = _probe_from_pc(command_runner, pc_ns, ["https", wan_ip, "443", "blocked.test"])
        assert not ok, f"Expected HTTPS SNI blocked.test to be dropped, got: {out}"

        ok, out = _probe_from_pc(command_runner, pc_ns, ["https", wan_ip, "443", "sub.blocked.test"])
        assert not ok, f"Expected HTTPS SNI sub.blocked.test to be dropped, got: {out}"

        ok, out = _probe_from_pc(command_runner, pc_ns, ["https", wan_ip, "443", "allowed.test"])
        assert ok and "HTTPS_PASS" in out, f"Expected HTTPS SNI allowed.test to pass: {out}"

        # Option A precision-first: path-only rule does NOT block HTTPS SNI for pathsite.test
        ok, out = _probe_from_pc(command_runner, pc_ns, ["https", wan_ip, "443", "pathsite.test"])
        assert ok and "HTTPS_PASS" in out, f"Expected HTTPS SNI pathsite.test to pass: {out}"

        # 3. Blacklist DNS checks (gateway dnsmasq NXDOMAIN + forwarded WAN DNS drop)
        ok, out = _probe_from_pc(command_runner, pc_ns, ["dns", dut_lan_ip, "blocked.test"])
        assert ok and "DNS_RCODE=3" in out, f"Expected NXDOMAIN (RCODE=3) from dnsmasq, got: {out}"

        ok, out = _probe_from_pc(command_runner, pc_ns, ["dns", wan_dns_mock_ip, "blocked.test"])
        assert not ok, f"Expected forwarded DNS for blocked.test to be dropped, got: {out}"

        ok, out = _probe_from_pc(command_runner, pc_ns, ["dns", wan_dns_mock_ip, "allowed.test"])
        assert ok and "DNS_RCODE=0" in out, f"Expected forwarded DNS for allowed.test to pass: {out}"

        # 4. Whitelist mode check
        _gwapi_exec(
            gwapi_root,
            pc_ns,
            "    client.security.url_filtering.update_policy(active=False, filter_mode='whitelist')\n"
            "    st = client.security.url_filtering.fetch(validate_schema=False)\n"
            "    for _ in range(len(st.rules)):\n"
            "        client.security.url_filtering.delete_rule(1)\n"
            "    client.security.url_filtering.create_rule(url='allowed.test', active=True, port=0)\n"
            "    client.security.url_filtering.update_policy(active=True, filter_mode='whitelist')\n"
            "    print('{}')",
        )
        time.sleep(1.0)

        ok, out = _probe_from_pc(command_runner, pc_ns, ["http", wan_ip, "80", "allowed.test", "/"])
        assert ok and "HTTP_PASS" in out, f"Whitelist HTTP allowed.test failed: {out}"
        ok, out = _probe_from_pc(command_runner, pc_ns, ["http", wan_ip, "80", "unlisted.test", "/"])
        assert not ok, f"Whitelist HTTP unlisted.test should be dropped: {out}"

        ok, out = _probe_from_pc(command_runner, pc_ns, ["https", wan_ip, "443", "allowed.test"])
        assert ok and "HTTPS_PASS" in out, f"Whitelist HTTPS allowed.test failed: {out}"
        ok, out = _probe_from_pc(command_runner, pc_ns, ["https", wan_ip, "443", "unlisted.test"])
        assert not ok, f"Whitelist HTTPS unlisted.test should be dropped: {out}"

        ok, out = _probe_from_pc(command_runner, pc_ns, ["dns", wan_dns_mock_ip, "allowed.test"])
        assert ok and "DNS_RCODE=0" in out, f"Whitelist DNS allowed.test failed: {out}"
        ok, out = _probe_from_pc(command_runner, pc_ns, ["dns", wan_dns_mock_ip, "unlisted.test"])
        assert not ok, f"Whitelist DNS unlisted.test should be dropped: {out}"

        # 5. Disable & Teardown check
        _gwapi_exec(
            gwapi_root,
            pc_ns,
            "    client.security.url_filtering.update_policy(active=False, filter_mode='blacklist')\n"
            "    print('{}')",
        )
        time.sleep(1.0)

        ok, out = _probe_from_pc(command_runner, pc_ns, ["http", wan_ip, "80", "blocked.test", "/"])
        assert ok and "HTTP_PASS" in out, f"Expected HTTP restored after disable: {out}"
        ok, out = _probe_from_pc(command_runner, pc_ns, ["https", wan_ip, "443", "blocked.test"])
        assert ok and "HTTPS_PASS" in out, f"Expected HTTPS restored after disable: {out}"
        ok, out = _probe_from_pc(command_runner, pc_ns, ["dns", wan_dns_mock_ip, "blocked.test"])
        assert ok and "DNS_RCODE=0" in out, f"Expected DNS restored after disable: {out}"
    finally:
        wan_runner.run(["ip", "addr", "del", f"{wan_dns_mock_ip}/{wan_prefix}", "dev", "eth0"], check=False)
        # Always restore initial URL filtering state
        _gwapi_exec(
            gwapi_root,
            pc_ns,
            "    client.security.url_filtering.update_policy(active=False, filter_mode=payload['mode'])\n"
            "    st = client.security.url_filtering.fetch(validate_schema=False)\n"
            "    for _ in range(len(st.rules)):\n"
            "        client.security.url_filtering.delete_rule(1)\n"
            "    for r in payload['rules']:\n"
            "        client.security.url_filtering.create_rule(url=r['url'], active=r['active'], port=r['port'])\n"
            "    client.security.url_filtering.update_policy(active=payload['active'], filter_mode=payload['mode'])\n"
            "    print('{}')",
            payload=initial,
        )
