# WAN Internet Uplink Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add opt-in, L3-isolated IPv4 Internet uplink for `ns-wan` in `netlab` using a point-to-point transit `veth` and double NAT (`ns-wan` + host `iptables` chains), plus unconditional host `br-test-wan` IPv6 RA isolation.

**Architecture:** `WanInternetManager` manages a dedicated L3 transit `veth` (`v-wan-inet` on host <-> `eth-inet` in `ns-wan`, default `100.64.250.0/30`, IPv6 disabled on both ends), double NAT, dedicated Docker-safe host `iptables` chains (`NETLAB_WAN_IN`, `NETLAB_WAN_FWD`, `NETLAB_WAN_NAT`), `ns-wan` egress guard chains (`NETLAB_WAN_NS_*`), `/etc/netns/<wan_ns>/resolv.conf`, and atomic `state/wan-internet.json`. `WanServiceManager` forwards external DNS via `dnsmasq-dns` when enabled, and `TopologyManager`, CLI, `StateObserver`, and `PreflightDoctor` integrate lifecycle, rollback, cleanup, and visibility.

**Tech Stack:** Python 3.10+, `pytest`, `pyyaml`, Linux `iproute2` (`ip`), `sysctl`, `iptables`, `dnsmasq`.

**Spec:** `docs/superpowers/specs/2026-12-10-wan-internet-uplink-design.md`

## Global Constraints

- All OS commands must flow through `CommandRunner` / `NetlinkCli` (no raw `subprocess` calls).
- All configuration models remain `@dataclass(frozen=True)` with strict validation (`ConfigError` on unknown keys or invalid values).
- Root required for mutating operations (`SafetyGuard.require_root()`), non-root allowed for `status`, `diagnose`, `--dry-run`, and `tests/unit/`.
- Zero side effects under `DryRunRunner` (no state files, no `/etc/netns` writes, no OS signals or kernel mutations).
- Persistent JSON files use atomic `tempfile.mkstemp` + `fsync` + `0o644` + `preserve_sudo_owner()` + `os.replace()` with `"schema_version": 1`.
- All code, comments, docs, commits, and `.ai/` files must be 100% ASCII/English and free of vendor, customer, or host-specific hardware details.
- Never modify the host uplink interface itself (`nmcli`, `ip addr`, bridge membership, routes); never flush global host `iptables` chains.

## Review Focus

1. **`DryRunRunner` zero-side-effect invariant:** `WanInternetManager.enable()` and `disable()` under `DryRunRunner` must not fail when `ns-wan` or uplink links are absent in a mock/dry-run environment and must never write `state/wan-internet.json` or `/etc/netns/<wan_ns>/resolv.conf` (pinned in Task 2).
2. **Idempotent `enable()` preserving original `previous_ip_forward`:** Calling `enable()` twice when host `net.ipv4.ip_forward` started at `0` must preserve `previous_ip_forward=0` in `wan-internet.json` so `disable()` restores `0`, whereas when host started at `1`, `disable()` must never set `net.ipv4.ip_forward=0` (pinned in Task 2).
3. **Orphaned host firewall cleanup without state file:** `disable()` must discover and remove `NETLAB_WAN_IN`, `NETLAB_WAN_FWD`, and `NETLAB_WAN_NAT` jump rules via `iptables -S` even if `state/wan-internet.json` was deleted or the uplink interface changed (pinned in Task 2).
4. **Non-managed `/etc/netns/<wan_ns>/resolv.conf` protection:** `disable()` must only delete `/etc/netns/<wan_ns>/resolv.conf` if it starts with `# Managed by netlab wan-internet`; operator-authored files without that header must be left untouched (pinned in Task 2).
5. **Non-default or colliding uplink rejection before mutation:** Passing `--uplink` / `wan.internet_uplink_if` pointing to a lab interface/bridge or an interface with no host IPv4 default route must fail fast before creating any `veth` or `iptables` rule (pinned in Task 2).

---

### Task 1: WAN Internet Configuration Models, Base Profile, and Strict Validation

**Files:**
- Modify: `src/netlab/config/models.py` (`WanConfig`, lines 77-117)
- Modify: `src/netlab/config/loader.py` (`_validate_config`, lines 207-240)
- Modify: `configs/profiles/base.yaml` (`wan` section, lines 32-71)
- Test: `tests/unit/test_config.py`

