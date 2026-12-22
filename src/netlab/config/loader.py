"""Layered YAML + env + CLI configuration loader with strict validation."""

from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import fields
from pathlib import Path
from typing import Any, Mapping

import yaml

from netlab.exceptions import ConfigError

from .models import (
    CaptureConfig,
    CoexConfig,
    CwmpConfig,
    DutConfig,
    LabConfig,
    LanConfig,
    RemoteConfig,
    RuntimePaths,
    TopologyConfig,
    WanConfig,
    WireRateConfig,
)

_SECTION_MODELS: dict[str, type[Any]] = {
    "topology": TopologyConfig,
    "wan": WanConfig,
    "lan": LanConfig,
    "coex": CoexConfig,
    "remote": RemoteConfig,
    "dut": DutConfig,
    "wire_rate": WireRateConfig,
    "capture": CaptureConfig,
    "cwmp": CwmpConfig,
}

_RATE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kKmMgG]?)(?:[bB](?:it)?(?:/s)?)?\s*$")
_VALID_MODES = {"virtual", "physical", "coex"}
_VALID_IP_VERSIONS = {"dual", "4", "v4", "ipv4", "6", "v6", "ipv6"}
_VALID_WAN_BACKENDS = {"auto", "kea", "dnsmasq"}
_VALID_IPV6_MODES = {"dual-stack", "slaac", "stateless", "stateful", "stateful-pd", "pd-only", "ds-lite"}
_VALID_UNICAST_MODES = {"sequential", "concurrent"}
_VALID_ENGINES = {"auto", "iperf3", "python"}
_VALID_DUT_PLATFORMS = {"noop", "manual", "ssh-generic"}
_VALID_CWMP_BACKENDS = {"mock", "genieacs"}
_VALID_CWMP_MODES = {"auto", "netns", "host"}


def parse_rate_to_bps(rate: str) -> int:
    """Parse bitrate strings like '950M', '1G', '80.0M', '512k', '1000' into bits/sec."""
    if not isinstance(rate, str) or not rate.strip():
        raise ConfigError(f"Invalid bitrate value: {rate!r}")
    match = _RATE_RE.match(rate)
    if not match:
        raise ConfigError(f"Invalid bitrate format: {rate!r}")
    num = float(match.group(1))
    if num <= 0:
        raise ConfigError(f"Bitrate must be positive: {rate!r}")
    unit = match.group(2).upper()
    scale = {"": 1, "K": 1_000, "M": 1_000_000, "G": 1_000_000_000}[unit]
    return int(round(num * scale))


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _load_yaml_dict(path: Path) -> dict[str, Any]:
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise ConfigError(f"Invalid YAML in {path}: {exc}") from exc
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"Configuration root must be a mapping in {path}")
    return raw


def _deep_merge(target: dict[str, Any], patch: Mapping[str, Any], *, source: str) -> None:
    for section, values in patch.items():
        if section not in _SECTION_MODELS:
            raise ConfigError(f"Unknown configuration section '{section}' in {source}")
        if not isinstance(values, Mapping):
            raise ConfigError(f"Section '{section}' must be a mapping in {source}")
        sec_dict = target.setdefault(section, {})
        valid_fields = {f.name for f in fields(_SECTION_MODELS[section])}
        for key, value in values.items():
            if key not in valid_fields:
                raise ConfigError(f"Unknown configuration key '{section}.{key}' in {source}")
            sec_dict[key] = value


def _coerce_env_value(raw: str, current: Any) -> Any:
    if isinstance(current, bool):
        low = raw.strip().lower()
        if low in {"1", "true", "yes", "on"}:
            return True
        if low in {"0", "false", "no", "off"}:
            return False
        raise ConfigError(f"Invalid boolean environment value: {raw!r}")
    if isinstance(current, int):
        try:
            return int(raw)
        except ValueError as exc:
            raise ConfigError(f"Invalid integer environment value: {raw!r}") from exc
    if isinstance(current, float):
        try:
            return float(raw)
        except ValueError as exc:
            raise ConfigError(f"Invalid float environment value: {raw!r}") from exc
    if isinstance(current, (list, tuple)):
        return [item.strip() for item in raw.split(",") if item.strip()]
    return raw


