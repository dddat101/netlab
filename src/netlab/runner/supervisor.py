"""Background process supervision with PID tracking, signal escalation, and readiness polling."""

from __future__ import annotations

import os
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Mapping, Sequence

from netlab.exceptions import CommandError

from .command import CommandRunner, DryRunRunner, NetnsRunner


@dataclass(frozen=True)
class ManagedJob:
    job_id: str
    pid: int
    argv: tuple[str, ...]
    netns: str | None
    pidfile: Path | None
    log_path: Path | None


class ProcessSupervisor:
    """Tracks background child processes and guarantees deterministic cleanup."""

    def __init__(self, runner: CommandRunner, *, state_dir: Path) -> None:
        self._runner = runner
        self._state_dir = state_dir
        self._procs: dict[str, tuple[subprocess.Popen[bytes] | None, ManagedJob, IO[bytes] | None]] = {}

    def __enter__(self) -> ProcessSupervisor:
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self.stop_all()

    def spawn(
        self,
        job_id: str,
        argv: Sequence[str],
        *,
        netns: str | None = None,
        log_path: Path | None = None,
        pidfile: Path | None = None,
        env: Mapping[str, str] | None = None,
    ) -> ManagedJob:
        cmd = (
            ("ip", "netns", "exec", netns, *(str(p) for p in argv))
            if netns
            else tuple(str(p) for p in argv)
        )
        if isinstance(self._runner, DryRunRunner):
            self._runner.run(cmd, check=False)
            job = ManagedJob(
                job_id=job_id,
                pid=0,
                argv=cmd,
                netns=netns,
                pidfile=pidfile,
                log_path=log_path,
            )
            self._procs[job_id] = (None, job, None)
            return job

        log_handle: IO[bytes] | None = None
        stdout_target: int | IO[bytes] = subprocess.DEVNULL
        stderr_target: int | IO[bytes] = subprocess.DEVNULL
        if log_path is not None:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_handle = log_path.open("wb")
            stdout_target = log_handle
            stderr_target = subprocess.STDOUT

        merged_env = None
        if env is not None:
            merged_env = dict(os.environ)
            merged_env.update(env)

        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.DEVNULL,
                stdout=stdout_target,
                stderr=stderr_target,
                env=merged_env,
                start_new_session=True,
            )
        except OSError as exc:
            if log_handle is not None:
                log_handle.close()
            raise CommandError(cmd, 127, stderr=str(exc), message=f"Failed to spawn {cmd[0]}: {exc}") from exc

        if pidfile is not None:
            pidfile.parent.mkdir(parents=True, exist_ok=True)
            pidfile.write_text(f"{proc.pid}\n", encoding="utf-8")

        job = ManagedJob(
            job_id=job_id,
            pid=proc.pid,
            argv=cmd,
            netns=netns,
            pidfile=pidfile,
            log_path=log_path,
        )
        self._procs[job_id] = (proc, job, log_handle)
        return job

    def wait(self, job_id: str, *, timeout_s: float | None = None) -> int:
        entry = self._procs.get(job_id)
        if entry is None:
            raise KeyError(f"Unknown supervised job: {job_id}")
        proc, job, log_handle = entry
        if proc is None:
            return 0
        try:
            return proc.wait(timeout=timeout_s)
        finally:
            if proc.poll() is not None:
                self._cleanup_job_files(job, log_handle)
                self._procs.pop(job_id, None)

    def stop(self, job_id: str, *, grace_s: float = 2.0) -> None:
        entry = self._procs.pop(job_id, None)
        if entry is None:
            return
        proc, job, log_handle = entry
        try:
            if proc is not None and proc.poll() is None:
                self._terminate_process_group(proc.pid, proc=proc, grace_s=grace_s)
                if proc.poll() is None:
                    try:
                        proc.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        pass
        finally:
            self._cleanup_job_files(job, log_handle)

    def stop_all(self, *, grace_s: float = 2.0) -> None:
        for job_id in list(self._procs.keys()):
            self.stop(job_id, grace_s=grace_s)

    def is_job_alive(self, job_id: str, *, settle_s: float = 0.0) -> bool:
        """Return True if a supervised job is still running (reaping exited children)."""
        if isinstance(self._runner, DryRunRunner):
            return True
        entry = self._procs.get(job_id)
        if entry is None:
            return False
        proc, job, log_handle = entry
        if proc is None:
            return True
        deadline = time.monotonic() + max(0.0, settle_s)
        while True:
            if proc.poll() is not None:
                self._cleanup_job_files(job, log_handle)
                self._procs.pop(job_id, None)
                return False
            if time.monotonic() >= deadline:
                return True
            time.sleep(0.02)

    def _cleanup_job_files(self, job: ManagedJob, log_handle: IO[bytes] | None) -> None:
        if log_handle is not None:
            try:
                log_handle.close()
            except OSError:
                pass
        if job.pidfile is not None:
            try:
                job.pidfile.unlink(missing_ok=True)
            except OSError:
                pass

    @staticmethod
    def _is_zombie(pid: int) -> bool:
        stat_path = Path(f"/proc/{pid}/stat")
        try:
            content = stat_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            return False
        rparen = content.rfind(")")
        if rparen == -1:
            return False
        fields = content[rparen + 2 :].split()
        return bool(fields and fields[0] == "Z")

    @staticmethod
    def _terminate_process_group(
        pid: int,
        *,
        proc: subprocess.Popen[bytes] | None = None,
        grace_s: float = 2.0,
    ) -> None:
        try:
            os.killpg(pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except PermissionError:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                return

        deadline = time.monotonic() + max(0.05, grace_s)
        while time.monotonic() < deadline:
            if proc is not None and proc.poll() is not None:
                return
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            if ProcessSupervisor._is_zombie(pid):
                return
            time.sleep(0.02)

        try:
            os.killpg(pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        except PermissionError:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                return

    @staticmethod
    def read_pidfile(pidfile: Path) -> int | None:
        if not pidfile.is_file():
            return None
        try:
            raw = pidfile.read_text(encoding="utf-8").strip()
            pid = int(raw)
            return pid if pid > 0 else None
        except (OSError, ValueError):
            return None

    def is_pidfile_running(self, pidfile: Path) -> bool:
        pid = self.read_pidfile(pidfile)
        if pid is None:
            return False
        for job_id, (proc, job, log_handle) in list(self._procs.items()):
            if proc is not None and proc.pid == pid:
                if proc.poll() is not None:
                    self._cleanup_job_files(job, log_handle)
                    self._procs.pop(job_id, None)
                    return False
                return True
        if self._is_zombie(pid):
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    def stop_pidfile(self, pidfile: Path, *, grace_s: float = 2.0) -> bool:
        if isinstance(self._runner, DryRunRunner):
            self._runner.run(["#stop-pidfile", str(pidfile)], check=False)
            return False
        pid = self.read_pidfile(pidfile)
        stopped = False
        if pid is not None:
            for job_id, (proc, _job, _lh) in list(self._procs.items()):
                if proc is not None and proc.pid == pid:
                    self.stop(job_id, grace_s=grace_s)
                    return True
            try:
                os.kill(pid, signal.SIGTERM)
                stopped = True
            except ProcessLookupError:
                stopped = False
            except PermissionError:
                stopped = False

            if stopped:
                deadline = time.monotonic() + max(0.05, grace_s)
                while time.monotonic() < deadline:
                    if self._is_zombie(pid):
                        break
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        break
                    time.sleep(0.02)
                else:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except OSError:
                        pass
        try:
            pidfile.unlink(missing_ok=True)
        except OSError:
            pass
        return stopped

    def wait_port_listening(
        self,
        netns: str | None,
        proto: str,
        port: int,
        *,
        timeout_s: float = 5.0,
        poll_interval_s: float = 0.1,
    ) -> bool:
        flag = "-ltnH" if proto.lower() == "tcp" else "-lunH"
        cmd = ["ss", flag, f"sport = :{port}"]
        target_runner: CommandRunner = NetnsRunner(netns, self._runner) if netns else self._runner
        if isinstance(self._runner, DryRunRunner):
            target_runner.run(cmd, check=False)
            return True

        deadline = time.monotonic() + max(0.01, timeout_s)
        while True:
            res = target_runner.run(cmd, check=False)
            if res.returncode == 0 and f":{port}" in res.stdout:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(poll_interval_s)
