"""GenieACS Docker stack lifecycle and Pure L3 (zero-NAT) WAN namespace routing interconnect."""

from __future__ import annotations

import ipaddress
import os
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from netlab.config import LabConfig
from netlab.config.models import preserve_sudo_owner
from netlab.exceptions import ConfigError, NetlabError
from netlab.infra.netlink_cli import NetlinkCli
from netlab.infra.safety import SafetyGuard
from netlab.runner import CommandRunner, DryRunRunner, NetnsRunner

from .certs import ensure_tls_certificate
from .genieacs_nbi import GenieAcsNbiClient
from .models import (
    CWMP_STATE_SCHEMA_VERSION,
    CwmpServiceStatus,
    GenieAcsInterconnectState,
    load_interconnect_state,
    save_interconnect_state,
)

CWMP_HOST_VETH = "v-cwmp-host"
CWMP_NS_VETH = "eth-cwmp"
CWMP_BR_VETH = "v-cwmp-br"

_HOST_CHAIN_FWD = "NETLAB_CWMP_FWD"
_HOST_CHAIN_NO_NAT = "NETLAB_CWMP_NO_NAT"
_HOST_CHAIN_RAW = "NETLAB_CWMP_RAW"
_NS_CHAIN_FWD = "NETLAB_CWMP_NS_FWD"
# Legacy NAT chain names cleaned defensively during upgrades from NAT mode
_LEGACY_NS_CHAINS_NAT = ("NETLAB_CWMP_NS_DNAT", "NETLAB_CWMP_NS_SNAT", "NETLAB_CWMP_NS_NAT")


def derive_cwmp_transit_endpoints(transit_cidr: str) -> tuple[str, str, int]:
    """Derive host and namespace IPv4 endpoints from a <= /30 CIDR."""
    try:
        net = ipaddress.IPv4Network(transit_cidr, strict=False)
    except ValueError as exc:
        raise ConfigError(f"Invalid cwmp.transit_cidr: {transit_cidr!r}") from exc
    if net.prefixlen > 30:
        raise ConfigError(f"cwmp.transit_cidr prefix must be <= 30, got /{net.prefixlen}")
    base = int(net.network_address)
    return str(ipaddress.IPv4Address(base + 1)), str(ipaddress.IPv4Address(base + 2)), net.prefixlen


def derive_cwmp_docker_ips(docker_subnet: str) -> tuple[str, str, str, str]:
    """Derive static Docker bridge gateway, proxy, genieacs, and mongo IPv4 addresses (.1, .10, .11, .12)."""
    try:
        net = ipaddress.IPv4Network(docker_subnet, strict=False)
    except ValueError as exc:
        raise ConfigError(f"Invalid cwmp.docker_subnet: {docker_subnet!r}") from exc
    if net.prefixlen > 28:
        raise ConfigError(f"cwmp.docker_subnet prefix must be <= 28, got /{net.prefixlen}")
    base = int(net.network_address)
    return (
        str(ipaddress.IPv4Address(base + 1)),
        str(ipaddress.IPv4Address(base + 10)),
        str(ipaddress.IPv4Address(base + 11)),
        str(ipaddress.IPv4Address(base + 12)),
    )


