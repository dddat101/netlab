"""Standalone `netlab` CLI for lab infrastructure setup, cleanup, services, status, and diagnose."""

from __future__ import annotations

import argparse
from contextlib import nullcontext
from dataclasses import replace
import json
import math
import os
import sys
from pathlib import Path
from typing import Sequence

from netlab.config import LabConfig, load_lab_config
from netlab.cwmp import CwmpServiceManager, analyze_genieacs_debug_log, format_latency_text
from netlab.dut import UpgradeRequest, create_dut
from netlab.exceptions import ConfigError, DutConnectivityError, NetlabError, PrivilegeError
from netlab.infra import (
    LanDhcpManager,
    NetlinkCli,
    SafetyGuard,
    TopologyManager,
    WanInternetManager,
    WanServiceManager,
    load_topology_state,
    load_wan_internet_state,
)
from netlab.infra.diagnose import PreflightDoctor
from netlab.infra.state import StateObserver
from netlab.logging_utils import tee_output_to_file
from netlab.runner import CommandRunner, DryRunRunner, LocalRunner, ProcessSupervisor


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="netlab",
        description="Standalone multi-platform network verification lab CLI.",
    )
    parser.add_argument("--profile", default="virtual", help="Config profile name or YAML path (default: virtual).")
    parser.add_argument("--work-dir", default=None, help="Override runtime work directory (state/logs/captures/artifacts).")
    parser.add_argument("--debug", "-v", action="store_true", help="Print executed OS commands to stderr.")
    parser.add_argument(
        "-l",
        "--log-file",
        default=None,
        metavar="PATH",
        help="Tee all stdout/stderr output (ANSI-stripped) to a log file.",
    )

    log_parent = argparse.ArgumentParser(add_help=False)
    log_parent.add_argument(
        "-l",
        "--log-file",
        default=argparse.SUPPRESS,
        metavar="PATH",
        help="Tee all stdout/stderr output (ANSI-stripped) to a log file.",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_setup = sub.add_parser("setup", parents=[log_parent], help="Deploy virtual, physical, or coex network topology.")
    mode_grp = p_setup.add_mutually_exclusive_group()
    mode_grp.add_argument("--virtual", action="store_const", const="virtual", dest="mode")
    mode_grp.add_argument("--physical", "--single", action="store_const", const="physical", dest="mode")
    mode_grp.add_argument("--coex", action="store_const", const="coex", dest="mode")
    wan_grp = p_setup.add_mutually_exclusive_group()
    wan_grp.add_argument("--wan-dhcp", action="store_true", default=None, dest="wan_dhcp")
    wan_grp.add_argument("--no-wan-dhcp", action="store_false", dest="wan_dhcp")
    lan_grp = p_setup.add_mutually_exclusive_group()
    lan_grp.add_argument("--lan-dhcp", "--dhcp-client", action="store_true", default=None, dest="lan_dhcp")
    lan_grp.add_argument("--no-lan-dhcp", "--static-lan", action="store_false", dest="lan_dhcp")
    inet_grp = p_setup.add_mutually_exclusive_group()
    inet_grp.add_argument("--wan-internet", action="store_true", default=None, dest="wan_internet")
    inet_grp.add_argument("--no-wan-internet", action="store_false", dest="wan_internet")
    cwmp_grp = p_setup.add_mutually_exclusive_group()
    cwmp_grp.add_argument("--cwmp", action="store_true", default=None, dest="cwmp")
    cwmp_grp.add_argument("--no-cwmp", action="store_false", dest="cwmp")
    p_setup.add_argument(
        "--cwmp-mode",
        choices=("auto", "netns", "host"),
        default=None,
        dest="cwmp_mode",
        help="Override cwmp.mode when starting CWMP during setup.",
    )
    p_setup.add_argument("--dry-run", "-n", action="store_true", help="Preview commands without modifying the host.")
    p_setup.add_argument(
        "--allow-default-route",
        action="store_true",
        help="Unsafe override: allow attaching the host default-route interface.",
    )

    p_clean = sub.add_parser("cleanup", parents=[log_parent], help="Tear down topology or purge runtime data.")
    p_clean.add_argument(
        "target",
        nargs="?",
        choices=("logs", "captures", "artifacts", "data"),
        default=None,
        help="Optional non-root data purge target (leaves topology intact).",
    )
    rest_grp = p_clean.add_mutually_exclusive_group()
    rest_grp.add_argument("--restore", "-r", action="store_true", default=None, dest="restore")
    rest_grp.add_argument("--down", "-d", "--no-restore", action="store_false", dest="restore")
    p_clean.add_argument("--logs", action="store_true", help="Also purge logs/.")
    p_clean.add_argument("--captures", action="store_true", help="Also purge captures/.")
    p_clean.add_argument("--artifacts", action="store_true", help="Also purge artifacts/.")
    p_clean.add_argument("--all", "-a", action="store_true", help="Tear down topology and purge all runtime data.")
    p_clean.add_argument("--dry-run", "-n", action="store_true", help="Preview cleanup commands.")

    p_wan = sub.add_parser("wan", parents=[log_parent], help="Manage upstream WAN DHCP/RA/DNS/TFTP/Internet services in ns-wan.")
    p_wan.add_argument("action", choices=("start", "stop", "status", "internet"))
    p_wan.add_argument("internet_action", nargs="?", choices=("on", "off", "status"), default=None)
    p_wan.add_argument("--backend", choices=("auto", "kea", "dnsmasq"), default=None)
    p_wan.add_argument("--uplink", default=None, help="Override host uplink interface for 'wan internet on'.")
    p_wan.add_argument("--dry-run", "-n", action="store_true", help="Preview commands without modifying the host.")
    p_wan.add_argument("--json", action="store_true", dest="as_json")

    p_dhcp = sub.add_parser("dhcp", parents=[log_parent], help="Manage LAN client DHCP daemons inside client namespaces.")
    p_dhcp.add_argument("action", choices=("start", "renew", "stop", "release", "status"))
    p_dhcp.add_argument("target", nargs="?", default="all")
    p_dhcp.add_argument("--json", action="store_true", dest="as_json")

    p_status = sub.add_parser("status", parents=[log_parent], help="Inspect current runtime topology, namespaces, and daemons.")
    p_status.add_argument("--wifi", "-w", action="store_true", help="Show only wireless namespaces.")
    p_status.add_argument("--json", action="store_true", dest="as_json", help="Output structured JSON.")

    p_diag = sub.add_parser("diagnose", parents=[log_parent], help="Run non-destructive pre-flight host diagnostics.")
    p_diag.add_argument("--json", action="store_true", dest="as_json", help="Output structured JSON.")

    dut_common = argparse.ArgumentParser(add_help=False)
    dut_ns_grp = dut_common.add_mutually_exclusive_group()
    dut_ns_grp.add_argument(
        "--netns",
        default=None,
        help="Execute DUT transport inside the given network namespace.",
    )
    dut_ns_grp.add_argument(
        "--host-net",
        action="store_true",
        help="Execute DUT transport on the host network (bypass configured dut.netns).",
    )
    dut_common.add_argument(
        "--dry-run",
        "-n",
        action="store_true",
        help="Preview DUT commands without executing side effects.",
    )
    dut_common.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Output structured JSON.",
    )

    p_dut = sub.add_parser("dut", parents=[log_parent], help="Probe, inspect, or upgrade the target DUT.")
    dut_sub = p_dut.add_subparsers(dest="dut_action", required=True)

    dut_sub.add_parser(
        "probe",
        parents=[log_parent, dut_common],
        help="Verify DUT reachability, available tools, and boot state.",
    )
    dut_sub.add_parser(
        "status",
        parents=[log_parent, dut_common],
        help="Collect DUT runtime telemetry and boot state.",
    )

    p_dut_up = dut_sub.add_parser(
        "upgrade",
        parents=[log_parent, dut_common],
        help="Push and flash a firmware image on the DUT.",
    )
    p_dut_up.add_argument("image", help="Path to the local firmware image file.")
    p_dut_up.add_argument("--port", type=int, default=None, help="Override ephemeral HTTP server port.")
    p_dut_up.add_argument("--no-reboot", action="store_true", help="Skip reboot and recovery wait after flashing.")
    p_dut_up.add_argument(
        "--allow-same-bank",
        action="store_true",
        help="Allow upgrade to succeed even if the active boot bank did not change.",
    )
    p_dut_up.add_argument(
        "--timeout",
        type=float,
        default=180.0,
        help="Reboot recovery timeout in seconds (default: 180.0).",
    )

    cwmp_common = argparse.ArgumentParser(add_help=False)
    cwmp_common.add_argument("--dry-run", "-n", action="store_true", help="Preview CWMP commands without side effects.")
    cwmp_common.add_argument("--json", action="store_true", dest="as_json", help="Output structured JSON.")

    p_cwmp = sub.add_parser("cwmp", parents=[log_parent], help="Manage CWMP (TR-069) mock servers, GenieACS, and latency.")
    cwmp_sub = p_cwmp.add_subparsers(dest="cwmp_action", required=True)

    p_cwmp_up = cwmp_sub.add_parser("up", parents=[log_parent, cwmp_common], help="Start CWMP mock or GenieACS backend.")
    p_cwmp_up.add_argument("--backend", choices=("mock", "genieacs"), default=None)
    p_cwmp_up.add_argument("--mode", choices=("auto", "netns", "host"), default=None)
    p_cwmp_up.add_argument("--acs-mode", default="normal", help="Mock ACS mode (normal|hold_request|fault_8800|fault_8811|forbidden_403).")
    p_cwmp_up.add_argument("--rpc", default="download_config", help="Mock ACS RPC (download_config|get_param|set_param|reboot|empty).")
    p_cwmp_up.add_argument("--ns", default="", help="Override target WAN namespace.")
    p_cwmp_up.add_argument("--bridge", default="", help="Override target WAN bridge.")
    p_cwmp_up.add_argument("--wait-ready", type=float, default=30.0, help="Seconds to wait for GenieACS NBI readiness.")

    p_cwmp_down = cwmp_sub.add_parser("down", parents=[log_parent, cwmp_common], help="Stop CWMP services and unlink interconnect.")
    p_cwmp_down.add_argument("--backend", choices=("mock", "genieacs", "all"), default="all")

    p_cwmp_st = cwmp_sub.add_parser("status", parents=[log_parent, cwmp_common], help="Inspect CWMP daemon/container/interconnect state.")
    p_cwmp_st.add_argument("--backend", choices=("mock", "genieacs"), default=None)

    p_cwmp_link = cwmp_sub.add_parser("link-wan", parents=[log_parent, cwmp_common], help="Link running GenieACS stack to WAN namespace.")
    p_cwmp_link.add_argument("--ns", default="", help="Target namespace (default: topology.wan_ns).")
    p_cwmp_link.add_argument("--bridge", default="", help="Target WAN bridge if creating namespace.")

    cwmp_sub.add_parser("unlink-wan", parents=[log_parent, cwmp_common], help="Unlink GenieACS interconnect without stopping Docker.")

    p_cwmp_dbg = cwmp_sub.add_parser("debug", parents=[log_parent, cwmp_common], help="Inspect or configure GenieACS cwmp.debug filter.")
    p_cwmp_dbg.add_argument("debug_action", nargs="?", default="status", help="status | on | off | <custom filter>")

    p_cwmp_logs = cwmp_sub.add_parser("logs", parents=[log_parent, cwmp_common], help="Show or clean CWMP logs.")
    p_cwmp_logs.add_argument("log_target", nargs="?", choices=("cwmp", "proxy", "mock", "clean"), default="cwmp")
    p_cwmp_logs.add_argument("--lines", type=int, default=50, help="Number of tail lines to display.")

    p_cwmp_lat = cwmp_sub.add_parser("latency", parents=[log_parent, cwmp_common], help="Analyze CWMP RPC latency from GenieACS debug YAML.")
    p_cwmp_lat.add_argument("--log", dest="latency_log", default=None, help="Path to genieacs-debug.yaml (defaults to logs/cwmp/genieacs/genieacs-debug.yaml).")
    p_cwmp_lat.add_argument("--rpc", dest="latency_rpc", default=None, help="Optional RPC name filter.")

    return parser


