"""Interactive manual DUT adapter with strict non-TTY safety guard."""

from __future__ import annotations

import sys
from typing import Any, Callable

from netlab.exceptions import ManualActionRequiredError

from ..capabilities import Capability
from ..interface import (
    BaseDutAdapter,
    BootState,
    ProbeResult,
    RadioConfig,
    SsidConfig,
    StationInfo,
    UpgradeRequest,
    UpgradeResult,
)


def _default_is_tty() -> bool:
    try:
        return bool(sys.stdin.isatty())
    except Exception:
        return False


class _ManualWifiFacade:
    def __init__(self, adapter: ManualDutAdapter) -> None:
        self._adapter = adapter

    def configure_radio(self, config: RadioConfig) -> None:
        self._adapter.prompt_operator(
            f"Configure DUT radio: band={config.band}, channel={config.channel}, "
            f"width_mhz={config.width_mhz}, enabled={config.enabled}"
        )

    def configure_ssid(self, config: SsidConfig) -> None:
        self._adapter.prompt_operator(
            f"Configure DUT SSID: band={config.band}, ssid={config.ssid}, "
            f"security={config.security}, hidden={config.hidden}, enabled={config.enabled}"
        )

    def list_stations(self) -> list[StationInfo]:
        self._adapter.prompt_operator("Confirm DUT associated stations have been inspected")
        return []


class _ManualSystemFacade:
    def __init__(self, adapter: ManualDutAdapter) -> None:
        self._adapter = adapter

    def reboot(self, *, wait_ready_s: float = 0.0) -> None:
        self._adapter.prompt_operator(
            f"Reboot DUT manually and wait until ready (suggested wait={wait_ready_s:.0f}s)"
        )

    def collect_telemetry(self) -> dict[str, Any]:
        note = self._adapter.prompt_operator("Collect DUT telemetry manually (optional note)")
        return {"manual_note": note}

    def probe(self) -> ProbeResult:
        self._adapter.prompt_operator("Verify DUT reachability and probe status manually")
        return ProbeResult(reachable=True, hostname="manual", os_name="manual")

    def get_boot_state(self) -> BootState:
        note = self._adapter.prompt_operator("Inspect DUT boot bank and sequence manually (optional note)")
        return BootState(active_bank="unknown", sequence="unknown", raw_output=note)

    def upgrade_firmware(self, request: UpgradeRequest) -> UpgradeResult:
        self._adapter.prompt_operator(
            f"Upgrade DUT firmware manually using {request.image_path} (reboot={request.reboot})"
        )
        return UpgradeResult(
            image_name=request.image_path.name,
            image_bytes=0,
            rebooted=request.reboot,
        )


class _ManualDiagnosticsFacade:
    def __init__(self, adapter: ManualDutAdapter) -> None:
        self._adapter = adapter

    def run_ping(self, target: str, *, count: int = 4) -> dict[str, Any]:
        note = self._adapter.prompt_operator(f"Run ping diagnostic on DUT to {target} (count={count})")
        return {"manual_note": note, "target": target}

    def run_traceroute(self, target: str) -> dict[str, Any]:
        note = self._adapter.prompt_operator(f"Run traceroute diagnostic on DUT to {target}")
        return {"manual_note": note, "target": target}

    def run_dns_lookup(self, hostname: str) -> dict[str, Any]:
        note = self._adapter.prompt_operator(f"Run DNS lookup diagnostic on DUT for {hostname}")
        return {"manual_note": note, "hostname": hostname}


class ManualDutAdapter(BaseDutAdapter):
    """Operator-assisted DUT adapter that blocks cleanly in non-interactive runs."""

    platform = "manual"
    capabilities = frozenset(Capability)

    def __init__(
        self,
        *,
        input_fn: Callable[[str], str] = input,
        is_tty_fn: Callable[[], bool] = _default_is_tty,
    ) -> None:
        self._input_fn = input_fn
        self._is_tty_fn = is_tty_fn
        self.wifi = _ManualWifiFacade(self)
        self.system = _ManualSystemFacade(self)
        self.diagnostics = _ManualDiagnosticsFacade(self)

    def prompt_operator(self, instruction: str) -> str:
        if not self._is_tty_fn():
            raise ManualActionRequiredError(
                f"Manual DUT action required in non-TTY session: {instruction}"
            )
        return self._input_fn(f"[MANUAL DUT ACTION] {instruction} -- Press Enter when done: ")
