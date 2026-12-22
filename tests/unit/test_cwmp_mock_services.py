"""Offline non-root loopback protocol tests for Mock ACS, File Server, STUN, CPE, and WAN ACL."""

from __future__ import annotations

import shutil
import socket
import time
from pathlib import Path

import pytest

from netlab.cwmp import (
    MockAcsConfig,
    MockAcsServer,
    MockCpeClient,
    MockCpeConfig,
    MockFileServer,
    MockFileServerConfig,
    MockStunConfig,
    MockStunServer,
    build_stun_binding_request,
    ensure_tls_certificate,
    generate_udp_connection_request,
    parse_stun_message,
    probe_http_connection_request,
    run_wan_access_check,
    send_snmp_diag_trigger,
    verify_udp_connection_request,
)
from netlab.runner import LocalRunner

pytestmark = pytest.mark.unit


def test_cwmp_bootstrap_digest_tls_and_config_download_loopback(tmp_path: Path) -> None:
    use_tls = shutil.which("openssl") is not None
    cert_path: Path | None = None
    key_path: Path | None = None
    if use_tls:
        cert_path, key_path = ensure_tls_certificate(tmp_path / "certs", LocalRunner(), server_ip="127.0.0.1")

    cfg_xml = tmp_path / "config.xml"
    cfg_xml.write_text("<gateway_config><ok>1</ok></gateway_config>", encoding="utf-8")

    with MockFileServer(
        MockFileServerConfig(
            host="127.0.0.1",
            port=0,
            tls=use_tls,
            cert_path=cert_path,
            key_path=key_path,
            config_xml_path=cfg_xml,
            audit_log=tmp_path / "fs.jsonl",
        )
    ) as fs:
        with MockAcsServer(
            MockAcsConfig(
                host="127.0.0.1",
                port=0,
                tls=use_tls,
                cert_path=cert_path,
                key_path=key_path,
                mode="normal",
                next_rpc="download_config",
                file_server_url=f"{fs.base_url}/config.xml",
                audit_log=tmp_path / "acs.jsonl",
                state_file=tmp_path / "acs_state.json",
            )
        ) as acs:
            cpe = MockCpeClient(MockCpeConfig(audit_log=tmp_path / "cpe.jsonl"))
            res = cpe.run_inform_session(acs.url, events=("0 BOOTSTRAP", "1 BOOT"))

            assert res.ok is True
            assert "Download" in res.rpcs_handled
            assert f"{fs.base_url}/config.xml" in res.downloaded_urls
            assert "0 BOOTSTRAP" in acs.recorded_events
            assert any(e.action == "AUTH_CHALLENGE" for e in acs.audit_events)
            assert any(e.action == "TRANSFER_COMPLETE_RECEIVED" for e in acs.audit_events)
            assert any(e.action == "SERVED_CONFIG_XML" for e in fs.audit_events)


def test_cwmp_hold_request_and_special_char_uri_encoding_loopback() -> None:
    with MockAcsServer(MockAcsConfig(host="127.0.0.1", port=0, mode="hold_request", next_rpc="get_param")) as acs:
        cpe = MockCpeClient(MockCpeConfig(wifi_ssid="Lab_Home_2.4G#1", wifi_passphrase="Pass&Word@2026!"))
        res = cpe.run_inform_session(acs.url, events=("6 CONNECTION REQUEST",))

        assert res.ok is True
        assert res.hold_request_handled is True
        assert "GetParameterValues" in res.rpcs_handled
        assert acs.received_parameters["Device.WiFi.SSID.1.SSID"] == "Lab_Home_2.4G%231"
        assert acs.received_parameters["Device.WiFi.AccessPoint.1.Security.KeyPassphrase"] == "Pass%26Word%402026%21"


def test_cwmp_fault_codes_8800_and_8811_loopback() -> None:
    cpe = MockCpeClient(MockCpeConfig(software_version="2.01.00"))

    with MockAcsServer(MockAcsConfig(host="127.0.0.1", port=0, mode="fault_8800", next_rpc="empty")) as acs_8800:
        r8800 = cpe.run_inform_session(acs_8800.url, events=("1 BOOT",))
        assert r8800.ok is True
        assert r8800.fault_code == 8800
        assert r8800.factory_reset_triggered is False

    with MockAcsServer(MockAcsConfig(host="127.0.0.1", port=0, mode="fault_8811", next_rpc="empty")) as acs_8811:
        r8811 = cpe.run_inform_session(acs_8811.url, events=("1 BOOT",))
        assert r8811.ok is True
        assert r8811.fault_code == 8811
        assert r8811.factory_reset_triggered is True