**Interfaces:**
- Consumes: existing `WanConfig`, `load_lab_config()`, `_validate_ipv4()`, `ConfigError`
- Produces: five frozen fields on `WanConfig`:
  - `internet_enable: bool = False`
  - `internet_uplink_if: str = ""`
  - `internet_transit_cidr: str = "100.64.250.0/30"`
  - `internet_upstream_dns: tuple[str, ...] = ("8.8.8.8", "1.1.1.1")`
  - `internet_block_private: bool = True`

- [ ] **Step 1: Write failing config tests in `tests/unit/test_config.py`**

```python
def test_wan_internet_config_defaults_env_override_and_validation() -> None:
    cfg = load_lab_config("physical")
    assert cfg.wan.internet_enable is False
    assert cfg.wan.internet_uplink_if == ""
    assert cfg.wan.internet_transit_cidr == "100.64.250.0/30"
    assert cfg.wan.internet_upstream_dns == ("8.8.8.8", "1.1.1.1")
    assert cfg.wan.internet_block_private is True

    custom = load_lab_config(
        "physical",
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
            load_lab_config("physical", cli_overrides={"wan.internet_transit_cidr": bad_cidr})

    for bad_dns in (["not-an-ip"], ["8.8.8.8", "2001:4860:4860::8888"], [""]):
        with pytest.raises(ConfigError, match="internet_upstream_dns"):
            load_lab_config("physical", cli_overrides={"wan.internet_upstream_dns": bad_dns})
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/unit/test_config.py::test_wan_internet_config_defaults_env_override_and_validation -v`
Expected: FAIL with `AttributeError` (`WanConfig` has no `internet_enable`).

- [ ] **Step 3: Add `WanConfig` fields, `base.yaml` defaults, and validation**

1. Add the five fields with exact defaults to `WanConfig` in `src/netlab/config/models.py` and matching keys to `configs/profiles/base.yaml`.
2. In `src/netlab/config/loader.py:_validate_config()`:
   - Validate `cfg.wan.internet_transit_cidr` with `ipaddress.IPv4Network(cfg.wan.internet_transit_cidr, strict=False)` and require `net.prefixlen <= 30`; raise `ConfigError` mentioning `wan.internet_transit_cidr` on `ValueError` or `prefixlen > 30`.
   - Validate every element `entry` of `cfg.wan.internet_upstream_dns` is a non-empty valid `IPv4Address`; raise `ConfigError` mentioning `wan.internet_upstream_dns` otherwise.

- [ ] **Step 4: Run config unit tests**

Run: `pytest tests/unit/test_config.py -v`
Expected: PASS (all tests in `test_config.py`).

- [ ] **Step 5: Commit Task 1**

```bash
git -C <netlab-root> add src/netlab/config/models.py src/netlab/config/loader.py configs/profiles/base.yaml tests/unit/test_config.py
git -C <netlab-root> commit -m "feat(config): add wan internet uplink configuration and validation"
```

---

### Task 2: `WanInternetManager` — L3 Transit, Double NAT, Isolation Chains, `resolv.conf`, and State

**Files:**
- Create: `src/netlab/infra/wan_internet.py`
- Modify: `src/netlab/infra/__init__.py`
- Test: `tests/unit/test_wan_internet.py`

