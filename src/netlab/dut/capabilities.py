"""Capability definitions for multi-platform DUT adapters."""

from __future__ import annotations

from enum import Enum


class Capability(str, Enum):
    """Normalized capabilities that a DUT control adapter may advertise."""

    WIFI_CONFIG = "WIFI_CONFIG"
    BAND_STEERING = "BAND_STEERING"
    QOS_POLICY = "QOS_POLICY"
    DIAGNOSTICS_API = "DIAGNOSTICS_API"
    TELEMETRY_DUMP = "TELEMETRY_DUMP"
    REBOOT = "REBOOT"
    PROBE = "PROBE"
    FIRMWARE_UPGRADE = "FIRMWARE_UPGRADE"
