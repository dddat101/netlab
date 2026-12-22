"""Offline unit tests for CommandRunner hierarchy and ProcessSupervisor."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from netlab.exceptions import CommandError
from netlab.runner import (
    CommandResult,
    DryRunRunner,
    FakeCommandRunner,
    LocalRunner,
    NetnsRunner,
    ProcessSupervisor,
    SshRunner,
)


pytestmark = pytest.mark.unit


def test_netns_and_ssh_runners_wrap_and_quote_safely() -> None:
    fake = FakeCommandRunner()
    NetnsRunner("ns-wan", fake).run(["ip", "-j", "addr", "show"])
    assert fake.history[-1] == ("ip", "netns", "exec", "ns-wan", "ip", "-j", "addr", "show")

    SshRunner("192.168.100.84", "tester", port=2222, key_path="/tmp/k", inner=fake).run(
        ["iperf3", "-c", "10.10.0.1; id"]
    )
    ssh_cmd = fake.history[-1]
    assert ssh_cmd[0] == "ssh"
    assert "-p" in ssh_cmd and "2222" in ssh_cmd
    assert "-i" in ssh_cmd and "/tmp/k" in ssh_cmd
    assert "tester@192.168.100.84" in ssh_cmd
    assert "'10.10.0.1; id'" in ssh_cmd[-1]


def test_ssh_runner_password_uses_sshpass_env_without_exposing_secret_in_argv() -> None:
    fake = FakeCommandRunner()
    secret = "test-only-secret"
    runner = SshRunner("192.0.2.1", "admin", port=22, password=secret, inner=fake)
    runner.run(["echo", "OK"])

    cmd = fake.history[-1]
    assert cmd[:3] == ("sshpass", "-e", "ssh")
    assert secret not in " ".join(cmd)
    assert secret not in runner.format_command(["echo", "OK"])
    assert "BatchMode=yes" not in cmd
    assert "BatchMode=no" in cmd
    assert "StrictHostKeyChecking=no" in cmd
    assert fake.env_history[-1] is not None
    assert fake.env_history[-1]["SSHPASS"] == secret


def test_dry_run_runner_logs_without_executing() -> None:
    logged: list[str] = []
    res = DryRunRunner(logger=logged.append).run(["tc", "qdisc", "replace", "dev", "eth0"])
    assert res.returncode == 0
    assert logged == ["tc qdisc replace dev eth0"]


def test_local_runner_executes_and_raises_command_error_on_failure() -> None:
    runner = LocalRunner()
    ok = runner.run([sys.executable, "-c", "print('hello')"])
    assert ok.returncode == 0
    assert ok.stdout.strip() == "hello"

    with pytest.raises(CommandError) as exc_info:
        runner.run([sys.executable, "-c", "import sys; sys.stderr.write('boom'); sys.exit(7)"])
    assert exc_info.value.returncode == 7
    assert "boom" in exc_info.value.stderr


def test_supervisor_cleans_up_children_on_keyboard_interrupt(tmp_path: Path) -> None:
    runner = LocalRunner()
    pidfile = tmp_path / "sleeper.pid"
    spawned_pid = -1
    with pytest.raises(KeyboardInterrupt):
        with ProcessSupervisor(runner, state_dir=tmp_path) as sup:
            job = sup.spawn(
                "sleeper",
                [sys.executable, "-c", "import time; time.sleep(30)"],
                pidfile=pidfile,
                log_path=tmp_path / "sleeper.log",
            )
            spawned_pid = job.pid
            assert sup.is_pidfile_running(pidfile)
            raise KeyboardInterrupt

    assert spawned_pid > 0
    with pytest.raises(ProcessLookupError):
        os.kill(spawned_pid, 0)
    assert not pidfile.exists()


def test_supervisor_wait_port_listening_polls_ss_until_ready_or_timeout(tmp_path: Path) -> None:
    calls = 0

    def handler(argv: tuple[str, ...]) -> CommandResult:
        nonlocal calls
        calls += 1
        out = "" if calls < 2 else "UNCONN 0 0 10.10.0.1:53 0.0.0.0:*\n"
        return CommandResult(argv=argv, returncode=0, stdout=out, stderr="", duration_s=0.0)

    fake = FakeCommandRunner(handler=handler)
    sup = ProcessSupervisor(fake, state_dir=tmp_path)
    assert sup.wait_port_listening("ns-wan", "udp", 53, timeout_s=1.0, poll_interval_s=0.01) is True
    assert calls == 2
    assert fake.history[0] == ("ip", "netns", "exec", "ns-wan", "ss", "-lunH", "sport = :53")

    always_empty = FakeCommandRunner()
    sup_fail = ProcessSupervisor(always_empty, state_dir=tmp_path)
    assert sup_fail.wait_port_listening("ns-wan", "tcp", 5002, timeout_s=0.05, poll_interval_s=0.01) is False


def test_supervisor_reaps_exited_child_immediately_and_detects_startup_crash(tmp_path: Path) -> None:
    import time

    sup = ProcessSupervisor(LocalRunner(), state_dir=tmp_path)
    pidfile = tmp_path / "crash.pid"
    # Spawn a process that immediately exits with error code 1
    sup.spawn("fast-crash", [sys.executable, "-c", "raise SystemExit(1)"], pidfile=pidfile)
    assert sup.is_job_alive("fast-crash", settle_s=0.3) is False
    assert sup.is_pidfile_running(pidfile) is False

    # Stopping an already-exited or fast-exiting child should NOT sleep the full grace_s
    sup.spawn("quick-exit", [sys.executable, "-c", "import time; time.sleep(0.05)"])
    t0 = time.monotonic()
    sup.stop("quick-exit", grace_s=2.0)
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0


def test_supervisor_dry_run_stop_pidfile_does_not_kill_or_unlink(tmp_path: Path) -> None:
    dry = DryRunRunner(logger=lambda _m: None)
    sup = ProcessSupervisor(dry, state_dir=tmp_path)
    pidfile = tmp_path / "live.pid"
    pidfile.write_text("999999\n", encoding="utf-8")
    assert sup.stop_pidfile(pidfile) is False
    assert pidfile.is_file()