def test_cwmp_wan_acl_http_and_udp_cr_replay_protection() -> None:
    cpe = MockCpeClient(
        MockCpeConfig(
            cr_allowed_subnets=("127.0.0.1/32",),
            cr_username="cr_user",
            cr_password="cr_password_secret",
        )
    )
    http_port, udp_port = cpe.start_cr_listeners(host="127.0.0.1", http_port=0, udp_port=0)
    try:
        # Whitelisted 127.0.0.1 -> receives 401 challenge, then 204 after Digest auth
        res_allow = run_wan_access_check("127.0.0.1", mode="whitelisted", target_port=http_port, check_remote_ports=False)
        assert res_allow.passed is True
        assert res_allow.http_status == 401

        auth_status = probe_http_connection_request(
            "127.0.0.1", http_port, username="cr_user", password="cr_password_secret"
        )
        assert auth_status == 204

        # Unauthorized 127.0.0.222 -> rejected with 403
        res_deny = run_wan_access_check(
            "127.0.0.1",
            mode="unauthorized",
            target_port=http_port,
            source_ip="127.0.0.222",
            check_remote_ports=False,
        )
        assert res_deny.passed is True
        assert res_deny.http_status == 403

        # Valid UDP CR -> accepted; replayed timestamp & bad signature -> dropped
        ts = int(time.time())
        valid_pkt, _, _ = generate_udp_connection_request(
            "127.0.0.1", udp_port, username="cr_user", password="cr_password_secret", msg_id=10, timestamp=ts
        )
        bad_sig_pkt = valid_pkt.replace(b"sig=", b"sig=DEAD")
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.sendto(valid_pkt, ("127.0.0.1", udp_port))
            time.sleep(0.15)
            sock.sendto(valid_pkt, ("127.0.0.1", udp_port))  # replay same ts
            sock.sendto(bad_sig_pkt, ("127.0.0.1", udp_port))
            time.sleep(0.15)
        finally:
            sock.close()

        actions = [e.action for e in cpe.audit_events]
        assert actions.count("UDP_CR_AUTHENTICATED_OK") == 1
        assert actions.count("UDP_CR_DROPPED_INVALID") >= 2
    finally:
        cpe.stop_cr_listeners()


def test_stun_binding_and_upgrade_guards_and_snmp_trigger(tmp_path: Path) -> None:
    with MockStunServer(MockStunConfig(host="127.0.0.1", port=0)) as stun:
        req, tid = build_stun_binding_request()
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.settimeout(2.0)
        try:
            sock.sendto(req, ("127.0.0.1", stun.port))
            resp, _ = sock.recvfrom(2048)
        finally:
            sock.close()
        parsed = parse_stun_message(resp)
        assert parsed is not None
        assert parsed["trans_id"] == tid
        assert parsed["mapped_address"] is not None
        assert parsed["mapped_address"][0] == "127.0.0.1"

    pkt, _, ts = generate_udp_connection_request("10.10.0.100", 7547, username="u", password="p", msg_id=1, timestamp=1000)
    ok, _ = verify_udp_connection_request(pkt, expected_username="u", expected_password="p", last_timestamp=999)
    assert ok is True
    ok_replay, info_replay = verify_udp_connection_request(pkt, expected_username="u", expected_password="p", last_timestamp=1000)
    assert ok_replay is False
    assert info_replay["reason"] == "replayed_timestamp"

    # Downgrade, multicast IDLE, WAN traffic IDLE, and diagnostic throttle
    cpe = MockCpeClient(MockCpeConfig(software_version="2.00.00", control_traffic_limit=50000))
    assert cpe.check_firmware_upgrade("1.99.99").reason == "downgrade_rejected"
    assert cpe.check_firmware_upgrade("2.00.00").reason == "downgrade_rejected"
    assert cpe.check_firmware_upgrade("2.00.08", active_igmp_joins=["239.255.0.1"]).reason == "active_multicast"
    assert cpe.check_firmware_upgrade("2.00.08", wan_tx_bytes_60s=90000).reason == "active_wan_traffic"
    assert cpe.check_firmware_upgrade("2.00.08", active_igmp_joins=["224.0.0.1"], wan_tx_bytes_60s=1000).allowed is True

    assert cpe.should_throttle_diagnostic(min_interval_s=600.0, now_s=1000.0) is False
    assert cpe.should_throttle_diagnostic(min_interval_s=600.0, now_s=1100.0) is True
    assert cpe.should_throttle_diagnostic(min_interval_s=600.0, now_s=1700.0) is False

    # SNMP trigger loopback receive check
    recv_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    recv_sock.bind(("127.0.0.1", 0))
    recv_sock.settimeout(2.0)
    try:
        port = recv_sock.getsockname()[1]
        sent = send_snmp_diag_trigger("127.0.0.1", target_port=port, nms_ip="10.10.0.10", audit_log=tmp_path / "snmp.jsonl")
        got, _ = recv_sock.recvfrom(1024)
        assert got == sent
        assert b"SNMP_SET" in got
    finally:
        recv_sock.close()
