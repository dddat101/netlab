"""Offline unit tests for multi-platform DUT abstraction (Noop and Manual adapters)."""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path

import pytest

from netlab.config import DutConfig, load_lab_config
from netlab.dut import (
    BootState,
    Capability,
    ManualDutAdapter,
    NoopDutAdapter,
    ProbeResult,
    RadioConfig,
    SsidConfig,
    UpgradeRequest,
    UpgradeResult,
    create_dut,
)
from netlab.exceptions import (
    ConfigError,
    DutConnectivityError,
    DutUpgradeError,
    ManualActionRequiredError,
    NetlabError,
)


pytestmark = pytest.mark.unit


def test_noop_adapter_reports_no_capabilities_and_fails_require() -> None:
    dut = create_dut(DutConfig(platform="noop"))
    assert isinstance(dut, NoopDutAdapter)
    assert dut.platform == "noop"
    assert not dut.supports(Capability.WIFI_CONFIG)
    with pytest.raises(NetlabError, match="WIFI_CONFIG"):
        dut.require(Capability.WIFI_CONFIG)


def test_manual_adapter_guards_non_tty_and_prompts_in_tty() -> None:
    non_tty = ManualDutAdapter(is_tty_fn=lambda: False)
    assert non_tty.supports(Capability.WIFI_CONFIG)
    with pytest.raises(ManualActionRequiredError):
        non_tty.wifi.configure_radio(RadioConfig(band="5g", channel=36, width_mhz=80))

    prompts: list[str] = []
    tty_dut = ManualDutAdapter(input_fn=lambda p: prompts.append(p) or "", is_tty_fn=lambda: True)
    tty_dut.wifi.configure_radio(RadioConfig(band="5g", channel=36, width_mhz=80))
    tty_dut.wifi.configure_ssid(SsidConfig(band="5g", ssid="NETLAB_5G", security="wpa3-sae"))
    assert len(prompts) == 2
    assert "channel=36" in prompts[0]
    assert "NETLAB_5G" in prompts[1]


def test_create_dut_rejects_unknown_platform() -> None:
    with pytest.raises(ConfigError, match="unknown"):
        create_dut(DutConfig(platform="unknown_vendor"))


def test_dut_exceptions_inherit_from_netlab_error() -> None:
    assert issubclass(DutConnectivityError, NetlabError)
    assert issubclass(DutUpgradeError, NetlabError)


def test_dut_models_are_frozen_and_serialize_to_json() -> None:
    probe = ProbeResult(
        reachable=True,
        rtt_ms=1.25,
        hostname="gw-dut",
        os_name="Linux",
        uname="Linux gw-dut 6.1.0",
        tools_available=("curl", "ip"),
        tools_missing=("ss",),
    )
    pre = BootState(active_bank="A", sequence="10", raw_output="bank=A seq=10")
    post = BootState(active_bank="B", sequence="11")
    req = UpgradeRequest(image_path=Path("/tmp/fw.img"))
    res = UpgradeResult(
        image_name="fw.img",
        image_bytes=1024,
        pre_boot=pre,
        post_boot=post,
        bank_switched=True,
        rebooted=True,
        reboot_recovery_s=42.5,
    )

    with pytest.raises(dataclasses.FrozenInstanceError):
        probe.reachable = False  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        pre.active_bank = "B"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        req.reboot = False  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        res.rebooted = False  # type: ignore[misc]

    probe_dict = probe.to_dict()
    assert probe_dict["tools_available"] == ["curl", "ip"]
    assert probe_dict["tools_missing"] == ["ss"]
    assert json.loads(json.dumps(probe_dict)) == probe_dict

    res_dict = res.to_dict()
    assert res_dict["pre_boot"] == {"active_bank": "A", "sequence": "10", "raw_output": "bank=A seq=10"}
    assert res_dict["post_boot"] == {"active_bank": "B", "sequence": "11", "raw_output": ""}
    assert json.loads(json.dumps(res_dict)) == res_dict

    no_boot = UpgradeResult(
        image_name="fw.img",
        image_bytes=512,
        pre_boot=None,
        post_boot=None,
        bank_switched=None,
        rebooted=False,
        reboot_recovery_s=None,
    )
    assert no_boot.to_dict()["pre_boot"] is None
    assert no_boot.to_dict()["post_boot"] is None


def test_noop_adapter_rejects_probe_and_firmware_upgrade(tmp_path: Path) -> None:
    dut = create_dut(DutConfig(platform="noop"))
    assert not dut.supports(Capability.PROBE)
    assert not dut.supports(Capability.FIRMWARE_UPGRADE)
    with pytest.raises(NetlabError, match="PROBE"):
        dut.system.probe()
    with pytest.raises(NetlabError, match="PROBE"):
        dut.system.get_boot_state()
    with pytest.raises(NetlabError, match="FIRMWARE_UPGRADE"):
        dut.system.upgrade_firmware(UpgradeRequest(image_path=tmp_path / "fw.img"))