**Interfaces:**
- Consumes: `LabConfig`, `preserve_sudo_owner`, `NetlinkCli`, `SafetyGuard`, `CommandRunner`, `DryRunRunner`, `ConfigError`, `NetlabError`, `SafetyError`
- Produces:
  - Constants: `WAN_INTERNET_HOST_VETH = "v-wan-inet"`, `WAN_INTERNET_NS_IFACE = "eth-inet"`, `MANAGED_RESOLV_HEADER = "# Managed by netlab wan-internet"`
  - `@dataclass(frozen=True) class WanInternetState`: fields `schema_version: int`, `active: bool`, `uplink_if: str`, `transit_cidr: str`, `host_ip: str`, `ns_ip: str`, `block_private: bool`, `upstream_dns: tuple[str, ...]`, `previous_ip_forward: int | None`, `updated_at: str`
  - `save_wan_internet_state(path: Path, state: WanInternetState) -> None`
  - `load_wan_internet_state(path: Path) -> WanInternetState | None`
  - `class WanInternetManager`:
    - `__init__(self, config: LabConfig, runner: CommandRunner, netlink: NetlinkCli, *, check_root: bool = True, resolv_dir: Path | None = None)` (`resolv_dir` defaults to `Path("/etc/netns")` so offline unit tests can pass `tmp_path / "netns"`)
    - `state_file(self) -> Path` (`config.paths.state_dir / "wan-internet.json"`)
    - `resolve_uplink_interface(self, uplink_if: str | None = None, *, dry_run: bool = False) -> str`
    - `enable(self, uplink_if: str | None = None) -> WanInternetState`
    - `disable(self) -> None`
    - `status(self) -> dict[str, Any]`

- [ ] **Step 1: Write failing unit tests in `tests/unit/test_wan_internet.py`**

Create `tests/unit/test_wan_internet.py` with tests covering:
1. `test_wan_internet_enable_wires_veth_double_nat_firewall_resolv_and_state`:
   - Fake host default route `eno1`, existing `ns-wan`, `sysctl -n net.ipv4.ip_forward` returning `"0"`.
   - Asserts `v-wan-inet` <-> `eth-inet` creation, `disable_ipv6=1` on both ends, `100.64.250.1/30` on host and `100.64.250.2/30` in `ns-wan`, `default via 100.64.250.1 dev eth-inet`, `NETLAB_WAN_NS_NAT`/`NETLAB_WAN_NS_FWD`/`NETLAB_WAN_NS_OUT` in `ns-wan`, `NETLAB_WAN_IN`/`NETLAB_WAN_FWD`/`NETLAB_WAN_NAT` inserted at position 1 on host (including multicast/DHCP drop, upstream DNS TCP/UDP 53 allowlist before RFC1918/CGNAT/link-local drops, public egress accept, final DROP, and MASQUERADE), managed `resolv.conf` written under `resolv_dir / "ns-wan" / "resolv.conf"`, and `wan-internet.json` saved with `schema_version=1`, `active=True`, `previous_ip_forward=0`.
   - Also verifies `eno1` is never passed to `nmcli`, `ip addr`, or `ip link set`.
2. `test_wan_internet_idempotent_enable_preserves_initial_ip_forward_and_disable_restores_zero_only_when_changed`:
   - First `enable()` observes `ip_forward=0`, second `enable()` observes `ip_forward=1`, `disable()` restores `net.ipv4.ip_forward=0` and deletes state + managed `resolv.conf`.
   - Separate case where initial `ip_forward=1`: `disable()` does NOT call `sysctl -w net.ipv4.ip_forward=0`.
3. `test_wan_internet_disable_cleans_orphan_chains_without_state_file_and_preserves_unmanaged_resolv`:
   - No `wan-internet.json`; fake `iptables -S INPUT`/`FORWARD` and `iptables -t nat -S POSTROUTING` return existing jump rules to `NETLAB_WAN_IN`/`NETLAB_WAN_FWD`/`NETLAB_WAN_NAT`.
   - Pre-existing `resolv_dir / "ns-wan" / "resolv.conf"` without `MANAGED_RESOLV_HEADER`.
   - Asserts `disable()` deletes the discovered jump rules, flushes and deletes all 3 host chains, deletes `v-wan-inet`, and does NOT remove the unmanaged `resolv.conf`.
4. `test_wan_internet_rejects_colliding_or_non_default_uplink_and_rolls_back_mid_enable_failure`:
   - Rejects `--uplink br-test-wan` and `--uplink enxwan` (`SafetyError`) and `--uplink eth-secondary` with no IPv4 default route (`ConfigError`) before any mutating command.
   - Simulates `CommandError` during host `iptables` setup after `v-wan-inet` + managed `resolv.conf` were created; asserts rollback removes `v-wan-inet`, deletes managed `resolv.conf`, and does not leave `wan-internet.json`.
