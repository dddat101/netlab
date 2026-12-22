"""Virtual TR-069 CPE client simulator and HTTP/UDP Connection Request listener."""

from __future__ import annotations

import argparse
import ipaddress
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Sequence

from .mock_stun import verify_udp_connection_request
from .models import CwmpAuditEvent, append_audit_event
from .soap import (
    build_digest_authorization,
    build_digest_challenge,
    build_download_response_xml,
    build_get_parameter_values_response_xml,
    build_inform_xml,
    build_reboot_response_xml,
    build_set_parameter_values_response_xml,
    build_transfer_complete_xml,
    encode_cwmp_param_value,
    parse_cwmp_message,
    verify_digest_auth,
)


def _version_tuple(version: str) -> tuple[int, ...]:
    parts: list[int] = []
    for tok in version.strip().lstrip("vV").split("."):
        try:
            parts.append(int(tok))
        except ValueError:
            parts.append(0)
    return tuple(parts)


def is_ip_allowed(client_ip: str, subnets: Sequence[str]) -> bool:
    try:
        addr = ipaddress.ip_address(client_ip)
    except ValueError:
        return False
    for raw in subnets:
        try:
            if addr in ipaddress.ip_network(raw, strict=False):
                return True
        except ValueError:
            continue
    return False


@dataclass(frozen=True)
class MockCpeConfig:
    software_version: str = "1.00.00"
    manufacturer: str = "LAB_GATEWAY"
    oui: str = "001122"
    product_class: str = "GATEWAY"
    serial_number: str = "001122334455"
    cwmp_username: str = "gateway-00%3a11%3a22%3a33%3a44%3a55"
    cwmp_password: str = "Password123!"
    cr_username: str = "cr_user"
    cr_password: str = "cr_password_secret"
    cr_allowed_subnets: tuple[str, ...] = ("10.10.0.0/25", "198.51.100.0/24", "127.0.0.1/32")
    wifi_ssid: str = "Lab_Home_2.4G#1"
    wifi_passphrase: str = "Pass&Word@2026!"
    device_log: str = "<log>system_boot_ok;wan_up</log>"
    control_traffic_limit: int = 50000
    reserved_multicast: tuple[str, ...] = ("224.0.0.1", "224.0.0.2", "224.0.0.251", "239.255.255.250")
    audit_log: Path | None = None
    verify_tls: bool = False
    timeout_s: float = 10.0


@dataclass(frozen=True)
class UpgradeGuardResult:
    allowed: bool
    reason: str
    current_version: str
    offered_version: str


@dataclass(frozen=True)
class CwmpSessionResult:
    ok: bool
    events_sent: tuple[str, ...]
    rpcs_handled: tuple[str, ...] = ()
    downloaded_urls: tuple[str, ...] = ()
    fault_code: int | None = None
    hold_request_handled: bool = False
    factory_reset_triggered: bool = False
    error: str = ""


class _ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


