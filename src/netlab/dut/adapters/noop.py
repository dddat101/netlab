"""No-op DUT adapter for unmanaged or virtual topologies."""

from __future__ import annotations

from typing import Any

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


class _NoopWifiFacade:
    def __init__(self, adapter: NoopDutAdapter) -> None:
        self._adapter = adapter

    def configure_radio(self, config: RadioConfig) -> None:
        self._adapter.require(Capability.WIFI_CONFIG)

    def configure_ssid(self, config: SsidConfig) -> None:
        self._adapter.require(Capability.WIFI_CONFIG)

    def list_stations(self) -> list[StationInfo]:
        self._adapter.require(Capability.TELEMETRY_DUMP)
        return []


class _NoopSystemFacade:
    def __init__(self, adapter: NoopDutAdapter) -> None:
        self._adapter = adapter

    def reboot(self, *, wait_ready_s: float = 0.0) -> None:
        self._adapter.require(Capability.REBOOT)

    def collect_telemetry(self) -> dict[str, Any]:
        self._adapter.require(Capability.TELEMETRY_DUMP)
        return {}

    def probe(self) -> ProbeResult:
        self._adapter.require(Capability.PROBE)
        return ProbeResult(reachable=False)

    def get_boot_state(self) -> BootState:
        self._adapter.require(Capability.PROBE)
        return BootState(active_bank="unknown", sequence="unknown")

    def upgrade_firmware(self, request: UpgradeRequest) -> UpgradeResult:
        self._adapter.require(Capability.FIRMWARE_UPGRADE)
        return UpgradeResult(image_name=request.image_path.name, image_bytes=0)


class _NoopDiagnosticsFacade:
    def __init__(self, adapter: NoopDutAdapter) -> None:
        self._adapter = adapter

    def run_ping(self, target: str, *, count: int = 4) -> dict[str, Any]:
        self._adapter.require(Capability.DIAGNOSTICS_API)
        return {}

    def run_traceroute(self, target: str) -> dict[str, Any]:
        self._adapter.require(Capability.DIAGNOSTICS_API)
        return {}

    def run_dns_lookup(self, hostname: str) -> dict[str, Any]:
        self._adapter.require(Capability.DIAGNOSTICS_API)
        return {}


class NoopDutAdapter(BaseDutAdapter):
    """Adapter advertising zero automated capabilities."""

    platform = "noop"
    capabilities = frozenset()

    def __init__(self) -> None:
        self.wifi = _NoopWifiFacade(self)
        self.system = _NoopSystemFacade(self)
        self.diagnostics = _NoopDiagnosticsFacade(self)
