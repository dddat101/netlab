"""Upstream WAN service manager: Kea DHCPv4/v6 + radvd, dnsmasq fallback, local WAN DNS, and TFTP."""

from __future__ import annotations

import ipaddress
import os
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from netlab.config import LabConfig
from netlab.config.models import preserve_sudo_owner
from netlab.exceptions import ConfigError, NetlabError
from netlab.runner import CommandRunner, DryRunRunner, ProcessSupervisor

from .netlink_cli import NetlinkCli
from .safety import SafetyGuard

_RA_MODE_FLAGS: dict[str, tuple[str, str, str]] = {
    "slaac": ("off", "off", "on"),
    "stateless": ("off", "on", "on"),
    "stateful": ("on", "on", "off"),
    "stateful-pd": ("on", "on", "off"),
    "pd-only": ("off", "on", "on"),
    "ds-lite": ("on", "on", "off"),
    "dual-stack": ("on", "on", "on"),
}


def encode_dhcp_option43_acs_url(acs_url: str, *, colon_separated: bool = False) -> str:
    """Encode TR-069 ACS URL as DHCPv4 Option 43 sub-option 1 (TLV: 0x01 <len> <ascii>)."""
    raw = acs_url.strip().encode("ascii")
    if not raw or len(raw) > 253:
        raise ConfigError(f"Invalid DHCP Option 43 ACS URL length ({len(raw)} bytes)")
    tlv = bytes([1, len(raw)]) + raw
    if colon_separated:
        return ":".join(f"{b:02x}" for b in tlv)
    return tlv.hex()


@dataclass(frozen=True)
class WanServiceStatus:
    namespace: str
    interface: str
    daemons: dict[str, int | None]
    leases: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


