"""Vendor-neutral DUT control protocols and normalized data models."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from netlab.exceptions import NetlabError

from .capabilities import Capability


@dataclass(frozen=True)
class StationInfo:
    mac: str
    band: str
    rssi_dbm: int | None = None
    tx_rate_mbps: float | None = None
    rx_rate_mbps: float | None = None


@dataclass(frozen=True)
class RadioConfig:
    band: str
    channel: int
    width_mhz: int = 80
    tx_power_pct: int | None = None
    enabled: bool = True


@dataclass(frozen=True)
class SsidConfig:
    band: str
    ssid: str
    security: str = "wpa2-psk"
    passphrase: str = ""
    hidden: bool = False
    enabled: bool = True


@dataclass(frozen=True)
class ProbeResult:
    reachable: bool
    rtt_ms: float | None = None
    hostname: str = ""
    os_name: str = ""
    uname: str = ""
    tools_available: tuple[str, ...] = ()
    tools_missing: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "reachable": self.reachable,
            "rtt_ms": self.rtt_ms,
            "hostname": self.hostname,
            "os_name": self.os_name,
            "uname": self.uname,
            "tools_available": list(self.tools_available),
            "tools_missing": list(self.tools_missing),
        }


@dataclass(frozen=True)
class BootState:
    active_bank: str
    sequence: str
    raw_output: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_bank": self.active_bank,
            "sequence": self.sequence,
            "raw_output": self.raw_output,
        }


@dataclass(frozen=True)
class UpgradeRequest:
    image_path: Path
    http_port: int | None = None
    reboot: bool = True
    reboot_timeout_s: float = 180.0
    netns: str | None = None
    allow_same_bank: bool = False


@dataclass(frozen=True)
class UpgradeResult:
    image_name: str
    image_bytes: int
    pre_boot: BootState | None = None
    post_boot: BootState | None = None
    bank_switched: bool | None = None
    rebooted: bool = False
    reboot_recovery_s: float | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "image_name": self.image_name,
            "image_bytes": self.image_bytes,
            "pre_boot": self.pre_boot.to_dict() if self.pre_boot is not None else None,
            "post_boot": self.post_boot.to_dict() if self.post_boot is not None else None,
            "bank_switched": self.bank_switched,
            "rebooted": self.rebooted,
            "reboot_recovery_s": self.reboot_recovery_s,
        }


class WifiFacade(Protocol):
    def configure_radio(self, config: RadioConfig) -> None: ...

    def configure_ssid(self, config: SsidConfig) -> None: ...

    def list_stations(self) -> list[StationInfo]: ...


class SystemFacade(Protocol):
    def reboot(self, *, wait_ready_s: float = 0.0) -> None: ...

    def collect_telemetry(self) -> dict[str, Any]: ...

    def probe(self) -> ProbeResult: ...

    def get_boot_state(self) -> BootState: ...

    def upgrade_firmware(self, request: UpgradeRequest) -> UpgradeResult: ...


class DiagnosticsFacade(Protocol):
    def run_ping(self, target: str, *, count: int = 4) -> dict[str, Any]: ...

    def run_traceroute(self, target: str) -> dict[str, Any]: ...

    def run_dns_lookup(self, hostname: str) -> dict[str, Any]: ...


class DutControl(Protocol):
    """Top-level vendor-neutral interface consumed by scenarios."""

    platform: str
    capabilities: frozenset[Capability]
    wifi: WifiFacade
    system: SystemFacade
    diagnostics: DiagnosticsFacade

    def supports(self, capability: Capability) -> bool: ...

    def require(self, capability: Capability) -> None: ...


class BaseDutAdapter:
    """Shared capability-checking helper for concrete DUT adapters."""

    platform: str = "unknown"
    capabilities: frozenset[Capability] = frozenset()

    def supports(self, capability: Capability) -> bool:
        return capability in self.capabilities

    def require(self, capability: Capability) -> None:
        if not self.supports(capability):
            raise NetlabError(
                f"DUT adapter '{self.platform}' does not support required capability {capability.value}"
            )
