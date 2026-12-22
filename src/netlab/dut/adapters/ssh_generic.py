"""Vendor-neutral SSH DUT adapter supporting probe, telemetry, reboot, and HTTP-bridge upgrade."""

from __future__ import annotations

import ipaddress
import math
import re
import shlex
import tempfile
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from netlab.config import DutConfig
from netlab.exceptions import (
    CommandError,
    ConfigError,
    DutConnectivityError,
    DutUpgradeError,
)
from netlab.runner import (
    CommandResult,
    CommandRunner,
    DryRunRunner,
    LocalRunner,
    NetnsRunner,
    ProcessSupervisor,
)

from ..capabilities import Capability
from ..interface import (
    BaseDutAdapter,
    BootState,
    ProbeResult,
    RadioConfig,
    SsidConfig,
    StationInfo,
    UpgradeRequest,
    UpgradeResult,
)
from ..transport import SshTransport

_SHELL_METACHARS = ("&&", "||", "|", ";", ">", "<", "$(", "`", "\n")
_CONNECTIVITY_EXIT_CODES = frozenset({124, 255})
_REBOOT_DISCONNECT_MARKERS = (
    "closed by remote host",
    "connection reset",
    "broken pipe",
    "received disconnect",
)


def _is_connectivity_failure(exc: CommandError) -> bool:
    if exc.returncode in _CONNECTIVITY_EXIT_CODES:
        return True
    # LocalRunner uses rc=127 with "Failed to execute ..." on local OSError (e.g. missing ssh);
    # remote rc=127 means a missing command on the DUT, not an SSH connectivity failure.
    if exc.returncode == 127 and str(exc).startswith("Failed to execute "):
        return True
    return False


def _render_template(template: str, mapping: Mapping[str, str]) -> str:
    rendered = template
    for key, value in mapping.items():
        rendered = rendered.replace("{" + key + "}", value)
    return rendered


def _parse_ping_rtt_ms(stdout: str) -> float | None:
    match = re.search(r"time=([0-9]+(?:\.[0-9]+)?)\s*ms", stdout)
    if match:
        return float(match.group(1))
    summary = re.search(
        r"(?:rtt|round-trip)\s+min/avg/max[^=]*=\s*[0-9.]+/([0-9]+(?:\.[0-9]+)?)/",
        stdout,
    )
    if summary:
        return float(summary.group(1))
    return None


def _extract_regex(pattern: str, text: str, *, field_name: str) -> str:
    if not pattern:
        return "unknown"
    try:
        match = re.search(pattern, text, re.MULTILINE)
    except re.error as exc:
        raise ConfigError(f"Invalid {field_name} regex {pattern!r}: {exc}") from exc
    if match is None:
        return "unknown"
    if match.lastindex:
        return match.group(match.lastindex).strip()
    return match.group(0).strip()


def _parse_remote_size(stdout: str) -> int | None:
    stripped = stdout.strip()
    if not stripped:
        return None
    first_line = stripped.splitlines()[0].strip()
    if first_line.isdigit():
        return int(first_line)
    for line in stripped.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[4].isdigit():
            return int(parts[4])
    return None


def _build_probe_script(tools: tuple[str, ...]) -> str:
    lines = [
        "printf 'AUTH:OK\\n'",
        "printf 'HOSTNAME:%s\\n' \"$(hostname 2>/dev/null || uname -n 2>/dev/null || true)\"",
        "printf 'UNAME:%s\\n' \"$(uname -a 2>/dev/null || true)\"",
        (
            "if [ -r /etc/os-release ]; then "
            "os_name=$(. /etc/os-release 2>/dev/null && printf '%s' \"${PRETTY_NAME:-${NAME:-}}\"); "
            "else os_name=''; fi"
        ),
        "[ -n \"$os_name\" ] || os_name=$(uname -s 2>/dev/null || true)",
        "printf 'OS_NAME:%s\\n' \"$os_name\"",
    ]
    clean_tools = [t.strip() for t in tools if t.strip()]
    if clean_tools:
        quoted = " ".join(shlex.quote(t) for t in clean_tools)
        lines.append(
            f"for tool in {quoted}; do "
            "if command -v \"$tool\" >/dev/null 2>&1; then "
            "printf 'TOOL:%s:AVAILABLE\\n' \"$tool\"; "
            "else printf 'TOOL:%s:MISSING\\n' \"$tool\"; fi; "
            "done"
        )
    return "\n".join(lines)


