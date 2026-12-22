"""Thread-safe stdout/stderr tee logging utilities with ANSI stripping and sudo ownership preservation."""

from __future__ import annotations

import os
import re
import sys
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, TextIO

from netlab.config.models import preserve_sudo_owner

_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def strip_ansi(text: str) -> str:
    """Remove ANSI CSI escape sequences from text before writing to plain log files."""
    return _ANSI_ESCAPE_RE.sub("", text)


class TeeStream:
    """Text stream wrapper that forwards writes to an original stream and a shared log file."""

    def __init__(self, primary: TextIO, log_handle: TextIO, lock: threading.Lock) -> None:
        self._primary = primary
        self._log_handle = log_handle
        self._lock = lock

    @property
    def primary(self) -> TextIO:
        return self._primary

    @property
    def encoding(self) -> str:
        return getattr(self._primary, "encoding", "utf-8") or "utf-8"

    def write(self, data: str) -> int:
        if not data:
            return 0
        with self._lock:
            written = self._primary.write(data)
            if not self._log_handle.closed:
                self._log_handle.write(strip_ansi(data))
                self._log_handle.flush()
            return written

    def writelines(self, lines: Any) -> None:
        for line in lines:
            self.write(line)

    def flush(self) -> None:
        with self._lock:
            self._primary.flush()
            if not self._log_handle.closed:
                self._log_handle.flush()

    def isatty(self) -> bool:
        try:
            return bool(self._primary.isatty())
        except Exception:
            return False

    def fileno(self) -> int:
        return self._primary.fileno()

    def __getattr__(self, name: str) -> Any:
        return getattr(self._primary, name)


class TeeSession:
    """Manages an active stdout/stderr (+ optional extra writer) tee session to a file."""

    def __init__(self, log_path: Path, *, header: str | None = None) -> None:
        self.log_path = log_path
        self._header = header
        self._lock = threading.Lock()
        self._handle: TextIO | None = None
        self._orig_stdout: TextIO | None = None
        self._orig_stderr: TextIO | None = None
        self._stdout_tee: TeeStream | None = None
        self._stderr_tee: TeeStream | None = None

    @property
    def handle(self) -> TextIO:
        assert self._handle is not None
        return self._handle

    @property
    def lock(self) -> threading.Lock:
        return self._lock

    @property
    def orig_stdout(self) -> TextIO | None:
        return self._orig_stdout

    @property
    def stdout_tee(self) -> TeeStream | None:
        return self._stdout_tee

    def start(self) -> Path:
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        preserve_sudo_owner(self.log_path.parent)
        self._handle = self.log_path.open("w", encoding="utf-8", buffering=1)
        try:
            os.chmod(self.log_path, 0o644)
        except OSError:
            pass
        preserve_sudo_owner(self.log_path)

        if self._header is not None:
            self._handle.write(f"{self._header}\n")
            self._handle.flush()

        self._orig_stdout = sys.stdout
        self._orig_stderr = sys.stderr
        self._stdout_tee = TeeStream(self._orig_stdout, self._handle, self._lock)
        self._stderr_tee = TeeStream(self._orig_stderr, self._handle, self._lock)
        sys.stdout = self._stdout_tee
        sys.stderr = self._stderr_tee
        return self.log_path

    def wrap_stream(self, stream: TextIO) -> TeeStream:
        """Return a TeeStream for an auxiliary stream, reusing stdout tee if identical."""
        if stream is self._orig_stdout and self._stdout_tee is not None:
            return self._stdout_tee
        if stream is self._orig_stderr and self._stderr_tee is not None:
            return self._stderr_tee
        return TeeStream(stream, self.handle, self._lock)

    def stop(self) -> None:
        if self._orig_stdout is not None:
            sys.stdout = self._orig_stdout
            self._orig_stdout = None
        if self._orig_stderr is not None:
            sys.stderr = self._orig_stderr
            self._orig_stderr = None
        if self._handle is not None:
            try:
                self._handle.flush()
                self._handle.close()
            except OSError:
                pass
            self._handle = None
        try:
            os.chmod(self.log_path, 0o644)
        except OSError:
            pass
        preserve_sudo_owner(self.log_path)


@contextmanager
def tee_output_to_file(log_path: Path, *, header: str | None = None) -> Iterator[Path]:
    """Context manager that tees sys.stdout and sys.stderr (ANSI-stripped) into log_path."""
    effective_header = (
        header
        if header is not None
        else f"=== netlab log started at {datetime.now(timezone.utc).isoformat()} ==="
    )
    session = TeeSession(log_path, header=effective_header)
    path = session.start()
    try:
        yield path
    finally:
        session.stop()