class MockCpeClient:
    """Zero-global-state TR-069 CPE simulator for virtual protocol verification."""

    def __init__(self, config: MockCpeConfig | None = None) -> None:
        self.config = config or MockCpeConfig()
        self._lock = threading.Lock()
        self._audit_events: list[CwmpAuditEvent] = []
        self._params: dict[str, str] = {
            "Device.DeviceInfo.SoftwareVersion": self.config.software_version,
            "Device.WiFi.SSID.1.SSID": self.config.wifi_ssid,
            "Device.WiFi.AccessPoint.1.Security.KeyPassphrase": self.config.wifi_passphrase,
            "Device.DeviceInfo.DeviceLog": self.config.device_log,
            "Device.ManagementServer.PeriodicInformInterval": "86400",
        }
        self._last_udp_ts = 0
        self._cr_nonce = f"cpe_nonce_{int(time.time())}"
        self._http_cr: _ReusableThreadingHTTPServer | None = None
        self._http_cr_thread: threading.Thread | None = None
        self._udp_cr_sock: socket.socket | None = None
        self._udp_cr_thread: threading.Thread | None = None
        self._udp_stop = threading.Event()
        self._diag_last_sent_ts: float = 0.0

    @property
    def audit_events(self) -> list[CwmpAuditEvent]:
        with self._lock:
            return list(self._audit_events)

    @property
    def http_cr_port(self) -> int:
        if self._http_cr is None:
            return 0
        return int(self._http_cr.server_address[1])

    @property
    def udp_cr_port(self) -> int:
        if self._udp_cr_sock is None:
            return 0
        return int(self._udp_cr_sock.getsockname()[1])

    def _record(self, action: str, details: dict[str, Any]) -> None:
        ev = CwmpAuditEvent.create(action, details)
        with self._lock:
            self._audit_events.append(ev)
        if self.config.audit_log is not None:
            append_audit_event(self.config.audit_log, ev)

    def _ssl_context(self) -> ssl.SSLContext:
        if self.config.verify_tls:
            return ssl.create_default_context()
        return ssl._create_unverified_context()  # noqa: SLF001

    def _post_cwmp(self, url: str, body: str, *, auth_header: str | None = None) -> tuple[int, dict[str, str], str]:
        data = body.encode("utf-8")
        headers = {"Content-Type": "text/xml; charset=utf-8"} if body else {}
        if auth_header:
            headers["Authorization"] = auth_header
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        ctx = self._ssl_context() if url.lower().startswith("https://") else None
        try:
            with urllib.request.urlopen(req, timeout=self.config.timeout_s, context=ctx) as resp:
                resp_headers = {k.lower(): v for k, v in resp.headers.items()}
                return int(resp.status), resp_headers, resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            resp_headers = {k.lower(): v for k, v in exc.headers.items()}
            payload = exc.read().decode("utf-8", errors="replace")
            return int(exc.code), resp_headers, payload

    def _download_file(self, url: str) -> bytes:
        ctx = self._ssl_context() if url.lower().startswith("https://") else None
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=self.config.timeout_s, context=ctx) as resp:
            if int(resp.status) != 200:
                raise RuntimeError(f"Download failed with HTTP {resp.status}")
            return resp.read()

    def check_firmware_upgrade(
        self,
        offered_version: str,
        *,
        active_igmp_joins: Sequence[str] = (),
        wan_tx_bytes_60s: int = 0,
    ) -> UpgradeGuardResult:
        """Validate firmware downgrade protection and IDLE condition before upgrade reboot."""
        cur = self.config.software_version
        if _version_tuple(offered_version) <= _version_tuple(cur):
            self._record("DOWNGRADE_REJECTED", {"current": cur, "offered": offered_version})
            return UpgradeGuardResult(False, "downgrade_rejected", cur, offered_version)

        non_reserved = [g for g in active_igmp_joins if g not in self.config.reserved_multicast]
        if non_reserved:
            self._record("UPGRADE_POSTPONED_MULTICAST", {"active_groups": non_reserved})
            return UpgradeGuardResult(False, "active_multicast", cur, offered_version)

        if wan_tx_bytes_60s > self.config.control_traffic_limit:
            self._record(
                "UPGRADE_POSTPONED_WAN_TRAFFIC",
                {"wan_tx_bytes_60s": wan_tx_bytes_60s, "limit": self.config.control_traffic_limit},
            )
            return UpgradeGuardResult(False, "active_wan_traffic", cur, offered_version)

        self._record("UPGRADE_IDLE_VERIFIED", {"offered": offered_version})
        return UpgradeGuardResult(True, "idle_verified", cur, offered_version)

    def should_throttle_diagnostic(self, *, min_interval_s: float = 600.0, now_s: float | None = None) -> bool:
        now = time.time() if now_s is None else now_s
        throttled_elapsed: float | None = None
        with self._lock:
            if self._diag_last_sent_ts > 0 and (now - self._diag_last_sent_ts) < min_interval_s:
                throttled_elapsed = now - self._diag_last_sent_ts
            else:
                self._diag_last_sent_ts = now
        if throttled_elapsed is not None:
            self._record("DIAG_THROTTLED", {"elapsed_s": round(throttled_elapsed, 3)})
            return True
        return False

    def run_inform_session(
        self,
        acs_url: str,
        *,
        events: Sequence[str] = ("0 BOOTSTRAP", "1 BOOT"),
    ) -> CwmpSessionResult:
        """Execute a complete TR-069 CWMP Inform + Digest + RPC session against an ACS."""
        encoded_params = {
            "Device.DeviceInfo.SoftwareVersion": self._params["Device.DeviceInfo.SoftwareVersion"],
            "Device.WiFi.SSID.1.SSID": encode_cwmp_param_value(self._params["Device.WiFi.SSID.1.SSID"]),
            "Device.WiFi.AccessPoint.1.Security.KeyPassphrase": encode_cwmp_param_value(
                self._params["Device.WiFi.AccessPoint.1.Security.KeyPassphrase"]
            ),
            "Device.DeviceInfo.DeviceLog": encode_cwmp_param_value(self._params["Device.DeviceInfo.DeviceLog"]),
        }
        inform_xml = build_inform_xml(
            events=events,
            parameters=encoded_params,
            manufacturer=self.config.manufacturer,
            oui=self.config.oui,
            product_class=self.config.product_class,
            serial_number=self.config.serial_number,
            cwmp_id="1",
        )

        auth_header: str | None = None
        uri = "/"
        code, headers, body = self._post_cwmp(acs_url, inform_xml)
        if code == 401 and "www-authenticate" in headers:
            auth_header = build_digest_authorization(
                headers["www-authenticate"],
                method="POST",
                uri=uri,
                username=self.config.cwmp_username,
                password=self.config.cwmp_password,
            )
            self._record("DIGEST_AUTH_ATTEMPT", {"username": self.config.cwmp_username})
            code, headers, body = self._post_cwmp(acs_url, inform_xml, auth_header=auth_header)

        if code == 403:
            self._record("ACS_FORBIDDEN_403", {"url": acs_url})
            return CwmpSessionResult(ok=False, events_sent=tuple(events), error="HTTP 403 Forbidden")
        if code != 200:
            return CwmpSessionResult(ok=False, events_sent=tuple(events), error=f"Inform failed with HTTP {code}")

        parsed = parse_cwmp_message(body)
        if parsed is None:
            return CwmpSessionResult(ok=False, events_sent=tuple(events), error="Invalid SOAP response to Inform")

        if parsed.rpc_name == "Fault":
            fcode = parsed.fault_code
            self._record("CWMP_FAULT_RECEIVED", {"fault_code": fcode, "fault_string": parsed.fault_string})
            factory_reset = False
            if fcode == 8811:
                factory_reset = True
                self._record(
                    "FACTORY_RESET_TRIGGERED",
                    {"fault_code": 8811, "preserved_software_version": self.config.software_version},
                )
            return CwmpSessionResult(
                ok=True,
                events_sent=tuple(events),
                fault_code=fcode,
                factory_reset_triggered=factory_reset,
            )

        if parsed.rpc_name != "InformResponse":
            return CwmpSessionResult(ok=False, events_sent=tuple(events), error=f"Expected InformResponse, got {parsed.rpc_name}")

        hold_handled = False
        if parsed.hold_requests:
            hold_handled = True
            self._record("HOLD_REQUEST_HANDLED", {"cwmp_id": parsed.cwmp_id})

        # Empty POST to solicit ACS commands
        rpcs_handled: list[str] = []
        downloaded_urls: list[str] = []
        next_payload = ""

        for _ in range(8):
            code, _, body = self._post_cwmp(acs_url, next_payload, auth_header=auth_header)
            if code == 204 or not body.strip():
                break
            if code != 200:
                return CwmpSessionResult(
                    ok=False,
                    events_sent=tuple(events),
                    rpcs_handled=tuple(rpcs_handled),
                    downloaded_urls=tuple(downloaded_urls),
                    hold_request_handled=hold_handled,
                    error=f"RPC exchange failed with HTTP {code}",
                )
            rpc = parse_cwmp_message(body)
            if rpc is None:
                break
            rpcs_handled.append(rpc.rpc_name)

            if rpc.rpc_name == "Download":
                dl_bytes = self._download_file(rpc.download_url)
                downloaded_urls.append(rpc.download_url)
                self._record("CONFIG_DOWNLOADED_SUCCESS", {"url": rpc.download_url, "bytes": len(dl_bytes)})
                # Send DownloadResponse then TransferComplete
                self._post_cwmp(acs_url, build_download_response_xml(status=1, cwmp_id=rpc.cwmp_id), auth_header=auth_header)
                tc_xml = build_transfer_complete_xml(command_key=rpc.command_key or "cmd_dl_1", cwmp_id="tc_1")
                self._post_cwmp(acs_url, tc_xml, auth_header=auth_header)
                next_payload = ""
            elif rpc.rpc_name == "GetParameterValues":
                out_params: dict[str, str] = {}
                for name in rpc.parameter_names:
                    val = self._params.get(name, "")
                    out_params[name] = encode_cwmp_param_value(val)
                next_payload = build_get_parameter_values_response_xml(out_params, cwmp_id=rpc.cwmp_id)
            elif rpc.rpc_name == "SetParameterValues":
                with self._lock:
                    self._params.update(rpc.parameters)
                self._record("SET_PARAMETERS_APPLIED", {"parameters": dict(rpc.parameters)})
                next_payload = build_set_parameter_values_response_xml(status=0, cwmp_id=rpc.cwmp_id)
            elif rpc.rpc_name == "Reboot":
                self._record("REBOOT_RPC_ACCEPTED", {"command_key": rpc.command_key})
                next_payload = build_reboot_response_xml(cwmp_id=rpc.cwmp_id)
            elif rpc.rpc_name == "TransferCompleteResponse":
                next_payload = ""
            else:
                next_payload = ""

        return CwmpSessionResult(
            ok=True,
            events_sent=tuple(events),
            rpcs_handled=tuple(rpcs_handled),
            downloaded_urls=tuple(downloaded_urls),
            hold_request_handled=hold_handled,
        )

    def start_cr_listeners(
        self,
        *,
        host: str = "127.0.0.1",
        http_port: int = 0,
        udp_port: int = 0,
        enable_udp: bool = True,
    ) -> tuple[int, int]:
        """Start HTTP and optional UDP Connection Request listeners in background threads."""
        parent = self

        class _CrHandler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:
                client_ip = self.client_address[0]
                if not is_ip_allowed(client_ip, parent.config.cr_allowed_subnets):
                    parent._record("CR_REJECTED_UNAUTHORIZED_IP", {"client_ip": client_ip})
                    self.send_response(403)
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return

                auth = self.headers.get("Authorization")
                ok = verify_digest_auth(
                    auth,
                    method="GET",
                    expected_username=parent.config.cr_username,
                    expected_password=parent.config.cr_password,
                    default_realm="CPE_CR",
                    expected_nonce=parent._cr_nonce,
                )
                if not ok:
                    challenge = build_digest_challenge(realm="CPE_CR", nonce=parent._cr_nonce)
                    parent._record("CR_AUTH_CHALLENGE_SENT", {"client_ip": client_ip})
                    self.send_response(401)
                    self.send_header("WWW-Authenticate", challenge)
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    return

                parent._record("HTTP_CR_AUTHENTICATED_OK", {"client_ip": client_ip})
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.send_header("Connection", "close")
                self.end_headers()

        self._http_cr = _ReusableThreadingHTTPServer((host, http_port), _CrHandler)
        self._http_cr_thread = threading.Thread(
            target=self._http_cr.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
        )
        self._http_cr_thread.start()

        actual_udp = 0
        if enable_udp:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, udp_port))
            sock.settimeout(0.2)
            self._udp_cr_sock = sock
            self._udp_stop.clear()

            def _udp_loop() -> None:
                while not self._udp_stop.is_set():
                    try:
                        data, addr = sock.recvfrom(2048)
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    client_ip = addr[0]
                    if not is_ip_allowed(client_ip, parent.config.cr_allowed_subnets):
                        parent._record("UDP_CR_REJECTED_UNAUTHORIZED_IP", {"client_ip": client_ip})
                        continue
                    with parent._lock:
                        last_ts = parent._last_udp_ts
                    ok, info = verify_udp_connection_request(
                        data,
                        expected_username=parent.config.cr_username,
                        expected_password=parent.config.cr_password,
                        last_timestamp=last_ts,
                    )
                    if ok:
                        with parent._lock:
                            parent._last_udp_ts = int(info["ts"])
                        parent._record("UDP_CR_AUTHENTICATED_OK", {"client_ip": client_ip, **info})
                    else:
                        parent._record("UDP_CR_DROPPED_INVALID", {"client_ip": client_ip, **info})

            self._udp_cr_thread = threading.Thread(target=_udp_loop, daemon=True)
            self._udp_cr_thread.start()
            actual_udp = int(sock.getsockname()[1])

        return int(self._http_cr.server_address[1]), actual_udp

    def stop_cr_listeners(self) -> None:
        if self._http_cr is not None:
            self._http_cr.shutdown()
            self._http_cr.server_close()
            self._http_cr = None
        if self._http_cr_thread is not None:
            self._http_cr_thread.join(timeout=3.0)
            self._http_cr_thread = None
        self._udp_stop.set()
        if self._udp_cr_sock is not None:
            try:
                self._udp_cr_sock.close()
            except OSError:
                pass
            self._udp_cr_sock = None
        if self._udp_cr_thread is not None:
            self._udp_cr_thread.join(timeout=3.0)
            self._udp_cr_thread = None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="netlab Virtual TR-069 CPE Simulator")
    parser.add_argument("--acs-url", default="https://10.10.0.10:40443/")
    parser.add_argument("--event", default="0 BOOTSTRAP,1 BOOT")
    parser.add_argument("--trigger-diag", action="store_true")
    parser.add_argument("--listen", action="store_true")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--cr-port", type=int, default=7547)
    parser.add_argument("--username", default="gateway-00%3a11%3a22%3a33%3a44%3a55")
    parser.add_argument("--password", default="Password123!")
    parser.add_argument("--cr-user", default="cr_user")
    parser.add_argument("--cr-pass", default="cr_password_secret")
    parser.add_argument("--allowed-subnets", default="10.10.0.0/25,198.51.100.0/24,127.0.0.1/32")
    parser.add_argument("--audit-log", default=None)
    args = parser.parse_args(argv)

    subnets = tuple(s.strip() for s in args.allowed_subnets.split(",") if s.strip())
    cfg = MockCpeConfig(
        cwmp_username=args.username,
        cwmp_password=args.password,
        cr_username=args.cr_user,
        cr_password=args.cr_pass,
        cr_allowed_subnets=subnets,
        audit_log=Path(args.audit_log) if args.audit_log else None,
    )
    cpe = MockCpeClient(cfg)

    if args.listen:
        cpe.start_cr_listeners(host=args.host, http_port=args.cr_port, udp_port=args.cr_port)
        try:
            while True:
                time.sleep(0.5)
        except KeyboardInterrupt:
            pass
        finally:
            cpe.stop_cr_listeners()
        return 0

    events = ["X_LAB_EVENT device_log"] if args.trigger_diag else [e.strip() for e in args.event.split(",") if e.strip()]
    res = cpe.run_inform_session(args.acs_url, events=events)
    return 0 if res.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
