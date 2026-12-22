"""Bidirectional UDP iperf3 orchestrator supporting sequential, concurrent, local, and SSH remote execution."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from netlab.config import RemoteConfig, WireRateConfig
from netlab.exceptions import CommandError, ConfigError
from netlab.runner import CommandRunner, NetnsRunner, ProcessSupervisor, SshRunner

from .protocol import udp_payload_for_l2_frame


class Iperf3Runner:
    """Runs bidirectional UDP iperf3 tests with clean server supervision and JSON output retention."""

    def __init__(self, runner: CommandRunner, supervisor: ProcessSupervisor) -> None:
        self._runner = runner
        self._supervisor = supervisor

    def _build_client_argv(
        self,
        *,
        wan_ip: str,
        port: int,
        config: WireRateConfig,
        reverse_from_server: bool,
        remote_dev: str | None,
    ) -> list[str]:
        payload_len = udp_payload_for_l2_frame(config.packet_size)
        argv = [
            "iperf3",
            "-c",
            wan_ip,
            "-p",
            str(port),
            "-u",
            "-b",
            config.bitrate,
            "-l",
            str(payload_len),
            "-t",
            str(config.duration_s),
            "-O",
            str(config.omit_s),
            "-w",
            config.socket_buffer,
        ]
        if remote_dev:
            argv.extend(["--bind-dev", remote_dev])
        if reverse_from_server:
            argv.append("-R")
        argv.append("-J")
        return argv

    def _make_client_runner(
        self,
        *,
        lan_ns: str,
        remote: RemoteConfig | None,
        use_remote: bool,
    ) -> CommandRunner:
        if not use_remote:
            return NetnsRunner(lan_ns, self._runner)
        if remote is None or not remote.host.strip():
            raise ConfigError("Remote mode requires remote.host to be configured")
        return SshRunner(
            host=remote.host,
            user=remote.user,
            port=remote.port,
            key_path=remote.key_path,
            ssh_opts=remote.ssh_opts,
            inner=self._runner,
        )

    def _start_server(self, wan_ns: str, port: int, log_path: Path, job_id: str) -> str:
        self._supervisor.spawn(
            job_id,
            ["iperf3", "-s", "-p", str(port)],
            netns=wan_ns,
            log_path=log_path,
        )
        if not self._supervisor.wait_port_listening(wan_ns, "tcp", port, timeout_s=5.0):
            self._supervisor.stop(job_id, grace_s=1.0)
            raise CommandError(
                ("iperf3", "-s", "-p", str(port)),
                1,
                message=f"iperf3 server in {wan_ns} failed to listen on TCP port {port}",
            )
        return job_id

    def _run_client(
        self,
        client_runner: CommandRunner,
        argv: list[str],
        output_path: Path,
        timeout_s: float,
    ) -> Path:
        res = client_runner.run(argv, check=True, timeout_s=timeout_s)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(res.stdout, encoding="utf-8")
        return output_path

    def run_bidirectional(
        self,
        wan_ns: str,
        wan_ip: str,
        lan_ns: str,
        config: WireRateConfig,
        output_dir: Path,
        *,
        remote: RemoteConfig | None = None,
        use_remote: bool = False,
        remote_dev: str | None = None,
    ) -> tuple[Path, Path]:
        """Run forward (WAN->LAN via -R) and reverse (LAN->WAN) UDP iperf3 streams."""
        output_dir.mkdir(parents=True, exist_ok=True)
        fwd_json = output_dir / "iperf3_forward.json"
        rev_json = output_dir / "iperf3_reverse.json"

        bind_dev = (remote_dev or (remote.lan_dev if remote else "")) if use_remote else None
        client_runner = self._make_client_runner(lan_ns=lan_ns, remote=remote, use_remote=use_remote)
        client_timeout = float(config.duration_s + config.omit_s + 30)

        fwd_argv = self._build_client_argv(
            wan_ip=wan_ip,
            port=config.forward_port,
            config=config,
            reverse_from_server=True,
            remote_dev=bind_dev,
        )
        rev_argv = self._build_client_argv(
            wan_ip=wan_ip,
            port=config.reverse_port,
            config=config,
            reverse_from_server=False,
            remote_dev=bind_dev,
        )

        mode = config.unicast_mode.strip().lower()
        if mode == "concurrent":
            srv_fwd = self._start_server(
                wan_ns,
                config.forward_port,
                output_dir / "iperf3_server_forward.log",
                f"iperf3-srv-fwd-{config.forward_port}",
            )
            srv_rev: str | None = None
            try:
                srv_rev = self._start_server(
                    wan_ns,
                    config.reverse_port,
                    output_dir / "iperf3_server_reverse.log",
                    f"iperf3-srv-rev-{config.reverse_port}",
                )
                with ThreadPoolExecutor(max_workers=2) as pool:
                    fut_fwd = pool.submit(self._run_client, client_runner, fwd_argv, fwd_json, client_timeout)
                    fut_rev = pool.submit(self._run_client, client_runner, rev_argv, rev_json, client_timeout)
                    fut_fwd.result()
                    fut_rev.result()
            finally:
                if srv_rev is not None:
                    self._supervisor.stop(srv_rev, grace_s=2.0)
                self._supervisor.stop(srv_fwd, grace_s=2.0)
            return fwd_json, rev_json

        if mode != "sequential":
            raise ConfigError(f"Unsupported unicast_mode '{config.unicast_mode}'; expected sequential or concurrent")

        # Sequential mode: Forward (WAN -> LAN) then Reverse (LAN -> WAN)
        srv_fwd = self._start_server(
            wan_ns,
            config.forward_port,
            output_dir / "iperf3_server_forward.log",
            f"iperf3-srv-fwd-{config.forward_port}",
        )
        try:
            self._run_client(client_runner, fwd_argv, fwd_json, client_timeout)
        finally:
            self._supervisor.stop(srv_fwd, grace_s=2.0)

        srv_rev = self._start_server(
            wan_ns,
            config.reverse_port,
            output_dir / "iperf3_server_reverse.log",
            f"iperf3-srv-rev-{config.reverse_port}",
        )
        try:
            self._run_client(client_runner, rev_argv, rev_json, client_timeout)
        finally:
            self._supervisor.stop(srv_rev, grace_s=2.0)

        return fwd_json, rev_json
