"""Typed command runners for local host, Linux netns, Remote SSH, dry-run, and tests."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Mapping, Protocol, Sequence

from netlab.exceptions import CommandError


@dataclass(frozen=True)
class CommandResult:
    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    duration_s: float


class CommandRunner(Protocol):
    """Protocol implemented by all synchronous command runners."""

    def format_command(self, argv: Sequence[str]) -> str:
        ...

    def run(
        self,
        argv: Sequence[str],
        *,
        check: bool = True,
        timeout_s: float | None = None,
        env: Mapping[str, str] | None = None,
        input_text: str | None = None,
    ) -> CommandResult:
        ...


class LocalRunner:
    """Executes commands directly on the local host via subprocess."""

    def __init__(
        self,
        *,
        debug: bool = False,
        logger: Callable[[str], None] | None = None,
    ) -> None:
        self._debug = debug
        self._logger = logger or (lambda msg: print(f"[cmd] {msg}", file=sys.stderr))

    def format_command(self, argv: Sequence[str]) -> str:
        return shlex.join(str(part) for part in argv)

    def run(
        self,
        argv: Sequence[str],
        *,
        check: bool = True,
        timeout_s: float | None = None,
        env: Mapping[str, str] | None = None,
        input_text: str | None = None,
    ) -> CommandResult:
        cmd = tuple(str(part) for part in argv)
        if self._debug:
            self._logger(self.format_command(cmd))
        merged_env = None
        if env is not None:
            merged_env = dict(os.environ)
            merged_env.update(env)
        started = time.monotonic()
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                env=merged_env,
                input=input_text,
                check=False,
            )
        except OSError as exc:
            raise CommandError(cmd, 127, stderr=str(exc), message=f"Failed to execute {cmd[0]}: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            out = exc.stdout if isinstance(exc.stdout, str) else ""
            err = exc.stderr if isinstance(exc.stderr, str) else ""
            raise CommandError(
                cmd,
                124,
                stdout=out,
                stderr=err,
                message=f"Command timed out after {timeout_s}s: {self.format_command(cmd)}",
            ) from exc

        duration = time.monotonic() - started
        result = CommandResult(
            argv=cmd,
            returncode=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            duration_s=duration,
        )
        if check and result.returncode != 0:
            raise CommandError(cmd, result.returncode, stdout=result.stdout, stderr=result.stderr)
        return result


class NetnsRunner:
    """Wraps commands with `ip netns exec <namespace>`."""

    def __init__(self, namespace: str, inner: CommandRunner) -> None:
        self.namespace = namespace
        self._inner = inner

    def _wrap(self, argv: Sequence[str]) -> tuple[str, ...]:
        return ("ip", "netns", "exec", self.namespace, *(str(p) for p in argv))

    def format_command(self, argv: Sequence[str]) -> str:
        return self._inner.format_command(self._wrap(argv))

    def run(
        self,
        argv: Sequence[str],
        *,
        check: bool = True,
        timeout_s: float | None = None,
        env: Mapping[str, str] | None = None,
        input_text: str | None = None,
    ) -> CommandResult:
        return self._inner.run(
            self._wrap(argv),
            check=check,
            timeout_s=timeout_s,
            env=env,
            input_text=input_text,
        )


class SshRunner:
    """Executes commands on a remote host via OpenSSH with strict shell quoting."""

    def __init__(
        self,
        host: str,
        user: str,
        *,
        port: int = 22,
        key_path: str = "",
        password: str = "",
        ssh_opts: Sequence[str] = (
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            "-o",
            "StrictHostKeyChecking=accept-new",
        ),
        inner: CommandRunner | None = None,
    ) -> None:
        self.host = host
        self.user = user
        self.port = port
        self.key_path = key_path
        self._password = password
        self.ssh_opts = tuple(ssh_opts)
        self._inner = inner or LocalRunner()

    def _use_password_auth(self) -> bool:
        return bool(self._password) and not bool(self.key_path)

    def build_ssh_argv(self, argv: Sequence[str]) -> tuple[str, ...]:
        if self._use_password_auth():
            filtered_opts: list[str] = []
            idx = 0
            while idx < len(self.ssh_opts):
                tok = self.ssh_opts[idx]
                if tok == "-o" and idx + 1 < len(self.ssh_opts):
                    opt_val = self.ssh_opts[idx + 1]
                    if opt_val.startswith(("BatchMode=", "StrictHostKeyChecking=", "UserKnownHostsFile=")):
                        idx += 2
                        continue
                    filtered_opts.extend([tok, opt_val])
                    idx += 2
                    continue
                filtered_opts.append(tok)
                idx += 1
            cmd: list[str] = [
                "sshpass",
                "-e",
                "ssh",
                *filtered_opts,
                "-o",
                "BatchMode=no",
                "-o",
                "StrictHostKeyChecking=no",
                "-o",
                "UserKnownHostsFile=/dev/null",
                "-o",
                "LogLevel=ERROR",
                "-p",
                str(self.port),
            ]
        else:
            cmd = ["ssh", *self.ssh_opts, "-p", str(self.port)]
            if self.key_path:
                expanded = str(Path(self.key_path).expanduser())
                cmd.extend(["-i", expanded])
        if not argv:
            cmd.append("-T")
        cmd.append(f"{self.user}@{self.host}")
        if argv:
            cmd.append(shlex.join(str(part) for part in argv))
        return tuple(cmd)

    def format_command(self, argv: Sequence[str]) -> str:
        return self._inner.format_command(self.build_ssh_argv(argv))

    def run(
        self,
        argv: Sequence[str],
        *,
        check: bool = True,
        timeout_s: float | None = None,
        env: Mapping[str, str] | None = None,
        input_text: str | None = None,
    ) -> CommandResult:
        merged_env: Mapping[str, str] | None = env
        if self._use_password_auth():
            merged_env = {**(dict(env) if env is not None else {}), "SSHPASS": self._password}
        return self._inner.run(
            self.build_ssh_argv(argv),
            check=check,
            timeout_s=timeout_s,
            env=merged_env,
            input_text=input_text,
        )


class DryRunRunner:
    """Logs commands without invoking OS side effects."""

    def __init__(self, logger: Callable[[str], None] | None = None) -> None:
        self._logger = logger or (lambda msg: print(f"[dry-run] {msg}"))
        self.history: list[tuple[str, ...]] = []

    def format_command(self, argv: Sequence[str]) -> str:
        return shlex.join(str(part) for part in argv)

    def run(
        self,
        argv: Sequence[str],
        *,
        check: bool = True,
        timeout_s: float | None = None,
        env: Mapping[str, str] | None = None,
        input_text: str | None = None,
    ) -> CommandResult:
        cmd = tuple(str(part) for part in argv)
        self.history.append(cmd)
        self._logger(self.format_command(cmd))
        return CommandResult(argv=cmd, returncode=0, stdout="", stderr="", duration_s=0.0)


class FakeCommandRunner:
    """Deterministic in-memory CommandRunner for offline unit tests."""

    def __init__(
        self,
        *,
        responses: Mapping[tuple[str, ...], CommandResult] | None = None,
        handler: Callable[[tuple[str, ...]], CommandResult | None] | None = None,
    ) -> None:
        self._responses = dict(responses or {})
        self._handler = handler
        self.history: list[tuple[str, ...]] = []
        self.env_history: list[dict[str, str] | None] = []

    def format_command(self, argv: Sequence[str]) -> str:
        return shlex.join(str(part) for part in argv)

    def run(
        self,
        argv: Sequence[str],
        *,
        check: bool = True,
        timeout_s: float | None = None,
        env: Mapping[str, str] | None = None,
        input_text: str | None = None,
    ) -> CommandResult:
        cmd = tuple(str(part) for part in argv)
        self.history.append(cmd)
        self.env_history.append(dict(env) if env is not None else None)
        result: CommandResult | None = None
        if self._handler is not None:
            result = self._handler(cmd)
        if result is None:
            result = self._responses.get(
                cmd,
                CommandResult(argv=cmd, returncode=0, stdout="", stderr="", duration_s=0.0),
            )
        if check and result.returncode != 0:
            raise CommandError(cmd, result.returncode, stdout=result.stdout, stderr=result.stderr)
        return result
