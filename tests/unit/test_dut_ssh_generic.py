"""Offline unit tests for vendor-neutral SshGenericDutAdapter (ssh-generic)."""

from __future__ import annotations

import shlex
import subprocess
import typing
from pathlib import Path
from typing import Any, Mapping, Sequence

import pytest

from netlab.config import DutConfig, load_lab_config
from netlab.dut import (
    BootState,
    Capability,
    ProbeResult,
    RadioConfig,
    SshGenericDutAdapter,
    UpgradeRequest,
    UpgradeResult,
    create_dut,
    register_dut_adapter,
)
from netlab.exceptions import (
    ConfigError,
    DutConnectivityError,
    DutUpgradeError,
    NetlabError,
)
from netlab.runner import CommandResult, DryRunRunner, FakeCommandRunner, LocalRunner, ManagedJob


pytestmark = pytest.mark.unit


class _FakeSupervisor:
    """In-memory ProcessSupervisor test double that never spawns OS processes."""

    def __init__(self, *, listening: bool = True) -> None:
        self.listening = listening
        self.spawn_calls: list[dict[str, Any]] = []
        self.wait_calls: list[dict[str, Any]] = []
        self.stop_calls: list[str] = []

    def spawn(
        self,
        job_id: str,
        argv: Sequence[str],
        *,
        netns: str | None = None,
        log_path: Path | None = None,
        pidfile: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> ManagedJob:
        cmd = tuple(str(p) for p in argv)
        self.spawn_calls.append(
            {
                "job_id": job_id,
                "argv": cmd,
                "netns": netns,
                "log_path": log_path,
                "pidfile": pidfile,
                "env": env,
            }
        )
        return ManagedJob(
            job_id=job_id,
            pid=4242,
            argv=cmd,
            netns=netns,
            pidfile=pidfile,
            log_path=log_path,
        )

    def wait_port_listening(
        self,
        netns: str | None,
        proto: str,
        port: int,
        *,
        timeout_s: float = 5.0,
        poll_interval_s: float = 0.1,
    ) -> bool:
        self.wait_calls.append(
            {
                "netns": netns,
                "proto": proto,
                "port": port,
                "timeout_s": timeout_s,
                "poll_interval_s": poll_interval_s,
            }
        )
        return self.listening

    def stop(self, job_id: str, *, grace_s: float = 2.0) -> None:
        self.stop_calls.append(job_id)


def _extract_remote_sh(cmd: tuple[str, ...]) -> str:
    """Extract the remote shell command string from an ssh CommandRunner invocation."""
    if "ssh" not in cmd:
        return ""
    tokens = shlex.split(cmd[-1])
    if len(tokens) >= 3 and tokens[0] == "sh" and tokens[1] == "-c":
        return tokens[2]
    return cmd[-1]


def _make_config(**overrides: Any) -> DutConfig:
    defaults: dict[str, Any] = {
        "platform": "ssh-generic",
        "host": "192.168.1.1",
        "user": "root",
        "port": 22,
        "netns": "ns-pc",
        "http_port": 8088,
        "remote_tmp_dir": "/var/tmp",
        "probe_tools": ("curl", "ip", "ss"),
        "bootstate_cmd": "cat /proc/bootstate",
        "bootstate_bank_regex": r"active_bank=([AB])",
        "bootstate_seq_regex": r"sequence=(\d+)",
        "flash_cmd_template": "sysupgrade {remote_image}",
        "flash_success_markers": ("FLASH_OK",),
    }
    defaults.update(overrides)
    return DutConfig(**defaults)


def test_probe_parses_ping_ssh_and_tool_availability() -> None:
    cfg = _make_config()

    def handler(cmd: tuple[str, ...]) -> CommandResult:
        if "ping" in cmd:
            return CommandResult(
                argv=cmd,
                returncode=0,
                stdout="64 bytes from 192.168.1.1: icmp_seq=1 ttl=64 time=1.23 ms\n",
                stderr="",
                duration_s=0.01,
            )
        remote = _extract_remote_sh(cmd)
        if "AUTH:OK" in remote:
            return CommandResult(
                argv=cmd,
                returncode=0,
                stdout=(
                    "AUTH:OK\n"
                    "HOSTNAME:gw-dut\n"
                    "UNAME:Linux gw-dut 6.1.0\n"
                    "OS_NAME:Linux\n"
                    "TOOL:curl:AVAILABLE\n"
                    "TOOL:ip:AVAILABLE\n"
                    "TOOL:ss:MISSING\n"
                ),
                stderr="",
                duration_s=0.02,
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    fake = FakeCommandRunner(handler=handler)
    dut = SshGenericDutAdapter(cfg, runner=fake, supervisor=_FakeSupervisor())
    assert dut.platform == "ssh-generic"
    assert dut.supports(Capability.PROBE)
    assert dut.supports(Capability.TELEMETRY_DUMP)
    assert dut.supports(Capability.REBOOT)
    assert dut.supports(Capability.FIRMWARE_UPGRADE)

    probe = dut.system.probe()
    assert probe == ProbeResult(
        reachable=True,
        rtt_ms=1.23,
        hostname="gw-dut",
        os_name="Linux",
        uname="Linux gw-dut 6.1.0",
        tools_available=("curl", "ip"),
        tools_missing=("ss",),
    )
    assert len(fake.history) == 2
    assert fake.history[0][:4] == ("ip", "netns", "exec", "ns-pc")
    assert fake.history[1][:4] == ("ip", "netns", "exec", "ns-pc")


def test_probe_raises_dut_connectivity_error_on_ssh_failure() -> None:
    cfg = _make_config(netns="")

    def handler(cmd: tuple[str, ...]) -> CommandResult:
        if cmd[0] == "ping":
            return CommandResult(argv=cmd, returncode=1, stdout="", stderr="", duration_s=0.01)
        if cmd[0] == "ssh":
            return CommandResult(
                argv=cmd,
                returncode=255,
                stdout="",
                stderr="ssh: connect to host 192.168.1.1 port 22: Connection refused",
                duration_s=0.01,
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    fake = FakeCommandRunner(handler=handler)
    dut = SshGenericDutAdapter(cfg, runner=fake, supervisor=_FakeSupervisor())
    with pytest.raises(DutConnectivityError, match="192.168.1.1"):
        dut.system.probe()


def test_get_boot_state_parses_configured_regexes() -> None:
    empty_cfg = _make_config(bootstate_cmd="")
    empty_runner = FakeCommandRunner()
    empty_dut = SshGenericDutAdapter(empty_cfg, runner=empty_runner, supervisor=_FakeSupervisor())
    assert empty_dut.system.get_boot_state() == BootState("unknown", "unknown", "")
    assert empty_runner.history == []

    cfg = _make_config()

    def handler(cmd: tuple[str, ...]) -> CommandResult:
        remote = _extract_remote_sh(cmd)
        if "cat /proc/bootstate" in remote:
            return CommandResult(
                argv=cmd,
                returncode=0,
                stdout="active_bank=A\nsequence=10\n",
                stderr="",
                duration_s=0.01,
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    dut = SshGenericDutAdapter(cfg, runner=FakeCommandRunner(handler=handler), supervisor=_FakeSupervisor())
    state = dut.system.get_boot_state()
    assert state == BootState(
        active_bank="A",
        sequence="10",
        raw_output="active_bank=A\nsequence=10\n",
    )


def test_upgrade_happy_path_switches_bank_and_cleans_up_http_server(tmp_path: Path) -> None:
    fw_path = tmp_path / "fw-update.img"
    payload = b"generic-firmware-image-bytes-0123456789"
    fw_path.write_bytes(payload)

    cfg = _make_config()
    boot_calls = 0
    clock = [0.0]

    def fake_monotonic() -> float:
        return clock[0]

    def fake_sleep(secs: float) -> None:
        clock[0] += secs

    def handler(cmd: tuple[str, ...]) -> CommandResult:
        nonlocal boot_calls
        if "route" in cmd and "get" in cmd:
            return CommandResult(
                argv=cmd,
                returncode=0,
                stdout="192.168.1.1 dev eth0 src 192.168.1.10 uid 0 \n",
                stderr="",
                duration_s=0.01,
            )
        if "ping" in cmd:
            return CommandResult(argv=cmd, returncode=0, stdout="time=1.0 ms\n", stderr="", duration_s=0.01)

        remote = _extract_remote_sh(cmd)
        if "cat /proc/bootstate" in remote:
            boot_calls += 1
            if boot_calls == 1:
                return CommandResult(argv=cmd, returncode=0, stdout="active_bank=A\nsequence=10\n", stderr="", duration_s=0.01)
            return CommandResult(argv=cmd, returncode=0, stdout="active_bank=B\nsequence=11\n", stderr="", duration_s=0.01)
        if "curl" in remote:
            assert "http://192.168.1.10:8088/fw-update.img" in remote
            assert "/var/tmp/fw-update.img" in remote
            return CommandResult(argv=cmd, returncode=0, stdout="", stderr="", duration_s=0.05)
        if "stat -c %s" in remote:
            return CommandResult(argv=cmd, returncode=0, stdout=f"{len(payload)}\n", stderr="", duration_s=0.01)
        if "sysupgrade" in remote:
            assert "/var/tmp/fw-update.img" in remote
            return CommandResult(argv=cmd, returncode=0, stdout="Writing bank B...\nFLASH_OK\n", stderr="", duration_s=0.2)
        if remote.startswith("rm -f"):
            assert "/var/tmp/fw-update.img" in remote
            return CommandResult(argv=cmd, returncode=0, stdout="", stderr="", duration_s=0.01)
        if "reboot" in remote:
            return CommandResult(argv=cmd, returncode=0, stdout="", stderr="", duration_s=0.01)
        if "READY" in remote or remote == "true":
            return CommandResult(argv=cmd, returncode=0, stdout="READY\n", stderr="", duration_s=0.01)
        raise AssertionError(f"Unexpected command: {cmd}")

    fake = FakeCommandRunner(handler=handler)
    sup = _FakeSupervisor(listening=True)
    dut = create_dut(cfg, runner=fake, supervisor=sup)
    assert isinstance(dut, SshGenericDutAdapter)
    dut._sleep_fn = fake_sleep  # type: ignore[attr-defined]
    dut._monotonic_fn = fake_monotonic  # type: ignore[attr-defined]

    res = dut.system.upgrade_firmware(UpgradeRequest(image_path=fw_path, reboot=True, reboot_timeout_s=30.0))
    assert isinstance(res, UpgradeResult)
    assert res.image_name == "fw-update.img"
    assert res.image_bytes == len(payload)
    assert res.pre_boot == BootState("A", "10", "active_bank=A\nsequence=10\n")
    assert res.post_boot == BootState("B", "11", "active_bank=B\nsequence=11\n")
    assert res.bank_switched is True
    assert res.rebooted is True
    assert res.reboot_recovery_s is not None and res.reboot_recovery_s >= 0.0

    assert len(sup.spawn_calls) == 1
    spawn_argv = sup.spawn_calls[0]["argv"]
    assert spawn_argv[:4] == ("python3", "-m", "http.server", "8088")
    assert "--directory" in spawn_argv and str(tmp_path) in spawn_argv
    assert sup.spawn_calls[0]["netns"] == "ns-pc"
    assert len(sup.wait_calls) == 1
    assert sup.wait_calls[0]["port"] == 8088
    assert sup.wait_calls[0]["proto"] == "tcp"
    assert len(sup.stop_calls) == 1
    assert any("rm -f" in _extract_remote_sh(c) for c in fake.history)


def test_upgrade_hard_fails_when_bank_does_not_switch_unless_allowed(tmp_path: Path) -> None:
    fw_path = tmp_path / "fw.img"
    payload = b"image-bytes"
    fw_path.write_bytes(payload)
    cfg = _make_config()

    def handler(cmd: tuple[str, ...]) -> CommandResult:
        if "route" in cmd and "get" in cmd:
            return CommandResult(argv=cmd, returncode=0, stdout="192.168.1.1 dev eth0 src 192.168.1.10\n", stderr="", duration_s=0.0)
        if "ping" in cmd:
            return CommandResult(argv=cmd, returncode=0, stdout="time=1.0 ms\n", stderr="", duration_s=0.0)
        remote = _extract_remote_sh(cmd)
        if "cat /proc/bootstate" in remote:
            return CommandResult(argv=cmd, returncode=0, stdout="active_bank=A\nsequence=10\n", stderr="", duration_s=0.0)
        if "stat -c %s" in remote:
            return CommandResult(argv=cmd, returncode=0, stdout=f"{len(payload)}\n", stderr="", duration_s=0.0)
        if "sysupgrade" in remote:
            return CommandResult(argv=cmd, returncode=0, stdout="FLASH_OK\n", stderr="", duration_s=0.0)
        return CommandResult(argv=cmd, returncode=0, stdout="", stderr="", duration_s=0.0)

    clock = [0.0]
    dut = SshGenericDutAdapter(
        cfg,
        runner=FakeCommandRunner(handler=handler),
        supervisor=_FakeSupervisor(),
        sleep_fn=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic_fn=lambda: clock[0],
    )

    with pytest.raises(DutUpgradeError, match="bank"):
        dut.system.upgrade_firmware(UpgradeRequest(image_path=fw_path, allow_same_bank=False))

    res = dut.system.upgrade_firmware(UpgradeRequest(image_path=fw_path, allow_same_bank=True))
    assert res.bank_switched is False
    assert res.pre_boot is not None and res.pre_boot.active_bank == "A"
    assert res.post_boot is not None and res.post_boot.active_bank == "A"
    assert res.rebooted is True


def test_upgrade_cleans_up_http_server_and_prepare_tmpdir_on_size_mismatch_or_interrupt(tmp_path: Path) -> None:
    raw_fw = tmp_path / "raw.bin"
    raw_fw.write_bytes(b"raw")
    prepared_bytes = b"prepared-image-payload"
    seen_tmpdirs: list[Path] = []

    def run_for_case(*, simulate_interrupt: bool) -> None:
        cfg = _make_config(
            bootstate_cmd="",
            image_prepare_cmd="pack_fw --in {input} --out {output}",
        )

        def handler(cmd: tuple[str, ...]) -> CommandResult:
            if cmd[0] == "pack_fw":
                out_file = Path(cmd[4])
                seen_tmpdirs.append(out_file.parent)
                out_file.write_bytes(prepared_bytes)
                return CommandResult(argv=cmd, returncode=0, stdout="", stderr="", duration_s=0.0)
            if "route" in cmd and "get" in cmd:
                return CommandResult(argv=cmd, returncode=0, stdout="192.168.1.1 dev eth0 src 192.168.1.10\n", stderr="", duration_s=0.0)
            remote = _extract_remote_sh(cmd)
            if "stat -c %s" in remote:
                reported = len(prepared_bytes) if simulate_interrupt else len(prepared_bytes) - 3
                return CommandResult(argv=cmd, returncode=0, stdout=f"{reported}\n", stderr="", duration_s=0.0)
            if "sysupgrade" in remote and simulate_interrupt:
                raise KeyboardInterrupt("user cancelled flash")
            return CommandResult(argv=cmd, returncode=0, stdout="FLASH_OK\n", stderr="", duration_s=0.0)

        fake = FakeCommandRunner(handler=handler)
        sup = _FakeSupervisor()
        dut = SshGenericDutAdapter(cfg, runner=fake, supervisor=sup)
        if simulate_interrupt:
            with pytest.raises(KeyboardInterrupt):
                dut.system.upgrade_firmware(UpgradeRequest(image_path=raw_fw))
        else:
            with pytest.raises(DutUpgradeError, match="mismatch"):
                dut.system.upgrade_firmware(UpgradeRequest(image_path=raw_fw))

        assert len(sup.stop_calls) == 1
        assert any(_extract_remote_sh(c).startswith("rm -f") for c in fake.history)
        assert not seen_tmpdirs[-1].exists()

    run_for_case(simulate_interrupt=False)
    run_for_case(simulate_interrupt=True)
    assert len(seen_tmpdirs) == 2


def test_upgrade_runs_image_prepare_cmd_and_fails_if_output_missing(tmp_path: Path) -> None:
    raw_fw = tmp_path / "raw.bin"
    raw_fw.write_bytes(b"raw")
    prepared_bytes = b"packed-image-123456"
    seen_tmpdirs: list[Path] = []

    # Case 1: prepare hook creates {output} and adapter serves/verifies its size
    cfg_ok = _make_config(
        bootstate_cmd="",
        image_prepare_cmd="pack_fw --in {input} --out {output}",
    )

    def ok_handler(cmd: tuple[str, ...]) -> CommandResult:
        if cmd[0] == "pack_fw":
            assert cmd[2] == str(raw_fw)
            out_file = Path(cmd[4])
            seen_tmpdirs.append(out_file.parent)
            out_file.write_bytes(prepared_bytes)
            return CommandResult(argv=cmd, returncode=0, stdout="", stderr="", duration_s=0.0)
        if "route" in cmd and "get" in cmd:
            return CommandResult(argv=cmd, returncode=0, stdout="192.168.1.1 dev eth0 src 192.168.1.10\n", stderr="", duration_s=0.0)
        remote = _extract_remote_sh(cmd)
        if "stat -c %s" in remote:
            return CommandResult(argv=cmd, returncode=0, stdout=f"{len(prepared_bytes)}\n", stderr="", duration_s=0.0)
        if "sysupgrade" in remote:
            return CommandResult(argv=cmd, returncode=0, stdout="FLASH_OK\n", stderr="", duration_s=0.0)
        return CommandResult(argv=cmd, returncode=0, stdout="", stderr="", duration_s=0.0)

    sup_ok = _FakeSupervisor()
    dut_ok = SshGenericDutAdapter(cfg_ok, runner=FakeCommandRunner(handler=ok_handler), supervisor=sup_ok)
    res = dut_ok.system.upgrade_firmware(UpgradeRequest(image_path=raw_fw, reboot=False))
    assert res.image_bytes == len(prepared_bytes)
    assert str(seen_tmpdirs[-1]) in sup_ok.spawn_calls[0]["argv"]
    assert not seen_tmpdirs[-1].exists()

    # Case 2: prepare hook exits 0 without creating {output} -> DutUpgradeError + cleanup
    def missing_handler(cmd: tuple[str, ...]) -> CommandResult:
        if cmd[0] == "pack_fw":
            seen_tmpdirs.append(Path(cmd[4]).parent)
            return CommandResult(argv=cmd, returncode=0, stdout="done\n", stderr="", duration_s=0.0)
        raise AssertionError(f"Should not execute {cmd}")

    sup_fail = _FakeSupervisor()
    dut_fail = SshGenericDutAdapter(cfg_ok, runner=FakeCommandRunner(handler=missing_handler), supervisor=sup_fail)
    with pytest.raises(DutUpgradeError, match="image_prepare_cmd"):
        dut_fail.system.upgrade_firmware(UpgradeRequest(image_path=raw_fw, reboot=False))
    assert sup_fail.spawn_calls == []
    assert not seen_tmpdirs[-1].exists()


def test_upgrade_no_reboot_skips_reboot_and_polling(tmp_path: Path) -> None:
    fw_path = tmp_path / "fw.img"
    payload = b"fw-no-reboot"
    fw_path.write_bytes(payload)
    cfg = _make_config()

    def handler(cmd: tuple[str, ...]) -> CommandResult:
        if "route" in cmd and "get" in cmd:
            return CommandResult(argv=cmd, returncode=0, stdout="192.168.1.1 dev eth0 src 192.168.1.10\n", stderr="", duration_s=0.0)
        remote = _extract_remote_sh(cmd)
        if "cat /proc/bootstate" in remote:
            return CommandResult(argv=cmd, returncode=0, stdout="active_bank=A\nsequence=10\n", stderr="", duration_s=0.0)
        if "stat -c %s" in remote:
            return CommandResult(argv=cmd, returncode=0, stdout=f"{len(payload)}\n", stderr="", duration_s=0.0)
        if "sysupgrade" in remote:
            return CommandResult(argv=cmd, returncode=0, stdout="FLASH_OK\n", stderr="", duration_s=0.0)
        return CommandResult(argv=cmd, returncode=0, stdout="", stderr="", duration_s=0.0)

    fake = FakeCommandRunner(handler=handler)
    dut = SshGenericDutAdapter(cfg, runner=fake, supervisor=_FakeSupervisor())
    res = dut.system.upgrade_firmware(UpgradeRequest(image_path=fw_path, reboot=False))
    assert res.rebooted is False
    assert res.bank_switched is None
    assert res.post_boot is None
    assert res.reboot_recovery_s is None
    assert not any("reboot" in _extract_remote_sh(c) for c in fake.history)


def test_upgrade_reboot_timeout_raises_dut_connectivity_error(tmp_path: Path) -> None:
    fw_path = tmp_path / "fw.img"
    payload = b"fw-timeout"
    fw_path.write_bytes(payload)
    cfg = _make_config()
    clock = [0.0]

    def handler(cmd: tuple[str, ...]) -> CommandResult:
        if "route" in cmd and "get" in cmd:
            return CommandResult(argv=cmd, returncode=0, stdout="192.168.1.1 dev eth0 src 192.168.1.10\n", stderr="", duration_s=0.0)
        if "ping" in cmd:
            return CommandResult(argv=cmd, returncode=1, stdout="", stderr="", duration_s=0.0)
        remote = _extract_remote_sh(cmd)
        if "cat /proc/bootstate" in remote:
            return CommandResult(argv=cmd, returncode=0, stdout="active_bank=A\nsequence=10\n", stderr="", duration_s=0.0)
        if "stat -c %s" in remote:
            return CommandResult(argv=cmd, returncode=0, stdout=f"{len(payload)}\n", stderr="", duration_s=0.0)
        if "sysupgrade" in remote:
            return CommandResult(argv=cmd, returncode=0, stdout="FLASH_OK\n", stderr="", duration_s=0.0)
        return CommandResult(argv=cmd, returncode=0, stdout="", stderr="", duration_s=0.0)

    dut = SshGenericDutAdapter(
        cfg,
        runner=FakeCommandRunner(handler=handler),
        supervisor=_FakeSupervisor(),
        sleep_fn=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic_fn=lambda: clock[0],
    )
    with pytest.raises(DutConnectivityError, match="recover"):
        dut.system.upgrade_firmware(UpgradeRequest(image_path=fw_path, reboot=True, reboot_timeout_s=10.0))
    assert clock[0] >= 10.0


def test_upgrade_dry_run_has_zero_side_effects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import tempfile

    dry_tmp = tmp_path / "isolated_tmp"
    dry_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(dry_tmp))
    monkeypatch.setattr(tempfile, "tempdir", str(dry_tmp))
    monkeypatch.setattr(
        subprocess,
        "Popen",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Popen must not run under DryRunRunner")),
    )

    fw_path = tmp_path / "fw-dry.img"
    fw_path.write_bytes(b"dry-run-bytes")
    cfg = _make_config(image_prepare_cmd="pack_fw --in {input} --out {output}")
    dry = DryRunRunner(logger=lambda _m: None)
    dut = SshGenericDutAdapter(cfg, runner=dry, state_dir=tmp_path / "state")

    res = dut.system.upgrade_firmware(UpgradeRequest(image_path=fw_path, reboot=True))
    assert res.image_name == "fw-dry.img"
    assert res.image_bytes == len(b"dry-run-bytes")
    assert res.rebooted is True
    assert res.bank_switched is None
    assert list(dry_tmp.iterdir()) == []
    assert not (tmp_path / "state").exists()
    assert any("http.server" in " ".join(c) for c in dry.history)
    assert any("sysupgrade" in " ".join(c) for c in dry.history)


def test_collect_telemetry_and_registry_and_loader_validation(tmp_path: Path) -> None:
    cfg = _make_config()

    def handler(cmd: tuple[str, ...]) -> CommandResult:
        remote = _extract_remote_sh(cmd)
        if "===UPTIME===" in remote:
            return CommandResult(
                argv=cmd,
                returncode=0,
                stdout=(
                    "===UPTIME===\n"
                    " 11:00:00 up 2 days,  1:15,  load average: 0.12, 0.08, 0.05\n"
                    "===MEMINFO===\n"
                    "MemTotal:         524288 kB\n"
                    "MemAvailable:     262144 kB\n"
                    "===IP_LINK===\n"
                    "lo               UNKNOWN        00:00:00:00:00:00 <LOOPBACK,UP>\n"
                    "eth0             UP             02:00:00:00:00:01 <BROADCAST,MULTICAST,UP>\n"
                ),
                stderr="",
                duration_s=0.01,
            )
        if "cat /proc/bootstate" in remote:
            return CommandResult(argv=cmd, returncode=0, stdout="active_bank=B\nsequence=12\n", stderr="", duration_s=0.01)
        raise AssertionError(f"Unexpected command: {cmd}")

    dut = create_dut(cfg, runner=FakeCommandRunner(handler=handler), supervisor=_FakeSupervisor())
    tel = dut.system.collect_telemetry()
    assert "up 2 days" in tel["uptime"]
    assert tel["meminfo"]["MemTotal"] == "524288 kB"
    assert len(tel["links"]) == 2
    assert tel["boot_state"]["active_bank"] == "B"

    with pytest.raises(NetlabError, match="WIFI_CONFIG"):
        dut.wifi.configure_radio(RadioConfig(band="5g", channel=36))

    # Empty flash_cmd_template fails with ConfigError
    bad_cfg = _make_config(flash_cmd_template="")
    bad_dut = create_dut(bad_cfg, runner=FakeCommandRunner(), supervisor=_FakeSupervisor())
    fw = tmp_path / "x.img"
    fw.write_bytes(b"123")
    with pytest.raises(ConfigError, match="flash_cmd_template"):
        bad_dut.system.upgrade_firmware(UpgradeRequest(image_path=fw))

    # 1-arg custom factory backward compatibility
    from netlab.dut.adapters.registry import _REGISTRY

    class _CustomDut:
        platform = "custom-1arg"
        capabilities = frozenset()

    try:
        register_dut_adapter("custom-1arg", lambda c: _CustomDut())
        custom = create_dut(DutConfig(platform="custom-1arg"), runner=FakeCommandRunner(), supervisor=_FakeSupervisor())
        assert custom.platform == "custom-1arg"
    finally:
        _REGISTRY.pop("custom-1arg", None)

    # ls -l fallback size parsing and request.netns="" overriding config.netns
    fw_ls = tmp_path / "ls-fallback.img"
    fw_ls.write_bytes(b"ls-fallback-data")

    def ls_handler(cmd: tuple[str, ...]) -> CommandResult:
        assert cmd[:3] != ("ip", "netns", "exec")
        if "route" in cmd and "get" in cmd:
            return CommandResult(argv=cmd, returncode=0, stdout="192.168.1.1 dev eth0 src 192.168.1.10\n", stderr="", duration_s=0.0)
        remote = _extract_remote_sh(cmd)
        if "stat -c %s" in remote:
            return CommandResult(
                argv=cmd,
                returncode=0,
                stdout=f"-rw-r--r-- 1 root root {len(b'ls-fallback-data')} Dec 4 11:00 /var/tmp/ls-fallback.img\n",
                stderr="",
                duration_s=0.0,
            )
        if "sysupgrade" in remote:
            return CommandResult(argv=cmd, returncode=0, stdout="FLASH_OK\n", stderr="", duration_s=0.0)
        return CommandResult(argv=cmd, returncode=0, stdout="", stderr="", duration_s=0.0)

    sup_ls = _FakeSupervisor()
    dut_ls = create_dut(_make_config(bootstate_cmd="", netns="ns-pc"), runner=FakeCommandRunner(handler=ls_handler), supervisor=sup_ls)
    res_ls = dut_ls.system.upgrade_firmware(UpgradeRequest(image_path=fw_ls, reboot=False, netns=""))
    assert res_ls.image_bytes == len(b"ls-fallback-data")
    assert sup_ls.spawn_calls[0]["netns"] is None

    # Loader accepts ssh-generic and validates dut.http_port
    loaded = load_lab_config(
        "virtual",
        work_dir=tmp_path,
        cli_overrides={"dut.platform": "ssh-generic", "dut.http_port": 9090},
    )
    assert loaded.dut.platform == "ssh-generic"
    assert loaded.dut.http_port == 9090
    with pytest.raises(ConfigError, match="dut.http_port"):
        load_lab_config("virtual", work_dir=tmp_path, cli_overrides={"dut.http_port": 70000})

    # Flash marker mismatch raises DutUpgradeError and stops HTTP server + cleans remote file
    fw_mark = tmp_path / "mark.img"
    fw_mark.write_bytes(b"mark-payload")

    def bad_marker_handler(cmd: tuple[str, ...]) -> CommandResult:
        if "route" in cmd and "get" in cmd:
            return CommandResult(argv=cmd, returncode=0, stdout="192.168.1.1 dev eth0 src 192.168.1.10\n", stderr="", duration_s=0.0)
        remote = _extract_remote_sh(cmd)
        if "stat -c %s" in remote:
            return CommandResult(argv=cmd, returncode=0, stdout=f"{len(b'mark-payload')}\n", stderr="", duration_s=0.0)
        if "sysupgrade" in remote:
            return CommandResult(argv=cmd, returncode=0, stdout="unexpected output without marker\n", stderr="", duration_s=0.0)
        return CommandResult(argv=cmd, returncode=0, stdout="", stderr="", duration_s=0.0)

    sup_mark = _FakeSupervisor()
    fake_mark = FakeCommandRunner(handler=bad_marker_handler)
    dut_mark = create_dut(_make_config(bootstate_cmd=""), runner=fake_mark, supervisor=sup_mark)
    with pytest.raises(DutUpgradeError, match="success marker"):
        dut_mark.system.upgrade_firmware(UpgradeRequest(image_path=fw_mark))
    assert len(sup_mark.stop_calls) == 1
    assert any(_extract_remote_sh(c).startswith("rm -f") for c in fake_mark.history)


def test_type_hints_resolve_without_name_error() -> None:
    for target in (
        SshGenericDutAdapter.__init__,
        SshGenericDutAdapter._probe,
        SshGenericDutAdapter._get_boot_state,
        SshGenericDutAdapter._collect_telemetry,
        SshGenericDutAdapter._run_upgrade_ssh,
        SshGenericDutAdapter._upgrade_firmware,
        create_dut,
    ):
        hints = typing.get_type_hints(target)
        assert isinstance(hints, dict)
    assert typing.get_type_hints(SshGenericDutAdapter._run_upgrade_ssh)["return"] is CommandResult


def test_upgrade_classifies_remote_rc_127_as_upgrade_error_vs_connectivity_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fw_path = tmp_path / "fw.img"
    fw_path.write_bytes(b"payload")

    # Case A: remote command missing (e.g. curl missing on DUT -> remote sh exits 127)
    def remote_127_handler(cmd: tuple[str, ...]) -> CommandResult:
        if "route" in cmd and "get" in cmd:
            return CommandResult(argv=cmd, returncode=0, stdout="192.168.1.1 dev eth0 src 192.168.1.10\n", stderr="", duration_s=0.0)
        remote = _extract_remote_sh(cmd)
        if "curl" in remote:
            return CommandResult(argv=cmd, returncode=127, stdout="", stderr="sh: curl: not found\n", duration_s=0.0)
        return CommandResult(argv=cmd, returncode=0, stdout="", stderr="", duration_s=0.0)

    sup_remote = _FakeSupervisor()
    dut_remote = SshGenericDutAdapter(
        _make_config(bootstate_cmd=""),
        runner=FakeCommandRunner(handler=remote_127_handler),
        supervisor=sup_remote,
    )
    with pytest.raises(DutUpgradeError, match="download failed"):
        dut_remote.system.upgrade_firmware(UpgradeRequest(image_path=fw_path))
    assert len(sup_remote.stop_calls) == 1

    # Case B: SSH connection failure (rc=255) during upgrade raises DutConnectivityError
    def ssh_255_handler(cmd: tuple[str, ...]) -> CommandResult:
        if "route" in cmd and "get" in cmd:
            return CommandResult(argv=cmd, returncode=0, stdout="192.168.1.1 dev eth0 src 192.168.1.10\n", stderr="", duration_s=0.0)
        if "ssh" in cmd:
            return CommandResult(argv=cmd, returncode=255, stdout="", stderr="ssh: connect failed", duration_s=0.0)
        return CommandResult(argv=cmd, returncode=0, stdout="", stderr="", duration_s=0.0)

    dut_255 = SshGenericDutAdapter(
        _make_config(bootstate_cmd=""),
        runner=FakeCommandRunner(handler=ssh_255_handler),
        supervisor=_FakeSupervisor(),
    )
    with pytest.raises(DutConnectivityError, match="download"):
        dut_255.system.upgrade_firmware(UpgradeRequest(image_path=fw_path))

    # Case C: local ssh binary missing (LocalRunner raises OSError -> rc=127 "Failed to execute ...")
    local_runner = LocalRunner()
    real_subprocess_run = subprocess.run

    def fake_subprocess_run(cmd: Sequence[str], *args: Any, **kwargs: Any) -> Any:
        if cmd and cmd[0] == "ssh":
            raise FileNotFoundError(2, "No such file or directory", "ssh")
        return real_subprocess_run(cmd, *args, **kwargs)

    class _LocalRouteShim:
        def format_command(self, argv: Sequence[str]) -> str:
            return local_runner.format_command(argv)

        def run(self, argv: Sequence[str], *, check: bool = True, timeout_s: float | None = None, env: Any = None, input_text: str | None = None) -> CommandResult:
            cmd = tuple(str(p) for p in argv)
            if "route" in cmd and "get" in cmd:
                return CommandResult(argv=cmd, returncode=0, stdout="192.168.1.1 dev eth0 src 192.168.1.10\n", stderr="", duration_s=0.0)
            return local_runner.run(cmd, check=check, timeout_s=timeout_s, env=env, input_text=input_text)

    monkeypatch.setattr(subprocess, "run", fake_subprocess_run)
    dut_missing_ssh = SshGenericDutAdapter(
        _make_config(netns="", bootstate_cmd=""),
        runner=_LocalRouteShim(),
        supervisor=_FakeSupervisor(),
    )
    with pytest.raises(DutConnectivityError, match="Failed to execute ssh"):
        dut_missing_ssh.system.upgrade_firmware(UpgradeRequest(image_path=fw_path))


def test_get_boot_state_supports_alternation_regex_matching_group_2() -> None:
    cfg = _make_config(
        bootstate_cmd="cat /proc/bootstate",
        bootstate_bank_regex=r"(?:bank=([AB])|slot=([AB]))",
        bootstate_seq_regex=r"(?:seq=(\d+)|sequence=(\d+))",
    )

    def handler(cmd: tuple[str, ...]) -> CommandResult:
        remote = _extract_remote_sh(cmd)
        if "cat /proc/bootstate" in remote:
            return CommandResult(
                argv=cmd,
                returncode=0,
                stdout="slot=B\nsequence=22\n",
                stderr="",
                duration_s=0.01,
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    dut = SshGenericDutAdapter(cfg, runner=FakeCommandRunner(handler=handler), supervisor=_FakeSupervisor())
    state = dut.system.get_boot_state()
    assert state == BootState(
        active_bank="B",
        sequence="22",
        raw_output="slot=B\nsequence=22\n",
    )


def test_upgrade_explicit_http_port_8088_overrides_config_port_and_none_uses_config(tmp_path: Path) -> None:
    fw_path = tmp_path / "fw.img"
    payload = b"port-override-payload"
    fw_path.write_bytes(payload)
    cfg = _make_config(bootstate_cmd="", http_port=9000)

    def make_handler(expected_port: int):
        def handler(cmd: tuple[str, ...]) -> CommandResult:
            if "route" in cmd and "get" in cmd:
                return CommandResult(
                    argv=cmd,
                    returncode=0,
                    stdout="192.168.1.1 dev eth0 src 192.168.1.10\n",
                    stderr="",
                    duration_s=0.0,
                )
            remote = _extract_remote_sh(cmd)
            if "curl" in remote:
                assert f"http://192.168.1.10:{expected_port}/fw.img" in remote
                return CommandResult(argv=cmd, returncode=0, stdout="", stderr="", duration_s=0.0)
            if "stat -c %s" in remote:
                return CommandResult(argv=cmd, returncode=0, stdout=f"{len(payload)}\n", stderr="", duration_s=0.0)
            if "sysupgrade" in remote:
                return CommandResult(argv=cmd, returncode=0, stdout="FLASH_OK\n", stderr="", duration_s=0.0)
            return CommandResult(argv=cmd, returncode=0, stdout="", stderr="", duration_s=0.0)

        return handler

    # Omitting http_port (defaults to None) falls back to cfg.http_port=9000
    default_req = UpgradeRequest(image_path=fw_path, reboot=False)
    assert default_req.http_port is None
    sup_default = _FakeSupervisor()
    dut_default = SshGenericDutAdapter(cfg, runner=FakeCommandRunner(handler=make_handler(9000)), supervisor=sup_default)
    dut_default.system.upgrade_firmware(default_req)
    assert sup_default.spawn_calls[0]["argv"][:4] == ("python3", "-m", "http.server", "9000")
    assert sup_default.wait_calls[0]["port"] == 9000

    # Explicit http_port=8088 overrides cfg.http_port=9000
    sup_override = _FakeSupervisor()
    dut_override = SshGenericDutAdapter(cfg, runner=FakeCommandRunner(handler=make_handler(8088)), supervisor=sup_override)
    dut_override.system.upgrade_firmware(UpgradeRequest(image_path=fw_path, http_port=8088, reboot=False))
    assert sup_override.spawn_calls[0]["argv"][:4] == ("python3", "-m", "http.server", "8088")
    assert sup_override.wait_calls[0]["port"] == 8088


@pytest.mark.parametrize(
    "disconnect_stderr",
    [
        "Connection to 192.168.1.1 closed by remote host.\n",
        "Connection reset by peer\n",
        "packet_write_wait: Connection to 192.168.1.1 port 22: Broken pipe\n",
        "Received disconnect from 192.168.1.1 port 22:11: disconnected by user\n",
    ],
)
def test_reboot_disconnect_markers_proceed_to_recovery_polling(disconnect_stderr: str) -> None:
    cfg = _make_config(bootstate_cmd="")
    clock = [0.0]
    ping_calls = 0

    def handler(cmd: tuple[str, ...]) -> CommandResult:
        nonlocal ping_calls
        if "ping" in cmd:
            ping_calls += 1
            return CommandResult(argv=cmd, returncode=0, stdout="time=1.0 ms\n", stderr="", duration_s=0.0)
        remote = _extract_remote_sh(cmd)
        if "sync; sync; reboot" in remote:
            return CommandResult(argv=cmd, returncode=255, stdout="", stderr=disconnect_stderr, duration_s=0.0)
        if "READY" in remote:
            return CommandResult(argv=cmd, returncode=0, stdout="READY\n", stderr="", duration_s=0.0)
        raise AssertionError(f"Unexpected command: {cmd}")

    dut = SshGenericDutAdapter(
        cfg,
        runner=FakeCommandRunner(handler=handler),
        supervisor=_FakeSupervisor(),
        sleep_fn=lambda s: clock.__setitem__(0, clock[0] + s),
        monotonic_fn=lambda: clock[0],
    )
    dut.system.reboot(wait_ready_s=15.0)
    assert ping_calls >= 1


def test_reboot_non_disconnect_rc_255_still_raises_connectivity_error() -> None:
    cfg = _make_config(bootstate_cmd="")

    def handler(cmd: tuple[str, ...]) -> CommandResult:
        remote = _extract_remote_sh(cmd)
        if "sync; sync; reboot" in remote:
            return CommandResult(
                argv=cmd,
                returncode=255,
                stdout="",
                stderr="Permission denied (publickey).\n",
                duration_s=0.0,
            )
        raise AssertionError(f"Unexpected command: {cmd}")

    dut = SshGenericDutAdapter(cfg, runner=FakeCommandRunner(handler=handler), supervisor=_FakeSupervisor())
    with pytest.raises(DutConnectivityError, match="rebooting"):
        dut.system.reboot(wait_ready_s=15.0)


@pytest.mark.parametrize("bad_timeout", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_timeouts_raise_config_error(tmp_path: Path, bad_timeout: float) -> None:
    fw_path = tmp_path / "fw.img"
    fw_path.write_bytes(b"payload")
    cfg = _make_config(bootstate_cmd="")
    runner = FakeCommandRunner()
    dut = SshGenericDutAdapter(cfg, runner=runner, supervisor=_FakeSupervisor())

    with pytest.raises(ConfigError, match="reboot_timeout_s"):
        dut.system.upgrade_firmware(UpgradeRequest(image_path=fw_path, reboot=True, reboot_timeout_s=bad_timeout))
    with pytest.raises(ConfigError, match="reboot_timeout_s"):
        dut.system.upgrade_firmware(UpgradeRequest(image_path=fw_path, reboot=False, reboot_timeout_s=bad_timeout))
    with pytest.raises(ConfigError, match="timeout_s"):
        dut.system.reboot(wait_ready_s=bad_timeout)
    assert runner.history == []