def _apply_env_overrides(merged: dict[str, Any], env: Mapping[str, str]) -> None:
    for key, val in env.items():
        if not key.startswith("NETLAB_") or "__" not in key:
            continue
        body = key[len("NETLAB_") :]
        section_raw, field_raw = body.split("__", 1)
        section = section_raw.lower()
        field_name = field_raw.lower()
        if section not in _SECTION_MODELS:
            raise ConfigError(f"Unknown configuration section '{section}' in env var {key}")
        model_cls = _SECTION_MODELS[section]
        valid_fields = {f.name: f for f in fields(model_cls)}
        if field_name not in valid_fields:
            raise ConfigError(f"Unknown configuration key '{section}.{field_name}' in env var {key}")
        default_instance = model_cls()
        current = merged.get(section, {}).get(field_name, getattr(default_instance, field_name))
        merged.setdefault(section, {})[field_name] = _coerce_env_value(val, current)


def _apply_cli_overrides(merged: dict[str, Any], overrides: Mapping[str, Any]) -> None:
    for dotted_key, value in overrides.items():
        if value is None:
            continue
        if "." not in dotted_key:
            raise ConfigError(f"Unknown CLI override key '{dotted_key}' (expected section.field)")
        section, field_name = dotted_key.split(".", 1)
        if section not in _SECTION_MODELS:
            raise ConfigError(f"Unknown configuration section '{section}' in CLI override '{dotted_key}'")
        valid_fields = {f.name for f in fields(_SECTION_MODELS[section])}
        if field_name not in valid_fields:
            raise ConfigError(f"Unknown configuration key '{dotted_key}' in CLI override")
        merged.setdefault(section, {})[field_name] = value


def _build_section(section_name: str, data: Mapping[str, Any]) -> Any:
    model_cls = _SECTION_MODELS[section_name]
    normalized: dict[str, Any] = {}
    default_obj = model_cls()
    for f in fields(model_cls):
        if f.name not in data:
            continue
        val = data[f.name]
        default_val = getattr(default_obj, f.name)
        if isinstance(default_val, tuple) and isinstance(val, list):
            if default_val and isinstance(default_val[0], int):
                val = tuple(int(x) for x in val)
            else:
                val = tuple(str(x) for x in val)
        normalized[f.name] = val
    return model_cls(**normalized)


def _validate_ipv4(value: str, field_name: str) -> None:
    if not value:
        return
    try:
        ipaddress.IPv4Address(value)
    except ValueError as exc:
        raise ConfigError(f"Invalid IPv4 address for {field_name}: {value!r}") from exc


def _validate_ipv6(value: str, field_name: str) -> None:
    if not value:
        return
    try:
        ipaddress.IPv6Address(value)
    except ValueError as exc:
        raise ConfigError(f"Invalid IPv6 address for {field_name}: {value!r}") from exc


def _validate_cidr(value: str, field_name: str, *, version: int) -> None:
    try:
        net = ipaddress.ip_interface(value)
        if net.version != version:
            raise ValueError("wrong IP version")
    except ValueError as exc:
        raise ConfigError(f"Invalid IPv{version} CIDR for {field_name}: {value!r}") from exc


def _validate_port(value: int, field_name: str) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not (1 <= value <= 65535):
        raise ConfigError(f"Invalid port for {field_name}: {value!r} (expected 1..65535)")


