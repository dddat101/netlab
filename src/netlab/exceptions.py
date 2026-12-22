"""Domain exception hierarchy for netlab."""

from __future__ import annotations


class NetlabError(Exception):
    """Base exception for all netlab errors."""


class ConfigError(NetlabError):
    """Raised on invalid or unknown configuration values."""


class PrivilegeError(NetlabError):
    """Raised when an operation requires root privileges."""


class SafetyError(NetlabError):
    """Raised when an operation violates host network safety guardrails."""


class CommandError(NetlabError):
    """Raised when an underlying OS or remote command fails."""

    def __init__(
        self,
        argv: tuple[str, ...],
        returncode: int,
        stdout: str = "",
        stderr: str = "",
        message: str | None = None,
    ) -> None:
        self.argv = argv
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        detail = message or f"Command exited with code {returncode}: {' '.join(argv)}"
        if stderr.strip():
            detail = f"{detail}\nstderr: {stderr.strip()}"
        super().__init__(detail)


class CaptureError(NetlabError):
    """Raised when packet capture setup or teardown fails."""


class ManualActionRequiredError(NetlabError):
    """Raised when a manual DUT step is required in a non-interactive session."""


class DutConnectivityError(NetlabError):
    """Raised when a DUT target is unreachable or SSH authentication fails."""


class DutUpgradeError(NetlabError):
    """Raised when a DUT firmware upgrade fails or fails to switch boot banks."""
