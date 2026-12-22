"""Offline non-root unit tests for CwmpFlowCapture, GenieACS YAML flow parsing, and Mermaid export."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from netlab.capture import CaptureManager
from netlab.cwmp import (
    CwmpFlowCapture,
    build_cwmp_bpf,
    build_flow_trace,
    extract_port_from_url,
    format_flow_summary,
    parse_genieacs_debug_slice,
    render_flow_mermaid,
)
from netlab.runner import CommandResult, DryRunRunner, FakeCommandRunner, ProcessSupervisor

pytestmark = pytest.mark.unit


SAMPLE_DEBUG_LOG = """---
event: incoming HTTP request
timestamp: 2026-12-18T23:55:12.473Z
remoteAddress: "::ffff:10.20.0.10"
deviceId: 001122-GATEWAY-SN0001
localPort: 7547
method: POST
url: /
headers:
  x-real-ip: 10.10.0.101
  content-length: "1200"
body: "<SOAP-ENV:Envelope xmlns:SOAP-ENV=\\"http://schemas.xmlsoap.org/soap/envelope/\\" xmlns:cwmp=\\"urn:dslforum-org:cwmp-1-2\\"><SOAP-ENV:Header><cwmp:ID>101</cwmp:ID></SOAP-ENV:Header><SOAP-ENV:Body><cwmp:Inform><DeviceId><SerialNumber>SN0001</SerialNumber></DeviceId><Event><EventStruct><EventCode>6 CONNECTION REQUEST</EventCode></EventStruct></Event></cwmp:Inform></SOAP-ENV:Body></SOAP-ENV:Envelope>"
---
event: outgoing HTTP response
timestamp: 2026-12-18T23:55:12.475Z
remoteAddress: "::ffff:10.20.0.10"
deviceId: 001122-GATEWAY-SN0001
statusCode: 401
headers:
  content-length: 12
  www-authenticate: Digest realm="GenieACS",qop="auth",nonce="abc123"
body: Unauthorized
---
event: incoming HTTP request
timestamp: 2026-12-18T23:55:12.494Z
remoteAddress: "::ffff:10.20.0.10"
deviceId: 001122-GATEWAY-SN0001
localPort: 7547
method: POST
url: /
headers:
  x-real-ip: 10.10.0.101
  authorization: Digest username="secret_user", nonce="abc123", response="deadbeef"
body: "<SOAP-ENV:Envelope xmlns:SOAP-ENV=\\"http://schemas.xmlsoap.org/soap/envelope/\\" xmlns:cwmp=\\"urn:dslforum-org:cwmp-1-2\\"><SOAP-ENV:Header><cwmp:ID>102</cwmp:ID></SOAP-ENV:Header><SOAP-ENV:Body><cwmp:Inform><Event><EventStruct><EventCode>6 CONNECTION REQUEST</EventCode></EventStruct></Event></cwmp:Inform></SOAP-ENV:Body></SOAP-ENV:Envelope>"
---
event: outgoing HTTP response
timestamp: 2026-12-18T23:55:12.496Z
remoteAddress: "::ffff:10.20.0.10"
deviceId: 001122-GATEWAY-SN0001
statusCode: 200
headers:
  set-cookie: session=074fba
body: >-
  <?xml version="1.0" encoding="UTF-8"?>
  <soap-env:Envelope xmlns:soap-env="http://schemas.xmlsoap.org/soap/envelope/" xmlns:cwmp="urn:dslforum-org:cwmp-1-2"><soap-env:Header><cwmp:ID>102</cwmp:ID></soap-env:Header><soap-env:Body><cwmp:InformResponse><MaxEnvelopes>1</MaxEnvelopes></cwmp:InformResponse></soap-env:Body></soap-env:Envelope>
---
event: incoming HTTP request
timestamp: 2026-12-18T23:55:12.510Z
deviceId: 001122-GATEWAY-SN0001
method: POST
url: /
headers:
  cookie: session=074fba
  content-length: "0"
body: ""
---
event: outgoing HTTP response
timestamp: 2026-12-18T23:55:12.520Z
deviceId: 001122-GATEWAY-SN0001
statusCode: 200
headers:
  content-type: text/xml
