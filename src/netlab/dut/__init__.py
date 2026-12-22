"""Multi-platform DUT abstraction package."""

from .adapters import (
    ManualDutAdapter,
    NoopDutAdapter,
    SshGenericDutAdapter,
    create_dut,
    register_dut_adapter,
)
from .capabilities import Capability
from .interface import (
    BaseDutAdapter,
    BootState,
    DiagnosticsFacade,
    DutControl,
    ProbeResult,
    RadioConfig,
    SsidConfig,
    StationInfo,
    SystemFacade,
    UpgradeRequest,
    UpgradeResult,
    WifiFacade,
)
from .transport import DutTransport, NullTransport, SshTransport

__all__ = [
    "BaseDutAdapter",
    "BootState",
    "Capability",
    "DiagnosticsFacade",
    "DutControl",
    "DutTransport",
    "ManualDutAdapter",
    "NoopDutAdapter",
    "NullTransport",
    "ProbeResult",
    "RadioConfig",
    "SshGenericDutAdapter",
    "SshTransport",
    "SsidConfig",
    "StationInfo",
    "SystemFacade",
    "UpgradeRequest",
    "UpgradeResult",
    "WifiFacade",
    "create_dut",
    "register_dut_adapter",
]
