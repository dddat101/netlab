"""Adapter registry and factory for multi-platform DUT control."""

from __future__ import annotations

import inspect
from typing import Any, Callable

from netlab.config import DutConfig
from netlab.exceptions import ConfigError
from netlab.runner import CommandRunner, ProcessSupervisor

from ..interface import DutControl
from .manual import ManualDutAdapter
from .noop import NoopDutAdapter
from .ssh_generic import SshGenericDutAdapter

AdapterFactory = Callable[..., DutControl]

_REGISTRY: dict[str, AdapterFactory] = {
    "noop": lambda _cfg: NoopDutAdapter(),
    "manual": lambda _cfg: ManualDutAdapter(),
    "ssh-generic": lambda cfg, *, runner=None, supervisor=None: SshGenericDutAdapter(
        cfg,
        runner=runner,
        supervisor=supervisor,
    ),
}


def register_dut_adapter(platform: str, factory: AdapterFactory) -> None:
    """Register a custom DUT adapter factory by platform name."""
    key = platform.strip().lower()
    if not key:
        raise ConfigError("DUT adapter platform name must not be empty")
    _REGISTRY[key] = factory


def create_dut(
    config: DutConfig,
    *,
    runner: CommandRunner | None = None,
    supervisor: ProcessSupervisor | None = None,
) -> DutControl:
    """Instantiate a DUT adapter from DutConfig."""
    key = config.platform.strip().lower()
    factory = _REGISTRY.get(key)
    if factory is None:
        known = ", ".join(sorted(_REGISTRY))
        raise ConfigError(f"Unknown DUT platform '{config.platform}'. Registered adapters: {known}")

    sig = inspect.signature(factory)
    accepts_kwargs = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    kwargs: dict[str, Any] = {}
    if accepts_kwargs or "runner" in sig.parameters:
        kwargs["runner"] = runner
    if accepts_kwargs or "supervisor" in sig.parameters:
        kwargs["supervisor"] = supervisor
    return factory(config, **kwargs)