5. `test_wan_internet_dry_run_has_zero_side_effects_and_status_is_non_root`:
   - `DryRunRunner` with `enable()` and `disable()` succeeds without writing `wan-internet.json` or `resolv.conf`.
   - `status()` works with `check_root=True` as non-root and reports `active`, `uplink_if`, `transit_cidr`, `host_ip`, `ns_ip`, `block_private`, `upstream_dns`.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/unit/test_wan_internet.py -v`
Expected: FAIL with `ModuleNotFoundError: No module named 'netlab.infra.wan_internet'`.

- [ ] **Step 3: Implement `src/netlab/infra/wan_internet.py` and export from `src/netlab/infra/__init__.py`**

Implement `WanInternetState`, atomic `save_wan_internet_state()` / `load_wan_internet_state()`, and `WanInternetManager`:
- Use `ipaddress.IPv4Network(cfg.wan.internet_transit_cidr, strict=False)` to derive `host_ip = str(hosts[0])`, `ns_ip = str(hosts[1])`, `prefixlen = net.prefixlen`, `transit_cidr = str(net)`.
- Host jump cleanup helper `_cleanup_host_chains()`: for each `(table, parent_chain, target_chain)` in `(("filter", "INPUT", "NETLAB_WAN_IN"), ("filter", "FORWARD", "NETLAB_WAN_FWD"), ("nat", "POSTROUTING", "NETLAB_WAN_NAT"))`, query `iptables [-t nat] -S <parent_chain>` (via `runner.run(..., check=False)`), parse any `-A <parent_chain> ... -j <target_chain>` lines into `-D <parent_chain> ... -j <target_chain>` using `shlex.split`, execute each deletion, then `-F <target_chain>` and `-X <target_chain>` (`check=False`). Do the same inside `ns-wan` for `NETLAB_WAN_NS_FWD`, `NETLAB_WAN_NS_OUT`, `NETLAB_WAN_NS_NAT`.
- Host/NS `iptables` mutations during `enable()` use `check=True` (via `runner.run(["iptables", ...], check=True)` / `NetnsRunner`) so failures trigger rollback cleanly.
- Read host `net.ipv4.ip_forward` via `runner.run(["sysctl", "-n", "net.ipv4.ip_forward"], check=False)`.
- Write managed `resolv.conf` atomically (`# Managed by netlab wan-internet\n` + `nameserver <ip>\n` per entry) when not `DryRunRunner`; delete only if the file starts with `MANAGED_RESOLV_HEADER`.
- Export `WanInternetManager`, `WanInternetState`, `load_wan_internet_state`, `save_wan_internet_state` in `src/netlab/infra/__init__.py`.

- [ ] **Step 4: Run unit tests**

Run: `pytest tests/unit/test_wan_internet.py -v`
Expected: PASS (all 5 tests).

- [ ] **Step 5: Commit Task 2**

```bash
git -C <netlab-root> add src/netlab/infra/wan_internet.py src/netlab/infra/__init__.py tests/unit/test_wan_internet.py
git -C <netlab-root> commit -m "feat(infra): add WanInternetManager for L3-isolated double-NAT WAN uplink"
```

---

### Task 3: `WanServiceManager` Upstream DNS Forwarding and Live DNS Restart

**Files:**
- Modify: `src/netlab/infra/wan.py` (`_start_local_dns`, `start`, add `restart_local_dns`)
- Test: `tests/unit/test_wan_and_dhcp.py`

**Interfaces:**
- Consumes: `cfg.wan.internet_enable`, `cfg.wan.internet_upstream_dns` (from Task 1)
- Produces:
  - `WanServiceManager.start(self, backend: str | None = None, *, internet_enable: bool | None = None) -> WanServiceStatus`
  - `WanServiceManager.restart_local_dns(self, *, internet_enable: bool) -> bool`

- [ ] **Step 1: Write failing tests in `tests/unit/test_wan_and_dhcp.py`**

```python
def test_wan_local_dns_forwards_upstream_when_internet_enabled_and_supports_live_restart(
    tmp_path: Path,
) -> None:
    # 1. internet_enable=True emits server=8.8.8.8 / server=1.1.1.1, keeps listen-address=10.10.0.1,
    #    bind-interfaces, no-resolv, local=/netlab.test/, local=/invalid/, host-record=aftr.example.com,...,
    #    and omits local=/example.com/.
    # 2. restart_local_dns(internet_enable=False) regenerates dnsmasq-dns.conf without server= lines
    #    and restores local=/example.com/.
```