def _classify_dut_error(exc: NetlabError) -> tuple[str, int]:
    """Map NetlabError to (JSON error kind, semantic CLI exit code) for `netlab dut`."""
    if isinstance(exc, ConfigError):
        return ("config", 2)
    if isinstance(exc, PrivilegeError):
        return ("privilege", 2)
    if isinstance(exc, DutConnectivityError):
        return ("connectivity", 4)
    return ("execution", 1)


def _handle_dut_command(
    args: argparse.Namespace,
    cfg: LabConfig,
    runner: CommandRunner,
    supervisor: ProcessSupervisor,
    *,
    dry_run: bool,
) -> int:
    if args.host_net:
        effective_netns = ""
    elif args.netns is not None:
        effective_netns = args.netns.strip()
    else:
        effective_netns = cfg.dut.netns.strip()

    if effective_netns and not dry_run and os.geteuid() != 0:
        raise PrivilegeError(
            f"DUT operation in network namespace '{effective_netns}' requires root privileges "
            "(use --host-net or --dry-run, or run with sudo)"
        )

    dut_cfg = replace(cfg.dut, netns=effective_netns)
    with supervisor:
        dut = create_dut(dut_cfg, runner=runner, supervisor=supervisor)

        if args.dut_action == "probe":
            probe = dut.system.probe()
            boot_state = dut.system.get_boot_state()
            if args.as_json:
                print(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "ok": True,
                            "probe": probe.to_dict(),
                            "boot_state": boot_state.to_dict(),
                        },
                        indent=2,
                    )
                )
            else:
                rtt_part = f" rtt={probe.rtt_ms:.2f}ms" if probe.rtt_ms is not None else ""
                print(
                    f"DUT probe: reachable={probe.reachable} host={probe.hostname or dut_cfg.host}"
                    f" os={probe.os_name or 'unknown'}{rtt_part} bank={boot_state.active_bank}"
                )
            return 0

        if args.dut_action == "status":
            telemetry = dut.system.collect_telemetry()
            boot_state = dut.system.get_boot_state()
            if args.as_json:
                print(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "ok": True,
                            "telemetry": telemetry,
                            "boot_state": boot_state.to_dict(),
                        },
                        indent=2,
                    )
                )
            else:
                print(
                    f"DUT status: uptime={telemetry.get('uptime', '')!r} "
                    f"bank={boot_state.active_bank} seq={boot_state.sequence}"
                )
            return 0

        if args.dut_action == "upgrade":
            http_port = args.port if args.port is not None else dut_cfg.http_port
            if isinstance(http_port, bool) or not isinstance(http_port, int) or not (1 <= http_port <= 65535):
                raise ConfigError(f"Invalid http_port: {http_port!r} (expected 1..65535)")
            if not math.isfinite(args.timeout):
                raise ConfigError(f"Upgrade reboot timeout must be finite, got {args.timeout}")
            reboot = not args.no_reboot
            if reboot and args.timeout <= 0:
                raise ConfigError(f"Upgrade reboot timeout must be > 0, got {args.timeout}")
            request = UpgradeRequest(
                image_path=Path(args.image),
                http_port=http_port,
                reboot=reboot,
                reboot_timeout_s=args.timeout,
                netns=effective_netns or None,
                allow_same_bank=args.allow_same_bank,
            )
            result = dut.system.upgrade_firmware(request)
            if args.as_json:
                print(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "ok": True,
                            "upgrade": result.to_dict(),
                        },
                        indent=2,
                    )
                )
            else:
                print(
                    f"DUT upgrade complete: image={result.image_name} bytes={result.image_bytes} "
                    f"rebooted={result.rebooted} bank_switched={result.bank_switched}"
                )
            return 0

    raise ConfigError(f"Unknown dut action: {args.dut_action}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    log_ctx = tee_output_to_file(Path(args.log_file)) if args.log_file else nullcontext()

    with log_ctx:
        return _dispatch(args)


def _dispatch(args: argparse.Namespace) -> int:
    try:
        work_dir = Path(args.work_dir) if args.work_dir else None
        cfg = load_lab_config(args.profile, work_dir=work_dir)
        dry_run = bool(getattr(args, "dry_run", False))
        as_json = bool(getattr(args, "as_json", False))
        if dry_run:
            runner: CommandRunner = DryRunRunner(
                logger=(lambda _msg: None) if (as_json and args.command in {"dut", "wan", "cwmp"}) else None
            )
        else:
            runner = LocalRunner(debug=args.debug)
        supervisor = ProcessSupervisor(runner, state_dir=cfg.paths.state_dir)

        if args.command == "dut":
            return _handle_dut_command(args, cfg, runner, supervisor, dry_run=dry_run)

        netlink = NetlinkCli(runner)
        wan_mgr = WanServiceManager(cfg, runner, supervisor, netlink)
        wan_internet_mgr = WanInternetManager(cfg, runner, netlink)
        dhcp_mgr = LanDhcpManager(cfg, runner, supervisor, netlink)
        cwmp_mgr = CwmpServiceManager(cfg, runner, supervisor, netlink)
        topo_mgr = TopologyManager(
            cfg,
            runner,
            wan_manager=wan_mgr,
            dhcp_manager=dhcp_mgr,
            wan_internet_manager=wan_internet_mgr,
            cwmp_manager=cwmp_mgr,
        )

        if args.command == "setup":
            state = topo_mgr.setup(
                mode=args.mode,
                wan_dhcp=args.wan_dhcp,
                lan_dhcp=args.lan_dhcp,
                wan_internet=args.wan_internet,
                cwmp=args.cwmp,
                cwmp_mode=args.cwmp_mode,
                dry_run=dry_run,
                allow_default_route=args.allow_default_route,
            )
            for warn in topo_mgr.last_warnings:
                print(f"[WARN] {warn}", file=sys.stderr)
            print(f"Topology ready: mode={state.mode}, namespaces={len(state.namespaces)}")
            return 0

        if args.command == "cleanup":
            if args.target is not None:
                topo_mgr.purge_data(
                    logs=args.target in {"logs", "data"},
                    captures=args.target in {"captures", "data"},
                    artifacts=args.target in {"artifacts", "data"},
                )
                print(f"Purged {args.target}.")
                return 0
            topo_mgr.cleanup(
                restore_interfaces=args.restore,
                purge_logs=args.logs or args.all,
                purge_captures=args.captures or args.all,
                purge_artifacts=args.artifacts or args.all,
            )
            print("Cleanup complete.")
            return 0

        if args.command == "wan":
            if args.action != "internet" and args.internet_action is not None:
                raise ConfigError(
                    f"Unexpected argument '{args.internet_action}' for 'netlab wan {args.action}'."
                )
            if args.action == "internet":
                sub_action = args.internet_action or "status"
                if sub_action == "on":
                    inet_state = wan_internet_mgr.enable(uplink_if=args.uplink)
                    warnings: list[str] = []
                    if not dry_run and wan_mgr.status().daemons.get("dnsmasq-dns") is not None:
                        if not wan_mgr.restart_local_dns(internet_enable=True):
                            warnings.append(
                                "Failed to restart local WAN DNS (dnsmasq-dns) with upstream forwarding."
                            )
                    for warn in warnings:
                        print(f"[WARN] {warn}", file=sys.stderr)
                    payload = {
                        "schema_version": inet_state.schema_version,
                        "active": inet_state.active,
                        "uplink_if": inet_state.uplink_if,
                        "transit_cidr": inet_state.transit_cidr,
                        "host_ip": inet_state.host_ip,
                        "ns_ip": inet_state.ns_ip,
                        "block_private": inet_state.block_private,
                        "upstream_dns": list(inet_state.upstream_dns),
                        "warnings": warnings,
                    }
                    if args.as_json:
                        print(json.dumps(payload, indent=2))
                    else:
                        print(
                            f"WAN internet enabled: uplink={inet_state.uplink_if}, "
                            f"transit={inet_state.transit_cidr} ({inet_state.host_ip} <-> {inet_state.ns_ip})"
                        )
                    return 0
                if sub_action == "off":
                    wan_internet_mgr.disable()
                    warnings = []
                    if not dry_run and wan_mgr.status().daemons.get("dnsmasq-dns") is not None:
                        if not wan_mgr.restart_local_dns(internet_enable=False):
                            warnings.append(
                                "Failed to restart local WAN DNS (dnsmasq-dns) in offline mode."
                            )
                    for warn in warnings:
                        print(f"[WARN] {warn}", file=sys.stderr)
                    if args.as_json:
                        snap_off = wan_internet_mgr.status()
                        snap_off["warnings"] = warnings
                        print(json.dumps(snap_off, indent=2))
                    else:
                        print("WAN internet disabled.")
                    return 0
                inet_snap = wan_internet_mgr.status()
                if args.as_json:
                    print(json.dumps(inet_snap, indent=2))
                else:
                    state_word = "ACTIVE" if inet_snap["active"] else "INACTIVE"
                    print(
                        f"WAN internet: {state_word} "
                        f"(uplink={inet_snap['uplink_if'] or '-'}, transit={inet_snap['transit_cidr']})"
                    )
                return 0

            if args.action == "start":
                saved_inet = load_wan_internet_state(wan_internet_mgr.state_file())
                if saved_inet is not None:
                    effective_inet = saved_inet.active
                else:
                    topo = load_topology_state(cfg.paths.topology_state_file)
                    if not dry_run and topo is not None and topo.active:
                        effective_inet = bool(wan_internet_mgr.status()["active"])
                    else:
                        effective_inet = cfg.wan.internet_enable
                st = wan_mgr.start(args.backend, internet_enable=effective_inet)
                for warn in st.warnings:
                    print(f"[WARN] {warn}", file=sys.stderr)
            elif args.action == "stop":
                wan_mgr.stop()
                print("WAN services stopped.")
                return 0
            else:
                st = wan_mgr.status()
            if args.as_json:
                print(json.dumps({"namespace": st.namespace, "interface": st.interface, "daemons": st.daemons, "leases": st.leases, "warnings": st.warnings}, indent=2))
            else:
                print(f"WAN ({st.namespace}:{st.interface}) daemons: {st.daemons}")
            return 0

        if args.command == "dhcp":
            if args.action == "start":
                started = dhcp_mgr.start(args.target)
                print(f"Started DHCP clients: {', '.join(started) or 'none'}")
            elif args.action == "renew":
                renewed = dhcp_mgr.renew(args.target)
                print(f"Renewed DHCP clients: {', '.join(renewed) or 'none'}")
            elif args.action == "stop":
                dhcp_mgr.stop(args.target)
                print("Stopped LAN DHCP clients.")
            elif args.action == "release":
                dhcp_mgr.release(args.target)
                print("Released LAN DHCP leases.")
            else:
                rows = dhcp_mgr.status()
                if args.as_json:
                    print(json.dumps(rows, indent=2))
                else:
                    for row in rows:
                        print(f"{row['namespace']:<14} exists={row['exists']} daemon={row['daemon']} pid={row['pid']}")
            return 0

        if args.command == "status":
            observer = StateObserver(cfg, netlink, supervisor)
            snap = observer.collect(wifi_only=args.wifi)
            if args.as_json:
                print(json.dumps(snap, indent=2))
            else:
                print(observer.format_text(snap))
            return 0

        if args.command == "diagnose":
            doctor = PreflightDoctor(cfg, netlink, SafetyGuard(netlink))
            report = doctor.run()
            if args.as_json:
                print(json.dumps(report, indent=2))
            else:
                print(doctor.format_text(report))
            return 0 if report["ok"] else 1

        if args.command == "cwmp":
            if args.cwmp_action == "up":
                st = cwmp_mgr.up(
                    backend=args.backend,
                    mode=args.mode or cfg.cwmp.mode,
                    acs_mode=args.acs_mode,
                    next_rpc=args.rpc,
                    target_ns=args.ns,
                    target_bridge=args.bridge,
                    wait_ready_s=args.wait_ready,
                )
                for warn in st.warnings:
                    print(f"[WARN] {warn}", file=sys.stderr)
                if args.as_json:
                    print(json.dumps(st.to_dict(), indent=2))
                else:
                    print(f"CWMP ({st.backend}) active={st.active} server_ip={st.server_ip} endpoints={st.endpoints}")
                return 0
            if args.cwmp_action == "down":
                cwmp_mgr.down(backend=args.backend)
                if args.as_json:
                    print(json.dumps({"schema_version": 1, "ok": True, "backend": args.backend, "active": False}, indent=2))
                else:
                    print(f"CWMP services stopped (backend={args.backend}).")
                return 0
            if args.cwmp_action == "status":
                st = cwmp_mgr.status(backend=args.backend)
                if args.as_json:
                    print(json.dumps(st.to_dict(), indent=2))
                else:
                    print(
                        f"CWMP ({st.backend}): active={st.active} ns={st.namespace or '-'} "
                        f"server_ip={st.server_ip} endpoints={st.endpoints}"
                    )
                return 0
            if args.cwmp_action == "link-wan":
                ic = cwmp_mgr.genieacs.link_wan(target_ns=args.ns, target_bridge=args.bridge)
                if args.as_json:
                    print(json.dumps({"schema_version": ic.schema_version, "active": ic.active, "wan_ns": ic.wan_ns, "server_ip": ic.server_ip, "transit_cidr": ic.transit_cidr}, indent=2))
                else:
                    print(f"GenieACS linked to {ic.wan_ns} (server_ip={ic.server_ip}, transit={ic.transit_cidr}).")
                return 0
            if args.cwmp_action == "unlink-wan":
                cwmp_mgr.genieacs.unlink_wan()
                if args.as_json:
                    print(json.dumps({"schema_version": 1, "ok": True, "active": False}, indent=2))
                else:
                    print("GenieACS WAN interconnect unlinked.")
                return 0
            if args.cwmp_action == "debug":
                val = cwmp_mgr.genieacs.configure_debug(args.debug_action)
                if args.as_json:
                    print(json.dumps({"schema_version": 1, "cwmp_debug": val}, indent=2))
                else:
                    print(f"GenieACS cwmp.debug: {val}")
                return 0
            if args.cwmp_action == "logs":
                if args.log_target == "clean":
                    cleared = cwmp_mgr.genieacs.clean_logs()
                    if args.as_json:
                        print(json.dumps({"schema_version": 1, "cleared_files": cleared}, indent=2))
                    else:
                        print(f"Truncated {cleared} CWMP log file(s).")
                    return 0
                target_path = (
                    cwmp_mgr.genieacs.debug_log_path
                    if args.log_target == "cwmp"
                    else (
                        cwmp_mgr.genieacs.proxy_log_path
                        if args.log_target == "proxy"
                        else cfg.paths.log_dir / "cwmp" / "acs_audit.jsonl"
                    )
                )
                if not target_path.is_file():
                    if args.as_json:
                        print(json.dumps({"schema_version": 1, "path": str(target_path), "lines": []}, indent=2))
                    else:
                        print(f"Log file not found: {target_path}")
                    return 0
                tail = target_path.read_text(encoding="utf-8", errors="replace").splitlines()[-max(1, args.lines):]
                if args.as_json:
                    print(json.dumps({"schema_version": 1, "path": str(target_path), "lines": tail}, indent=2))
                else:
                    print("\n".join(tail))
                return 0
            if args.cwmp_action == "latency":
                log_path = Path(args.latency_log) if args.latency_log else cwmp_mgr.genieacs.debug_log_path
                summary = analyze_genieacs_debug_log(log_path, target_rpc=args.latency_rpc)
                if args.as_json:
                    print(json.dumps(summary.to_dict(), indent=2))
                else:
                    print(format_latency_text(summary))
                return 0

    except NetlabError as exc:
        if getattr(args, "command", None) == "dut":
            kind, exit_code = _classify_dut_error(exc)
            if bool(getattr(args, "as_json", False)):
                print(
                    json.dumps(
                        {
                            "schema_version": 1,
                            "ok": False,
                            "error": {"kind": kind, "message": str(exc)},
                        },
                        indent=2,
                    )
                )
            else:
                print(f"Error: {exc}", file=sys.stderr)
            return exit_code
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
