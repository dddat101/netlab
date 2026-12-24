"""Offline unit tests for CWMP configuration, WAN Option 43, SOAP/Digest, certs, and latency."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from netlab.config import load_lab_config
from netlab.cwmp import (
    CWMP_STATE_SCHEMA_VERSION,
    CwmpAuditEvent,
    GenieAcsInterconnectState,
    analyze_debug_text,
    append_audit_event,
    build_digest_authorization,
    build_digest_challenge,
    build_download_xml,
    build_get_parameter_values_xml,
    build_inform_response_xml,
    build_inform_xml,
    build_soap_fault,
    decode_cwmp_param_value,
    encode_cwmp_param_value,
    ensure_tls_certificate,
    format_latency_text,
    load_interconnect_state,
    parse_cwmp_message,
    read_audit_events,
    save_interconnect_state,
    verify_digest_auth,
)
from netlab.exceptions import ConfigError
from netlab.infra import NetlinkCli
from netlab.infra.wan import WanServiceManager, encode_dhcp_option43_acs_url
from netlab.runner import CommandResult, DryRunRunner, FakeCommandRunner, ProcessSupervisor

pytestmark = pytest.mark.unit


def test_cwmp_config_defaults_and_overrides(tmp_path: Path) -> None:
    cfg = load_lab_config(
        "virtual",
        env={
            "NETLAB_CWMP__ENABLE": "true",
            "NETLAB_CWMP__BACKEND": "genieacs",
            "NETLAB_CWMP__MODE": "netns",
            "NETLAB_CWMP__SERVER_IP": "10.10.0.20",
        },
        cli_overrides={"wan.dhcp_option43_acs_url": "https://10.10.0.20:40443/"},
        work_dir=tmp_path,
    )
    assert cfg.cwmp.enable is True
    assert cfg.cwmp.backend == "genieacs"
    assert cfg.cwmp.mode == "netns"
    assert cfg.cwmp.server_ip == "10.10.0.20"
    assert cfg.cwmp.transit_cidr == "100.64.251.0/30"
    assert cfg.cwmp.acs_https_port == 40443
    assert cfg.wan.dhcp_option43_acs_url == "https://10.10.0.20:40443/"


@pytest.mark.parametrize(
    ("overrides", "err_match"),
    [
        ({"cwmp.backend": "invalid"}, "Invalid cwmp.backend"),
        ({"cwmp.mode": "bridge"}, "Invalid cwmp.mode"),
        ({"cwmp.server_ip": "999.1.1.1"}, "Invalid IPv4 address for cwmp.server_ip"),
        ({"cwmp.transit_cidr": "100.64.251.0/31"}, "Invalid prefix length for cwmp.transit_cidr"),
        ({"cwmp.docker_subnet": "10.20.0.0/29"}, "Invalid prefix length for cwmp.docker_subnet"),
        ({"cwmp.acs_https_port": 70000}, "Invalid port for cwmp.acs_https_port"),
        ({"wan.dhcp_option43_acs_url": "ftp://10.10.0.10/acs"}, "must start with http:// or https://"),
    ],
)
def test_cwmp_config_validation_errors(tmp_path: Path, overrides: dict[str, object], err_match: str) -> None:
    with pytest.raises(ConfigError, match=err_match):
        load_lab_config("virtual", cli_overrides=overrides, work_dir=tmp_path)


def test_dhcp_option43_encoding_and_kea_dnsmasq_rendering(tmp_path: Path) -> None:
    url = "https://10.10.0.10:40443/"
    hex_str = encode_dhcp_option43_acs_url(url)
    assert hex_str.startswith(f"01{len(url):02x}")
    assert bytes.fromhex(hex_str[4:]).decode("ascii") == url

    # Without Option 43 -> valid JSON without option 43
    cfg_plain = load_lab_config(
        "physical",
        cli_overrides={"wan.dhcp_option43_acs_url": "", "cwmp.backend": "mock", "cwmp.server_ip": "10.10.0.10"},
        work_dir=tmp_path / "plain",
    )
    cfg_plain.paths.ensure_dirs()
    fake = FakeCommandRunner()
    mgr_plain = WanServiceManager(
        cfg_plain, fake, ProcessSupervisor(fake, state_dir=cfg_plain.paths.state_dir), NetlinkCli(fake), check_root=False
    )
    kea_plain = mgr_plain.render_template("kea-dhcp4.conf.in", "eth0", cfg_plain.paths.state_dir / "kea-dhcp4.conf")
    parsed_plain = json.loads(kea_plain.read_text(encoding="utf-8"))
    opts_plain = parsed_plain["Dhcp4"]["subnet4"][0]["option-data"]
    assert all(opt.get("code") != 43 for opt in opts_plain)

    # With Option 43 -> valid JSON with option 43 hex + dnsmasq Option 43 + CWMP DNS records
    cfg_opt43 = load_lab_config(
        "physical",
        cli_overrides={
            "wan.dhcp_option43_acs_url": url,
            "cwmp.backend": "mock",
            "cwmp.server_ip": "10.10.0.10",
        },
        work_dir=tmp_path / "opt43",
    )
    cfg_opt43.paths.ensure_dirs()

    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "netns", "list"):
            return CommandResult(argv, 0, json.dumps([{"name": "ns-wan"}]), "", 0.0)
        if argv == ("ip", "netns", "exec", "ns-wan", "ip", "-j", "link", "show"):
            return CommandResult(argv, 0, json.dumps([{"ifname": "eth0"}]), "", 0.0)
        if "ss" in argv and "sport = :53" in argv:
            return CommandResult(argv, 0, "UNCONN 0 0 10.10.0.1:53 0.0.0.0:*\n", "", 0.0)
        return None

    fake2 = FakeCommandRunner(handler=handler)
    sup2 = ProcessSupervisor(fake2, state_dir=cfg_opt43.paths.state_dir)

    def fake_spawn(job_id: str, argv: list[str], **kwargs: object) -> object:
        pidfile = kwargs.get("pidfile")
        if isinstance(pidfile, Path):
            pidfile.write_text(f"{os.getpid()}\n", encoding="utf-8")
        return None

    sup2.spawn = fake_spawn  # type: ignore[method-assign]
    mgr_opt43 = WanServiceManager(
        cfg_opt43, fake2, sup2, NetlinkCli(fake2), which_fn=lambda n: f"/usr/sbin/{n}", check_root=False
    )
    kea_opt43 = mgr_opt43.render_template("kea-dhcp4.conf.in", "eth0", cfg_opt43.paths.state_dir / "kea-dhcp4.conf")
    parsed_opt43 = json.loads(kea_opt43.read_text(encoding="utf-8"))
    opts_opt43 = parsed_opt43["Dhcp4"]["subnet4"][0]["option-data"]
    opt43_entries = [o for o in opts_opt43 if o.get("code") == 43]
    assert len(opt43_entries) == 1
    assert opt43_entries[0]["data"] == hex_str
    assert opt43_entries[0]["csv-format"] is False

    mgr_opt43.start("dnsmasq")
    dnsmasq_wan = (cfg_opt43.paths.state_dir / "dnsmasq-wan.conf").read_text(encoding="utf-8")
    assert f"dhcp-option=43,{encode_dhcp_option43_acs_url(url, colon_separated=True)}" in dnsmasq_wan
    dns_conf = (cfg_opt43.paths.state_dir / "dnsmasq-dns.conf").read_text(encoding="utf-8")
    assert "host-record=acs.netlab.test,10.10.0.10" in dns_conf
    assert "host-record=file.netlab.test,10.10.0.10" in dns_conf
    assert "host-record=stun.netlab.test,10.10.0.10" in dns_conf


def test_soap_build_parse_digest_and_uri_encoding() -> None:
    raw_ssid = "Home_2.4G#1&+@!"
    encoded = encode_cwmp_param_value(raw_ssid)
    assert encoded == "Home_2.4G%231%26%2B%40%21"
    assert decode_cwmp_param_value(encoded) == raw_ssid

    inform_xml = build_inform_xml(
        events=["0 BOOTSTRAP", "1 BOOT"],
        parameters={"Device.WiFi.SSID.1.SSID": encoded},
        serial_number="SN123456",
        cwmp_id="42",
    )
    parsed = parse_cwmp_message(inform_xml)
    assert parsed is not None
    assert parsed.rpc_name == "Inform"
    assert parsed.cwmp_id == "42"
    assert parsed.events == ("0 BOOTSTRAP", "1 BOOT")
    assert parsed.serial_number == "SN123456"
    assert parsed.parameters["Device.WiFi.SSID.1.SSID"] == encoded

    resp_parsed = parse_cwmp_message(build_inform_response_xml(cwmp_id="42", hold_requests=True))
    assert resp_parsed is not None
    assert resp_parsed.rpc_name == "InformResponse"
    assert resp_parsed.hold_requests is True

    dl_parsed = parse_cwmp_message(build_download_xml(url="https://10.10.0.10:41443/config.xml", cwmp_id="7"))
    assert dl_parsed is not None
    assert dl_parsed.rpc_name == "Download"
    assert dl_parsed.download_url == "https://10.10.0.10:41443/config.xml"

    gpv_parsed = parse_cwmp_message(build_get_parameter_values_xml(["Device.DeviceInfo.SoftwareVersion"]))
    assert gpv_parsed is not None
    assert gpv_parsed.parameter_names == ("Device.DeviceInfo.SoftwareVersion",)

    fault_parsed = parse_cwmp_message(build_soap_fault(8811, "Terminated Device", cwmp_id="9"))
    assert fault_parsed is not None
    assert fault_parsed.rpc_name == "Fault"
    assert fault_parsed.fault_code == 8811
    assert fault_parsed.fault_string == "Terminated Device"

    challenge = build_digest_challenge(realm="LAB_CWMP", nonce="nonce_abc")
    auth_hdr = build_digest_authorization(
        challenge,
        method="POST",
        uri="/",
        username="gateway-00%3a11%3a22%3a33%3a44%3a55",
        password="Password123!",
    )
    assert verify_digest_auth(
        auth_hdr,
        method="POST",
        expected_username="gateway-00%3a11%3a22%3a33%3a44%3a55",
        expected_password="Password123!",
        expected_nonce="nonce_abc",
    )
    assert not verify_digest_auth(
        auth_hdr,
        method="POST",
        expected_username="gateway-00%3a11%3a22%3a33%3a44%3a55",
        expected_password="WrongPassword",
        expected_nonce="nonce_abc",
    )


def test_cert_generation_respects_dry_run_and_existing_files(tmp_path: Path) -> None:
    dry = DryRunRunner()
    cert_dir = tmp_path / "certs_dry"
    ensure_tls_certificate(cert_dir, dry, server_ip="10.10.0.10", dns_domain="netlab.test")
    assert not cert_dir.exists()
    joined_cmds = [" ".join(cmd) for cmd in dry.history]
    assert any("openssl genrsa -out" in c and "ca.key" in c for c in joined_cmds)
    assert any("openssl req -new -x509" in c and "basicConstraints=critical,CA:TRUE" in c for c in joined_cmds)
    assert any("openssl genrsa -out" in c and "server.key" in c for c in joined_cmds)
    assert any("openssl req -new -key" in c and "server.csr" in c for c in joined_cmds)
    assert any("openssl x509 -req -in" in c and "-extfile" in c for c in joined_cmds)

    fake = FakeCommandRunner()
    cert_dir2 = tmp_path / "certs_fake"
    cert, key = ensure_tls_certificate(cert_dir2, fake, server_ip="10.10.0.10", dns_domain="netlab.test")
    assert len(fake.history) == 5
    ext_text = (cert_dir2 / "server.ext").read_text(encoding="utf-8")
    assert "basicConstraints=critical,CA:FALSE" in ext_text
    assert "keyUsage=critical,digitalSignature,keyEncipherment" in ext_text
    assert "extendedKeyUsage=serverAuth" in ext_text
    assert "IP:10.10.0.10" in ext_text

    (cert_dir2 / "ca.key").write_text("CAKEY", encoding="utf-8")
    (cert_dir2 / "ca.crt").write_text("CACERT", encoding="utf-8")
    cert.write_text("CERT", encoding="utf-8")
    key.write_text("KEY", encoding="utf-8")
    ensure_tls_certificate(cert_dir2, fake)
    sign_cmds = [cmd for cmd in fake.history if cmd[:3] == ("openssl", "x509", "-req")]
    assert len(sign_cmds) == 1  # skipped regeneration because CA + server files already exist


def test_cert_regenerates_when_san_ip_changes_and_reuses_ca(tmp_path: Path) -> None:
    import stat

    from netlab.runner import LocalRunner

    runner = LocalRunner()
    cert_dir = tmp_path / "certs_san"
    cert, key = ensure_tls_certificate(cert_dir, runner, server_ip="10.10.0.10", dns_domain="netlab.test")
    ca_cert = cert_dir / "ca.crt"
    ca_key = cert_dir / "ca.key"
    first_ca_pem = ca_cert.read_text(encoding="utf-8")
    first_srv_pem = cert.read_text(encoding="utf-8")

    # Verify private key permissions and CA/leaf X.509 constraints.
    assert stat.S_IMODE(ca_key.stat().st_mode) == 0o600
    assert stat.S_IMODE(key.stat().st_mode) == 0o600
    ca_ext = runner.run(["openssl", "x509", "-in", str(ca_cert), "-noout", "-text"]).stdout
    assert "CA:TRUE" in ca_ext
    assert "Certificate Sign" in ca_ext
    srv_ext = runner.run(["openssl", "x509", "-in", str(cert), "-noout", "-text"]).stdout
    assert "CA:FALSE" in srv_ext
    assert "TLS Web Server Authentication" in srv_ext
    assert runner.run(["openssl", "verify", "-CAfile", str(ca_cert), str(cert)]).returncode == 0

    # Matching SAN keeps both CA and server certificate intact.
    ensure_tls_certificate(cert_dir, runner, server_ip="10.10.0.10", dns_domain="netlab.test")
    assert cert.read_text(encoding="utf-8") == first_srv_pem
    assert ca_cert.read_text(encoding="utf-8") == first_ca_pem

    # Adding/changing server_ip re-signs server.crt with new SANs while reusing ca.crt.
    ensure_tls_certificate(
        cert_dir,
        runner,
        server_ip="10.20.0.10",
        extra_ips=("10.10.0.10",),
        dns_domain="netlab.test",
    )
    san_out = runner.run(["openssl", "x509", "-in", str(cert), "-noout", "-ext", "subjectAltName"]).stdout
    assert "IP Address:10.20.0.10" in san_out
    assert "IP Address:10.10.0.10" in san_out
    assert cert.read_text(encoding="utf-8") != first_srv_pem
    assert ca_cert.read_text(encoding="utf-8") == first_ca_pem
    assert runner.run(["openssl", "verify", "-CAfile", str(ca_cert), str(cert)]).returncode == 0


def test_latency_analyzer_and_atomic_state_persistence(tmp_path: Path) -> None:
    sample_log = """
