"""Offline unit tests for `netlab dut` CLI subcommands and JSON error contract."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import netlab.cli.main as cli_main
from netlab.config import DutConfig
from netlab.dut import BootState, ProbeResult, UpgradeRequest, UpgradeResult
from netlab.exceptions import (
    ConfigError,
    DutConnectivityError,
    DutUpgradeError,
    NetlabError,
)
from netlab.runner import CommandRunner, DryRunRunner, ProcessSupervisor

pytestmark = pytest.mark.unit


class _FakeSystemFacade:
    def __init__(
        self,
        *,
        probe_result: ProbeResult | None = None,
        boot_state: BootState | None = None,
        telemetry: dict[str, Any] | None = None,
        upgrade_result: UpgradeResult | None = None,
        error: Exception | None = None,
    ) -> None:
        self._probe_result = probe_result or ProbeResult(
            reachable=True,
            rtt_ms=1.25,
            hostname="dut-lab",
            os_name="Generic Linux",
            uname="Linux dut-lab 6.1",
            tools_available=("curl", "ip"),
            tools_missing=(),
        )
        self._boot_state = boot_state or BootState(
            active_bank="bank_a",
            sequence="10",
            raw_output="active=bank_a seq=10",
        )
        self._telemetry = telemetry if telemetry is not None else {
            "uptime": "up 10 min",
            "meminfo": {"MemTotal": "512000 kB"},
            "links": ["eth0 UP"],
        }
        self._upgrade_result = upgrade_result or UpgradeResult(
            image_name="fw.bin",
            image_bytes=4096,
            pre_boot=BootState(active_bank="bank_a", sequence="10"),
            post_boot=BootState(active_bank="bank_b", sequence="11"),
            bank_switched=True,
            rebooted=True,
            reboot_recovery_s=24.5,
        )
        self._error = error
        self.upgrade_requests: list[UpgradeRequest] = []

    def probe(self) -> ProbeResult:
        if self._error is not None:
            raise self._error
        return self._probe_result

    def get_boot_state(self) -> BootState:
        if self._error is not None:
            raise self._error
        return self._boot_state

    def collect_telemetry(self) -> dict[str, Any]:
        if self._error is not None:
            raise self._error
        return dict(self._telemetry)

    def upgrade_firmware(self, request: UpgradeRequest) -> UpgradeResult:
        self.upgrade_requests.append(request)
        if self._error is not None:
            raise self._error
        return self._upgrade_result


def _make_fake_dut(system: _FakeSystemFacade) -> SimpleNamespace:
    return SimpleNamespace(platform="ssh-generic", system=system)


def test_dut_probe_json_success_emits_schema_v1_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    captured_calls: list[tuple[DutConfig, CommandRunner | None, ProcessSupervisor | None]] = []
    fake_system = _FakeSystemFacade()

    def fake_create_dut(
        config: DutConfig,
        *,
        runner: CommandRunner | None = None,
        supervisor: ProcessSupervisor | None = None,
    ) -> SimpleNamespace:
        captured_calls.append((config, runner, supervisor))
        return _make_fake_dut(fake_system)

    monkeypatch.setattr(cli_main, "create_dut", fake_create_dut, raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    rc = cli_main.main(
        ["--profile", "virtual", "--work-dir", str(tmp_path), "dut", "probe", "--json"]
    )
    captured = capsys.readouterr()

    assert rc == 0
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["schema_version"] == 1
    assert payload["ok"] is True
    assert payload["probe"]["reachable"] is True
    assert payload["probe"]["hostname"] == "dut-lab"
    assert payload["boot_state"]["active_bank"] == "bank_a"
    assert payload["boot_state"]["sequence"] == "10"
    assert len(captured_calls) == 1
    assert isinstance(captured_calls[0][2], ProcessSupervisor)


def test_dut_status_json_success_emits_telemetry_and_boot_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fake_system = _FakeSystemFacade(
        telemetry={"uptime": "123.45 67.89", "meminfo": {"MemFree": "256000 kB"}, "links": []},
        boot_state=BootState(active_bank="bank_b", sequence="42"),
    )
    monkeypatch.setattr(
        cli_main,
        "create_dut",
        lambda config, *, runner=None, supervisor=None: _make_fake_dut(fake_system),
        raising=False,
    )
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    rc = cli_main.main(
        ["--profile", "virtual", "--work-dir", str(tmp_path), "dut", "status", "--json"]
    )
    captured = capsys.readouterr()

    assert rc == 0
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["schema_version"] == 1
    assert payload["ok"] is True
    assert payload["telemetry"]["uptime"] == "123.45 67.89"
    assert payload["telemetry"]["meminfo"] == {"MemFree": "256000 kB"}
    assert payload["boot_state"]["active_bank"] == "bank_b"
    assert payload["boot_state"]["sequence"] == "42"


def test_dut_upgrade_json_success_forwards_flags_and_emits_upgrade_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fw_path = tmp_path / "firmware.bin"
    fw_path.write_bytes(b"fw-bytes")
    seen_configs: list[DutConfig] = []
    fake_system = _FakeSystemFacade()

    def fake_create_dut(
        config: DutConfig,
        *,
        runner: CommandRunner | None = None,
        supervisor: ProcessSupervisor | None = None,
    ) -> SimpleNamespace:
        seen_configs.append(config)
        return _make_fake_dut(fake_system)

    monkeypatch.setattr(cli_main, "create_dut", fake_create_dut, raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setenv("NETLAB_DUT__NETNS", "ns-pc")
    monkeypatch.setenv("NETLAB_DUT__HTTP_PORT", "8123")

    rc = cli_main.main(
        [
            "--profile",
            "virtual",
            "--work-dir",
            str(tmp_path),
            "dut",
            "upgrade",
            str(fw_path),
            "--host-net",
            "--port",
            "9099",
            "--no-reboot",
            "--allow-same-bank",
            "--timeout",
            "42.5",
            "--json",
        ]
    )
    captured = capsys.readouterr()

    assert rc == 0
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["schema_version"] == 1
    assert payload["ok"] is True
    assert payload["upgrade"]["image_name"] == "fw.bin"
    assert payload["upgrade"]["bank_switched"] is True

    assert len(seen_configs) == 1
    assert seen_configs[0].netns == ""
    assert len(fake_system.upgrade_requests) == 1
    req = fake_system.upgrade_requests[0]
    assert req.image_path == fw_path
    assert req.http_port == 9099
    assert req.reboot is False
    assert req.allow_same_bank is True
    assert req.reboot_timeout_s == pytest.approx(42.5)
    assert req.netns is None

    # Default --port falls back to cfg.dut.http_port and reboot defaults to True.
    rc_default = cli_main.main(
        [
            "--profile",
            "virtual",
            "--work-dir",
            str(tmp_path),
            "dut",
            "upgrade",
            str(fw_path),
            "--host-net",
            "--json",
        ]
    )
    assert rc_default == 0
    _ = capsys.readouterr()
    req_default = fake_system.upgrade_requests[1]
    assert req_default.http_port == 8123
    assert req_default.reboot is True
    assert req_default.allow_same_bank is False


def test_dut_netns_requires_root_unless_dry_run_and_host_net_allows_non_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen_calls: list[tuple[DutConfig, CommandRunner | None]] = []
    fake_system = _FakeSystemFacade()

    def fake_create_dut(
        config: DutConfig,
        *,
        runner: CommandRunner | None = None,
        supervisor: ProcessSupervisor | None = None,
    ) -> SimpleNamespace:
        seen_calls.append((config, runner))
        return _make_fake_dut(fake_system)

    monkeypatch.setattr(cli_main, "create_dut", fake_create_dut, raising=False)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    # 1. Non-root with --netns ns-pc --json fails fast with exit 2 and privilege error JSON.
    rc_nonroot_netns = cli_main.main(
        [
            "--profile",
            "virtual",
            "--work-dir",
            str(tmp_path),
            "dut",
            "probe",
            "--netns",
            "ns-pc",
            "--json",
        ]
    )
    cap1 = capsys.readouterr()
    assert rc_nonroot_netns == 2
    assert cap1.err == ""
    err_doc = json.loads(cap1.out)
    assert err_doc["schema_version"] == 1
    assert err_doc["ok"] is False
    assert err_doc["error"]["kind"] == "privilege"
    assert len(seen_calls) == 0

    # 2. --host-net --json overrides configured netns and succeeds non-root.
    monkeypatch.setenv("NETLAB_DUT__NETNS", "ns-pc")
    rc_host_net = cli_main.main(
        [
            "--profile",
            "virtual",
            "--work-dir",
            str(tmp_path),
            "dut",
            "probe",
            "--host-net",
            "--json",
        ]
    )
    cap2 = capsys.readouterr()
    assert rc_host_net == 0
    assert cap2.err == ""
    assert json.loads(cap2.out)["ok"] is True
    assert seen_calls[-1][0].netns == ""

    # 3. --netns ns-pc --dry-run --json succeeds non-root and uses DryRunRunner.
    rc_dry_run = cli_main.main(
        [
            "--profile",
            "virtual",
            "--work-dir",
            str(tmp_path),
            "dut",
            "probe",
            "--netns",
            "ns-pc",
            "--dry-run",
            "--json",
        ]
    )
    cap3 = capsys.readouterr()
    assert rc_dry_run == 0
    assert cap3.err == ""
    assert json.loads(cap3.out)["ok"] is True
    assert seen_calls[-1][0].netns == "ns-pc"
    assert isinstance(seen_calls[-1][1], DryRunRunner)

    # 4. Root with --netns ns-pc --json succeeds.
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    rc_root = cli_main.main(
        [
            "--profile",
            "virtual",
            "--work-dir",
            str(tmp_path),
            "dut",
            "probe",
            "--netns",
            "ns-pc",
            "--json",
        ]
    )
    cap4 = capsys.readouterr()
    assert rc_root == 0
    assert cap4.err == ""
    assert json.loads(cap4.out)["ok"] is True
    assert seen_calls[-1][0].netns == "ns-pc"


def test_dut_json_error_mapping_for_config_connectivity_and_upgrade_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 1000)

    # 1. ConfigError during load_lab_config still emits structured JSON on stdout with empty stderr.
    rc_bad_profile = cli_main.main(
        ["--profile", "nonexistent_profile", "dut", "probe", "--json"]
    )
    cap_profile = capsys.readouterr()
    assert rc_bad_profile == 2
    assert cap_profile.err == ""
    doc_profile = json.loads(cap_profile.out)
    assert doc_profile["schema_version"] == 1
    assert doc_profile["ok"] is False
    assert doc_profile["error"]["kind"] == "config"
    assert doc_profile["error"]["message"]

    # 2. Adapter-level errors map cleanly to semantic exit codes and kinds.
    cases: list[tuple[NetlabError, int, str]] = [
        (ConfigError("bad dut setting"), 2, "config"),
        (DutConnectivityError("ssh timed out"), 4, "connectivity"),
        (DutUpgradeError("flash checksum mismatch"), 1, "execution"),
        (NetlabError("unexpected dut failure"), 1, "execution"),
    ]
    for exc, expected_rc, expected_kind in cases:
        fake_system = _FakeSystemFacade(error=exc)
        monkeypatch.setattr(
            cli_main,
            "create_dut",
            lambda config, *, runner=None, supervisor=None, sys_facade=fake_system: _make_fake_dut(sys_facade),
            raising=False,
        )
        rc = cli_main.main(
            ["--profile", "virtual", "--work-dir", str(tmp_path), "dut", "probe", "--json"]
        )
        cap = capsys.readouterr()
        assert rc == expected_rc
        assert cap.err == ""
        doc = json.loads(cap.out)
        assert doc["schema_version"] == 1
        assert doc["ok"] is False
        assert doc["error"]["kind"] == expected_kind
        assert str(exc) in doc["error"]["message"]

    # 3. Without --json, errors print to stderr and return the semantic exit code.
    fake_conn_err = _FakeSystemFacade(error=DutConnectivityError("unreachable"))
    monkeypatch.setattr(
        cli_main,
        "create_dut",
        lambda config, *, runner=None, supervisor=None: _make_fake_dut(fake_conn_err),
        raising=False,
    )
    rc_text = cli_main.main(
        ["--profile", "virtual", "--work-dir", str(tmp_path), "dut", "probe"]
    )
    cap_text = capsys.readouterr()
    assert rc_text == 4
    assert cap_text.out == ""
    assert "unreachable" in cap_text.err


def test_dut_ssh_generic_dry_run_json_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setenv("NETLAB_DUT__PLATFORM", "ssh-generic")
    monkeypatch.setenv("NETLAB_DUT__NETNS", "ns-pc")
    monkeypatch.setenv("NETLAB_DUT__FLASH_CMD_TEMPLATE", "sysupgrade {remote_image}")

    rc_probe = cli_main.main(
        [
            "--profile",
            "virtual",
            "--work-dir",
            str(tmp_path),
            "dut",
            "probe",
            "--dry-run",
            "--json",
        ]
    )
    cap_probe = capsys.readouterr()
    assert rc_probe == 0
    assert cap_probe.err == ""
    probe_doc = json.loads(cap_probe.out)
    assert probe_doc["schema_version"] == 1
    assert probe_doc["ok"] is True
    assert probe_doc["probe"]["reachable"] is True
    assert probe_doc["probe"]["os_name"] == "dry-run"

    fw_path = tmp_path / "dry-fw.bin"
    rc_up = cli_main.main(
        [
            "--profile",
            "virtual",
            "--work-dir",
            str(tmp_path),
            "dut",
            "upgrade",
            str(fw_path),
            "--dry-run",
            "--json",
        ]
    )
    cap_up = capsys.readouterr()
    assert rc_up == 0
    assert cap_up.err == ""
    up_doc = json.loads(cap_up.out)
    assert up_doc["schema_version"] == 1
    assert up_doc["ok"] is True
    assert up_doc["upgrade"]["image_name"] == "dry-fw.bin"


def test_dut_upgrade_cli_port_8088_overrides_config_http_port_9000_and_rejects_nonfinite_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fw_path = tmp_path / "fw.bin"
    fw_path.write_bytes(b"fw-bytes")
    histories: list[list[tuple[str, ...]]] = []

    class _SpyDryRunRunner(DryRunRunner):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            histories.append(self.history)

    monkeypatch.setattr(cli_main, "DryRunRunner", _SpyDryRunRunner)
    monkeypatch.setattr(os, "geteuid", lambda: 1000)
    monkeypatch.setenv("NETLAB_DUT__PLATFORM", "ssh-generic")
    monkeypatch.setenv("NETLAB_DUT__HTTP_PORT", "9000")
    monkeypatch.setenv("NETLAB_DUT__FLASH_CMD_TEMPLATE", "sysupgrade {remote_image}")

    # Explicit --port 8088 overrides dut.http_port=9000 end-to-end.
    rc_override = cli_main.main(
        [
            "--profile",
            "virtual",
            "--work-dir",
            str(tmp_path),
            "dut",
            "upgrade",
            str(fw_path),
            "--host-net",
            "--no-reboot",
            "--port",
            "8088",
            "--dry-run",
            "--json",
        ]
    )
    cap_override = capsys.readouterr()
    assert rc_override == 0
    assert cap_override.err == ""
    assert json.loads(cap_override.out)["ok"] is True
    assert any("http.server 8088" in " ".join(cmd) for cmd in histories[-1])
    assert any(":8088/fw.bin" in " ".join(cmd) for cmd in histories[-1])

    # Omitting --port uses dut.http_port=9000.
    rc_default = cli_main.main(
        [
            "--profile",
            "virtual",
            "--work-dir",
            str(tmp_path),
            "dut",
            "upgrade",
            str(fw_path),
            "--host-net",
            "--no-reboot",
            "--dry-run",
            "--json",
        ]
    )
    cap_default = capsys.readouterr()
    assert rc_default == 0
    assert cap_default.err == ""
    assert json.loads(cap_default.out)["ok"] is True
    assert any("http.server 9000" in " ".join(cmd) for cmd in histories[-1])
    assert any(":9000/fw.bin" in " ".join(cmd) for cmd in histories[-1])

    # Non-finite --timeout (nan/inf) fails cleanly with ConfigError JSON exit code 2.
    for bad_timeout in ("nan", "inf", "-inf"):
        rc_bad = cli_main.main(
            [
                "--profile",
                "virtual",
                "--work-dir",
                str(tmp_path),
                "dut",
                "upgrade",
                str(fw_path),
                "--host-net",
                f"--timeout={bad_timeout}",
                "--dry-run",
                "--json",
            ]
        )
        cap_bad = capsys.readouterr()
        assert rc_bad == 2
        assert cap_bad.err == ""
        doc_bad = json.loads(cap_bad.out)
        assert doc_bad["ok"] is False
        assert doc_bad["error"]["kind"] == "config"