class WanServiceManager:
    """Controls Kea DHCPv4/DHCPv6, radvd, dnsmasq fallback, and authoritative WAN DNS in ns-wan."""

    def __init__(
        self,
        config: LabConfig,
        runner: CommandRunner,
        supervisor: ProcessSupervisor,
        netlink: NetlinkCli,
        *,
        which_fn: Callable[[str], str | None] = shutil.which,
        check_root: bool = True,
    ) -> None:
        self._cfg = config
        self._runner = runner
        self._supervisor = supervisor
        self._netlink = netlink
        self._which = which_fn
        self._safety = SafetyGuard(netlink, which_fn=which_fn)
        self._check_root = check_root

    def _wan_ns(self) -> str:
        return self._cfg.topology.wan_ns

    def _wan_iface(self) -> str:
        ns = self._wan_ns()
        if self._netlink.netns_exists(ns):
            if self._netlink.link_exists("eth0", netns=ns):
                return "eth0"
            if self._netlink.link_exists("eth-wan", netns=ns):
                return "eth-wan"
        return "eth0"

    def _ip_flags(self) -> tuple[bool, bool]:
        ver = self._cfg.topology.ip_version.lower()
        is_v4 = ver not in {"6", "v6", "ipv6"}
        is_v6 = ver not in {"4", "v4", "ipv4"}
        return is_v4, is_v6

    def _resolve_ra_flags(self) -> tuple[str, str, str]:
        w = self._cfg.wan
        default_m, default_o, default_a = _RA_MODE_FLAGS.get(w.ipv6_mode, ("on", "on", "on"))
        return (
            w.ra_managed_flag or default_m,
            w.ra_other_config_flag or default_o,
            w.ra_autonomous_flag or default_a,
        )

    def render_template(self, template_name: str, iface: str, dst: Path) -> Path:
        src = self._cfg.paths.templates_dir / template_name
        if not src.is_file():
            raise ConfigError(f"WAN template not found: {src}")
        w = self._cfg.wan
        ra_m, ra_o, ra_a = self._resolve_ra_flags()
        v4_dns = f"{w.ipv4_dns}, {w.ipv4_dns2}" if w.ipv4_dns2 else w.ipv4_dns
        v6_dns = f"{w.ipv6_dns}, {w.ipv6_dns2}" if w.ipv6_dns2 else w.ipv6_dns
        v6_rdnss = f"{w.ipv6_dns} {w.ipv6_dns2}" if w.ipv6_dns2 else w.ipv6_dns

        opt43_url = w.dhcp_option43_acs_url.strip()
        if opt43_url:
            opt43_hex = encode_dhcp_option43_acs_url(opt43_url, colon_separated=False)
            opt43_comma = ","
            opt43_block = (
                '          {\n'
                '            "code": 43,\n'
                '            "csv-format": false,\n'
                f'            "data": "{opt43_hex}"\n'
                '          }'
            )
        else:
            opt43_comma = ""
            opt43_block = ""

        replacements = {
            "@DUT_IF@": iface,
            "@WAN_IPV4_SUBNET@": w.ipv4_subnet,
            "@WAN_IPV4_POOL_START@": w.ipv4_pool_start,
            "@WAN_IPV4_POOL_END@": w.ipv4_pool_end,
            "@WAN_IPV4_ROUTER@": w.ipv4_ip,
            "@WAN_IPV4_DNS@": v4_dns,
            "@WAN_IPV4_DNS1@": w.ipv4_dns,
            "@WAN_IPV4_DNS2@": w.ipv4_dns2 or "8.8.8.8",
            "@OPTION43_COMMA@": opt43_comma,
            "@OPTION43_BLOCK@": opt43_block,
            "@WAN_IPV6_PREFIX@": w.ipv6_prefix,
            "@WAN_IPV6_POOL_START@": w.ipv6_pool_start,
            "@WAN_IPV6_POOL_END@": w.ipv6_pool_end,
            "@PD_PREFIX@": w.pd_prefix,
            "@PD_PREFIX_LEN@": str(w.pd_prefix_len),
            "@PD_DELEGATED_LEN@": str(w.pd_delegated_len),
            "@WAN_IPV6_DNS@": v6_dns,
            "@WAN_IPV6_RDNSS@": v6_rdnss,
            "@WAN_DNS_DOMAIN@": w.dns_domain,
            "@RA_MANAGED_FLAG@": ra_m,
            "@RA_OTHER_CONFIG_FLAG@": ra_o,
            "@RA_AUTONOMOUS_FLAG@": ra_a,
            "@AFTR_NAME@": w.aftr_name,
            "@DHCP_VALID_LIFETIME_SEC@": str(w.dhcp_valid_lifetime_sec),
            "@DHCP_RENEW_TIMER_SEC@": str(w.dhcp_renew_timer_sec),
            "@DHCP_REBIND_TIMER_SEC@": str(w.dhcp_rebind_timer_sec),
            "@DHCP6_PREFERRED_LIFETIME_SEC@": str(w.dhcp6_preferred_lifetime_sec),
            "@RA_LIFETIME_SEC@": str(w.ra_lifetime_sec),
            "@RA_MIN_INTERVAL_SEC@": str(w.ra_min_interval_sec),
            "@RA_MAX_INTERVAL_SEC@": str(w.ra_max_interval_sec),
        }
        rendered = src.read_text(encoding="utf-8")
        for token, value in replacements.items():
            rendered = rendered.replace(token, value)
        if not isinstance(self._runner, DryRunRunner):
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(rendered, encoding="utf-8")
        return dst

    def _is_daemon_alive(self, job_id: str, pidfile: Path) -> bool:
        if isinstance(self._runner, DryRunRunner):
            return True
        if job_id in getattr(self._supervisor, "_procs", {}):
            return self._supervisor.is_job_alive(job_id, settle_s=0.15)
        if not self._supervisor.is_job_alive(job_id, settle_s=0.0):
            # Support unit tests that stub spawn() + is_pidfile_running() directly
            return self._supervisor.is_pidfile_running(pidfile)
        return True

    def _prepare_kea_runtime(self) -> None:
        if self._which("apparmor_parser"):
            self._runner.run(["apparmor_parser", "-R", "/etc/apparmor.d/usr.sbin.kea-dhcp4"], check=False)
            self._runner.run(["apparmor_parser", "-R", "/etc/apparmor.d/usr.sbin.kea-dhcp6"], check=False)
        if not isinstance(self._runner, DryRunRunner):
            (self._cfg.paths.state_dir / "kea").mkdir(parents=True, exist_ok=True)
            for run_dir in ("/run/kea", "/run/lock/kea"):
                try:
                    os.makedirs(run_dir, exist_ok=True)
                    os.chmod(run_dir, 0o755)
                except OSError:
                    pass

    def _start_kea_v4(self, iface: str) -> bool:
        if not self._which("kea-dhcp4"):
            return False
        self._prepare_kea_runtime()
        state = self._cfg.paths.state_dir
        pidfile = state / "kea-dhcp4.pid"
        conffile = self.render_template("kea-dhcp4.conf.in", iface, state / "kea-dhcp4.conf")
        self._supervisor.stop_pidfile(pidfile)
        self._supervisor.spawn(
            "kea-dhcp4",
            ["kea-dhcp4", "-c", str(conffile)],
            netns=self._wan_ns(),
            pidfile=pidfile,
            log_path=self._cfg.paths.log_dir / "kea-dhcp4.log",
        )
        return self._is_daemon_alive("kea-dhcp4", pidfile)

    def _start_kea_v6(self, iface: str) -> bool:
        if not self._which("kea-dhcp6"):
            return False
        self._prepare_kea_runtime()
        state = self._cfg.paths.state_dir
        pidfile = state / "kea-dhcp6.pid"
        conffile = self.render_template("kea-dhcp6.conf.in", iface, state / "kea-dhcp6.conf")
        self._supervisor.stop_pidfile(pidfile)
        self._supervisor.spawn(
            "kea-dhcp6",
            ["kea-dhcp6", "-c", str(conffile)],
            netns=self._wan_ns(),
            pidfile=pidfile,
            log_path=self._cfg.paths.log_dir / "kea-dhcp6.log",
        )
        return self._is_daemon_alive("kea-dhcp6", pidfile)

    def _start_radvd(self, iface: str) -> bool:
        if not self._which("radvd"):
            return False
        state = self._cfg.paths.state_dir
        pidfile = state / "radvd.pid"
        conffile = self.render_template("radvd.conf.in", iface, state / "radvd.conf")
        self._supervisor.stop_pidfile(pidfile)
        self._supervisor.spawn(
            "radvd",
            ["radvd", "-n", "-C", str(conffile), "-p", str(pidfile)],
            netns=self._wan_ns(),
            pidfile=pidfile,
            log_path=self._cfg.paths.log_dir / "radvd.log",
        )
        return self._is_daemon_alive("radvd", pidfile)

    def _start_dnsmasq_dhcp(self, iface: str, *, enable_v4: bool, enable_v6: bool) -> bool:
        if not self._which("dnsmasq"):
            return False
        w = self._cfg.wan
        state = self._cfg.paths.state_dir
        pidfile = state / "dnsmasq-wan.pid"
        conffile = state / "dnsmasq-wan.conf"
        leasefile = state / "dnsmasq-wan.leases"
        logfile = self._cfg.paths.log_dir / "dnsmasq-wan.log"
        self._supervisor.stop_pidfile(pidfile)

        lines = [
            "port=0",
            "no-resolv",
            "no-hosts",
            f"interface={iface}",
            "bind-interfaces",
            f"dhcp-leasefile={leasefile}",
            f"log-facility={logfile}",
            "log-dhcp",
        ]
        if enable_v4:
            lines.append(f"dhcp-range={w.ipv4_pool_start},{w.ipv4_pool_end},{w.dhcp_valid_lifetime_sec}")
            lines.append(f"dhcp-option=option:router,{w.ipv4_ip}")
            dns_opt = f"{w.ipv4_dns},{w.ipv4_dns2}" if w.ipv4_dns2 else w.ipv4_dns
            lines.append(f"dhcp-option=option:dns-server,{dns_opt}")
            if w.dhcp_option43_acs_url.strip():
                opt43_colon = encode_dhcp_option43_acs_url(w.dhcp_option43_acs_url, colon_separated=True)
                lines.append(f"dhcp-option=43,{opt43_colon}")
        if enable_v6:
            lines.append("enable-ra")
            lines.append(f"dhcp-range={w.ipv6_pool_start},{w.ipv6_pool_end},64,{w.dhcp_valid_lifetime_sec}")
            lines.append(f"dhcp-option=option6:dns-server,[{w.ipv6_dns}]")

        if not isinstance(self._runner, DryRunRunner):
            conffile.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self._supervisor.spawn(
            "dnsmasq-wan",
            ["dnsmasq", "-k", f"--conf-file={conffile}", f"--pid-file={pidfile}"],
            netns=self._wan_ns(),
            pidfile=pidfile,
            log_path=logfile,
        )
        return self._is_daemon_alive("dnsmasq-wan", pidfile)

    def _start_local_dns(
        self,
        iface: str,
        *,
        is_v4: bool,
        is_v6: bool,
        internet_enable: bool = False,
    ) -> bool:
        if not self._which("dnsmasq"):
            return False
        w = self._cfg.wan
        state = self._cfg.paths.state_dir
        pidfile = state / "dnsmasq-dns.pid"
        conffile = state / "dnsmasq-dns.conf"
        logfile = self._cfg.paths.log_dir / "dnsmasq-dns.log"
        self._supervisor.stop_pidfile(pidfile)

        lines = [
            "port=53",
            f"no-dhcp-interface={iface}",
            "no-resolv",
            "no-hosts",
            "bind-interfaces",
        ]
        if is_v4:
            lines.append(f"listen-address={w.ipv4_dns}")
        if is_v6:
            lines.append(f"listen-address={w.ipv6_dns}")
        lines.extend(
            [
                "domain-needed",
                "bogus-priv",
                f"local=/{w.dns_domain}/",
                "local=/invalid/",
            ]
        )
        if not internet_enable:
            lines.append("local=/example.com/")
        lines.append(f"domain={w.dns_domain}")
        if internet_enable:
            for dns_ip in w.internet_upstream_dns:
                lines.append(f"server={dns_ip}")
        if is_v4 and is_v6:
            lines.extend(
                [
                    f"host-record={w.dns_domain},{w.ipv4_dns},{w.ipv6_dns}",
                    f"host-record=wan.{w.dns_domain},{w.ipv4_dns},{w.ipv6_dns}",
                    f"host-record=dual.{w.dns_domain},{w.ipv4_dns},{w.ipv6_dns}",
                    f"host-record=ipv4.{w.dns_domain},{w.ipv4_dns}",
                    f"host-record=ipv6.{w.dns_domain},{w.ipv6_dns}",
                ]
            )
        elif is_v4:
            lines.extend(
                [
                    f"host-record={w.dns_domain},{w.ipv4_dns}",
                    f"host-record=wan.{w.dns_domain},{w.ipv4_dns}",
                    f"host-record=ipv4.{w.dns_domain},{w.ipv4_dns}",
                ]
            )
        elif is_v6:
            lines.extend(
                [
                    f"host-record={w.dns_domain},{w.ipv6_dns}",
                    f"host-record=wan.{w.dns_domain},{w.ipv6_dns}",
                    f"host-record=ipv6.{w.dns_domain},{w.ipv6_dns}",
                ]
            )
        if is_v6:
            lines.append(f"host-record={w.aftr_name},{w.ipv6_dns}")
        if is_v4 and self._cfg.cwmp.dns_hosts:
            if self._cfg.cwmp.backend == "genieacs" and self._cfg.cwmp.docker_subnet:
                net = ipaddress.IPv4Network(self._cfg.cwmp.docker_subnet, strict=False)
                cwmp_ip = str(ipaddress.IPv4Address(int(net.network_address) + 10))
            else:
                cwmp_ip = self._cfg.cwmp.server_ip
            if cwmp_ip:
                for host in self._cfg.cwmp.dns_hosts:
                    lines.append(f"host-record={host}.{w.dns_domain},{cwmp_ip}")
        lines.extend(["log-queries", f"log-facility={logfile}"])

        if not isinstance(self._runner, DryRunRunner):
            conffile.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self._supervisor.spawn(
            "dnsmasq-dns",
            ["dnsmasq", "-k", f"--conf-file={conffile}", f"--pid-file={pidfile}"],
            netns=self._wan_ns(),
            pidfile=pidfile,
            log_path=logfile,
        )
        return self._supervisor.wait_port_listening(self._wan_ns(), "udp", 53, timeout_s=2.0, poll_interval_s=0.1)

    def _resolve_tftp_root(self) -> Path:
        raw = self._cfg.wan.tftp_root.strip()
        if raw:
            return Path(raw)
        return self._cfg.paths.state_dir / "tftp"

    def _start_local_tftp(self, *, is_v4: bool, is_v6: bool) -> bool:
        python_bin = self._which("python3")
        if not python_bin:
            return False
        w = self._cfg.wan
        state = self._cfg.paths.state_dir
        pidfile = state / "tftp-wan.pid"
        logfile = self._cfg.paths.log_dir / "tftp-wan.log"
        tftp_root = self._resolve_tftp_root()
        self._supervisor.stop_pidfile(pidfile)

        if not isinstance(self._runner, DryRunRunner):
            tftp_root.mkdir(parents=True, exist_ok=True)
            preserve_sudo_owner(tftp_root)

        argv = [
            python_bin or sys.executable,
            "-m",
            "netlab.infra.tftp_server",
            "--root",
            str(tftp_root),
            "--port",
            str(w.tftp_port),
            "--allow-write" if w.tftp_allow_write else "--read-only",
        ]
        bind_ips: list[str] = []
        if is_v4 and w.ipv4_ip:
            bind_ips.append(w.ipv4_ip)
        if is_v6 and w.ipv6_cidr:
            bind_ips.append(str(ipaddress.ip_interface(w.ipv6_cidr).ip))
        for addr in bind_ips:
            argv.extend(["--bind", addr])

        src_dir = str(self._cfg.paths.repo_root / "src")
        existing_pp = os.environ.get("PYTHONPATH", "")
        py_path = f"{src_dir}{os.pathsep}{existing_pp}" if existing_pp else src_dir

        self._supervisor.spawn(
            "tftp-wan",
            argv,
            netns=self._wan_ns(),
            pidfile=pidfile,
            log_path=logfile,
            env={"PYTHONPATH": py_path},
        )
        return self._supervisor.wait_port_listening(
            self._wan_ns(),
            "udp",
            w.tftp_port,
            timeout_s=2.0,
            poll_interval_s=0.1,
        )

    def restart_local_dns(self, *, internet_enable: bool) -> bool:
        is_dry = isinstance(self._runner, DryRunRunner)
        if not is_dry and self._check_root:
            self._safety.require_root("netlab wan internet")
        if not is_dry:
            self._cfg.paths.ensure_dirs()
        iface = self._wan_iface()
        is_v4, is_v6 = self._ip_flags()
        return self._start_local_dns(iface, is_v4=is_v4, is_v6=is_v6, internet_enable=internet_enable)

    def start(self, backend: str | None = None, *, internet_enable: bool | None = None) -> WanServiceStatus:
        is_dry = isinstance(self._runner, DryRunRunner)
        if not is_dry and self._check_root:
            self._safety.require_root("netlab wan start")
        if not is_dry:
            self._cfg.paths.ensure_dirs()

        selected = backend or self._cfg.wan.dhcp_backend
        if selected not in {"auto", "kea", "dnsmasq"}:
            raise ConfigError(f"Unsupported WAN DHCP backend: {selected!r}")

        iface = self._wan_iface()
        is_v4, is_v6 = self._ip_flags()
        use_internet = self._cfg.wan.internet_enable if internet_enable is None else internet_enable
        warnings: list[str] = []

        kea_v4_ok = False
        kea_v6_ok = False
        radvd_started = False
        if selected in {"auto", "kea"}:
            if is_v4:
                kea_v4_ok = self._start_kea_v4(iface)
            if is_v6:
                radvd_started = self._start_radvd(iface)
                if self._cfg.wan.ipv6_mode == "slaac":
                    kea_v6_ok = radvd_started
                else:
                    kea_v6_ok = self._start_kea_v6(iface) and radvd_started

        need_v4_fb = is_v4 and not kea_v4_ok
        need_v6_fb = is_v6 and not kea_v6_ok
        if need_v4_fb or need_v6_fb:
            if selected == "kea":
                failed = []
                if need_v4_fb:
                    failed.append("kea-dhcp4")
                if need_v6_fb:
                    failed.append("kea-dhcp6/radvd")
                raise NetlabError(
                    f"Explicit WAN backend 'kea' failed to start ({', '.join(failed)}). "
                    "Use '--backend auto' or '--backend dnsmasq' to allow fallback."
                )
            if need_v6_fb and radvd_started:
                self._supervisor.stop_pidfile(self._cfg.paths.state_dir / "radvd.pid")
            if need_v6_fb and self._cfg.wan.ipv6_mode in {"dual-stack", "stateful-pd", "pd-only", "ds-lite"}:
                warnings.append(
                    f"Degraded mode: falling back to dnsmasq for IPv6 ({self._cfg.wan.ipv6_mode}); "
                    "DHCPv6 Prefix Delegation (IA_PD) is unavailable under dnsmasq."
                )
            elif selected == "auto":
                warnings.append("Kea unavailable; falling back to dnsmasq WAN DHCP server.")
            self._start_dnsmasq_dhcp(iface, enable_v4=need_v4_fb, enable_v6=need_v6_fb)

        if self._cfg.wan.dns_enable:
            if not self._start_local_dns(iface, is_v4=is_v4, is_v6=is_v6, internet_enable=use_internet):
                warnings.append(f"Authoritative local WAN DNS failed to bind port 53 in {self._wan_ns()}.")

        if self._cfg.wan.tftp_enable:
            if not self._start_local_tftp(is_v4=is_v4, is_v6=is_v6):
                warnings.append(
                    f"Local WAN TFTP server failed to bind UDP port {self._cfg.wan.tftp_port} in {self._wan_ns()}."
                )

        st = self.status()
        return WanServiceStatus(
            namespace=st.namespace,
            interface=st.interface,
            daemons=st.daemons,
            leases=st.leases,
            warnings=warnings,
        )

    def stop(self) -> None:
        is_dry = isinstance(self._runner, DryRunRunner)
        if not is_dry and self._check_root:
            self._safety.require_root("netlab wan stop")
        state = self._cfg.paths.state_dir
        for name in ("kea-dhcp4", "kea-dhcp6", "radvd", "dnsmasq-dns", "dnsmasq-wan", "tftp-wan"):
            self._supervisor.stop_pidfile(state / f"{name}.pid")
        if self._netlink.netns_exists(self._wan_ns()):
            for proc in ("kea-dhcp4", "kea-dhcp6", "radvd", "dnsmasq"):
                self._runner.run(["ip", "netns", "exec", self._wan_ns(), "pkill", "-TERM", proc], check=False)
            self._runner.run(
                ["ip", "netns", "exec", self._wan_ns(), "pkill", "-TERM", "-f", "netlab.infra.tftp_server"],
                check=False,
            )

    def status(self) -> WanServiceStatus:
        state = self._cfg.paths.state_dir
        daemons: dict[str, int | None] = {}
        for name in ("kea-dhcp4", "kea-dhcp6", "radvd", "dnsmasq-dns", "dnsmasq-wan", "tftp-wan"):
            pidfile = state / f"{name}.pid"
            daemons[name] = self._supervisor.read_pidfile(pidfile) if self._supervisor.is_pidfile_running(pidfile) else None

        leases: list[dict[str, str]] = []
        leasefile = state / "dnsmasq-wan.leases"
        if leasefile.is_file():
            for line in leasefile.read_text(encoding="utf-8", errors="replace").splitlines():
                parts = line.split()
                if len(parts) >= 4:
                    leases.append({"mac": parts[1], "ip": parts[2], "hostname": parts[3]})

        return WanServiceStatus(
            namespace=self._wan_ns(),
            interface=self._wan_iface(),
            daemons=daemons,
            leases=leases,
        )