- [ ] **Step 2: Run test to verify it fails**

Run: `pytest tests/unit/test_wan_and_dhcp.py::test_wan_local_dns_forwards_upstream_when_internet_enabled_and_supports_live_restart -v`
Expected: FAIL (`TypeError: start() got an unexpected keyword argument 'internet_enable'`).

- [ ] **Step 3: Update `src/netlab/infra/wan.py`**

1. Update `_start_local_dns(self, iface: str, *, is_v4: bool, is_v6: bool, internet_enable: bool = False) -> bool`:
   - When `internet_enable` is `False`: keep `"local=/example.com/"` and emit no `server=` directives.
   - When `internet_enable` is `True`: omit `"local=/example.com/"` and emit `f"server={dns_ip}"` for each IP in `self._cfg.wan.internet_upstream_dns`.
2. Update `start(self, backend: str | None = None, *, internet_enable: bool | None = None) -> WanServiceStatus`:
   - Compute `use_internet = self._cfg.wan.internet_enable if internet_enable is None else internet_enable` and pass `internet_enable=use_internet` to `_start_local_dns()`.
3. Add `restart_local_dns(self, *, internet_enable: bool) -> bool`:
   - Checks root (unless `DryRunRunner` or `not self._check_root`), resolves `iface = self._wan_iface()` and `is_v4, is_v6 = self._ip_flags()`, calls `_start_local_dns(iface, is_v4=is_v4, is_v6=is_v6, internet_enable=internet_enable)`.

- [ ] **Step 4: Run WAN & DHCP unit tests**

Run: `pytest tests/unit/test_wan_and_dhcp.py -v`
Expected: PASS (all existing and new tests).

- [ ] **Step 5: Commit Task 3**

```bash
git -C <netlab-root> add src/netlab/infra/wan.py tests/unit/test_wan_and_dhcp.py
git -C <netlab-root> commit -m "feat(wan): add conditional upstream DNS forwarding and live DNS restart"
```

---

### Task 4: `TopologyManager` Integration and Unconditional `br-test-wan` IPv6 RA Isolation

**Files:**
- Modify: `src/netlab/infra/topology.py`
- Test: `tests/unit/test_topology_and_safety.py`

**Interfaces:**
- Consumes: `WanInternetManager` protocol (`enable()`, `disable()`), `WanServiceManager.start(..., internet_enable=...)`, `WAN_INTERNET_HOST_VETH`
- Produces:
  - `class _WanInternetManagerProto(Protocol)` (`enable(self, uplink_if: str | None = None) -> Any`, `disable(self) -> None`)
  - `TopologyManager.__init__(..., wan_internet_manager: _WanInternetManagerProto | None = None, ...)`
  - `TopologyManager.setup(..., wan_internet: bool | None = None, ...)`

- [ ] **Step 1: Write failing tests in `tests/unit/test_topology_and_safety.py`**

Add tests covering:
1. `test_physical_setup_disables_ipv6_on_wan_bridge_and_veth_and_wires_wan_internet_with_rollback`:
   - Verifies `_setup_physical()` sets `net.ipv6.conf.br-test-wan.disable_ipv6=1` and `net.ipv6.conf.v-wan-h.disable_ipv6=1` even when `wan_internet=False`.
   - Verifies `setup(wan_internet=True)` calls `wan_internet_manager.enable()`, passes `internet_enable=True` to `wan_manager.start()`, and on mid-setup `KeyboardInterrupt` unwinds `wan_internet_manager.disable()` in LIFO rollback.
   - Verifies `cleanup()` always calls `wan_internet_manager.disable()` and deletes `v-wan-inet`.