def _parse_probe_output(stdout: str) -> tuple[bool, str, str, str, tuple[str, ...], tuple[str, ...]]:
    auth_ok = False
    hostname = ""
    uname = ""
    os_name = ""
    available: list[str] = []
    missing: list[str] = []
    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line == "AUTH:OK":
            auth_ok = True
        elif line.startswith("HOSTNAME:"):
            hostname = line.split(":", 1)[1].strip()
        elif line.startswith("UNAME:"):
            uname = line.split(":", 1)[1].strip()
        elif line.startswith("OS_NAME:"):
            os_name = line.split(":", 1)[1].strip()
        elif line.startswith("TOOL:"):
            parts = line.split(":", 2)
            if len(parts) == 3:
                tool_name, status = parts[1].strip(), parts[2].strip()
                if status == "AVAILABLE":
                    available.append(tool_name)
                elif status == "MISSING":
                    missing.append(tool_name)
    return auth_ok, hostname, uname, os_name, tuple(available), tuple(missing)


def _parse_telemetry_output(stdout: str) -> dict[str, Any]:
    sections: dict[str, list[str]] = {"UPTIME": [], "MEMINFO": [], "IP_LINK": []}
    current: str | None = None
    for raw_line in stdout.splitlines():
        stripped = raw_line.strip()
        if stripped == "===UPTIME===":
            current = "UPTIME"
            continue
        if stripped == "===MEMINFO===":
            current = "MEMINFO"
            continue
        if stripped == "===IP_LINK===":
            current = "IP_LINK"
            continue
        if current is not None and stripped:
            sections[current].append(stripped)

    uptime_str = sections["UPTIME"][0] if sections["UPTIME"] else ""
    meminfo: dict[str, str] = {}
    for line in sections["MEMINFO"]:
        if ":" in line:
            key, val = line.split(":", 1)
            meminfo[key.strip()] = val.strip()

    links: list[dict[str, str]] = []
    for line in sections["IP_LINK"]:
        parts = line.split()
        if len(parts) >= 2:
            links.append({"name": parts[0], "state": parts[1], "raw": line})
        else:
            links.append({"name": "", "state": "", "raw": line})

    return {
        "uptime": uptime_str,
        "meminfo": meminfo,
        "links": links,
    }


class _UnsupportedWifiFacade:
    def __init__(self, adapter: SshGenericDutAdapter) -> None:
        self._adapter = adapter

    def configure_radio(self, config: RadioConfig) -> None:
        self._adapter.require(Capability.WIFI_CONFIG)

    def configure_ssid(self, config: SsidConfig) -> None:
        self._adapter.require(Capability.WIFI_CONFIG)

    def list_stations(self) -> list[StationInfo]:
        self._adapter.require(Capability.WIFI_CONFIG)
        return []


class _UnsupportedDiagnosticsFacade:
    def __init__(self, adapter: SshGenericDutAdapter) -> None:
        self._adapter = adapter

    def run_ping(self, target: str, *, count: int = 4) -> dict[str, Any]:
        self._adapter.require(Capability.DIAGNOSTICS_API)
        return {}

    def run_traceroute(self, target: str) -> dict[str, Any]:
        self._adapter.require(Capability.DIAGNOSTICS_API)
        return {}

    def run_dns_lookup(self, hostname: str) -> dict[str, Any]:
        self._adapter.require(Capability.DIAGNOSTICS_API)
        return {}


