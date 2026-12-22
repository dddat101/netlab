"""Immutable typed configuration dataclasses for netlab."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path


def preserve_sudo_owner(path: Path) -> None:
    """When invoked via sudo, restore original non-root UID/GID ownership on created paths."""
    if os.geteuid() != 0:
        return
    uid_raw = os.environ.get("SUDO_UID")
    gid_raw = os.environ.get("SUDO_GID")
    if not uid_raw or not gid_raw:
        return
    try:
        os.chown(path, int(uid_raw), int(gid_raw))
    except (OSError, ValueError):
        pass


@dataclass(frozen=True)
class RuntimePaths:
    repo_root: Path
    work_dir: Path
    state_dir: Path
    log_dir: Path
    capture_dir: Path
    artifact_dir: Path
    templates_dir: Path

    @property
    def topology_state_file(self) -> Path:
        return self.state_dir / "topology.json"

    def ensure_dirs(self) -> None:
        for path in (self.state_dir, self.log_dir, self.capture_dir, self.artifact_dir):
            path.mkdir(parents=True, exist_ok=True)
            preserve_sudo_owner(path)


@dataclass(frozen=True)
class TopologyConfig:
    mode: str = "virtual"
    ip_version: str = "dual"
    wan_bridge: str = "br-test-wan"
    lan_bridge: str = "br-test-lan"
    lan2_bridge: str = "br-test-lan2"
    wan_ns: str = "ns-wan"
    dut_ns: str = "ns-dut"
    pc_ns: str = "ns-pc"
    pc2_ns: str = "ns-pc2"
    stb_ns: str = "ns-stb"
    wlan2g_ns: str = "ns-wlan2g"
    wlan5g_ns: str = "ns-wlan5g"
    wlan6g_ns: str = "ns-wlan6g"
    phone1_ns: str = "ns-phone1"
    phone2_ns: str = "ns-phone2"
    wan_if: str = ""
    lan_if: str = ""
    lan2_if: str = ""
    stb_if: str = ""
    vlan_trunk_if: str = ""
    vlan_ids: tuple[int, ...] = (10, 20, 31, 32, 33)
    wan_rate_limit: str = "1000mbit"
    wan_burst_buffer: str = "512kb"
    pc_rate_limit: str = "1000mbit"
    pc_burst_buffer: str = "512kb"
    stb_rate_limit: str = "100mbit"
    stb_burst_buffer: str = "512kb"
    stb_queue_limit: str = "4mb"
    restore_interfaces_on_cleanup: bool = True


@dataclass(frozen=True)
class WanConfig:
    dhcp_enable: bool = False
    dhcp_backend: str = "auto"
    dns_enable: bool = True
    dns_domain: str = "netlab.test"
    dhcp_option43_acs_url: str = ""
    tftp_enable: bool = False
    tftp_port: int = 69
    tftp_root: str = ""
    tftp_allow_write: bool = True
    internet_enable: bool = False
    internet_uplink_if: str = ""
    internet_transit_cidr: str = "100.64.250.0/30"
    internet_upstream_dns: tuple[str, ...] = ("8.8.8.8", "1.1.1.1")
    internet_block_private: bool = True
    ipv4_ip: str = "10.10.0.1"
    ipv4_prefix: int = 24
    ipv4_subnet: str = "10.10.0.0/24"
    ipv4_pool_start: str = "10.10.0.100"
    ipv4_pool_end: str = "10.10.0.200"
    ipv4_dns: str = "10.10.0.1"
    ipv4_dns2: str = ""
    dut_wan_ip: str = "10.10.0.100"
    ipv6_mode: str = "dual-stack"
    ipv6_cidr: str = "2001:db8:10::1/64"
    ipv6_prefix: str = "2001:db8:10::/64"
    ipv6_pool_start: str = "2001:db8:10::1000"
    ipv6_pool_end: str = "2001:db8:10::1fff"
    ipv6_dns: str = "2001:db8:10::1"
    ipv6_dns2: str = ""
    dut_wan_ipv6: str = "2001:db8:10::2/64"
    pd_prefix: str = "2001:db8:100::"
    pd_prefix_len: int = 56
    pd_delegated_len: int = 60
    aftr_name: str = "aftr.example.com"
    dhcp_valid_lifetime_sec: int = 43200
    dhcp_renew_timer_sec: int = 21600
    dhcp_rebind_timer_sec: int = 34560
    dhcp6_preferred_lifetime_sec: int = 28800
    ra_lifetime_sec: int = 1800
    ra_min_interval_sec: int = 3
    ra_max_interval_sec: int = 10
    ra_managed_flag: str = ""
    ra_other_config_flag: str = ""
    ra_autonomous_flag: str = ""


@dataclass(frozen=True)
class LanConfig:
    dhcp_client: bool = False
    gateway_ip: str = "192.168.1.1"
    prefix: int = 24
    gateway_ipv6: str = "2001:db8:100::1/64"
    host_bridge_ip: str = "192.168.1.250"
    pc_ip: str = "192.168.1.10"
    stb_ip: str = "192.168.1.20"
    wlan2g_ip: str = "192.168.1.31"
    wlan5g_ip: str = "192.168.1.32"
    wlan6g_ip: str = "192.168.1.33"
    phone1_ip: str = "192.168.1.41"
    phone2_ip: str = "192.168.1.42"


@dataclass(frozen=True)
class CoexConfig:
    lan2_dhcp_client: bool = True
    gateway_ip: str = "192.168.2.1"
    prefix: int = 24
    host_bridge_ip: str = "192.168.2.250"
    pc2_ip: str = "192.168.2.10"


@dataclass(frozen=True)
class RemoteConfig:
    enabled: bool = False
    host: str = ""
    user: str = "network"
    port: int = 22
    key_path: str = "~/.ssh/id_ed25519"
    lan_dev: str = "eno1"
    ssh_opts: tuple[str, ...] = (
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=5",
        "-o",
        "StrictHostKeyChecking=accept-new",
    )


@dataclass(frozen=True)
class DutConfig:
    platform: str = "noop"
    host: str = "192.168.1.1"
    user: str = "root"
    port: int = 22
    key_path: str = ""
    password: str = field(default="", repr=False)
    ssh_mode: str = "exec"
    shell_escape_cmd: str = "sh"
    netns: str = ""
    http_port: int = 8088
    remote_tmp_dir: str = "/var/tmp"
    probe_tools: tuple[str, ...] = ("curl", "ip", "ss", "ping")
    bootstate_cmd: str = ""
    bootstate_bank_regex: str = ""
    bootstate_seq_regex: str = ""
    flash_cmd_template: str = ""
    flash_success_markers: tuple[str, ...] = ()
    download_cmd_template: str = "rm -f {remote_image} && curl -f -s -S -o {remote_image} {url}"
    image_prepare_cmd: str = ""


@dataclass(frozen=True)
class WireRateConfig:
    engine: str = "auto"
    bitrate: str = "950M"
    duration_s: int = 10
    omit_s: int = 2
    unicast_mode: str = "sequential"
    socket_buffer: str = "4M"
    forward_port: int = 5002
    reverse_port: int = 5012
    packet_size: int = 1024
    max_loss_pct: float = 0.0
    min_throughput_ratio: float = 0.85
    mcast_group: str = "239.255.0.1"
    mcast_port: int = 5003
    mcast_rate_mbps: float = 80.0
    mcast_packets: int = 2000
    mcast_warmup_packets: int = 30
    mcast_timeout_s: float = 5.0


@dataclass(frozen=True)
class CaptureConfig:
    enabled: bool = True
    snaplen: int = 96
    immediate_mode: bool = True


@dataclass(frozen=True)
class CwmpConfig:
    enable: bool = False
    backend: str = "mock"
    mode: str = "auto"
    server_ip: str = "10.10.0.10"
    unauthorized_ip: str = "10.10.0.222"
    transit_cidr: str = "100.64.251.0/30"
    docker_subnet: str = "10.20.0.0/24"
    docker_bridge: str = "br-netlab-cwmp"
    acs_https_port: int = 40443
    acs_http_port: int = 8080
    cwmp_http_port: int = 7547
    file_server_port: int = 41443
    stun_port: int = 3478
    cpe_cr_port: int = 7547
    snmp_port: int = 161
    genieacs_nbi_port: int = 7557
    genieacs_fs_port: int = 7567
    genieacs_ui_port: int = 3000
    cwmp_username: str = "gateway-00%3a11%3a22%3a33%3a44%3a55"
    cwmp_password: str = field(default="Password123!", repr=False)
    cr_username: str = "cr_user"
    cr_password: str = field(default="cr_password_secret", repr=False)
    cr_allowed_subnets: tuple[str, ...] = ("10.10.0.0/25", "10.20.0.0/24", "198.51.100.0/24")
    tls_enabled: bool = True
    dns_hosts: tuple[str, ...] = ("acs", "prov", "file", "stun")


@dataclass(frozen=True)
class LabConfig:
    profile: str
    paths: RuntimePaths
    topology: TopologyConfig
    wan: WanConfig
    lan: LanConfig
    coex: CoexConfig
    remote: RemoteConfig
    dut: DutConfig
    wire_rate: WireRateConfig
    capture: CaptureConfig
    cwmp: CwmpConfig = field(default_factory=CwmpConfig)
