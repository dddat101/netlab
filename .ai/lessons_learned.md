# Lessons Learned & Runtime Traps

Documented runtime bugs, OS/tooling pitfalls, and verified resolutions encountered during `netlab` development.

## 1. `tempfile.mkstemp()` Creates `0600 root:root` Files Under `sudo`
- **Symptom:** After `sudo netlab setup` or `sudo pytest`, non-root `netlab status` reported `topology=inactive` and non-root `netlab cleanup artifacts` failed (or silently skipped root-owned files).
- **Root Cause:** `tempfile.mkstemp()` defaults to permissions `0600` owned by `root:root` when invoked under `sudo`. Non-root `load_topology_state()` caught `OSError` (`PermissionError`) and returned `None`, while `shutil.rmtree(..., ignore_errors=True)` hid deletion failures.
- **Resolution:** Every atomic JSON writer now calls `os.chmod(tmp_name, 0o644)` and `preserve_sudo_owner()` (`src/netlab/config/models.py:10`) before `os.replace()`. Directory creators (`RuntimePaths.ensure_dirs()`, `run_artifact_dir`, `CaptureManager`) also apply `preserve_sudo_owner()`, and `purge_data()` (`src/netlab/infra/topology.py:624`) raises `PrivilegeError` on `PermissionError`.

## 2. Unreaped Child Zombies Stall Teardown and Mask Kea Startup Crashes
- **Symptom:** (a) Stopping `tcpdump`/`iperf3` slept the full `grace_s=2.0s` per process (doubling E2E runtime from `9.95s` to `22.38s`); (b) `WanServiceManager` failed to detect `kea-dhcp4`/`kea-dhcp6` crashing on startup and never triggered `dnsmasq` fallback.
- **Root Cause:** `ProcessSupervisor` held unreaped `subprocess.Popen` children while polling `os.kill(pid, 0)`. On Linux, `os.kill(zombie_pid, 0)` succeeds (`0`) until the parent reaps the zombie.
- **Resolution:** `_terminate_process_group()` (`src/netlab/runner/supervisor.py:193`), `is_job_alive()` (`src/netlab/runner/supervisor.py:147`), and `is_pidfile_running()` (`src/netlab/runner/supervisor.py:242`) now poll `proc.poll()` and check `/proc/<pid>/stat` for state `'Z'`. `WanServiceManager._is_daemon_alive()` (`src/netlab/infra/wan.py:134`) uses `settle_s=0.15` to catch immediate daemon crashes.

## 3. `except Exception:` Misses `KeyboardInterrupt` During `TopologyManager.setup()`
- **Symptom:** Pressing `Ctrl+C` mid-setup bypassed `_RollbackStack.unwind()`, leaving half-created namespaces, unmanaged NICs, and running WAN/DHCP daemons.
- **Root Cause:** In Python 3, `KeyboardInterrupt` inherits from `BaseException`, not `Exception`. Additionally, `wan_manager.stop` and `dhcp_manager.stop` were not registered on the rollback stack before starting daemons.
- **Resolution:** `TopologyManager.setup()` (`src/netlab/infra/topology.py:188`) catches `BaseException` to unwind rollback before re-raising, and `_setup_physical()`/`_setup_coex()` push `wan_manager.stop` and `dhcp_manager.stop` onto `rollback` prior to calling `start()`.

## 4. Competing Router Advertisements When Falling Back from Kea to `dnsmasq`
- **Symptom:** Under `wan.dhcp_backend: auto`, if `kea-dhcp6` failed after `radvd` started, starting `dnsmasq-wan` with `enable-ra` left both `radvd` and `dnsmasq` advertising conflicting RA flags (`M`/`O`/`A`).
- **Root Cause:** `WanServiceManager.start()` started `radvd` before `kea-dhcp6` and did not stop `radvd` upon fallback; explicit `--backend kea` also silently fell back to `dnsmasq`.
- **Resolution:** In `WanServiceManager.start()` (`src/netlab/infra/wan.py:321`), explicit `--backend kea` raises `NetlabError` on Kea failure, and `auto` IPv6 fallback explicitly calls `stop_pidfile(radvd.pid)` before starting `dnsmasq-wan`.