class _SshGenericSystemFacade:
    def __init__(self, adapter: SshGenericDutAdapter) -> None:
        self._adapter = adapter

    def probe(self) -> ProbeResult:
        self._adapter.require(Capability.PROBE)
        return self._adapter._probe()

    def collect_telemetry(self) -> dict[str, Any]:
        self._adapter.require(Capability.TELEMETRY_DUMP)
        return self._adapter._collect_telemetry()

    def get_boot_state(self) -> BootState:
        self._adapter.require(Capability.PROBE)
        return self._adapter._get_boot_state()

    def reboot(self, *, wait_ready_s: float = 0.0) -> None:
        self._adapter.require(Capability.REBOOT)
        self._adapter._reboot_and_wait(timeout_s=wait_ready_s)

    def upgrade_firmware(self, request: UpgradeRequest) -> UpgradeResult:
        self._adapter.require(Capability.FIRMWARE_UPGRADE)
        return self._adapter._upgrade_firmware(request)


class SshGenericDutAdapter(BaseDutAdapter):
    """Vendor-neutral SSH DUT adapter driven by DutConfig commands and templates."""

    platform = "ssh-generic"
    capabilities = frozenset(
        {
            Capability.PROBE,
            Capability.TELEMETRY_DUMP,
            Capability.REBOOT,
            Capability.FIRMWARE_UPGRADE,
        }
    )

    def __init__(
        self,
        config: DutConfig,
        *,
        runner: CommandRunner | None = None,
        supervisor: ProcessSupervisor | None = None,
        state_dir: Path | None = None,
        sleep_fn: Callable[[float], None] = time.sleep,
        monotonic_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config
        self._runner: CommandRunner = runner if runner is not None else LocalRunner()
        effective_state_dir = state_dir if state_dir is not None else Path(tempfile.gettempdir()) / "netlab"
        self._supervisor = (
            supervisor
            if supervisor is not None
            else ProcessSupervisor(self._runner, state_dir=effective_state_dir)
        )
        self._sleep_fn = sleep_fn
        self._monotonic_fn = monotonic_fn
        self.wifi = _UnsupportedWifiFacade(self)
        self.system = _SshGenericSystemFacade(self)
        self.diagnostics = _UnsupportedDiagnosticsFacade(self)

    def _is_dry_run(self) -> bool:
        return isinstance(self._runner, DryRunRunner)

    def _scope_for_netns(self, netns: str | None) -> tuple[str | None, CommandRunner, SshTransport]:
        effective = (self._config.netns if netns is None else netns).strip()
        scoped_runner: CommandRunner = (
            NetnsRunner(effective, self._runner) if effective else self._runner
        )
        return (effective or None), scoped_runner, SshTransport(self._config, scoped_runner)

    def _probe(self) -> ProbeResult:
        _, scoped_runner, transport = self._scope_for_netns(None)
        ping_res = scoped_runner.run(
            ["ping", "-c", "1", "-W", "2", self._config.host],
            check=False,
            timeout_s=5.0,
        )
        rtt_ms = _parse_ping_rtt_ms(ping_res.stdout) if ping_res.returncode == 0 else None

        script = _build_probe_script(self._config.probe_tools)
        try:
            ssh_res = transport.execute(["sh", "-c", script], timeout_s=15.0)
        except CommandError as exc:
            raise DutConnectivityError(
                f"SSH probe failed for {self._config.user}@{self._config.host}:{self._config.port}: {exc}"
            ) from exc

        if self._is_dry_run():
            clean_tools = tuple(t.strip() for t in self._config.probe_tools if t.strip())
            return ProbeResult(
                reachable=True,
                rtt_ms=None,
                hostname=self._config.host,
                os_name="dry-run",
                uname="",
                tools_available=clean_tools,
                tools_missing=(),
            )

        auth_ok, hostname, uname, os_name, available, missing = _parse_probe_output(ssh_res.stdout)
        if not auth_ok:
            raise DutConnectivityError(
                f"SSH probe did not receive AUTH:OK from {self._config.user}@{self._config.host}:{self._config.port}"
            )
        return ProbeResult(
            reachable=True,
            rtt_ms=rtt_ms,
            hostname=hostname,
            os_name=os_name,
            uname=uname,
            tools_available=available,
            tools_missing=missing,
        )

    def _get_boot_state(self, *, netns: str | None = None) -> BootState:
        cmd = self._config.bootstate_cmd.strip()
        if not cmd:
            return BootState(active_bank="unknown", sequence="unknown", raw_output="")
        _, _, transport = self._scope_for_netns(netns)
        try:
            res = transport.execute(["sh", "-c", cmd], timeout_s=15.0)
        except CommandError as exc:
            if _is_connectivity_failure(exc):
                raise DutConnectivityError(
                    f"SSH connection failed while querying boot state on {self._config.host}: {exc}"
                ) from exc
            raise

        if self._is_dry_run():
            return BootState(active_bank="unknown", sequence="unknown", raw_output="")

        active_bank = _extract_regex(
            self._config.bootstate_bank_regex,
            res.stdout,
            field_name="dut.bootstate_bank_regex",
        )
        sequence = _extract_regex(
            self._config.bootstate_seq_regex,
            res.stdout,
            field_name="dut.bootstate_seq_regex",
        )
        return BootState(active_bank=active_bank, sequence=sequence, raw_output=res.stdout)

    def _collect_telemetry(self) -> dict[str, Any]:
        _, _, transport = self._scope_for_netns(None)
        script = "\n".join(
            [
                "printf '===UPTIME===\\n'",
                "uptime 2>/dev/null || cat /proc/uptime 2>/dev/null || true",
                "printf '===MEMINFO===\\n'",
                "grep -E '^(MemTotal|MemFree|MemAvailable|Buffers|Cached):' /proc/meminfo 2>/dev/null || head -n 5 /proc/meminfo 2>/dev/null || true",
                "printf '===IP_LINK===\\n'",
                "ip -br link 2>/dev/null || ip link show 2>/dev/null || true",
            ]
        )
        try:
            res = transport.execute(["sh", "-c", script], timeout_s=20.0)
        except CommandError as exc:
            if _is_connectivity_failure(exc):
                raise DutConnectivityError(
                    f"SSH connection failed while collecting telemetry on {self._config.host}: {exc}"
                ) from exc
            raise

        if self._is_dry_run():
            telemetry: dict[str, Any] = {"uptime": "", "meminfo": {}, "links": []}
        else:
            telemetry = _parse_telemetry_output(res.stdout)

        boot_state = self._get_boot_state() if self._config.bootstate_cmd.strip() else None
        telemetry["boot_state"] = boot_state.to_dict() if boot_state is not None else None
        return telemetry

    def _reboot_and_wait(self, *, timeout_s: float, netns: str | None = None) -> float | None:
        if not math.isfinite(timeout_s):
            raise ConfigError(f"timeout_s must be finite, got {timeout_s}")
        _, scoped_runner, transport = self._scope_for_netns(netns)
        started = self._monotonic_fn()
        try:
            transport.execute(["sh", "-c", "sync; sync; reboot"], timeout_s=15.0)
        except CommandError as exc:
            stderr_low = exc.stderr.lower()
            if not (exc.returncode == 255 and any(m in stderr_low for m in _REBOOT_DISCONNECT_MARKERS)):
                if _is_connectivity_failure(exc):
                    raise DutConnectivityError(
                        f"SSH connection failed while rebooting {self._config.host}: {exc}"
                    ) from exc
                raise

        if timeout_s <= 0:
            return None
        if self._is_dry_run():
            scoped_runner.run(["ping", "-c", "1", "-W", "2", self._config.host], check=False, timeout_s=5.0)
            transport.execute(["sh", "-c", "printf 'READY\\n'"], timeout_s=10.0)
            return 0.0

        deadline = started + timeout_s
        grace_s = min(3.0, timeout_s * 0.1)
        if grace_s > 0:
            self._sleep_fn(grace_s)

        poll_interval_s = min(2.0, max(0.1, timeout_s * 0.1))
        while True:
            ping_res = scoped_runner.run(
                ["ping", "-c", "1", "-W", "2", self._config.host],
                check=False,
                timeout_s=5.0,
            )
            if ping_res.returncode == 0:
                try:
                    ready_res = transport.execute(["sh", "-c", "printf 'READY\\n'"], timeout_s=10.0)
                    if ready_res.returncode == 0:
                        return round(max(0.0, self._monotonic_fn() - started), 3)
                except CommandError:
                    pass

            now = self._monotonic_fn()
            if now >= deadline:
                raise DutConnectivityError(
                    f"DUT {self._config.host} did not recover within {timeout_s:.1f}s after reboot"
                )
            self._sleep_fn(min(poll_interval_s, deadline - now))

    def _run_image_prepare(
        self,
        raw_image: Path,
        prepared_path: Path,
        *,
        dry_run: bool,
    ) -> None:
        template = self._config.image_prepare_cmd.strip()
        if any(op in template for op in _SHELL_METACHARS):
            cmd_str = _render_template(
                template,
                {
                    "input": shlex.quote(str(raw_image)),
                    "output": shlex.quote(str(prepared_path)),
                },
            )
            argv: Sequence[str] = ["sh", "-c", cmd_str]
        else:
            try:
                raw_tokens = shlex.split(template)
            except ValueError as exc:
                raise ConfigError(f"Invalid dut.image_prepare_cmd quoting: {exc}") from exc
            argv = [
                _render_template(
                    tok,
                    {
                        "input": str(raw_image),
                        "output": str(prepared_path),
                    },
                )
                for tok in raw_tokens
            ]

        try:
            self._runner.run(argv, check=True, timeout_s=300.0)
        except CommandError as exc:
            raise DutUpgradeError(f"image_prepare_cmd failed: {exc}") from exc

        if not dry_run:
            if not prepared_path.is_file() or prepared_path.stat().st_size <= 0:
                raise DutUpgradeError(
                    f"image_prepare_cmd completed without creating non-empty output file: {prepared_path}"
                )

    def _resolve_source_ip(self, scoped_runner: CommandRunner, *, dry_run: bool) -> tuple[str, str]:
        try:
            route_res = scoped_runner.run(
                ["ip", "-4", "route", "get", self._config.host],
                check=True,
                timeout_s=10.0,
            )
        except CommandError as exc:
            raise DutUpgradeError(
                f"Failed to resolve route source IP to {self._config.host}: {exc}"
            ) from exc

        if dry_run:
            return "192.0.2.10", "192.0.2.10"

        match = re.search(r"\bsrc\s+(\S+)", route_res.stdout)
        if not match:
            raise DutUpgradeError(
                f"Could not parse source IP from `ip -4 route get {self._config.host}` output: {route_res.stdout!r}"
            )
        src_raw = match.group(1)
        try:
            ip_obj = ipaddress.ip_address(src_raw)
        except ValueError as exc:
            raise DutUpgradeError(f"Invalid route source IP {src_raw!r}: {exc}") from exc
        url_host = f"[{src_raw}]" if ip_obj.version == 6 else src_raw
        return src_raw, url_host

    @staticmethod
    def _run_upgrade_ssh(
        transport: SshTransport,
        command: str,
        *,
        stage: str,
        timeout_s: float,
    ) -> CommandResult:
        try:
            return transport.execute(["sh", "-c", command], timeout_s=timeout_s)
        except CommandError as exc:
            if _is_connectivity_failure(exc):
                raise DutConnectivityError(f"SSH connection lost during {stage}: {exc}") from exc
            raise DutUpgradeError(f"Firmware {stage} failed: {exc}") from exc

    def _validate_upgrade_request(self, request: UpgradeRequest, *, dry_run: bool) -> tuple[Path, int]:
        if not self._config.flash_cmd_template.strip():
            raise ConfigError("dut.flash_cmd_template must be configured for firmware upgrade")
        if not self._config.download_cmd_template.strip():
            raise ConfigError("dut.download_cmd_template must be configured for firmware upgrade")

        http_port = request.http_port if request.http_port is not None else self._config.http_port
        if isinstance(http_port, bool) or not isinstance(http_port, int) or not (1 <= http_port <= 65535):
            raise ConfigError(f"Invalid http_port: {http_port!r} (expected 1..65535)")
        if not math.isfinite(request.reboot_timeout_s):
            raise ConfigError(f"reboot_timeout_s must be finite, got {request.reboot_timeout_s}")
        if request.reboot and request.reboot_timeout_s <= 0:
            raise ConfigError(f"reboot_timeout_s must be > 0, got {request.reboot_timeout_s}")

        raw_image = Path(request.image_path)
        if not dry_run:
            if not raw_image.is_file() or raw_image.stat().st_size <= 0:
                raise DutUpgradeError(f"Firmware image file does not exist or is empty: {raw_image}")
        return raw_image, http_port

    def _upgrade_firmware(self, request: UpgradeRequest) -> UpgradeResult:
        dry_run = self._is_dry_run()
        raw_image, http_port = self._validate_upgrade_request(request, dry_run=dry_run)

        effective_netns, scoped_runner, transport = self._scope_for_netns(request.netns)
        http_job_id = f"dut-http-{http_port}"
        remote_dir = self._config.remote_tmp_dir.rstrip("/") or "/var/tmp"
        remote_image = ""
        remote_file_pending = False
        http_started = False
        http_stopped = False
        prepare_tmpdir: tempfile.TemporaryDirectory[str] | None = None

        try:
            if self._config.image_prepare_cmd.strip():
                if dry_run:
                    serve_path = Path(tempfile.gettempdir()) / "netlab-dry-run" / raw_image.name
                    self._run_image_prepare(raw_image, serve_path, dry_run=True)
                    image_bytes = raw_image.stat().st_size if raw_image.is_file() else 0
                else:
                    prepare_tmpdir = tempfile.TemporaryDirectory(prefix="netlab-fw-prep-")
                    serve_path = Path(prepare_tmpdir.name) / raw_image.name
                    self._run_image_prepare(raw_image, serve_path, dry_run=False)
                    image_bytes = serve_path.stat().st_size
            else:
                serve_path = raw_image
                image_bytes = raw_image.stat().st_size if raw_image.is_file() else 0

            has_bootstate = bool(self._config.bootstate_cmd.strip())
            pre_boot = self._get_boot_state(netns=effective_netns) if has_bootstate else None

            src_ip, url_host = self._resolve_source_ip(scoped_runner, dry_run=dry_run)
            http_cmd = [
                "python3",
                "-m",
                "http.server",
                str(http_port),
                "--bind",
                src_ip,
                "--directory",
                str(serve_path.parent),
            ]
            if dry_run:
                scoped_runner.run(http_cmd, check=False)
            else:
                self._supervisor.spawn(http_job_id, http_cmd, netns=effective_netns)
                http_started = True
                if not self._supervisor.wait_port_listening(
                    effective_netns,
                    "tcp",
                    http_port,
                    timeout_s=5.0,
                    poll_interval_s=0.1,
                ):
                    raise DutUpgradeError(f"Ephemeral HTTP server failed to listen on port {http_port}")

            remote_image = f"{remote_dir}/{serve_path.name}"
            q_remote = shlex.quote(remote_image)
            url = f"http://{url_host}:{http_port}/{urllib.parse.quote(serve_path.name)}"
            download_cmd = _render_template(
                self._config.download_cmd_template,
                {
                    "remote_image": q_remote,
                    "url": shlex.quote(url),
                    "image_name": shlex.quote(serve_path.name),
                    "host": shlex.quote(url_host),
                    "port": str(http_port),
                },
            )
            remote_file_pending = True
            self._run_upgrade_ssh(transport, download_cmd, stage="download", timeout_s=300.0)

            size_cmd = f"stat -c %s {q_remote} 2>/dev/null || ls -l {q_remote}"
            size_res = self._run_upgrade_ssh(transport, size_cmd, stage="size verification", timeout_s=15.0)
            if not dry_run:
                remote_bytes = _parse_remote_size(size_res.stdout)
                if remote_bytes is None:
                    raise DutUpgradeError(
                        f"Could not parse remote firmware size for {remote_image}: {size_res.stdout!r}"
                    )
                if remote_bytes != image_bytes:
                    raise DutUpgradeError(
                        f"Remote firmware size mismatch for {serve_path.name}: "
                        f"expected {image_bytes} bytes, got {remote_bytes} bytes"
                    )

            flash_cmd = _render_template(
                self._config.flash_cmd_template,
                {
                    "remote_image": q_remote,
                    "image_name": shlex.quote(serve_path.name),
                    "url": shlex.quote(url),
                },
            )
            flash_res = self._run_upgrade_ssh(transport, flash_cmd, stage="flash", timeout_s=300.0)

            markers = tuple(m for m in self._config.flash_success_markers if m)
            if markers and not dry_run:
                combined = f"{flash_res.stdout}\n{flash_res.stderr}"
                if not any(marker in combined for marker in markers):
                    raise DutUpgradeError(
                        f"Firmware flash output did not contain any expected success marker {markers!r}"
                    )

            # Remove temporary remote image and stop HTTP server immediately before reboot.
            try:
                transport.execute(["sh", "-c", f"rm -f {q_remote}"], timeout_s=15.0)
            except CommandError:
                pass
            remote_file_pending = False
            if http_started and not http_stopped:
                self._supervisor.stop(http_job_id)
                http_stopped = True

            if not request.reboot:
                return UpgradeResult(
                    image_name=serve_path.name,
                    image_bytes=image_bytes,
                    pre_boot=pre_boot,
                    post_boot=None,
                    bank_switched=None,
                    rebooted=False,
                    reboot_recovery_s=None,
                )

            reboot_recovery_s = self._reboot_and_wait(
                timeout_s=request.reboot_timeout_s,
                netns=effective_netns,
            )
            post_boot = self._get_boot_state(netns=effective_netns) if has_bootstate else None

            bank_switched: bool | None = None
            if (
                not dry_run
                and pre_boot is not None
                and post_boot is not None
                and pre_boot.active_bank != "unknown"
                and post_boot.active_bank != "unknown"
            ):
                bank_switched = pre_boot.active_bank != post_boot.active_bank
                if not bank_switched and not request.allow_same_bank:
                    raise DutUpgradeError(
                        f"DUT remained on active bank '{post_boot.active_bank}' after reboot "
                        "(pass allow_same_bank=True to override)"
                    )

            return UpgradeResult(
                image_name=serve_path.name,
                image_bytes=image_bytes,
                pre_boot=pre_boot,
                post_boot=post_boot,
                bank_switched=bank_switched,
                rebooted=True,
                reboot_recovery_s=reboot_recovery_s,
            )
        finally:
            try:
                if remote_file_pending and remote_image and not dry_run:
                    try:
                        transport.execute(["sh", "-c", f"rm -f {shlex.quote(remote_image)}"], timeout_s=15.0)
                    except Exception:
                        pass
            finally:
                try:
                    if http_started and not http_stopped:
                        self._supervisor.stop(http_job_id)
                        http_stopped = True
                finally:
                    if prepare_tmpdir is not None:
                        prepare_tmpdir.cleanup()