body: "<soap-env:Envelope xmlns:soap-env=\\"http://schemas.xmlsoap.org/soap/envelope/\\" xmlns:cwmp=\\"urn:dslforum-org:cwmp-1-2\\"><soap-env:Header><cwmp:ID>103</cwmp:ID></soap-env:Header><soap-env:Body><cwmp:GetParameterValues><ParameterNames><string>Device.Invalid.DoesNotExist</string></ParameterNames></cwmp:GetParameterValues></soap-env:Body></soap-env:Envelope>"
---
event: incoming HTTP request
timestamp: 2026-12-18T23:55:12.535Z
deviceId: 001122-GATEWAY-SN0001
method: POST
url: /
headers:
  cookie: session=074fba
body: "<SOAP-ENV:Envelope xmlns:SOAP-ENV=\\"http://schemas.xmlsoap.org/soap/envelope/\\" xmlns:cwmp=\\"urn:dslforum-org:cwmp-1-2\\"><SOAP-ENV:Header><cwmp:ID>103</cwmp:ID></SOAP-ENV:Header><SOAP-ENV:Body><SOAP-ENV:Fault><faultcode>Client</faultcode><faultstring>CWMP fault</faultstring><detail><cwmp:Fault><FaultCode>9005</FaultCode><FaultString>Invalid parameter name</FaultString></cwmp:Fault></detail></SOAP-ENV:Fault></SOAP-ENV:Body></SOAP-ENV:Envelope>"
---
event: outgoing HTTP response
timestamp: 2026-12-18T23:55:12.540Z
deviceId: 001122-GATEWAY-SN0001
statusCode: 204
headers:
  connection: close
body: ""
"""


def test_build_cwmp_bpf_and_url_port() -> None:
    assert extract_port_from_url("http://10.10.0.101:30005/") == 30005
    assert extract_port_from_url("http://10.10.0.101/") is None
    bpf = build_cwmp_bpf(
        ports=[40443, 7547, 8080, 7547],
        connection_request_url="http://10.10.0.101:30005/cr",
    )
    assert bpf == "tcp port 7547 or tcp port 8080 or tcp port 30005 or tcp port 40443"


def test_parse_genieacs_debug_slice_and_renderers() -> None:
    steps = parse_genieacs_debug_slice(SAMPLE_DEBUG_LOG, device_id="001122-GATEWAY-SN0001")
    assert len(steps) == 8
    assert [s.rpc_name for s in steps] == [
        "Inform",
        "HTTP_401_CHALLENGE",
        "Inform",
        "InformResponse",
        "EMPTY_POST",
        "GetParameterValues",
        "Fault",
        "HTTP_204_END",
    ]
    assert steps[0].events == ("6 CONNECTION REQUEST",)
    assert steps[1].has_www_authenticate is True
    assert steps[2].has_auth_header is True
    assert steps[3].has_session_cookie is True
    assert steps[5].parameter_names == ("Device.Invalid.DoesNotExist",)
    assert steps[6].fault_code == 9005
    assert steps[6].fault_string == "Invalid parameter name"

    trace = build_flow_trace(
        test_id="TC-CWMP-LIVE-05",
        started_at="2026-12-18T23:55:12Z",
        stopped_at="2026-12-18T23:55:13Z",
        steps=steps,
    )
    assert trace.event_codes == ("6 CONNECTION REQUEST",)
    assert trace.fault_codes == (9005,)
    assert trace.rpc_counts["Inform"] == 2
    assert trace.rpc_counts["Fault"] == 1
    assert trace.rpc_counts["HTTP_204_END"] == 1

    summary = format_flow_summary(trace)
    assert "TC-CWMP-LIVE-05" in summary
    assert "9005 (Invalid parameter name)" in summary
    assert "secret_user" not in summary
    assert "deadbeef" not in summary

    mermaid = render_flow_mermaid(trace)
    assert mermaid.startswith("sequenceDiagram\n")
    assert "DUT->>ACS: POST /: Inform [id=101]" in mermaid
    assert "ACS-->>DUT: HTTP 401: HTTP_401_CHALLENGE" in mermaid
    assert "ACS-->>DUT: HTTP 204: HTTP_204_END" in mermaid
    assert "secret_user" not in mermaid


def test_cwmp_flow_capture_byte_offset_slicing_and_tshark(tmp_path: Path) -> None:
    debug_log = tmp_path / "genieacs-debug.yaml"
    pre_existing = """---
