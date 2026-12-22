"""Transport layer for communicating with a device under test (DUT)."""

from __future__ import annotations

import shlex
from typing import Protocol, Sequence

from netlab.config import DutConfig
from netlab.exceptions import CommandError, NetlabError
from netlab.runner import CommandResult, CommandRunner, DryRunRunner, NetnsRunner, SshRunner

_START_MARKER = "__NETLAB_START__"
_EXIT_MARKER_PREFIX = "__NETLAB_EXIT__:"
_END_MARKER = "__NETLAB_END__"
_DEFAULT_REMOTE_PATH = "/bin:/sbin:/usr/bin:/usr/sbin:/home/bin:/home/scripts:/opt/scripts:$PATH"


def _is_dry_run(runner: CommandRunner) -> bool:
    current: object = runner
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, DryRunRunner):
            return True
        if isinstance(current, NetnsRunner):
            current = getattr(current, "_inner", None)
        else:
            current = getattr(current, "_inner", None)
    return False


class DutTransport(Protocol):
    """Low-level command execution transport to a DUT."""

    def execute(self, argv: Sequence[str], *, timeout_s: float = 30.0) -> CommandResult: ...

    def close(self) -> None: ...


class NullTransport:
    """No-op transport used when no automated DUT control channel exists."""

    def execute(self, argv: Sequence[str], *, timeout_s: float = 30.0) -> CommandResult:
        raise NetlabError(f"DUT transport is disabled; cannot execute: {' '.join(argv)}")

    def close(self) -> None:
        return None


class SshTransport:
    """SSH transport delegating to netlab's SshRunner (exec or stdin-shell breakout)."""

    def __init__(self, config: DutConfig, runner: CommandRunner) -> None:
        self._config = config
        self._runner = runner
        self._ssh = SshRunner(
            host=config.host,
            user=config.user,
            port=config.port,
            key_path=config.key_path,
            password=config.password,
            inner=runner,
        )

    def _build_stdin_payload(self, argv: Sequence[str]) -> str:
        if len(argv) == 3 and argv[0] == "sh" and argv[1] == "-c":
            raw_script = str(argv[2])
        else:
            raw_script = shlex.join(str(part) for part in argv)

        lines: list[str] = []
        escape_cmd = self._config.shell_escape_cmd.strip()
        if escape_cmd:
            lines.append(escape_cmd)
        lines.append(f"export PATH={_DEFAULT_REMOTE_PATH}")
        lines.append(f'echo "{_START_MARKER}"')
        lines.append(raw_script)
        lines.append("_nl_rc=$?")
        lines.append(f'echo "{_EXIT_MARKER_PREFIX}${{_nl_rc}}"')
        lines.append(f'echo "{_END_MARKER}"')
        lines.append("exit")
        if escape_cmd:
            lines.append("exit")
        return "\n".join(lines) + "\n"

    def _execute_stdin_shell(
        self,
        argv: Sequence[str],
        *,
        timeout_s: float,
    ) -> CommandResult:
        payload = self._build_stdin_payload(argv)
        res = self._ssh.run((), check=True, timeout_s=timeout_s, input_text=payload)
        if _is_dry_run(self._runner):
            return res

        cleaned = res.stdout.replace("\r", "")
        raw_lines = cleaned.splitlines()
        start_idx: int | None = None
        for idx, line in enumerate(raw_lines):
            if line.strip() == _START_MARKER:
                start_idx = idx
                break
        if start_idx is None:
            raise CommandError(
                res.argv,
                65,
                stdout=res.stdout,
                stderr=res.stderr,
                message="DUT stdin-shell response did not contain payload start marker; verify ssh_mode/shell_escape_cmd",
            )

        body_lines: list[str] = []
        remote_rc = 0
        for line in raw_lines[start_idx + 1 :]:
            stripped = line.strip()
            if stripped == _END_MARKER:
                break
            if stripped.startswith(_EXIT_MARKER_PREFIX):
                code_str = stripped[len(_EXIT_MARKER_PREFIX) :].strip()
                if code_str.isdigit():
                    remote_rc = int(code_str)
                continue
            body_lines.append(line)

        extracted_stdout = ("\n".join(body_lines) + "\n") if body_lines else ""
        if remote_rc != 0:
            raise CommandError(
                res.argv,
                remote_rc,
                stdout=extracted_stdout,
                stderr=res.stderr,
            )
        return CommandResult(
            argv=res.argv,
            returncode=0,
            stdout=extracted_stdout,
            stderr=res.stderr,
            duration_s=res.duration_s,
        )

    def execute(self, argv: Sequence[str], *, timeout_s: float = 30.0) -> CommandResult:
        if self._config.ssh_mode == "stdin-shell":
            return self._execute_stdin_shell(argv, timeout_s=timeout_s)
        return self._ssh.run(argv, check=True, timeout_s=timeout_s)

    def close(self) -> None:
        return None