---
timestamp: 2026-12-18T10:00:00.100Z
body: |
  <SOAP-ENV:Envelope><SOAP-ENV:Header><cwmp:ID>101</cwmp:ID></SOAP-ENV:Header>
  <SOAP-ENV:Body><cwmp:GetParameterValues/></SOAP-ENV:Body></SOAP-ENV:Envelope>
---
timestamp: 2026-12-18T10:00:00.250Z
body: |
  <SOAP-ENV:Envelope><SOAP-ENV:Header><cwmp:ID>101</cwmp:ID></SOAP-ENV:Header>
  <SOAP-ENV:Body><cwmp:GetParameterValuesResponse/></SOAP-ENV:Body></SOAP-ENV:Envelope>
---
timestamp: 2026-12-18T10:00:01.000Z
body: |
  <SOAP-ENV:Envelope><SOAP-ENV:Header><cwmp:ID>102</cwmp:ID></SOAP-ENV:Header>
  <SOAP-ENV:Body><cwmp:SetParameterValues/></SOAP-ENV:Body></SOAP-ENV:Envelope>
---
timestamp: 2026-12-18T10:00:01.050Z
body: |
  <SOAP-ENV:Envelope><SOAP-ENV:Header><cwmp:ID>102</cwmp:ID></SOAP-ENV:Header>
  <SOAP-ENV:Body><cwmp:SetParameterValuesResponse/></SOAP-ENV:Body></SOAP-ENV:Envelope>
