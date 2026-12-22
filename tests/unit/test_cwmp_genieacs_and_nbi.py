"""Offline non-root unit tests for GenieAcsNbiClient, GenieAcsManager, and CwmpServiceManager."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from netlab.config import load_lab_config
from netlab.cwmp import (
    CWMP_HOST_VETH,
    CwmpServiceManager,
    GenieAcsManager,
    GenieAcsNbiClient,
    derive_cwmp_docker_ips,
    derive_cwmp_transit_endpoints,
    get_device_param,
    load_interconnect_state,
)
from netlab.exceptions import NetlabError
from netlab.infra import NetlinkCli
from netlab.runner import CommandResult, DryRunRunner, FakeCommandRunner, ProcessSupervisor

pytestmark = pytest.mark.unit


class _FakeNbiServer:
    def __init__(self) -> None:
        self.received_tasks: list[tuple[str, dict[str, Any]]] = []
        self.devices: list[dict[str, Any]] = [
            {
                "_id": "001122-GATEWAY-SN9999",
                "_deviceId": {
                    "_Manufacturer": "LAB_GW",
                    "_OUI": "001122",
                    "_ProductClass": "GATEWAY",
                    "_SerialNumber": "SN9999",
                },
                "_lastInform": "2026-12-18T10:00:00.000Z",
                "Device": {
                    "DeviceInfo": {"SoftwareVersion": {"_value": "3.01.00"}},
                    "ManagementServer": {
                        "ConnectionRequestURL": {"_value": "http://10.10.0.100:30005/cr"},
                        "PeriodicInformEnable": {"_value": True},
                        "PeriodicInformInterval": {"_value": 300},
                    },
                },
            }
        ]
        parent = self

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _reply(self, code: int, body: Any) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                if self.path.startswith("/devices"):
                    self._reply(200, parent.devices)
                elif self.path.startswith("/tasks"):
                    self._reply(200, [{"_id": "t1", "device": "001122-GATEWAY-SN9999", "name": "getParameterValues"}])
                elif self.path.startswith("/faults"):
                    self._reply(200, [])
                else:
                    self._reply(404, {"error": "not found"})

            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0") or "0")
                payload = json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}
                parent.received_tasks.append((self.path, payload))
                self._reply(200, {"_id": "task_ok", **payload})

            def do_DELETE(self) -> None:
                self._reply(200, {"ok": True})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self._httpd.server_address[1]}"

    def __enter__(self) -> _FakeNbiServer:
        self._thread.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=3.0)


def test_genieacs_nbi_client_full_lifecycle() -> None:
    with _FakeNbiServer() as srv:
        nbi = GenieAcsNbiClient(srv.url)
        assert nbi.is_ready() is True
        devs = nbi.list_devices()
        assert len(devs) == 1
        assert devs[0].serial_number == "SN9999"
        assert devs[0].software_version == "3.01.00"
        assert devs[0].connection_request_url == "http://10.10.0.100:30005/cr"
        assert get_device_param(devs[0], "Device.ManagementServer.PeriodicInformEnable") is True
        assert get_device_param(devs[0], "Device.ManagementServer.PeriodicInformInterval") == 300
        assert get_device_param(devs[0], "Device.NonExistent.Param") is None

        found = nbi.wait_for_device(serial_number="SN9999", timeout_s=2.0)
        assert found.device_id == "001122-GATEWAY-SN9999"

        gpv = nbi.get_parameter_values(found.device_id, ["Device.DeviceInfo.UpTime"])
        assert gpv["status"] == 200

        ref = nbi.refresh_object(found.device_id, "Device.DeviceInfo.")
        assert ref["status"] == 200
        assert srv.received_tasks[-1][1] == {"name": "refreshObject", "objectName": "Device.DeviceInfo."}

        spv = nbi.set_parameter_values(
            found.device_id,
            {
                "Device.ManagementServer.PeriodicInformEnable": True,
                "Device.ManagementServer.PeriodicInformInterval": 1800,
                "Device.ManagementServer.Username": "acs_user",
            },
        )
        assert spv["status"] == 200
        assert any("?connection_request" in path for path, _ in srv.received_tasks)
        spv_payload = srv.received_tasks[-1][1]
        assert spv_payload["name"] == "setParameterValues"
        assert ["Device.ManagementServer.PeriodicInformEnable", True, "xsd:boolean"] in spv_payload["parameterValues"]
        assert ["Device.ManagementServer.PeriodicInformInterval", 1800, "xsd:unsignedInt"] in spv_payload["parameterValues"]

        assert len(nbi.list_tasks(found.device_id)) == 1
        assert nbi.list_faults(found.device_id) == []
        assert nbi.clear_device_tasks(found.device_id) == 1
        assert nbi.clear_device_faults(found.device_id) == 0
        nbi.delete_task("t1")
        nbi.delete_fault("f1")


def test_genieacs_manager_up_link_unlink_down_and_dry_run(tmp_path: Path) -> None:
    host_ip, ns_ip, pfx = derive_cwmp_transit_endpoints("100.64.251.0/30")
    assert (host_ip, ns_ip, pfx) == ("100.64.251.1", "100.64.251.2", 30)
    assert derive_cwmp_docker_ips("10.20.0.0/24") == ("10.20.0.1", "10.20.0.10", "10.20.0.11", "10.20.0.12")

    # 1. Dry-run produces zero files and runs cleanly
    cfg_dry = load_lab_config("virtual", work_dir=tmp_path / "dry")
    dry = DryRunRunner()
    mgr_dry = GenieAcsManager(
        cfg_dry, dry, NetlinkCli(dry), which_fn=lambda n: f"/usr/bin/{n}", check_root=False
    )
    mgr_dry.up(mode="host", wait_ready_s=0.0)
    assert not mgr_dry.compose_file.exists()
    assert not mgr_dry.state_file.exists()
    assert any("docker compose" in " ".join(c) and "up -d" in " ".join(c) for c in dry.history)

    # 2. FakeCommandRunner verifies Pure L3 static routing, zero DNAT/SNAT, Docker no-NAT bypass, and clean unlink
    cfg = load_lab_config("physical", work_dir=tmp_path / "live_sim")
    cfg.paths.ensure_dirs()
    veth_present = False

    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        nonlocal veth_present
        joined = " ".join(argv)
        if argv == ("ip", "-j", "netns", "list"):
            return CommandResult(argv, 0, json.dumps([{"name": "ns-wan"}]), "", 0.0)
        if argv == ("ip", "netns", "exec", "ns-wan", "ip", "-j", "link", "show"):
            return CommandResult(argv, 0, json.dumps([{"ifname": "eth0"}]), "", 0.0)
        if argv == ("ip", "-j", "link", "show"):
            links = [{"ifname": CWMP_HOST_VETH}] if veth_present else []
            return CommandResult(argv, 0, json.dumps(links), "", 0.0)
        if "link add" in joined and CWMP_HOST_VETH in joined:
            veth_present = True
        if "link del" in joined and CWMP_HOST_VETH in joined:
            veth_present = False
        if argv == ("sysctl", "-n", "net.ipv4.ip_forward"):
            return CommandResult(argv, 0, "0\n", "", 0.0)
        if "docker ps" in joined:
            return CommandResult(argv, 0, "netlab-genieacs-server\tUp 5 seconds\t7547/tcp\n", "", 0.0)
        return CommandResult(argv, 0, "", "", 0.0)

    fake = FakeCommandRunner(handler=handler)
    mgr = GenieAcsManager(cfg, fake, NetlinkCli(fake), which_fn=lambda n: f"/usr/bin/{n}", check_root=False)
    st = mgr.up(mode="netns", wait_ready_s=0.0)

    assert mgr.compose_file.is_file()
    compose_text = mgr.compose_file.read_text(encoding="utf-8")
    assert "br-netlab-cwmp" in compose_text
    assert "10.20.0.10" in compose_text
    assert "10.20.0.11" in compose_text
    nginx_text = (mgr.runtime_dir / "nginx.conf").read_text(encoding="utf-8")
    assert "keepalive_timeout  65;\n    client_max_body_size 64M;" in nginx_text
    assert "listen 7567;" in nginx_text
    assert "proxy_pass http://genieacs_fs;" in nginx_text
    assert nginx_text.count("client_max_body_size 256M;") == 3
    assert nginx_text.count("proxy_buffering off;") == 2
    assert mgr.state_file.is_file()
    saved = load_interconnect_state(mgr.state_file)
    assert saved is not None
    assert saved.active is True
    assert saved.routing_mode == "l3_no_nat"
    assert saved.docker_subnet == "10.20.0.0/24"
    assert saved.docker_bridge == "br-netlab-cwmp"
    assert saved.proxy_ip == "10.20.0.10"
    assert saved.genieacs_ip == "10.20.0.11"
    assert saved.host_ip == "100.64.251.1"
    assert saved.ns_ip == "100.64.251.2"
    assert saved.added_server_ip is False
    assert saved.previous_ip_forward == 0
    assert st.interconnect["active"] is True
    assert st.interconnect["routing_mode"] == "l3_no_nat"
    assert st.endpoints["cwmp_http"] == "http://10.20.0.10:7547/"
    assert st.endpoints["cwmp_http_direct"] == "http://10.20.0.11:7547/"
    assert st.endpoints["genieacs_ui_wan"] == "http://10.20.0.10:3000/"
    assert st.endpoints["genieacs_nbi_wan"] == "http://10.20.0.10:7557/"

    history_str = [" ".join(c) for c in fake.history]
    assert any("route replace 10.20.0.0/24 via 100.64.251.1 dev eth-cwmp" in c for c in history_str)
    assert any("route replace 10.10.0.0/24 via 100.64.251.2 dev v-cwmp-host" in c for c in history_str)
    assert any("NETLAB_CWMP_RAW -i v-cwmp-host -d 10.20.0.0/24 -j ACCEPT" in c for c in history_str)
    assert any("NETLAB_CWMP_FWD -i v-cwmp-host -o br-netlab-cwmp -j ACCEPT" in c for c in history_str)
    assert any("NETLAB_CWMP_NO_NAT -s 10.20.0.0/24 -d 10.10.0.0/24 -o v-cwmp-host -j ACCEPT" in c for c in history_str)
    assert not any("-j DNAT" in c or "-j SNAT" in c for c in history_str)

    # Unlink restores ip_forward, deletes routes & chains, and removes state file
    mgr.unlink_wan()
    assert not mgr.state_file.exists()
    assert any("net.ipv4.ip_forward=0" in " ".join(c) for c in fake.history)
    assert any("-X NETLAB_CWMP_RAW" in " ".join(c) for c in fake.history)
    assert any("-X NETLAB_CWMP_FWD" in " ".join(c) for c in fake.history)
    assert any("-X NETLAB_CWMP_NO_NAT" in " ".join(c) for c in fake.history)
    assert any("route del 10.20.0.0/24 dev eth-cwmp" in " ".join(c) for c in fake.history)

    # Missing docker raises clear NetlabError
    mgr_nodocker = GenieAcsManager(cfg, fake, NetlinkCli(fake), which_fn=lambda n: None, check_root=False)
    with pytest.raises(NetlabError, match="Docker CLI is not installed"):
        mgr_nodocker.up(mode="host", wait_ready_s=0.0)


def test_cwmp_service_manager_mock_backend_spawns_and_stops(tmp_path: Path) -> None:
    cfg = load_lab_config("virtual", work_dir=tmp_path)
    cfg.paths.ensure_dirs()
    spawned: list[tuple[str, tuple[str, ...]]] = []

    def handler(argv: tuple[str, ...]) -> CommandResult | None:
        if argv == ("ip", "-j", "netns", "list"):
            return CommandResult(argv, 0, json.dumps([{"name": "ns-wan"}]), "", 0.0)
        if argv == ("ip", "netns", "exec", "ns-wan", "ip", "-j", "link", "show"):
            return CommandResult(argv, 0, json.dumps([{"ifname": "eth0"}]), "", 0.0)
        if argv == ("ip", "netns", "exec", "ns-wan", "ip", "-j", "-4", "addr", "show"):
            return CommandResult(argv, 0, json.dumps([{"ifname": "eth0", "addr_info": [{"local": "10.10.0.1"}]}]), "", 0.0)
        if "ss" in argv:
            return CommandResult(argv, 0, "LISTEN 0 5 0.0.0.0:40443 0.0.0.0:*\n", "", 0.0)
        return CommandResult(argv, 0, "", "", 0.0)

    fake = FakeCommandRunner(handler=handler)
    sup = ProcessSupervisor(fake, state_dir=cfg.paths.state_dir)

    def fake_spawn(job_id: str, argv: list[str], **kwargs: object) -> object:
        spawned.append((job_id, tuple(argv)))
        return None

    sup.spawn = fake_spawn  # type: ignore[method-assign]

    mgr = CwmpServiceManager(cfg, fake, sup, NetlinkCli(fake), which_fn=lambda n: f"/usr/bin/{n}", check_root=False)
    st = mgr.up(backend="mock", acs_mode="hold_request", next_rpc="get_param")

    assert st.backend == "mock"
    assert [job for job, _ in spawned] == ["cwmp-mock-acs", "cwmp-mock-fs", "cwmp-mock-stun"]
    assert any("10.10.0.10/24" in " ".join(c) for c in fake.history)
    assert any("10.10.0.222/24" in " ".join(c) for c in fake.history)
    mgr.down(backend="mock")