def test_manual_adapter_guards_non_tty_on_probe_and_upgrade(tmp_path: Path) -> None:
    dut = ManualDutAdapter(is_tty_fn=lambda: False)
    assert dut.supports(Capability.PROBE)
    assert dut.supports(Capability.FIRMWARE_UPGRADE)
    with pytest.raises(ManualActionRequiredError):
        dut.system.probe()
    with pytest.raises(ManualActionRequiredError):
        dut.system.get_boot_state()
    with pytest.raises(ManualActionRequiredError):
        dut.system.upgrade_firmware(UpgradeRequest(image_path=tmp_path / "fw.img"))

    prompts: list[str] = []
    tty_dut = ManualDutAdapter(input_fn=lambda p: prompts.append(p) or "ok", is_tty_fn=lambda: True)
    probe_res = tty_dut.system.probe()
    boot_res = tty_dut.system.get_boot_state()
    upg_res = tty_dut.system.upgrade_firmware(UpgradeRequest(image_path=tmp_path / "fw.img", reboot=False))
    assert len(prompts) == 3
    assert isinstance(probe_res, ProbeResult)
    assert isinstance(boot_res, BootState)
    assert isinstance(upg_res, UpgradeResult)
    assert upg_res.image_name == "fw.img"
    assert upg_res.rebooted is False


def test_dut_config_accepts_new_optional_fields_via_loader(tmp_path: Path) -> None:
    cfg = load_lab_config(
        "virtual",
        work_dir=tmp_path,
        cli_overrides={"dut.netns": "ns-pc", "dut.http_port": 8099},
    )
    assert cfg.dut.netns == "ns-pc"
    assert cfg.dut.http_port == 8099
    assert cfg.dut.remote_tmp_dir == "/var/tmp"
    assert cfg.dut.probe_tools == ("curl", "ip", "ss", "ping")
    assert cfg.dut.flash_success_markers == ()
    assert "{remote_image}" in cfg.dut.download_cmd_template
    assert cfg.dut.image_prepare_cmd == ""
    assert cfg.dut.ssh_mode == "exec"
    assert cfg.dut.shell_escape_cmd == "sh"

    with pytest.raises(ConfigError, match="ssh_mode"):
        load_lab_config("virtual", work_dir=tmp_path, cli_overrides={"dut.ssh_mode": "invalid"})


def test_ssh_transport_stdin_shell_mode_extracts_payload_and_exit_code() -> None:
    from netlab.dut.transport import SshTransport
    from netlab.exceptions import CommandError
    from netlab.runner import CommandResult, DryRunRunner, FakeCommandRunner

    captured_inputs: list[str | None] = []

    class _InputCapturingFake(FakeCommandRunner):
        def run(self, argv, *, check=True, timeout_s=None, env=None, input_text=None):
            captured_inputs.append(input_text)
            return super().run(argv, check=check, timeout_s=timeout_s, env=env, input_text=input_text)

    cfg = DutConfig(
        platform="ssh-generic",
        host="192.0.2.1",
        user="admin",
        password="secret",
        ssh_mode="stdin-shell",
        shell_escape_cmd="sh",
    )

    fake_ok = _InputCapturingFake(
        handler=lambda cmd: CommandResult(
            argv=cmd,
            returncode=0,
            stdout=(
                " > sh\r\n"
                "__NETLAB_START__\r\n"
                "AUTH:OK\r\n"
                "HOSTNAME:gw-dut\r\n"
                "__NETLAB_EXIT__:0\r\n"
                "__NETLAB_END__\r\n"
                " > Bye\r\n"
            ),
            stderr="",
            duration_s=0.0,
        )
    )
    res = SshTransport(cfg, fake_ok).execute(["sh", "-c", "printf 'AUTH:OK\\n'"])
    assert res.stdout == "AUTH:OK\nHOSTNAME:gw-dut\n"
    assert "-T" in fake_ok.history[-1]
    assert fake_ok.history[-1][-1] == "admin@192.0.2.1"
    assert captured_inputs[-1] is not None and "printf 'AUTH:OK\\n'" in captured_inputs[-1]

    fake_fail = _InputCapturingFake(
        handler=lambda cmd: CommandResult(
            argv=cmd,
            returncode=0,
            stdout=" > sh\n__NETLAB_START__\nmissing tool\n__NETLAB_EXIT__:127\n__NETLAB_END__\n",
            stderr="",
            duration_s=0.0,
        )
    )
    with pytest.raises(CommandError) as exc_info:
        SshTransport(cfg, fake_fail).execute(["sh", "-c", "no_such_tool"])
    assert exc_info.value.returncode == 127
    assert "missing tool" in exc_info.value.stdout

    fake_bad_shell = _InputCapturingFake(
        handler=lambda cmd: CommandResult(
            argv=cmd,
            returncode=0,
            stdout=" > unknown command\n",
            stderr="",
            duration_s=0.0,
        )
    )
    with pytest.raises(CommandError) as bad_exc:
        SshTransport(cfg, fake_bad_shell).execute(["sh", "-c", "echo hi"])
    assert bad_exc.value.returncode == 65

    dry_res = SshTransport(cfg, DryRunRunner(logger=lambda _m: None)).execute(["sh", "-c", "echo hi"])
    assert dry_res.returncode == 0