"""
    summary = analyze_debug_text(sample_log)
    assert summary.schema_version == CWMP_STATE_SCHEMA_VERSION
    assert summary.total_pairs == 2
    assert summary.per_rpc["GetParameterValues"]["avg_ms"] == pytest.approx(150.0, abs=0.5)
    assert summary.per_rpc["SetParameterValues"]["avg_ms"] == pytest.approx(50.0, abs=0.5)
    assert "GetParameterValues" in format_latency_text(summary)

    state_file = tmp_path / "cwmp-genieacs.json"
    st = GenieAcsInterconnectState(
        schema_version=CWMP_STATE_SCHEMA_VERSION,
        active=True,
        mode="netns",
        wan_ns="ns-wan",
        wan_iface="eth0",
        server_ip="10.10.0.10",
        server_prefix=24,
        wan_subnet="10.10.0.0/24",
        host_veth="v-cwmp-host",
        ns_veth="eth-cwmp",
        br_veth="",
        transit_cidr="100.64.251.0/30",
        host_ip="100.64.251.1",
        ns_ip="100.64.251.2",
        ports=(40443, 41443, 8080, 7547, 7567),
        added_server_ip=True,
        created_ns=False,
        previous_ip_forward=0,
        updated_at="2026-12-18T10:00:00Z",
    )
    save_interconnect_state(state_file, st)
    loaded = load_interconnect_state(state_file)
    assert loaded == st

    audit_path = tmp_path / "audit.jsonl"
    append_audit_event(audit_path, CwmpAuditEvent.create("INFORM_RECEIVED", {"events": ["0 BOOTSTRAP"]}))
    events = read_audit_events(audit_path)
    assert len(events) == 1
    assert events[0].action == "INFORM_RECEIVED"