2. `test_virtual_setup_supports_wan_internet_opt_in`:
   - Verifies `setup(mode="virtual", wan_internet=True)` invokes `wan_internet_manager.enable()` after wiring `ns-wan` and unwinds `disable()` on error.

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/unit/test_topology_and_safety.py -v`
Expected: FAIL (`TypeError` for `wan_internet_manager` / `wan_internet` kwargs or missing `disable_ipv6` sysctl).

- [ ] **Step 3: Update `src/netlab/infra/topology.py`**

1. Define `_WanInternetManagerProto` and update `_WanManagerProto.start()` signature to accept `internet_enable: bool | None = None` (keep call compatibility with stubs that only accept `start(backend)` by passing `internet_enable=use_wan_internet` only when `use_wan_internet` is explicitly enabled or checking inspect/optional kwarg — cleanest: update `_WanManagerProto` and test stubs cleanly, or pass `internet_enable=use_wan_internet` whenever `wan_internet` is resolved and update the 2 unit test stubs in `test_topology_and_safety.py` to accept `internet_enable: bool | None = None`).
2. Add `"v-wan-inet"` to `_all_known_veths()`.
3. In `_setup_physical()`:
   - Immediately after `nl.create_bridge(t.wan_bridge)`, run `nl.sysctl_set(f"net.ipv6.conf.{t.wan_bridge}.disable_ipv6", 1)`.
   - After creating `v-wan-h`, run `nl.sysctl_set("net.ipv6.conf.v-wan-h.disable_ipv6", 1)`.
   - If `use_wan_internet and self._wan_internet_manager is not None`: push `self._wan_internet_manager.disable` to `rollback` and call `self._wan_internet_manager.enable()`.
   - When calling `self._wan_manager.start(w.dhcp_backend, internet_enable=use_wan_internet)`, propagate `use_wan_internet`.
4. In `_setup_virtual()`:
   - Accept `wan_internet: bool | None = None`; if `use_wan_internet and self._wan_internet_manager is not None`: push `self._wan_internet_manager.disable` to `rollback` and call `self._wan_internet_manager.enable()` (after `ns-wan` is wired so `eth-inet` replaces `ns-wan`'s default route while keeping `<lan_subnet> via <dut_wan_ip>`).
5. In `cleanup()`:
   - Before deleting links/namespaces, if `self._wan_internet_manager is not None`, call `self._wan_internet_manager.disable()`.

- [ ] **Step 4: Run topology & safety unit tests**

Run: `pytest tests/unit/test_topology_and_safety.py -v`
Expected: PASS.

- [ ] **Step 5: Commit Task 4**

```bash
git -C <netlab-root> add src/netlab/infra/topology.py tests/unit/test_topology_and_safety.py
git -C <netlab-root> commit -m "feat(topology): integrate WAN internet uplink and block host br-test-wan IPv6 RA"
```

---

### Task 5: CLI, `StateObserver`, `PreflightDoctor`, Documentation, and Full Verification

**Files:**
- Modify: `src/netlab/cli/main.py`
- Modify: `src/netlab/infra/state.py`
- Modify: `src/netlab/infra/diagnose.py`
- Test: `tests/unit/test_cli_state_diagnose.py`
- Modify: `docs/configuration.md`, `docs/cli-reference.md`, `docs/architecture.md`, `.ai/domains/infra.md`

**Interfaces:**
- Consumes: `WanInternetManager`, `WanServiceManager.restart_local_dns()`, `TopologyManager.setup(..., wan_internet=...)`
- Produces:
  - CLI `netlab setup [--wan-internet | --no-wan-internet]`
  - CLI `netlab wan start|stop|status` (`start` preserves live `wan-internet.json` active state when present)
  - CLI `netlab wan internet [on|off|status] [--uplink IFACE] [--json]`
  - `StateObserver.collect()["wan_internet"]` dict + text line
  - `PreflightDoctor.run()` check `"wan:internet_uplink"` when `cfg.wan.internet_enable` is `True`

- [ ] **Step 1: Write failing tests in `tests/unit/test_cli_state_diagnose.py`**

Add tests covering:
1. `test_cli_setup_wan_internet_dry_run_and_wan_internet_status_json`:
   - `netlab --profile virtual --work-dir <tmp> setup --wan-internet --dry-run` returns 0 and logs `v-wan-inet` / `NETLAB_WAN_FWD` commands.
   - `netlab --profile physical --work-dir <tmp> wan internet status --json` returns 0 as non-root with `active=False` and `schema_version=1`.
   - `netlab --profile physical --work-dir <tmp> wan internet on --dry-run --json` returns 0 without mutating host.
   - `netlab --profile physical --work-dir <tmp> wan internet off --dry-run` returns 0.
2. `test_state_observer_and_preflight_doctor_report_wan_internet`:
   - `StateObserver.collect()` includes `"wan_internet"` and `format_text()` includes `"WAN Internet:"`.
   - `PreflightDoctor.run()` emits `"wan:internet_uplink"` `PASS` when `wan.internet_enable=True` with valid default-route uplink, and `FAIL` when `wan.internet_uplink_if` has no default route or collides with `wan_if`.
3. `test_cli_wan_start_preserves_live_wan_internet_state`:
   - When `state/wan-internet.json` has `active=True` while `cfg.wan.internet_enable=False`, `netlab wan start` passes `internet_enable=True` to `WanServiceManager.start()` (and when `active=False` while `cfg.wan.internet_enable=True`, passes `internet_enable=False`).

- [ ] **Step 2: Run tests to verify they fail**

Run: `pytest tests/unit/test_cli_state_diagnose.py -v`
Expected: FAIL (unrecognized CLI arguments `--wan-internet`, `internet`, missing `wan_internet` state key).

- [ ] **Step 3: Implement CLI, `StateObserver`, and `PreflightDoctor` updates**

1. `src/netlab/cli/main.py`:
   - Add mutually exclusive `--wan-internet` / `--no-wan-internet` (`default=None`, `dest="wan_internet"`) on `p_setup`.
   - On `p_wan`: set `action` choices `("start", "stop", "status", "internet")`, add optional `internet_action` (`nargs="?"`, `choices=("on", "off", "status")`, `default=None`), `--uplink` (`default=None`), and `--dry-run` / `-n` (`action="store_true"`).
   - Instantiate `wan_internet_mgr = WanInternetManager(cfg, runner, netlink)` and pass `wan_internet_manager=wan_internet_mgr` to `TopologyManager`.
   - Pass `wan_internet=args.wan_internet` in `setup`.
   - In `wan start`: load `saved_inet = load_wan_internet_state(wan_internet_mgr.state_file())`; set `effective_inet = saved_inet.active if saved_inet is not None else cfg.wan.internet_enable` and call `wan_mgr.start(args.backend, internet_enable=effective_inet)`.
   - In `wan internet`: default `sub_action = args.internet_action or "status"`; handle `"on"`, `"off"`, `"status"`. For `"on"`/`"off"`, if `wan_mgr.status().daemons.get("dnsmasq-dns") is not None` and not `dry_run`, call `wan_mgr.restart_local_dns(internet_enable=(sub_action == "on"))`. Emit JSON with `"schema_version": 1` when `--json` is passed.
   - Reject stray `internet_action` when `action != "internet"` with `ConfigError`.
2. `src/netlab/infra/state.py`:
   - Query `WanInternetManager(self._cfg, self._netlink._runner, self._netlink, check_root=False).status()`, include `"wan_internet"` in `collect()`, and render `WAN Internet:` summary line in `format_text()`.
3. `src/netlab/infra/diagnose.py`:
   - When `self._cfg.wan.internet_enable` is `True`, instantiate `WanInternetManager(self._cfg, self._netlink._runner, self._netlink, check_root=False)` and call `resolve_uplink_interface()`; record `PASS` or `FAIL` under `"wan:internet_uplink"`.

- [ ] **Step 4: Run full unit test suite**

Run: `pytest tests/unit -v`
Expected: PASS (all unit tests green, 0 failures).

- [ ] **Step 5: Update documentation and `.ai/domains/infra.md`**

Update `docs/configuration.md`, `docs/cli-reference.md`, `docs/architecture.md`, and `.ai/domains/infra.md` (100% ASCII/English, generic NIC names) to document the new `wan.internet_*` fields, `netlab setup --wan-internet`, `netlab wan internet on|off|status`, `WanInternetManager` architecture, and `br-test-wan` IPv6 RA isolation.

- [ ] **Step 6: Commit Task 5**

```bash
git -C <netlab-root> add src/netlab/cli/main.py src/netlab/infra/state.py src/netlab/infra/diagnose.py tests/unit/test_cli_state_diagnose.py docs/ .ai/domains/infra.md
git -C <netlab-root> commit -m "feat(cli): add wan internet CLI toggle, state reporting, preflight checks, and docs"
```
