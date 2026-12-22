"""Unified CWMP service manager orchestrating Python mock daemons or GenieACS Docker stack."""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path
from typing import Any, Callable

from netlab.config import LabConfig
from netlab.config.models import preserve_sudo_owner
from netlab.exceptions import ConfigError
from netlab.infra.netlink_cli import NetlinkCli
from netlab.infra.safety import SafetyGuard
from netlab.runner import CommandRunner, DryRunRunner, ProcessSupervisor

from .certs import ensure_tls_certificate
from .genieacs_manager import CWMP_HOST_VETH, GenieAcsManager
from .models import CWMP_STATE_SCHEMA_VERSION, CwmpServiceStatus, load_interconnect_state


class CwmpServiceManager:
    """Controls CWMP services for both 'mock' (pure Python) and 'genieacs' (Docker) backends."""

    def __init__(
        self,
        config: LabConfig,
        runner: CommandRunner,
        supervisor: ProcessSupervisor,
        netlink: NetlinkCli,
        *,
        which_fn: Callable[[str], str | None] = shutil.which,
        euid_fn: Callable[[], int] = os.geteuid,
        check_root: bool = True,
    ) -> None:
        self._cfg = config
        self._runner = runner
        self._supervisor = supervisor
        self._netlink = netlink
        self._which = which_fn
        self._safety = SafetyGuard(netlink, which_fn=which_fn, euid_fn=euid_fn)
        self._check_root = check_root
        self.genieacs = GenieAcsManager(
            config,
            runner,
            netlink,
            which_fn=which_fn,
            euid_fn=euid_fn,
            check_root=check_root,
        )

    def _python_env(self) -> dict[str, str]:
        src_dir = str(self._cfg.paths.repo_root / "src")
        existing = os.environ.get("PYTHONPATH", "")
        return {"PYTHONPATH": f"{src_dir}{os.pathsep}{existing}" if existing else src_dir}

    def _resolve_wan_ns_and_iface(self) -> tuple[str | None, str]:
        wan_ns = self._cfg.topology.wan_ns
        if self._netlink.netns_exists(wan_ns):
            for cand in ("eth0", "eth-wan"):
                if self._netlink.link_exists(cand, netns=wan_ns):
                    return wan_ns, cand
            return wan_ns, "eth0"
        return None, ""

    def _ensure_wan_cwmp_ips(self, wan_ns: str, iface: str) -> None:
        c = self._cfg.cwmp
        w = self._cfg.wan
        addrs = self._netlink.list_addrs(netns=wan_ns, family="4")
        present = {
            info.get("local")
            for entry in addrs
            if entry.get("ifname") == iface
            for info in entry.get("addr_info", [])
        }
        for ip_addr in (c.server_ip, c.unauthorized_ip):
            if ip_addr and ip_addr not in present:
                self._netlink.replace_addr(f"{ip_addr}/{w.ipv4_prefix}", iface, netns=wan_ns)

    def _render_mock_config_xml(self) -> Path:
        c = self._cfg.cwmp
        w = self._cfg.wan
        dst = self._cfg.paths.state_dir / "cwmp" / "files" / "config.xml"
        src = self._cfg.paths.templates_dir / "cwmp" / "config.xml.in"
        if src.is_file():
            text = src.read_text(encoding="utf-8")
            for tok, val in {
                "@CWMP_SERVER_IP@": c.server_ip,
                "@FILE_SERVER_PORT@": str(c.file_server_port),
                "@WAN_DNS_DOMAIN@": w.dns_domain,
                "@CR_ALLOWED_SUBNET1@": c.cr_allowed_subnets[0] if len(c.cr_allowed_subnets) > 0 else "10.10.0.0/25",
                "@CR_ALLOWED_SUBNET2@": c.cr_allowed_subnets[1] if len(c.cr_allowed_subnets) > 1 else "198.51.100.0/24",
            }.items():
                text = text.replace(tok, val)
            if not isinstance(self._runner, DryRunRunner):
                dst.parent.mkdir(parents=True, exist_ok=True)
                preserve_sudo_owner(dst.parent)
                dst.write_text(text, encoding="utf-8")
                preserve_sudo_owner(dst)
        return dst

    def start_mock(
        self,
        *,
        acs_mode: str = "normal",
        next_rpc: str = "download_config",
        netns: str | None = None,
    ) -> CwmpServiceStatus:
        """Spawn Mock ACS, Mock File Server, and Mock STUN Server via ProcessSupervisor."""
        is_dry = isinstance(self._runner, DryRunRunner)
        wan_ns, wan_iface = self._resolve_wan_ns_and_iface()
        target_ns = netns if netns is not None else wan_ns

        if target_ns and not is_dry and self._check_root:
            self._safety.require_root("netlab cwmp up (mock in netns)")

        if not is_dry:
            self._cfg.paths.ensure_dirs()
            (self._cfg.paths.log_dir / "cwmp").mkdir(parents=True, exist_ok=True)
            preserve_sudo_owner(self._cfg.paths.log_dir / "cwmp")

        if target_ns and wan_iface:
            self._ensure_wan_cwmp_ips(target_ns, wan_iface)

        c = self._cfg.cwmp
        state = self._cfg.paths.state_dir
        log_dir = self._cfg.paths.log_dir / "cwmp"
        certs_dir = state / "cwmp" / "certs"
        cert_path, key_path = ensure_tls_certificate(
            certs_dir,
            self._runner,
            server_ip=c.server_ip,
            dns_domain=self._cfg.wan.dns_domain,
            dns_hosts=c.dns_hosts,
        )
        cfg_xml = self._render_mock_config_xml()
        py_bin = self._which("python3") or sys.executable
        py_env = self._python_env()
        scheme = "https" if c.tls_enabled else "http"
        acs_port = c.acs_https_port if c.tls_enabled else c.acs_http_port

        acs_argv = [
            py_bin, "-m", "netlab.cwmp.mock_acs",
            "--host", "0.0.0.0",
            "--port", str(acs_port),
            "--mode", acs_mode,
            "--rpc", next_rpc,
            "--username", c.cwmp_username,
            "--password", c.cwmp_password,
            "--file-server-url", f"{scheme}://{c.server_ip}:{c.file_server_port}/config.xml",
            "--audit-log", str(log_dir / "acs_audit.jsonl"),
            "--state-file", str(state / "cwmp-acs-state.json"),
        ]
        if c.tls_enabled:
            acs_argv.extend(["--tls", "--cert", str(cert_path), "--key", str(key_path)])

        fs_argv = [
            py_bin, "-m", "netlab.cwmp.mock_file_server",
            "--host", "0.0.0.0",
            "--port", str(c.file_server_port),
            "--config-xml", str(cfg_xml),
            "--files-dir", str(state / "cwmp" / "files"),
            "--audit-log", str(log_dir / "file_server_audit.jsonl"),
        ]
        if c.tls_enabled:
            fs_argv.extend(["--tls", "--cert", str(cert_path), "--key", str(key_path)])

        stun_argv = [
            py_bin, "-m", "netlab.cwmp.mock_stun",
            "--host", "0.0.0.0",
            "--port", str(c.stun_port),
            "--audit-log", str(log_dir / "stun_audit.jsonl"),
        ]

        warnings: list[str] = []
        for job_id, pid_name, log_name, argv, proto, port in (
            ("cwmp-mock-acs", "cwmp-mock-acs.pid", "mock_acs.log", acs_argv, "tcp", acs_port),
            ("cwmp-mock-fs", "cwmp-mock-fs.pid", "mock_file_server.log", fs_argv, "tcp", c.file_server_port),
            ("cwmp-mock-stun", "cwmp-mock-stun.pid", "mock_stun.log", stun_argv, "udp", c.stun_port),
        ):
            pidfile = state / pid_name
            self._supervisor.stop_pidfile(pidfile)
            self._supervisor.spawn(
                job_id,
                argv,
                netns=target_ns,
                pidfile=pidfile,
                log_path=log_dir / log_name,
                env=py_env,
            )
            if target_ns and not is_dry:
                if not self._supervisor.wait_port_listening(target_ns, proto, port, timeout_s=3.0, poll_interval_s=0.1):
                    warnings.append(f"{job_id} did not report listening on {proto}/{port} within 3s.")

        st = self.status(backend="mock")
        if warnings:
            return CwmpServiceStatus(
                schema_version=st.schema_version,
                backend=st.backend,
                active=st.active,
                namespace=st.namespace,
                server_ip=st.server_ip,
                daemons=st.daemons,
                containers=st.containers,
                interconnect=st.interconnect,
                endpoints=st.endpoints,
                warnings=[*st.warnings, *warnings],
            )
        return st

    def stop_mock(self) -> None:
        state = self._cfg.paths.state_dir
        for pid_name in ("cwmp-mock-acs.pid", "cwmp-mock-fs.pid", "cwmp-mock-stun.pid"):
            self._supervisor.stop_pidfile(state / pid_name)

    def up(
        self,
        *,
        backend: str | None = None,
        mode: str = "auto",
        acs_mode: str = "normal",
        next_rpc: str = "download_config",
        target_ns: str = "",
        target_bridge: str = "",
        wait_ready_s: float = 30.0,
    ) -> CwmpServiceStatus:
        selected = backend or self._cfg.cwmp.backend
        if selected == "mock":
            ns = "" if mode == "host" else (target_ns or None)
            return self.start_mock(acs_mode=acs_mode, next_rpc=next_rpc, netns=ns)
        if selected == "genieacs":
            return self.genieacs.up(
                mode=mode,
                target_ns=target_ns,
                target_bridge=target_bridge,
                wait_ready_s=wait_ready_s,
            )
        raise ConfigError(f"Unsupported CWMP backend: {selected!r}")

    def down(self, *, backend: str | None = None) -> None:
        selected = backend or "all"
        if selected in {"mock", "all"}:
            self.stop_mock()
        if selected in {"genieacs", "all"}:
            if selected == "genieacs" or load_interconnect_state(self.genieacs.state_file) is not None or self.genieacs.compose_file.is_file():
                self.genieacs.down()

    def teardown_if_active(self) -> None:
        """Safe cleanup hook invoked by TopologyManager.cleanup()."""
        self.stop_mock()
        if load_interconnect_state(self.genieacs.state_file) is not None or self._netlink.link_exists(CWMP_HOST_VETH):
            self.genieacs.unlink_wan()

    def status(self, *, backend: str | None = None) -> CwmpServiceStatus:
        selected = backend or self._cfg.cwmp.backend
        if selected == "genieacs":
            return self.genieacs.status()
        c = self._cfg.cwmp
        state = self._cfg.paths.state_dir
        daemons: dict[str, int | None] = {}
        for name, pid_file in (
            ("cwmp-mock-acs", state / "cwmp-mock-acs.pid"),
            ("cwmp-mock-fs", state / "cwmp-mock-fs.pid"),
            ("cwmp-mock-stun", state / "cwmp-mock-stun.pid"),
        ):
            if self._supervisor.is_pidfile_running(pid_file):
                try:
                    daemons[name] = int(pid_file.read_text(encoding="utf-8").strip())
                except (OSError, ValueError):
                    daemons[name] = None
            else:
                daemons[name] = None
        wan_ns, _ = self._resolve_wan_ns_and_iface()
        scheme = "https" if c.tls_enabled else "http"
        acs_port = c.acs_https_port if c.tls_enabled else c.acs_http_port
        host_ip = c.server_ip if wan_ns else "127.0.0.1"
        return CwmpServiceStatus(
            schema_version=CWMP_STATE_SCHEMA_VERSION,
            backend="mock",
            active=any(pid is not None for pid in daemons.values()),
            namespace=wan_ns or "",
            server_ip=c.server_ip,
            daemons=daemons,
            endpoints={
                "cwmp_acs": f"{scheme}://{host_ip}:{acs_port}/",
                "file_server": f"{scheme}://{host_ip}:{c.file_server_port}/config.xml",
                "stun": f"udp://{host_ip}:{c.stun_port}",
            },
        )
