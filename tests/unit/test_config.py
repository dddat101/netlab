"""Offline unit tests for netlab layered configuration loading and validation."""

from __future__ import annotations

from pathlib import Path

import pytest

from netlab.config import LabConfig, load_lab_config, parse_rate_to_bps
from netlab.exceptions import ConfigError


pytestmark = pytest.mark.unit


def test_layered_precedence_cli_over_env_over_local_over_profile_over_base(tmp_path: Path) -> None:
    profiles_dir = tmp_path / "configs" / "profiles"
    profiles_dir.mkdir(parents=True)
    (profiles_dir / "base.yaml").write_text(
        (Path(__file__).resolve().parents[2] / "configs" / "profiles" / "base.yaml").read_text(
            encoding="utf-8"
        ),
        encoding="utf-8",
    )
    (profiles_dir / "virtual.yaml").write_text(
        "topology:\n  mode: 'virtual'\nwire_rate:\n  bitrate: '200M'\n  duration_s: 3\n",
        encoding="utf-8",
    )
    (profiles_dir / "virtual.local.yaml").write_text(
        "wire_rate:\n  bitrate: '300M'\n  duration_s: 5\n",
        encoding="utf-8",
    )

    cfg = load_lab_config(
        "virtual",
        env={"NETLAB_WIRE_RATE__BITRATE": "500M", "NETLAB_WAN__DNS_DOMAIN": "custom.test"},
        cli_overrides={"wire_rate.bitrate": "475M"},
        repo_root=tmp_path,
        work_dir=tmp_path / "runtime",
    )
    assert isinstance(cfg, LabConfig)
    assert cfg.topology.mode == "virtual"
    assert cfg.wire_rate.bitrate == "475M"
    assert cfg.wire_rate.duration_s == 5
    assert cfg.wan.ipv4_ip == "10.10.0.1"
    assert cfg.wan.dns_domain == "custom.test"
    assert cfg.paths.state_dir == (tmp_path / "runtime" / "state")


def test_base_and_builtin_profiles_load_canonical_defaults() -> None:
    virt = load_lab_config("virtual")
    phys = load_lab_config("physical")
    coex = load_lab_config("coex")

    assert virt.topology.mode == "virtual"
    assert virt.wan.dns_domain == "netlab.test"
    assert virt.wan.tftp_enable is False
    assert virt.wan.tftp_port == 69
    assert virt.lan.gateway_ip == "192.168.1.1"
    assert virt.lan.host_bridge_ip == "192.168.1.250"
    assert virt.lan.pc_ip == "192.168.1.10"
    assert virt.lan.stb_ip == "192.168.1.20"

    assert phys.topology.mode == "physical"
    assert phys.wan.dhcp_enable is True
    assert phys.wan.tftp_enable is True
    assert phys.lan.dhcp_client is True

    assert coex.topology.mode == "coex"
    assert coex.wan.tftp_enable is False
    assert coex.coex.gateway_ip == "192.168.2.1"
    assert coex.coex.pc2_ip == "192.168.2.10"


def test_config_rejects_unknown_keys_bad_cidr_bad_port_and_bad_rate() -> None:
    with pytest.raises(ConfigError, match="(?i)unknown"):
        load_lab_config("virtual", cli_overrides={"unknown_section.foo": 1})

    with pytest.raises(ConfigError, match="(?i)unknown"):
        load_lab_config("virtual", cli_overrides={"wan.nonexistent_field": 1})

    with pytest.raises(ConfigError, match="prefix"):
        load_lab_config("virtual", cli_overrides={"wan.ipv4_prefix": 33})

    with pytest.raises(ConfigError, match="port"):
        load_lab_config("virtual", cli_overrides={"wire_rate.forward_port": 70000})

    with pytest.raises(ConfigError, match="port"):
        load_lab_config("virtual", cli_overrides={"wan.tftp_port": 0})

    with pytest.raises(ConfigError, match="mode"):
        load_lab_config("virtual", cli_overrides={"topology.mode": "quantum"})

    with pytest.raises(ConfigError):
        parse_rate_to_bps("fast")


def test_parse_rate_to_bps_handles_units_and_decimals() -> None:
    assert parse_rate_to_bps("950M") == 950_000_000
    assert parse_rate_to_bps("1G") == 1_000_000_000
    assert parse_rate_to_bps("80.0M") == 80_000_000
    assert parse_rate_to_bps("512k") == 512_000
    assert parse_rate_to_bps("1000") == 1000


def test_wan_internet_config_defaults_env_override_and_validation(tmp_path: Path) -> None:
    profiles_dir = tmp_path / "configs" / "profiles"
    profiles_dir.mkdir(parents=True)
    tracked_profiles = Path(__file__).resolve().parents[2] / "configs" / "profiles"
    for name in ("base.yaml", "physical.yaml"):
        (profiles_dir / name).write_text((tracked_profiles / name).read_text(encoding="utf-8"), encoding="utf-8")

    cfg = load_lab_config("physical", repo_root=tmp_path, work_dir=tmp_path / "runtime")
    assert cfg.wan.internet_enable is False
    assert cfg.wan.internet_uplink_if == ""
    assert cfg.wan.internet_transit_cidr == "100.64.250.0/30"
    assert cfg.wan.internet_upstream_dns == ("8.8.8.8", "1.1.1.1")
    assert cfg.wan.internet_block_private is True

    custom = load_lab_config(
        "physical",
        repo_root=tmp_path,
        work_dir=tmp_path / "runtime",
        env={
            "NETLAB_WAN__INTERNET_ENABLE": "true",
            "NETLAB_WAN__INTERNET_UPLINK_IF": "eth-ext",
            "NETLAB_WAN__INTERNET_TRANSIT_CIDR": "100.64.251.0/30",
            "NETLAB_WAN__INTERNET_UPSTREAM_DNS": "1.1.1.1,9.9.9.9",
            "NETLAB_WAN__INTERNET_BLOCK_PRIVATE": "false",
        },
    )
    assert custom.wan.internet_enable is True
    assert custom.wan.internet_uplink_if == "eth-ext"
    assert custom.wan.internet_transit_cidr == "100.64.251.0/30"
    assert custom.wan.internet_upstream_dns == ("1.1.1.1", "9.9.9.9")
    assert custom.wan.internet_block_private is False

    for bad_cidr in ("100.64.250.0/31", "100.64.250.1/32", "2001:db8::/64", "not-a-cidr"):
        with pytest.raises(ConfigError, match="internet_transit_cidr"):
            load_lab_config(
                "physical",
                repo_root=tmp_path,
                work_dir=tmp_path / "runtime",
                cli_overrides={"wan.internet_transit_cidr": bad_cidr},
            )

    for bad_dns in (["not-an-ip"], ["8.8.8.8", "2001:4860:4860::8888"], [""]):
        with pytest.raises(ConfigError, match="internet_upstream_dns"):
            load_lab_config(
                "physical",
                repo_root=tmp_path,
                work_dir=tmp_path / "runtime",
                cli_overrides={"wan.internet_upstream_dns": bad_dns},
            )

    with pytest.raises(ConfigError, match="internet_upstream_dns"):
        load_lab_config(
            "physical",
            repo_root=tmp_path,
            work_dir=tmp_path / "runtime",
            cli_overrides={"wan.internet_upstream_dns": "8.8.8.8"},
        )

    with pytest.raises(ConfigError, match="internet_upstream_dns"):
        load_lab_config(
            "physical",
            repo_root=tmp_path,
            work_dir=tmp_path / "runtime",
            cli_overrides={"wan.internet_enable": True, "wan.internet_upstream_dns": []},
        )