## 5. `ip route replace` Rejects Non-Zero Host Bits & Duplicate `veth` Rename Breaks Virtual Idempotency
- **Symptom:** In `_setup_virtual()`, `ip route replace 192.168.1.1/24 ...` failed on `iproute2` (`Error: Invalid prefix for given prefix length`, masked by `check=False`), and running `sudo netlab --profile virtual setup` a second time failed at `rename_link("veth-wan", "eth0")` with `File exists`.
- **Root Cause:** Passing `gateway_ip/prefix` without masking host bits violates strict CIDR prefix validation; `_setup_virtual()` unconditionally recreated/renamed veth pairs without checking `link_exists("eth0")`.
- **Resolution:** `_setup_virtual()` (`src/netlab/infra/topology.py:234`) computes `ipaddress.ip_network(..., strict=False)` for the LAN subnet route and guards veth creation/rename with `if not nl.link_exists("eth0", netns=...)`.

## 6. `udhcpc` Hook Flushing All Families Wipes IPv6 SLAAC & Link-Local Addresses
- **Symptom:** Renewing an IPv4 DHCP lease inside a dual-stack namespace dropped `fe80::` and SLAAC/DHCPv6 addresses.
- **Root Cause:** `_UDHCPC_HOOK_SCRIPT` executed `ip addr flush dev "$interface"` without `-4`.
- **Resolution:** Updated `_UDHCPC_HOOK_SCRIPT` (`src/netlab/infra/dhcp_client.py:18`) to use `ip -4 addr flush` and `ip -4 addr add` / `ip -4 route replace`, plus writing `/etc/netns/$NETLAB_NS/resolv.conf`.

## 7. `coex` Mode Namespace Validation Mismatch in `pytest_plugin`
- **Symptom:** Running `pytest --profile coex` without `--auto-setup` failed fast claiming `ns-wan` and `ns-stb` were missing.
- **Root Cause:** `validate_existing_topology()` unconditionally required `[wan_ns, pc_ns, stb_ns]` for all modes, whereas `_setup_coex()` creates only `[pc_ns, pc2_ns]`.
- **Resolution:** `validate_existing_topology()` (`src/netlab/pytest_plugin.py:111`) selects required namespaces per mode (`coex`: `[pc_ns, pc2_ns]`; `physical`: `[wan_ns, pc_ns, stb_ns]`; `virtual`: `[wan_ns, dut_ns, pc_ns, stb_ns]`).

## 8. Eager CLI Import Causes `<frozen runpy>:128: RuntimeWarning`
- **Symptom:** Running `python3 -m netlab.cli.main ...` emitted `RuntimeWarning: 'netlab.cli.main' found in sys.modules after import of package 'netlab.cli'`.
- **Root Cause:** `src/netlab/cli/__init__.py` eagerly ran `from .main import main`.
- **Resolution:** Converted `src/netlab/cli/__init__.py` to lazy `__getattr__()` (`src/netlab/cli/__init__.py:10`) and added `src/netlab/__main__.py` for `python3 -m netlab`.

## 9. Writing `os.getpid()` to Mock PID Files Kills `pytest` Itself
- **Symptom:** Unit test for `LanDhcpManager.release()` exited abruptly with code `143` (`SIGTERM`).
- **Root Cause:** Test stub wrote `os.getpid()` (the `pytest` runner's own PID) into `udhcpc-ns-pc.pid`, so `stop_pidfile()` sent `SIGTERM` to `pytest`.
- **Resolution:** Unit tests always write synthetic non-existent PIDs (e.g., `"424242"`) and stub `is_pidfile_running` / `stop_pidfile`.

## 10. `SshRunner` Parameter Name and `sudo` Editable Install Path
- **Symptom:** (a) Calling `SshRunner(..., base_runner=...)` raised `TypeError`; (b) installing editable into `~/.local/bin` makes `sudo netlab` fail with `command not found` due to `sudo`'s `secure_path`.
- **Root Cause:** `SshRunner.__init__()` (`src/netlab/runner/command.py:146`) takes `inner: CommandRunner | None = None`; `sudo` only searches `/usr/local/bin`, `/usr/bin`, etc.
- **Resolution:** Standardized on `inner=` across `SshTransport` and `Iperf3Runner`, and install editable into `/usr/local/bin/netlab` via `sudo python3 -m pip install --break-system-packages --no-build-isolation --no-deps -e .`.