def _validate_prefix(value: int, field_name: str, *, max_len: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or not (1 <= value <= max_len):
        raise ConfigError(f"Invalid prefix length for {field_name}: {value!r} (expected 1..{max_len})")


def _validate_config(cfg: LabConfig) -> None:
    if cfg.topology.mode not in _VALID_MODES:
        raise ConfigError(f"Invalid topology.mode: {cfg.topology.mode!r}")
    if cfg.topology.ip_version not in _VALID_IP_VERSIONS:
        raise ConfigError(f"Invalid topology.ip_version: {cfg.topology.ip_version!r}")

    if cfg.wan.dhcp_backend not in _VALID_WAN_BACKENDS:
        raise ConfigError(f"Invalid wan.dhcp_backend: {cfg.wan.dhcp_backend!r}")
    if cfg.wan.ipv6_mode not in _VALID_IPV6_MODES:
        raise ConfigError(f"Invalid wan.ipv6_mode: {cfg.wan.ipv6_mode!r}")
    _validate_port(cfg.wan.tftp_port, "wan.tftp_port")

    try:
        transit_net = ipaddress.IPv4Network(cfg.wan.internet_transit_cidr, strict=False)
    except ValueError as exc:
        raise ConfigError(
            f"Invalid IPv4 CIDR for wan.internet_transit_cidr: {cfg.wan.internet_transit_cidr!r}"
        ) from exc
    if transit_net.prefixlen > 30:
        raise ConfigError(
            f"Invalid prefix length for wan.internet_transit_cidr: {cfg.wan.internet_transit_cidr!r} "
            "(expected prefix length <= 30)"
        )
    if not isinstance(cfg.wan.internet_upstream_dns, tuple):
        raise ConfigError(
            "wan.internet_upstream_dns must be a list of IPv4 addresses "
            f"(got {type(cfg.wan.internet_upstream_dns).__name__})"
        )
    if cfg.wan.internet_enable and not cfg.wan.internet_upstream_dns:
        raise ConfigError(
            "wan.internet_upstream_dns must contain at least one IPv4 address when wan.internet_enable is true"
        )
    for idx, dns_ip in enumerate(cfg.wan.internet_upstream_dns):
        if not isinstance(dns_ip, str) or not dns_ip.strip():
            raise ConfigError(f"Invalid IPv4 address for wan.internet_upstream_dns[{idx}]: {dns_ip!r}")
        _validate_ipv4(dns_ip, f"wan.internet_upstream_dns[{idx}]")

    _validate_ipv4(cfg.wan.ipv4_ip, "wan.ipv4_ip")
    _validate_prefix(cfg.wan.ipv4_prefix, "wan.ipv4_prefix", max_len=32)
    _validate_cidr(cfg.wan.ipv4_subnet, "wan.ipv4_subnet", version=4)
    _validate_ipv4(cfg.wan.ipv4_pool_start, "wan.ipv4_pool_start")
    _validate_ipv4(cfg.wan.ipv4_pool_end, "wan.ipv4_pool_end")
    _validate_ipv4(cfg.wan.ipv4_dns, "wan.ipv4_dns")
    _validate_ipv4(cfg.wan.ipv4_dns2, "wan.ipv4_dns2")
    _validate_ipv4(cfg.wan.dut_wan_ip, "wan.dut_wan_ip")

    _validate_cidr(cfg.wan.ipv6_cidr, "wan.ipv6_cidr", version=6)
    _validate_cidr(cfg.wan.ipv6_prefix, "wan.ipv6_prefix", version=6)
    _validate_ipv6(cfg.wan.ipv6_pool_start, "wan.ipv6_pool_start")
    _validate_ipv6(cfg.wan.ipv6_pool_end, "wan.ipv6_pool_end")
    _validate_ipv6(cfg.wan.ipv6_dns, "wan.ipv6_dns")
    _validate_ipv6(cfg.wan.ipv6_dns2, "wan.ipv6_dns2")
    _validate_cidr(cfg.wan.dut_wan_ipv6, "wan.dut_wan_ipv6", version=6)
    _validate_ipv6(cfg.wan.pd_prefix, "wan.pd_prefix")
    _validate_prefix(cfg.wan.pd_prefix_len, "wan.pd_prefix_len", max_len=128)
    _validate_prefix(cfg.wan.pd_delegated_len, "wan.pd_delegated_len", max_len=128)

    _validate_ipv4(cfg.lan.gateway_ip, "lan.gateway_ip")
    _validate_prefix(cfg.lan.prefix, "lan.prefix", max_len=32)
    _validate_cidr(cfg.lan.gateway_ipv6, "lan.gateway_ipv6", version=6)
    for lan_field in ("host_bridge_ip", "pc_ip", "stb_ip", "wlan2g_ip", "wlan5g_ip", "wlan6g_ip", "phone1_ip", "phone2_ip"):
        _validate_ipv4(getattr(cfg.lan, lan_field), f"lan.{lan_field}")

    _validate_ipv4(cfg.coex.gateway_ip, "coex.gateway_ip")
    _validate_prefix(cfg.coex.prefix, "coex.prefix", max_len=32)
    _validate_ipv4(cfg.coex.host_bridge_ip, "coex.host_bridge_ip")
    _validate_ipv4(cfg.coex.pc2_ip, "coex.pc2_ip")

    _validate_port(cfg.remote.port, "remote.port")
    if cfg.dut.platform not in _VALID_DUT_PLATFORMS:
        raise ConfigError(f"Invalid dut.platform: {cfg.dut.platform!r}")
    if cfg.dut.ssh_mode not in {"exec", "stdin-shell"}:
        raise ConfigError(f"Invalid dut.ssh_mode: {cfg.dut.ssh_mode!r} (expected 'exec' or 'stdin-shell')")
    _validate_port(cfg.dut.port, "dut.port")
    _validate_port(cfg.dut.http_port, "dut.http_port")

    if cfg.wire_rate.engine not in _VALID_ENGINES:
        raise ConfigError(f"Invalid wire_rate.engine: {cfg.wire_rate.engine!r}")
    if cfg.wire_rate.unicast_mode not in _VALID_UNICAST_MODES:
        raise ConfigError(f"Invalid wire_rate.unicast_mode: {cfg.wire_rate.unicast_mode!r}")
    parse_rate_to_bps(cfg.wire_rate.bitrate)
    if cfg.wire_rate.duration_s <= 0:
        raise ConfigError(f"wire_rate.duration_s must be > 0, got {cfg.wire_rate.duration_s}")
    if cfg.wire_rate.omit_s < 0:
        raise ConfigError(f"wire_rate.omit_s must be >= 0, got {cfg.wire_rate.omit_s}")
    _validate_port(cfg.wire_rate.forward_port, "wire_rate.forward_port")
    _validate_port(cfg.wire_rate.reverse_port, "wire_rate.reverse_port")
    _validate_port(cfg.wire_rate.mcast_port, "wire_rate.mcast_port")
    _validate_ipv4(cfg.wire_rate.mcast_group, "wire_rate.mcast_group")
    if not ipaddress.IPv4Address(cfg.wire_rate.mcast_group).is_multicast:
        raise ConfigError(f"wire_rate.mcast_group must be a multicast IPv4 address: {cfg.wire_rate.mcast_group!r}")
    if cfg.wire_rate.packet_size < 64 or cfg.wire_rate.packet_size > 9000:
        raise ConfigError(f"wire_rate.packet_size out of range (64..9000): {cfg.wire_rate.packet_size}")
    if not (0.0 <= cfg.wire_rate.max_loss_pct <= 100.0):
        raise ConfigError(f"wire_rate.max_loss_pct must be 0..100, got {cfg.wire_rate.max_loss_pct}")
    if not (0.0 <= cfg.wire_rate.min_throughput_ratio <= 1.0):
        raise ConfigError(f"wire_rate.min_throughput_ratio must be 0..1, got {cfg.wire_rate.min_throughput_ratio}")
    if cfg.wire_rate.mcast_rate_mbps <= 0 or cfg.wire_rate.mcast_packets <= 0:
        raise ConfigError("wire_rate multicast rate and packet count must be > 0")

    if cfg.capture.snaplen < 0:
        raise ConfigError(f"capture.snaplen must be >= 0, got {cfg.capture.snaplen}")

    if cfg.wan.dhcp_option43_acs_url:
        opt43_url = cfg.wan.dhcp_option43_acs_url.strip()
        if not (opt43_url.startswith("http://") or opt43_url.startswith("https://")):
            raise ConfigError(
                f"wan.dhcp_option43_acs_url must start with http:// or https://: {opt43_url!r}"
            )
        if len(opt43_url.encode("ascii", errors="replace")) > 253:
            raise ConfigError("wan.dhcp_option43_acs_url exceeds DHCP Option 43 TLV max length (253 bytes)")

    c = cfg.cwmp
    if c.backend not in _VALID_CWMP_BACKENDS:
        raise ConfigError(f"Invalid cwmp.backend: {c.backend!r} (expected 'mock' or 'genieacs')")
    if c.mode not in _VALID_CWMP_MODES:
        raise ConfigError(f"Invalid cwmp.mode: {c.mode!r} (expected 'auto', 'netns', or 'host')")
    _validate_ipv4(c.server_ip, "cwmp.server_ip")
    _validate_ipv4(c.unauthorized_ip, "cwmp.unauthorized_ip")
    try:
        cwmp_transit = ipaddress.IPv4Network(c.transit_cidr, strict=False)
    except ValueError as exc:
        raise ConfigError(f"Invalid IPv4 CIDR for cwmp.transit_cidr: {c.transit_cidr!r}") from exc
    if cwmp_transit.prefixlen > 30:
        raise ConfigError(
            f"Invalid prefix length for cwmp.transit_cidr: {c.transit_cidr!r} (expected prefix length <= 30)"
        )
    try:
        cwmp_docker_net = ipaddress.IPv4Network(c.docker_subnet, strict=False)
    except ValueError as exc:
        raise ConfigError(f"Invalid IPv4 CIDR for cwmp.docker_subnet: {c.docker_subnet!r}") from exc
    if cwmp_docker_net.prefixlen > 28:
        raise ConfigError(
            f"Invalid prefix length for cwmp.docker_subnet: {c.docker_subnet!r} (expected prefix length <= 28)"
        )
    if not c.docker_bridge.strip():
        raise ConfigError("cwmp.docker_bridge must be a non-empty interface name")
    for port_field in (
        "acs_https_port",
        "acs_http_port",
        "cwmp_http_port",
        "file_server_port",
        "stun_port",
        "cpe_cr_port",
        "snmp_port",
        "genieacs_nbi_port",
        "genieacs_fs_port",
        "genieacs_ui_port",
    ):
        _validate_port(getattr(c, port_field), f"cwmp.{port_field}")
    for idx, subnet in enumerate(c.cr_allowed_subnets):
        _validate_cidr(subnet, f"cwmp.cr_allowed_subnets[{idx}]", version=4)


def load_lab_config(
    profile: str | Path = "virtual",
    *,
    cli_overrides: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    repo_root: Path | None = None,
    work_dir: Path | None = None,
) -> LabConfig:
    """Load layered LabConfig: base.yaml -> profile -> .local.yaml -> env -> CLI."""
    root = (repo_root or _default_repo_root()).resolve()
    profiles_dir = root / "configs" / "profiles"
    base_file = profiles_dir / "base.yaml"
    if not base_file.is_file():
        raise ConfigError(f"Base configuration not found: {base_file}")

    merged: dict[str, Any] = {}
    _deep_merge(merged, _load_yaml_dict(base_file), source=str(base_file))

    profile_path = Path(profile)
    if profile_path.is_file():
        profile_name = profile_path.stem
        resolved_profile = profile_path.resolve()
    else:
        profile_name = str(profile)
        resolved_profile = profiles_dir / f"{profile_name}.yaml"
        if not resolved_profile.is_file():
            raise ConfigError(f"Profile configuration not found: {resolved_profile}")

    _deep_merge(merged, _load_yaml_dict(resolved_profile), source=str(resolved_profile))

    local_override = resolved_profile.with_name(f"{resolved_profile.stem}.local.yaml")
    if local_override.is_file():
        _deep_merge(merged, _load_yaml_dict(local_override), source=str(local_override))

    _apply_env_overrides(merged, os.environ if env is None else env)
    if cli_overrides:
        _apply_cli_overrides(merged, cli_overrides)

    effective_work = (work_dir or root).resolve()
    paths = RuntimePaths(
        repo_root=root,
        work_dir=effective_work,
        state_dir=effective_work / "state",
        log_dir=effective_work / "logs",
        capture_dir=effective_work / "captures",
        artifact_dir=effective_work / "artifacts",
        templates_dir=root / "configs" / "templates",
    )

    cfg = LabConfig(
        profile=profile_name,
        paths=paths,
        topology=_build_section("topology", merged.get("topology", {})),
        wan=_build_section("wan", merged.get("wan", {})),
        lan=_build_section("lan", merged.get("lan", {})),
        coex=_build_section("coex", merged.get("coex", {})),
        remote=_build_section("remote", merged.get("remote", {})),
        dut=_build_section("dut", merged.get("dut", {})),
        wire_rate=_build_section("wire_rate", merged.get("wire_rate", {})),
        capture=_build_section("capture", merged.get("capture", {})),
        cwmp=_build_section("cwmp", merged.get("cwmp", {})),
    )
    _validate_config(cfg)
    return cfg