class GenieAcsManager:
    """Manages GenieACS Docker stack, MongoDB cwmp.debug, and Pure L3 (no-NAT) routing to ns-wan."""

    def __init__(
        self,
        config: LabConfig,
        runner: CommandRunner,
        netlink: NetlinkCli,
        *,
        which_fn: Callable[[str], str | None] = shutil.which,
        euid_fn: Callable[[], int] = os.geteuid,
        check_root: bool = True,
    ) -> None:
        self._cfg = config
        self._runner = runner
        self._netlink = netlink
        self._which = which_fn
        self._euid = euid_fn
        self._safety = SafetyGuard(netlink, which_fn=which_fn, euid_fn=euid_fn)
        self._check_root = check_root

    @property
    def state_file(self) -> Path:
        return self._cfg.paths.state_dir / "cwmp-genieacs.json"

    @property
    def runtime_dir(self) -> Path:
        return self._cfg.paths.state_dir / "cwmp"

    @property
    def compose_file(self) -> Path:
        return self.runtime_dir / "docker-compose.yml"

    @property
    def genieacs_log_dir(self) -> Path:
        return self._cfg.paths.log_dir / "cwmp" / "genieacs"

    @property
    def nginx_log_dir(self) -> Path:
        return self._cfg.paths.log_dir / "cwmp" / "nginx"

    @property
    def debug_log_path(self) -> Path:
        return self.genieacs_log_dir / "genieacs-debug.yaml"

    @property
    def proxy_log_path(self) -> Path:
        return self.nginx_log_dir / "cwmp_access.log"

    def _resolve_compose_cmd(self) -> list[str]:
        if not self._which("docker"):
            raise NetlabError("Docker CLI is not installed; install docker.io and docker-compose-v2 for GenieACS backend.")
        res = self._runner.run(["docker", "compose", "version"], check=False)
        if res.returncode == 0:
            return ["docker", "compose", "-f", str(self.compose_file)]
        if self._which("docker-compose"):
            return ["docker-compose", "-f", str(self.compose_file)]
        raise NetlabError("Neither 'docker compose' nor 'docker-compose' is available.")

    def _render_file(self, template_rel: str, dst: Path, replacements: dict[str, str]) -> Path:
        src = self._cfg.paths.templates_dir / template_rel
        if not src.is_file():
            raise ConfigError(f"CWMP template not found: {src}")
        text = src.read_text(encoding="utf-8")
        for token, val in replacements.items():
            text = text.replace(token, val)
        if not isinstance(self._runner, DryRunRunner):
            dst.parent.mkdir(parents=True, exist_ok=True)
            preserve_sudo_owner(dst.parent)
            dst.write_text(text, encoding="utf-8")
            preserve_sudo_owner(dst)
        return dst

    def prepare_runtime_files(self) -> None:
        is_dry = isinstance(self._runner, DryRunRunner)
        c = self._cfg.cwmp
        w = self._cfg.wan
        docker_gw, proxy_ip, genieacs_ip, mongo_ip = derive_cwmp_docker_ips(c.docker_subnet)

        certs_dir = self.runtime_dir / "certs"
        files_dir = self.runtime_dir / "files"
        provisions_dir = self.runtime_dir / "provisions"

        if not is_dry:
            for d in (self.runtime_dir, certs_dir, files_dir, provisions_dir, self.genieacs_log_dir, self.nginx_log_dir):
                d.mkdir(parents=True, exist_ok=True)
                preserve_sudo_owner(d)
            for log_f in (self.debug_log_path, self.genieacs_log_dir / "genieacs-cwmp-access.log", self.proxy_log_path):
                log_f.touch(exist_ok=True)
                try:
                    os.chmod(log_f, 0o666)
                except OSError:
                    pass
            for log_dir in (self.genieacs_log_dir, self.nginx_log_dir):
                try:
                    os.chmod(log_dir, 0o777)
                except OSError:
                    pass

        ensure_tls_certificate(
            certs_dir,
            self._runner,
            server_ip=proxy_ip,
            extra_ips=(genieacs_ip, c.server_ip),
            dns_domain=w.dns_domain,
            dns_hosts=c.dns_hosts,
        )

        nginx_conf = self.runtime_dir / "nginx.conf"
        replacements = {
            "@CWMP_HTTP_PORT@": str(c.cwmp_http_port),
            "@GENIEACS_NBI_PORT@": str(c.genieacs_nbi_port),
            "@GENIEACS_FS_PORT@": str(c.genieacs_fs_port),
            "@GENIEACS_UI_PORT@": str(c.genieacs_ui_port),
            "@ACS_HTTPS_PORT@": str(c.acs_https_port),
            "@ACS_HTTP_PORT@": str(c.acs_http_port),
            "@FILE_SERVER_PORT@": str(c.file_server_port),
            "@WAN_DNS_DOMAIN@": w.dns_domain,
            "@CWMP_SERVER_IP@": proxy_ip,
            "@CWMP_DOCKER_BRIDGE@": c.docker_bridge,
            "@CWMP_DOCKER_SUBNET@": c.docker_subnet,
            "@CWMP_DOCKER_GATEWAY@": docker_gw,
            "@CWMP_PROXY_IP@": proxy_ip,
            "@CWMP_GENIEACS_IP@": genieacs_ip,
            "@CWMP_MONGO_IP@": mongo_ip,
            "@CR_ALLOWED_SUBNET1@": c.cr_allowed_subnets[0] if len(c.cr_allowed_subnets) > 0 else "10.10.0.0/25",
            "@CR_ALLOWED_SUBNET2@": c.cr_allowed_subnets[1] if len(c.cr_allowed_subnets) > 1 else "10.20.0.0/24",
            "@PROVISIONS_DIR@": str(provisions_dir),
            "@GENIEACS_LOG_DIR@": str(self.genieacs_log_dir),
            "@NGINX_CONF@": str(nginx_conf),
            "@CERTS_DIR@": str(certs_dir),
            "@FILES_DIR@": str(files_dir),
            "@NGINX_LOG_DIR@": str(self.nginx_log_dir),
        }
        self._render_file("cwmp/nginx.conf.in", nginx_conf, replacements)
        self._render_file("cwmp/docker-compose.yml.in", self.compose_file, replacements)
        self._render_file("cwmp/config.xml.in", files_dir / "config.xml", replacements)
        self._render_file("cwmp/bootstrap_cpe.js", provisions_dir / "bootstrap_cpe.js", {})

    def _resolve_ns_iface(self, ns: str) -> str | None:
        for candidate in ("eth0", "eth-wan"):
            if self._netlink.link_exists(candidate, netns=ns):
                return candidate
        return None

    def _read_ip_forward(self) -> int | None:
        res = self._runner.run(["sysctl", "-n", "net.ipv4.ip_forward"], check=False)
        if res.returncode != 0:
            return None
        try:
            return int(res.stdout.strip())
        except ValueError:
            return None

    def _cleanup_iptables_chains(self, wan_ns: str) -> None:
        # Host FORWARD + POSTROUTING no-NAT bypass chains
        self._runner.run(["iptables", "-D", "FORWARD", "-j", _HOST_CHAIN_FWD], check=False)
        self._runner.run(["iptables", "-F", _HOST_CHAIN_FWD], check=False)
        self._runner.run(["iptables", "-X", _HOST_CHAIN_FWD], check=False)

        self._runner.run(["iptables", "-t", "nat", "-D", "POSTROUTING", "-j", _HOST_CHAIN_NO_NAT], check=False)
        self._runner.run(["iptables", "-t", "nat", "-F", _HOST_CHAIN_NO_NAT], check=False)
        self._runner.run(["iptables", "-t", "nat", "-X", _HOST_CHAIN_NO_NAT], check=False)

        self._runner.run(["iptables", "-t", "raw", "-D", "PREROUTING", "-j", _HOST_CHAIN_RAW], check=False)
        self._runner.run(["iptables", "-t", "raw", "-F", _HOST_CHAIN_RAW], check=False)
        self._runner.run(["iptables", "-t", "raw", "-X", _HOST_CHAIN_RAW], check=False)

        if wan_ns and self._netlink.netns_exists(wan_ns):
            ns_run = NetnsRunner(wan_ns, self._runner)
            ns_run.run(["iptables", "-D", "FORWARD", "-j", _NS_CHAIN_FWD], check=False)
            ns_run.run(["iptables", "-F", _NS_CHAIN_FWD], check=False)
            ns_run.run(["iptables", "-X", _NS_CHAIN_FWD], check=False)

            # Defensively remove legacy NAT chains if upgrading from earlier DNAT/SNAT mode
            for legacy in _LEGACY_NS_CHAINS_NAT:
                for hook in ("PREROUTING", "OUTPUT", "POSTROUTING"):
                    ns_run.run(["iptables", "-t", "nat", "-D", hook, "-j", legacy], check=False)
                ns_run.run(["iptables", "-t", "nat", "-F", legacy], check=False)
                ns_run.run(["iptables", "-t", "nat", "-X", legacy], check=False)

    def link_wan(
        self,
        *,
        target_ns: str = "",
        target_bridge: str = "",
    ) -> GenieAcsInterconnectState:
        """Create Pure L3 (zero-NAT) veth routing between host Docker bridge and WAN namespace."""
        is_dry = isinstance(self._runner, DryRunRunner)
        if not is_dry and self._check_root:
            self._safety.require_root("netlab cwmp link-wan")

        c = self._cfg.cwmp
        w = self._cfg.wan
        t = self._cfg.topology
        wan_ns = target_ns or t.wan_ns
        host_ip, ns_ip, transit_prefix = derive_cwmp_transit_endpoints(c.transit_cidr)
        _, proxy_ip, genieacs_ip, mongo_ip = derive_cwmp_docker_ips(c.docker_subnet)

        existing = load_interconnect_state(self.state_file)
        prev_ip_fwd = existing.previous_ip_forward if existing is not None else self._read_ip_forward()

        if existing is not None or self._netlink.link_exists(CWMP_HOST_VETH):
            self.unlink_wan()

        created_ns = False
        wan_iface = "eth0"

        try:
            if not self._netlink.netns_exists(wan_ns):
                bridge = target_bridge or t.wan_bridge
                if not is_dry and not self._netlink.link_exists(bridge):
                    raise NetlabError(f"Cannot create namespace {wan_ns!r}: bridge {bridge!r} does not exist.")
                self._netlink.create_netns(wan_ns)
                created_ns = True
                self._netlink.set_link_up("lo", netns=wan_ns)
                self._netlink.delete_link(CWMP_BR_VETH)
                self._netlink.create_veth(CWMP_BR_VETH, "eth0", netns_b=wan_ns)
                self._netlink.set_master(CWMP_BR_VETH, bridge)
                self._netlink.set_link_up(CWMP_BR_VETH)
                self._netlink.replace_addr(f"{w.ipv4_ip}/{w.ipv4_prefix}", "eth0", netns=wan_ns)
                self._netlink.set_link_up("eth0", netns=wan_ns)
                wan_iface = "eth0"
            else:
                resolved = self._resolve_ns_iface(wan_ns)
                if not resolved and not is_dry:
                    raise NetlabError(f"Namespace {wan_ns!r} has no usable WAN interface (eth0/eth-wan).")
                wan_iface = resolved or "eth0"

            # 1. Create L3 transit veth pair between host and wan_ns
            self._netlink.create_veth(CWMP_HOST_VETH, CWMP_NS_VETH, netns_b=wan_ns)
            self._netlink.replace_addr(f"{host_ip}/{transit_prefix}", CWMP_HOST_VETH)
            self._netlink.set_link_up(CWMP_HOST_VETH)
            self._netlink.replace_addr(f"{ns_ip}/{transit_prefix}", CWMP_NS_VETH, netns=wan_ns)
            self._netlink.set_link_up(CWMP_NS_VETH, netns=wan_ns)

            # 2. Enable IPv4 forwarding on host and in wan_ns
            self._runner.run(["sysctl", "-q", "-w", "net.ipv4.ip_forward=1"], check=True)
            ns_run = NetnsRunner(wan_ns, self._runner)
            ns_run.run(["sysctl", "-q", "-w", "net.ipv4.ip_forward=1"], check=True)

            # 3. Pure L3 static routes (zero NAT in either direction)
            self._runner.run(["ip", "route", "replace", w.ipv4_subnet, "via", ns_ip, "dev", CWMP_HOST_VETH], check=True)
            ns_run.run(["ip", "route", "replace", c.docker_subnet, "via", host_ip, "dev", CWMP_NS_VETH], check=True)

            # 4. Allow direct L3 ingress from v-cwmp-host before Docker 28+ raw/PREROUTING container-IP DROP rules
            self._runner.run(["iptables", "-t", "raw", "-N", _HOST_CHAIN_RAW], check=False)
            self._runner.run(["iptables", "-t", "raw", "-F", _HOST_CHAIN_RAW], check=True)
            self._runner.run(
                [
                    "iptables", "-t", "raw", "-A", _HOST_CHAIN_RAW,
                    "-i", CWMP_HOST_VETH, "-d", c.docker_subnet, "-j", "ACCEPT",
                ],
                check=True,
            )
            self._runner.run(["iptables", "-t", "raw", "-I", "PREROUTING", "1", "-j", _HOST_CHAIN_RAW], check=True)

            # 5. Host FORWARD chain scoped strictly to v-cwmp-host <-> docker_bridge (precedes Docker DROP/isolation)
            self._runner.run(["iptables", "-N", _HOST_CHAIN_FWD], check=False)
            self._runner.run(["iptables", "-F", _HOST_CHAIN_FWD], check=True)
            self._runner.run(
                ["iptables", "-A", _HOST_CHAIN_FWD, "-i", CWMP_HOST_VETH, "-o", c.docker_bridge, "-j", "ACCEPT"],
                check=True,
            )
            self._runner.run(
                ["iptables", "-A", _HOST_CHAIN_FWD, "-i", c.docker_bridge, "-o", CWMP_HOST_VETH, "-j", "ACCEPT"],
                check=True,
            )
            self._runner.run(["iptables", "-I", "FORWARD", "1", "-j", _HOST_CHAIN_FWD], check=True)

            # 5. Bypass Docker's default POSTROUTING MASQUERADE for docker_subnet -> wan_subnet so DUT sees true ACS IP
            self._runner.run(["iptables", "-t", "nat", "-N", _HOST_CHAIN_NO_NAT], check=False)
            self._runner.run(["iptables", "-t", "nat", "-F", _HOST_CHAIN_NO_NAT], check=True)
            self._runner.run(
                [
                    "iptables", "-t", "nat", "-A", _HOST_CHAIN_NO_NAT,
                    "-s", c.docker_subnet, "-d", w.ipv4_subnet, "-o", CWMP_HOST_VETH,
                    "-j", "ACCEPT",
                ],
                check=True,
            )
            self._runner.run(["iptables", "-t", "nat", "-I", "POSTROUTING", "1", "-j", _HOST_CHAIN_NO_NAT], check=True)

            # 6. Namespace FORWARD accept rules (eth0 <-> eth-cwmp)
            ns_run.run(["iptables", "-N", _NS_CHAIN_FWD], check=False)
            ns_run.run(["iptables", "-F", _NS_CHAIN_FWD], check=True)
            ns_run.run(["iptables", "-A", _NS_CHAIN_FWD, "-i", wan_iface, "-o", CWMP_NS_VETH, "-j", "ACCEPT"], check=True)
            ns_run.run(["iptables", "-A", _NS_CHAIN_FWD, "-i", CWMP_NS_VETH, "-o", wan_iface, "-j", "ACCEPT"], check=True)
            ns_run.run(["iptables", "-I", "FORWARD", "1", "-j", _NS_CHAIN_FWD], check=True)
        except BaseException:
            self._cleanup_iptables_chains(wan_ns)
            self._runner.run(["ip", "route", "del", w.ipv4_subnet, "dev", CWMP_HOST_VETH], check=False)
            if self._netlink.netns_exists(wan_ns):
                NetnsRunner(wan_ns, self._runner).run(
                    ["ip", "route", "del", c.docker_subnet, "dev", CWMP_NS_VETH], check=False
                )
            self._netlink.delete_link(CWMP_HOST_VETH)
            if created_ns:
                self._netlink.delete_link(CWMP_BR_VETH)
                self._netlink.delete_netns(wan_ns)
            raise

        state = GenieAcsInterconnectState(
            schema_version=CWMP_STATE_SCHEMA_VERSION,
            active=True,
            mode="netns",
            wan_ns=wan_ns,
            wan_iface=wan_iface,
            server_ip=proxy_ip,
            server_prefix=w.ipv4_prefix,
            wan_subnet=w.ipv4_subnet,
            host_veth=CWMP_HOST_VETH,
            ns_veth=CWMP_NS_VETH,
            br_veth=CWMP_BR_VETH if created_ns else "",
            transit_cidr=c.transit_cidr,
            host_ip=host_ip,
            ns_ip=ns_ip,
            ports=(),
            added_server_ip=False,
            created_ns=created_ns,
            previous_ip_forward=prev_ip_fwd,
            updated_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            docker_subnet=c.docker_subnet,
            docker_bridge=c.docker_bridge,
            proxy_ip=proxy_ip,
            genieacs_ip=genieacs_ip,
            mongo_ip=mongo_ip,
            routing_mode="l3_no_nat",
        )
        if not is_dry:
            save_interconnect_state(self.state_file, state)
        return state

    def unlink_wan(self) -> None:
        """Idempotently tear down Pure L3 GenieACS <-> WAN netns routing and firewall chains."""
        is_dry = isinstance(self._runner, DryRunRunner)
        if not is_dry and self._check_root:
            self._safety.require_root("netlab cwmp unlink-wan")

        st = load_interconnect_state(self.state_file)
        wan_ns = st.wan_ns if st else self._cfg.topology.wan_ns
        wan_subnet = st.wan_subnet if st else self._cfg.wan.ipv4_subnet
        docker_subnet = st.docker_subnet if st else self._cfg.cwmp.docker_subnet
        host_veth = st.host_veth if st else CWMP_HOST_VETH
        ns_veth = st.ns_veth if st else CWMP_NS_VETH
        br_veth = st.br_veth if st else ""

        self._cleanup_iptables_chains(wan_ns)
        self._runner.run(["ip", "route", "del", wan_subnet, "dev", host_veth], check=False)
        if self._netlink.netns_exists(wan_ns):
            NetnsRunner(wan_ns, self._runner).run(["ip", "route", "del", docker_subnet, "dev", ns_veth], check=False)
        if self._netlink.link_exists(host_veth):
            self._netlink.delete_link(host_veth)

        if st and st.added_server_ip and self._netlink.netns_exists(wan_ns):
            self._runner.run(
                ["ip", "-n", wan_ns, "addr", "del", f"{st.server_ip}/{st.server_prefix}", "dev", st.wan_iface],
                check=False,
            )

        if st and st.created_ns:
            if br_veth and self._netlink.link_exists(br_veth):
                self._netlink.delete_link(br_veth)
            if self._netlink.netns_exists(wan_ns):
                self._netlink.delete_netns(wan_ns)

        if st and st.previous_ip_forward is not None:
            self._runner.run(["sysctl", "-q", "-w", f"net.ipv4.ip_forward={st.previous_ip_forward}"], check=False)

        if not is_dry and self.state_file.exists():
            try:
                self.state_file.unlink()
            except OSError:
                pass

    def configure_debug(self, action: str = "status") -> str:
        compose = self._resolve_compose_cmd()
        low = action.strip().lower()
        if low in {"status", "show"}:
            res = self._runner.run(
                [
                    *compose, "exec", "-T", "mongo", "mongosh", "genieacs", "--quiet",
                    "--eval", 'const c = db.config.findOne({_id: "cwmp.debug"}); print(c ? c.value : "DISABLED");',
                ],
                check=False,
            )
            return res.stdout.strip() or "DISABLED"
        if low in {"0", "off", "disable", "false"}:
            self._runner.run(
                [
                    *compose, "exec", "-T", "mongo", "mongosh", "genieacs", "--quiet",
                    "--eval", 'db.config.deleteOne({_id: "cwmp.debug"})',
                ],
                check=False,
            )
            return "DISABLED"
        value = "1" if low in {"1", "on", "enable", "true", ""} else action
        safe_val = value.replace("\\", "\\\\").replace("'", "\\'")
        self._runner.run(
            [
                *compose, "exec", "-T", "mongo", "mongosh", "genieacs", "--quiet",
                "--eval",
                f"db.config.updateOne({{_id: 'cwmp.debug'}}, {{$set: {{value: '{safe_val}', _id: 'cwmp.debug'}}}}, {{upsert: true}})",
            ],
            check=False,
        )
        return value

    def clean_logs(self) -> int:
        if isinstance(self._runner, DryRunRunner):
            return 0
        count = 0
        for log_dir in (self.genieacs_log_dir, self.nginx_log_dir):
            if not log_dir.is_dir():
                continue
            for item in log_dir.iterdir():
                if item.is_file():
                    item.write_bytes(b"")
                    count += 1
        return count

    def up(
        self,
        *,
        mode: str = "auto",
        target_ns: str = "",
        target_bridge: str = "",
        wait_ready_s: float = 30.0,
    ) -> CwmpServiceStatus:
        """Start GenieACS Docker stack and optionally establish Pure L3 routing to ns-wan."""
        is_dry = isinstance(self._runner, DryRunRunner)
        self.prepare_runtime_files()
        compose = self._resolve_compose_cmd()
        self._runner.run([*compose, "up", "-d"], check=True)

        warnings: list[str] = []
        if not is_dry and wait_ready_s > 0:
            nbi = GenieAcsNbiClient(f"http://127.0.0.1:{self._cfg.cwmp.genieacs_nbi_port}")
            deadline = time.monotonic() + wait_ready_s
            ready = False
            while time.monotonic() <= deadline:
                if nbi.is_ready(timeout_s=1.5):
                    ready = True
                    break
                time.sleep(1.0)
            if not ready:
                warnings.append(f"GenieACS NBI port {self._cfg.cwmp.genieacs_nbi_port} did not respond within {wait_ready_s}s.")

        self.configure_debug("on")

        wan_ns = target_ns or self._cfg.topology.wan_ns
        if mode == "netns":
            self.link_wan(target_ns=wan_ns, target_bridge=target_bridge)
        elif mode == "auto":
            if self._netlink.netns_exists(wan_ns) and self._resolve_ns_iface(wan_ns):
                self.link_wan(target_ns=wan_ns, target_bridge=target_bridge)
            elif self._netlink.link_exists(target_bridge or self._cfg.topology.wan_bridge):
                self.link_wan(target_ns=target_ns or "ns-acs", target_bridge=target_bridge)
        elif mode != "host":
            raise ConfigError(f"Invalid GenieACS mode: {mode!r} (expected 'auto', 'netns', or 'host')")

        st = self.status()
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

    def down(self) -> None:
        if load_interconnect_state(self.state_file) is not None or self._netlink.link_exists(CWMP_HOST_VETH):
            self.unlink_wan()
        if self.compose_file.is_file() or isinstance(self._runner, DryRunRunner):
            compose = self._resolve_compose_cmd()
            self._runner.run([*compose, "down"], check=False)

    def _list_containers(self) -> list[dict[str, str]]:
        if not self._which("docker"):
            return []
        res = self._runner.run(
            ["docker", "ps", "--filter", "name=netlab-genieacs", "--format", "{{.Names}}\t{{.Status}}\t{{.Ports}}"],
            check=False,
        )
        if res.returncode != 0:
            return []
        rows: list[dict[str, str]] = []
        for line in res.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2 and parts[0].strip():
                rows.append(
                    {
                        "name": parts[0].strip(),
                        "status": parts[1].strip(),
                        "ports": parts[2].strip() if len(parts) > 2 else "",
                    }
                )
        return rows

    def status(self) -> CwmpServiceStatus:
        c = self._cfg.cwmp
        _, proxy_ip, genieacs_ip, _ = derive_cwmp_docker_ips(c.docker_subnet)
        st = load_interconnect_state(self.state_file)
        containers = self._list_containers()
        linked = bool(st and st.active and self._netlink.link_exists(st.host_veth))
        active = bool(containers) or linked

        interconnect: dict[str, Any] = {
            "active": linked,
            "mode": st.mode if st else "host",
            "routing_mode": st.routing_mode if st else "l3_no_nat",
            "wan_ns": st.wan_ns if st else "",
            "docker_subnet": st.docker_subnet if st else c.docker_subnet,
            "docker_bridge": st.docker_bridge if st else c.docker_bridge,
            "proxy_ip": st.proxy_ip if st else proxy_ip,
            "genieacs_ip": st.genieacs_ip if st else genieacs_ip,
            "host_veth": st.host_veth if st else "",
            "transit_cidr": st.transit_cidr if st else c.transit_cidr,
        }
        dut_ip = proxy_ip if linked else "127.0.0.1"
        endpoints = {
            "cwmp_https": f"https://{dut_ip}:{c.acs_https_port}/",
            "cwmp_http": f"http://{dut_ip}:{c.cwmp_http_port}/",
            "cwmp_http_direct": f"http://{genieacs_ip}:{c.cwmp_http_port}/" if linked else f"http://127.0.0.1:{c.cwmp_http_port}/",
            "file_server": f"https://{dut_ip}:{c.file_server_port}/config.xml",
            "genieacs_nbi": f"http://127.0.0.1:{c.genieacs_nbi_port}/",
            "genieacs_ui": f"http://127.0.0.1:{c.genieacs_ui_port}/",
        }
        if linked:
            endpoints["genieacs_nbi_wan"] = f"http://{proxy_ip}:{c.genieacs_nbi_port}/"
            endpoints["genieacs_ui_wan"] = f"http://{proxy_ip}:{c.genieacs_ui_port}/"
            endpoints["genieacs_ui_direct"] = f"http://{genieacs_ip}:{c.genieacs_ui_port}/"
        return CwmpServiceStatus(
            schema_version=CWMP_STATE_SCHEMA_VERSION,
            backend="genieacs",
            active=active,
            namespace=st.wan_ns if linked and st else "",
            server_ip=proxy_ip,
            containers=containers,
            interconnect=interconnect,
            endpoints=endpoints,
        )