event: incoming HTTP request
timestamp: 2026-12-18T20:00:00.000Z
deviceId: 001122-GATEWAY-SN0001
method: POST
url: /
body: "<SOAP-ENV:Envelope xmlns:SOAP-ENV=\\"http://schemas.xmlsoap.org/soap/envelope/\\" xmlns:cwmp=\\"urn:dslforum-org:cwmp-1-2\\"><SOAP-ENV:Header><cwmp:ID>old</cwmp:ID></SOAP-ENV:Header><SOAP-ENV:Body><cwmp:Inform><Event><EventStruct><EventCode>0 BOOTSTRAP</EventCode></EventStruct></Event></cwmp:Inform></SOAP-ENV:Body></SOAP-ENV:Envelope>"
"""
    debug_log.write_text(pre_existing, encoding="utf-8")

    pcap_dir = tmp_path / "pcaps"
    out_dir = tmp_path / "artifacts"

    def fake_handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv and argv[0] == "tshark":
            return CommandResult(
                argv,
                0,
                "  1   0.000000 10.10.0.101 \u2192 10.20.0.10 HTTP 512 POST / HTTP/1.1\n",
                "",
                0.01,
            )
        return CommandResult(argv, 0, "", "", 0.0)

    fake = FakeCommandRunner(handler=fake_handler)
    sup = ProcessSupervisor(fake, state_dir=tmp_path / "state")

    def fake_spawn(job_id: str, argv: list[str], **kwargs: Any) -> object:
        # Simulate tcpdump creating a non-empty pcap file (> 24 bytes global header)
        if "-w" in argv:
            w_idx = argv.index("-w")
            pcap_file = Path(argv[w_idx + 1])
            pcap_file.parent.mkdir(parents=True, exist_ok=True)
            pcap_file.write_bytes(b"\xd4\xc3\xb2\xa1" + b"\x00" * 64)
        return None

    def fake_stop(job_id: str, *, grace_s: float = 2.0) -> None:
        return None

    sup.spawn = fake_spawn  # type: ignore[method-assign]
    sup.stop = fake_stop  # type: ignore[method-assign]
    cap_mgr = CaptureManager(sup, output_dir=pcap_dir)

    flow_cap = CwmpFlowCapture(
        test_id="tc_cwmp_live_01",
        output_dir=out_dir,
        capture_manager=cap_mgr,
        runner=fake,
        wan_ns="ns-wan",
        wan_iface="eth0",
        debug_log_path=debug_log,
        bpf="tcp port 7547 or tcp port 30005",
        which_fn=lambda name: f"/usr/bin/{name}",
    )
    flow_cap.start()

    # Append new test traffic after start()
    with debug_log.open("a", encoding="utf-8") as handle:
        handle.write(SAMPLE_DEBUG_LOG)

    artifacts = flow_cap.stop(outcome="passed", device_id="001122-GATEWAY-SN0001")
    # Pre-existing 0 BOOTSTRAP entry must be excluded!
    assert "0 BOOTSTRAP" not in artifacts.trace.event_codes
    assert "6 CONNECTION REQUEST" in artifacts.trace.event_codes
    assert len(artifacts.trace.steps) == 8

    assert artifacts.trace_json_path is not None and artifacts.trace_json_path.is_file()
    assert artifacts.summary_txt_path is not None and artifacts.summary_txt_path.is_file()
    assert artifacts.diagram_mmd_path is not None and artifacts.diagram_mmd_path.is_file()
    assert artifacts.pcap_timeline_path is not None and artifacts.pcap_timeline_path.is_file()
    assert artifacts.pcap_size_bytes == 68

    parsed_json = json.loads(artifacts.trace_json_path.read_text(encoding="utf-8"))
    assert parsed_json["schema_version"] == 1
    assert parsed_json["step_count"] == 8
    assert "POST / HTTP/1.1" in artifacts.pcap_timeline_path.read_text(encoding="utf-8")

    sc_arts = artifacts.as_scorecard_artifacts()
    assert set(sc_arts.keys()) == {
        "pcap",
        "flow_trace_json",
        "flow_summary_txt",
        "flow_diagram_mmd",
        "pcap_timeline_txt",
    }


def test_cwmp_flow_capture_dry_run_has_zero_side_effects(tmp_path: Path) -> None:
    dry = DryRunRunner()
    sup = ProcessSupervisor(dry, state_dir=tmp_path / "state")
    cap_mgr = CaptureManager(sup, output_dir=tmp_path / "pcaps")
    out_dir = tmp_path / "out"

    flow_cap = CwmpFlowCapture(
        test_id="tc_dry",
        output_dir=out_dir,
        capture_manager=cap_mgr,
        runner=dry,
        wan_ns="ns-wan",
        dry_run=True,
    )
    flow_cap.start()
    artifacts = flow_cap.stop()
    assert not out_dir.exists()
    assert artifacts.trace.steps == ()
    assert artifacts.as_scorecard_artifacts() == {}
