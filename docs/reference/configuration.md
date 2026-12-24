# Configuration Reference

`netlab` loads an immutable, strongly validated `LabConfig` object (`src/netlab/config/models.py`) via a deterministic 5-layer deep merge (`src/netlab/config/loader.py`). Unknown sections or keys fail fast with `ConfigError` so typos are never silently ignored.

---

## 1. Layered Precedence

Configuration layers are merged from lowest to highest priority:

1. **`configs/profiles/base.yaml`** — Canonical defaults for all 9 sections.
2. **`configs/profiles/<profile>.yaml`** (or an explicit YAML file path passed to `--profile`) — Mode profile (`virtual`, `physical`, or `coex`).
3. **`configs/profiles/<profile>.local.yaml`** (optional, gitignored) — Machine-specific hardware overrides such as physical NIC names and SSH target details.
4. **Environment variables (`NETLAB_<SECTION>__<FIELD>`)** — Double underscore separates section and field (case-insensitive, coerced to the target field's type).
5. **CLI / `pytest` overrides** — Highest precedence (e.g., `--bitrate`, `--duration`, `--remote`, `--no-capture`).

### Environment Variable Examples

```bash
export NETLAB_WIRE_RATE__BITRATE=500M
export NETLAB_WIRE_RATE__DURATION_S=5
export NETLAB_TOPOLOGY__WAN_IF=enx001122334455
export NETLAB_REMOTE__ENABLED=true
export NETLAB_REMOTE__HOST=198.51.100.20
```

### Local Hardware Override Example (`configs/profiles/physical.local.yaml`)

```yaml
topology:
  wan_if: "enx001122334455"
  lan_if: "enx66778899aabb"
  stb_if: "enxccddeeff0011"

remote:
  enabled: false
  host: "198.51.100.20"
  user: "tester"
  lan_dev: "eno1"
```

---

## 2. Built-In Profiles

| Profile | File | Key Overrides from `base.yaml` |
| :--- | :--- | :--- |
| `virtual` | `configs/profiles/virtual.yaml` | `topology.mode: "virtual"`, `wan.dhcp_enable: false`, `wan.dns_enable: false`, `wan.tftp_enable: false`, `lan.dhcp_client: false`, `wire_rate.bitrate: "200M"`, `duration_s: 3`, `omit_s: 1`, `min_throughput_ratio: 0.70`, `mcast_rate_mbps: 40.0`, `mcast_packets: 500`. |
| `physical` | `configs/profiles/physical.yaml` | `topology.mode: "physical"`, `wan.dhcp_enable: true`, `wan.dns_enable: true`, `wan.tftp_enable: true`, `lan.dhcp_client: true`, `dut.platform: "noop"`. |
| `coex` | `configs/profiles/coex.yaml` | `topology.mode: "coex"`, `wan.dhcp_enable: false`, `wan.dns_enable: false`, `wan.tftp_enable: false`, `lan.dhcp_client: false`, `coex.lan2_dhcp_client: true`. |

---

## 3. Section Reference (`base.yaml` Defaults)

### 3.1 `topology`

| Key | Default | Validation / Notes |
| :--- | :--- | :--- |
| `mode` | `"virtual"` | One of `virtual`, `physical`, `coex`. |
| `ip_version` | `"dual"` | One of `dual`, `4`, `6`, `v4`, `v6`, `ipv4`, `ipv6`. |
| `wan_bridge`, `lan_bridge`, `lan2_bridge` | `"br-test-wan"`, `"br-test-lan"`, `"br-test-lan2"` | Linux bridge names for `physical` / `coex`. |
| `wan_ns`, `dut_ns`, `pc_ns`, `pc2_ns`, `stb_ns` | `"ns-wan"`, `"ns-dut"`, `"ns-pc"`, `"ns-pc2"`, `"ns-stb"` | Core network namespace names. |
| `wlan2g_ns`, `wlan5g_ns`, `wlan6g_ns`, `phone1_ns`, `phone2_ns` | `"ns-wlan2g"`, `"ns-wlan5g"`, `"ns-wlan6g"`, `"ns-phone1"`, `"ns-phone2"` | Additional client namespaces. |
| `wan_if`, `lan_if`, `lan2_if`, `stb_if` | `""` | Physical NICs attached in `physical` / `coex`. Protected by `SafetyGuard`. |
| `vlan_trunk_if` | `""` | Optional trunk NIC whose sub-interfaces `<if>.<vid>` are cleaned up defensively. |
| `vlan_ids` | `[10, 20, 31, 32, 33]` | VLAN IDs cleaned up on `cleanup`. |
| `wan_rate_limit`, `wan_burst_buffer` | `"1000mbit"`, `"512kb"` | `tc` TBF shaper on WAN links. |
| `pc_rate_limit`, `pc_burst_buffer` | `"1000mbit"`, `"512kb"` | `tc` TBF shaper on `ns-pc`. |
| `stb_rate_limit`, `stb_burst_buffer`, `stb_queue_limit` | `"100mbit"`, `"512kb"`, `"4mb"` | `tc` TBF shaper on `ns-stb`. |
| `restore_interfaces_on_cleanup` | `true` | `true`: return NICs to NetworkManager (`managed yes`, `up`); `false`: flush & `down` (skipping host default-route NICs). |

### 3.2 `wan`

| Key | Default | Validation / Notes |
| :--- | :--- | :--- |
| `dhcp_enable` | `false` | Start upstream WAN DHCP/RA services automatically during `setup --physical`. |
| `dhcp_backend` | `"auto"` | `auto` (Kea primary, degraded `dnsmasq` fallback with `IA_PD` warning), `kea` (strict, fails if Kea unavailable), or `dnsmasq`. |
| `dns_enable` | `true` | Start authoritative local WAN DNS (`dnsmasq` port `53`) inside `ns-wan`. |
| `dns_domain` | `"netlab.test"` | Authoritative test domain (`wan.<domain>`, `dual.<domain>`, `ipv4.<domain>`, `ipv6.<domain>`, plus `cwmp.dns_hosts` records). |
| `dhcp_option43_acs_url` | `""` | Optional TR-069 ACS URL (`http://` or `https://`, <= 253 ASCII bytes) encoded as DHCPv4 Option 43 sub-option 1 (`TLV: 0x01 <len> <ascii>`) in Kea and `dnsmasq`. |
| `tftp_enable` | `false` (`true` in `physical`) | Start built-in dual-stack RFC 1350/2347 WAN TFTP server (`tftp-wan`) inside `ns-wan`. |
| `tftp_port` | `69` | UDP listen port (`1..65535`) bound to `wan.ipv4_ip` and/or `wan.ipv6_cidr` host IP. |
| `tftp_root` | `""` | Optional TFTP root directory override; defaults to `<work_dir>/state/tftp`. |
| `tftp_allow_write` | `true` | Allow TFTP WRQ uploads (e.g., DUT syslog TFTP export); set `false` for read-only RRQ mode. |
| `internet_enable` | `false` | Opt-in L3-isolated double-NAT IPv4 Internet uplink for `ns-wan` (`v-wan-inet` <-> `eth-inet`) and upstream DNS forwarding in `dnsmasq-dns`. |
| `internet_uplink_if` | `""` | Explicit host uplink interface (must hold a host IPv4 default route and not collide with lab NICs/bridges); empty auto-detects the host IPv4 default-route NIC. Secondary non-default uplinks are rejected with `ConfigError`. |
| `internet_transit_cidr` | `"100.64.250.0/30"` | IPv4 transit subnet (prefix `<= 30`) for host `v-wan-inet` (`.1`) <-> `ns-wan` `eth-inet` (`.2`), derived in O(1) time. |
| `internet_upstream_dns` | `["8.8.8.8", "1.1.1.1"]` | List of IPv4 upstream DNS servers (must be non-empty when `internet_enable: true`) used by `dnsmasq-dns` and `/etc/netns/<wan_ns>/resolv.conf`. |
| `internet_block_private` | `true` | Block lab egress to RFC 1918 / RFC 6598 / link-local ranges on the host uplink (configured `internet_upstream_dns` TCP/UDP 53 remain allowed). |
| `ipv4_ip`, `ipv4_prefix`, `ipv4_subnet` | `"10.10.0.1"`, `24`, `"10.10.0.0/24"` | Validated IPv4 address, prefix (`0..32`), and CIDR. |
| `ipv4_pool_start`, `ipv4_pool_end` | `"10.10.0.100"`, `"10.10.0.200"` | DHCPv4 lease pool. |
| `ipv4_dns`, `ipv4_dns2`, `dut_wan_ip` | `"10.10.0.1"`, `"8.8.8.8"`, `"10.10.0.100"` | Upstream DNS servers and virtual DUT WAN IPv4. |
| `ipv6_mode` | `"dual-stack"` | One of `dual-stack`, `slaac`, `stateless`, `stateful`, `stateful-pd`, `pd-only`, `ds-lite`. |
| `ipv6_cidr`, `ipv6_prefix` | `"2001:db8:10::1/64"`, `"2001:db8:10::/64"` | Validated IPv6 CIDRs. |
| `ipv6_pool_start`, `ipv6_pool_end` | `"2001:db8:10::1000"`, `"2001:db8:10::1fff"` | DHCPv6 IA_NA address pool. |
| `ipv6_dns`, `ipv6_dns2`, `dut_wan_ipv6` | `"2001:db8:10::1"`, `""`, `"2001:db8:10::2/64"` | Upstream IPv6 DNS and virtual DUT WAN IPv6. |
| `pd_prefix`, `pd_prefix_len`, `pd_delegated_len` | `"2001:db8:100::"`, `56`, `60` | DHCPv6 Prefix Delegation (`IA_PD`) pool (Kea only). |
| `aftr_name` | `"aftr.example.com"` | DS-Lite Option 64 AFTR FQDN (resolved via local WAN DNS AAAA). |
| `dhcp_valid_lifetime_sec`, `dhcp_renew_timer_sec`, `dhcp_rebind_timer_sec`, `dhcp6_preferred_lifetime_sec` | `43200`, `21600`, `34560`, `28800` | DHCPv4/DHCPv6 lease timers (seconds). |
| `ra_lifetime_sec`, `ra_min_interval_sec`, `ra_max_interval_sec` | `1800`, `3`, `10` | `radvd` router advertisement timers. |
| `ra_managed_flag`, `ra_other_config_flag`, `ra_autonomous_flag` | `""`, `""`, `""` | Optional `"on"`/`"off"` overrides for `M`, `O`, `A` RA flags. |

### 3.3 `lan` & `coex`

| Section / Key | Default | Notes |
| :--- | :--- | :--- |
| `lan.dhcp_client` | `false` | Run `udhcpc` / `dhclient` in LAN namespaces when `true`; configure static IPs when `false`. |
| `lan.gateway_ip`, `lan.prefix`, `lan.gateway_ipv6` | `"192.168.1.1"`, `24`, `"2001:db8:100::1/64"` | Cell 1 gateway addressing. |
| `lan.host_bridge_ip` | `"192.168.1.250"` | Host management IP assigned to `br-test-lan`. |
| `lan.pc_ip`, `lan.stb_ip` | `"192.168.1.10"`, `"192.168.1.20"` | Static wired client IPs. |
| `lan.wlan2g_ip`, `lan.wlan5g_ip`, `lan.wlan6g_ip` | `"192.168.1.31"`, `"192.168.1.32"`, `"192.168.1.33"` | Static wireless client IPs. |
| `lan.phone1_ip`, `lan.phone2_ip` | `"192.168.1.41"`, `"192.168.1.42"` | Static phone client IPs. |
| `coex.lan2_dhcp_client` | `true` | Enable DHCP client on Cell 2 (`ns-pc2`). |
| `coex.gateway_ip`, `coex.prefix`, `coex.host_bridge_ip`, `coex.pc2_ip` | `"192.168.2.1"`, `24`, `"192.168.2.250"`, `"192.168.2.10"` | Cell 2 addressing. |

### 3.4 `remote`, `dut`, `wire_rate`, `capture`

| Section / Key | Default | Validation / Notes |
| :--- | :--- | :--- |
| `remote.enabled`, `host`, `user`, `port`, `key_path`, `lan_dev`, `ssh_opts` | `false`, `""`, `"network"`, `22`, `"~/.ssh/id_ed25519"`, `"eno1"`, `BatchMode=yes` opts | SSH execution for `iperf3` LAN client (`--remote`). |
| `dut.platform`, `host`, `user`, `port`, `key_path` | `"noop"`, `"192.168.1.1"`, `"root"`, `22`, `""` | Built-in platforms: `noop`, `manual`, `ssh-generic` (custom adapters via `register_dut_adapter`). |
| `dut.netns`, `http_port`, `remote_tmp_dir` | `""`, `8088`, `"/var/tmp"` | Default DUT namespace (`""` = host network), ephemeral HTTP staging port (`1..65535`), and remote staging dir for `ssh-generic`. |
| `dut.probe_tools` | `("curl", "ip", "ss", "ping")` | Tool binaries checked by `netlab dut probe`. |
| `dut.bootstate_cmd`, `bootstate_bank_regex`, `bootstate_seq_regex` | `""`, `""`, `""` | Command and regex extractors for active dual-bank partition and sequence verification. |
| `dut.download_cmd_template`, `flash_cmd_template`, `flash_success_markers`, `image_prepare_cmd` | `curl` template, `""`, `()`, `""` | Config-driven transfer, flash/commit, success-marker matching, and optional `{input}` -> `{output}` local image preparation hook. |
| `wire_rate.engine` | `"auto"` | `auto`, `iperf3`, or `python` (`--remote` requires `iperf3`). |
| `wire_rate.bitrate` | `"950M"` | Validated rate string (`K`, `M`, `G` suffixes supported by `parse_rate_to_bps`). |
| `wire_rate.duration_s`, `omit_s` | `10`, `2` | `duration_s > 0`, `omit_s >= 0`. |
| `wire_rate.unicast_mode` | `"sequential"` | `sequential` or `concurrent` (bitrate applies **per direction** in both modes). |
| `wire_rate.socket_buffer` | `"4M"` | Passed to `iperf3 -w`. |
| `wire_rate.forward_port`, `reverse_port` | `5002`, `5012` | UDP/TCP ports (`1..65535`). |
| `wire_rate.packet_size` | `1024` | Target L2 Ethernet frame size (`64..9000`); `1024` maps to `982B` UDP payload. |
| `wire_rate.max_loss_pct`, `min_throughput_ratio` | `0.0`, `0.85` | Pass thresholds (`0..100` and `0.0..1.0`). |
| `wire_rate.mcast_group`, `mcast_port` | `"239.255.0.1"`, `5003` | Must be valid IPv4 multicast address (`224.0.0.0/4`) and valid port. |
| `wire_rate.mcast_rate_mbps`, `mcast_packets`, `mcast_warmup_packets`, `mcast_timeout_s` | `80.0`, `2000`, `30`, `5.0` | Multicast burst parameters (`rate > 0`, `packets > 0`). |
| `capture.enabled`, `snaplen`, `immediate_mode` | `true`, `96`, `true` | `snaplen >= 0` (`0` = full frame). |

### 3.5 `cwmp`

| Key | Default | Validation / Notes |
| :--- | :--- | :--- |
| `backend` | `"mock"` | `mock` (pure-Python stdlib servers, zero Docker) or `genieacs` (Docker Compose + Dual-Vantage interconnect). |
| `server_ip` | `"10.10.0.10"` | Secondary IPv4 address bound in `ns-wan` for ACS, File Server, and STUN (separate from WAN router `10.10.0.1`). |
| `unauthorized_ip` | `"10.10.0.222"` | Untrusted WAN source IPv4 alias used in `TC-CWMP-03` WAN access control tests. |
| `transit_cidr` | `"100.64.251.0/30"` | IPv4 transit subnet (prefix `<= 30`) for `v-cwmp-host` (`.1`) <-> `eth-cwmp` (`.2`), disjoint from `wan.internet_transit_cidr`. |
| `docker_subnet` | `"10.20.0.0/24"` | Pure L3 routed Docker core subnet (prefix `<= 28`): `.1` gateway, `.10` NGINX proxy, `.11` GenieACS, `.12` MongoDB. |
| `docker_bridge` | `"br-netlab-cwmp"` | Fixed Linux bridge name for the GenieACS Docker network used in `NETLAB_CWMP_FWD`. |
| `acs_https_port`, `acs_http_port`, `cwmp_http_port` | `40443`, `8080`, `7547` | Validated ports (`1..65535`) for TLS 1.2 ACS, alternative HTTP ACS, and standard TR-069 HTTP. |
| `file_server_port`, `stun_port`, `cpe_cr_port`, `snmp_port` | `41443`, `3478`, `7547`, `161` | Validated ports (`1..65535`) for TLS File Server, STUN/UDP CR, Mock CPE CR listener, and SNMP trigger. |
| `genieacs_nbi_port`, `genieacs_fs_port`, `genieacs_ui_port` | `7557`, `7567`, `3000` | Validated ports (`1..65535`) for host GenieACS NBI REST API, internal FS, and Web UI. |
| `cwmp_username`, `cwmp_password` | `"gateway-00%3a11%3a22%3a33%3a44%3a55"`, `"<cwmp-password>"` | Mock ACS/CPE HTTP Digest credentials (`cwmp_password` omitted from `repr`; see `configs/profiles/base.yaml` for lab default). |
| `cr_username`, `cr_password` | `"cr_user"`, `"<cr-password>"` | Mock CPE Connection Request Digest / Annex G HMAC-SHA1 credentials (`cr_password` omitted from `repr`; see `configs/profiles/base.yaml` for lab default). |
| `cr_allowed_subnets` | `["10.10.0.0/25", "198.51.100.0/24"]` | Validated IPv4 CIDRs permitted to issue Connection Requests to `MockCpeClient`. |
| `tls_enabled` | `true` | Enable TLS 1.2 (`openssl` self-signed cert) on Mock ACS and Mock File Server. |
| `dns_hosts` | `["acs", "prov", "file", "stun"]` | Hostnames published under `wan.dns_domain` pointing to `cwmp.server_ip` in `dnsmasq-dns`. |

Environment variable example: `NETLAB_CWMP__BACKEND=genieacs`, `NETLAB_CWMP__SERVER_IP=10.10.0.10`, `NETLAB_WAN__DHCP_OPTION43_ACS_URL=http://10.10.0.10:7547/`.

---

## 4. IPv6 WAN Modes & RA Flag Matrix

When `WanServiceManager` renders `configs/templates/radvd.conf.in`, the Router Advertisement flags (`AdvManagedFlag` **M**, `AdvOtherConfigFlag` **O**, `AdvAutonomous` **A**) default by `wan.ipv6_mode` (unless overridden via `wan.ra_*_flag`):

| `wan.ipv6_mode` | `M` (Managed) | `O` (OtherConfig) | `A` (Autonomous) | Daemons (Kea Backend) |
| :--- | :---: | :---: | :---: | :--- |
| `dual-stack` | `on` | `on` | `on` | `kea-dhcp4` + `kea-dhcp6` (IA_NA + IA_PD) + `radvd` |
| `slaac` | `off` | `off` | `on` | `kea-dhcp4` + `radvd` |
| `stateless` | `off` | `on` | `on` | `kea-dhcp4` + `kea-dhcp6` + `radvd` |
| `stateful` | `on` | `on` | `off` | `kea-dhcp4` + `kea-dhcp6` + `radvd` |
| `stateful-pd` | `on` | `on` | `off` | `kea-dhcp4` + `kea-dhcp6` (IA_NA + IA_PD) + `radvd` |
| `pd-only` | `off` | `on` | `on` | `kea-dhcp4` + `kea-dhcp6` (IA_PD) + `radvd` |
| `ds-lite` | `on` | `on` | `off` | `kea-dhcp6` (Option 64 `AFTR-Name`) + `radvd` + WAN DNS AAAA |

> **Degraded Fallback Note:** Under `dhcp_backend: "auto"`, if Kea binaries are missing or crash on startup, `WanServiceManager` stops `radvd` (preventing competing RAs), starts `dnsmasq-wan`, and emits an explicit warning whenever `IA_PD` is unavailable in the selected mode. Explicit `--backend kea` raises `NetlabError` instead of falling back silently.
