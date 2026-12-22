# Module: traffic-eval
**Source paths:** `src/netlab/traffic src/netlab/eval`
**Last updated:** 2026-12-03
**Overall Status:** `[VERIFIED]`

## 1. Core Execution Flows (Call Graph)
- `[VERIFIED]` **PERF Binary Protocol & Paced UDP Engine** (`pytest tests/unit/test_traffic_and_eval.py -v` -> 5 passed incl. real loopback UDP roundtrip + live `virtual` `TC-WR-02` multicast E2E at `c2fdf6d`):
  - `pack_header()` (`src/netlab/traffic/protocol.py:28`) / `unpack_header()` (`src/netlab/traffic/protocol.py:33`) encode/decode the 20-byte big-endian `!4sIId` header (`PERF_MAGIC`, `stream_id`, `seq`, `timestamp`); `udp_payload_for_l2_frame()` (`src/netlab/traffic/protocol.py:18`) maps 1024B L2 frames -> 982B UDP payload; `spin_sleep_until()` (`src/netlab/traffic/protocol.py:43`) provides sub-ms pacing.
  - `udp_engine.main()` (`src/netlab/traffic/udp_engine.py:391`) dispatches `unicast-recv` (`run_unicast_recv()` at `src/netlab/traffic/udp_engine.py:166`, optional NAT hole-punch via `HANDSHAKE_STREAM_ID`), `unicast-send` (`run_unicast_send()` at `src/netlab/traffic/udp_engine.py:238`, optional `--wait-handshake-port`), `mcast-recv` (`run_mcast_recv()` at `src/netlab/traffic/udp_engine.py:284`), and `mcast-send` (`run_mcast_send()` at `src/netlab/traffic/udp_engine.py:315`, warmup packets + paced burst).
  - `_receive_perf_loop()` (`src/netlab/traffic/udp_engine.py:129`) feeds `MulticastStatsTracker.record()` (`src/netlab/traffic/udp_engine.py:67`), ignoring `WARMUP_STREAM_ID`/`HANDSHAKE_STREAM_ID`, deduplicating by `seq`, counting duplicates and out-of-order packets, and writing atomic JSON via `write_json_atomic()` (`src/netlab/traffic/udp_engine.py:30`).
- `[VERIFIED]` **Virtual Multicast Forwarder** (live `virtual` `TC-WR-02` E2E: 500/500 unique packets, 0% loss at `c2fdf6d`):
  - `mcast_forwarder.main()` (`src/netlab/traffic/mcast_forwarder.py:72`) -> `run_forwarder()` (`src/netlab/traffic/mcast_forwarder.py:13`) joins multicast group on WAN IP and forwards datagrams out LAN IP inside `ns-dut` with clean `SIGTERM`/`SIGINT` handling via `_handle_stop()` (`src/netlab/traffic/mcast_forwarder.py:26`).
- `[VERIFIED]` **Bidirectional `iperf3` Orchestration** (unit-tested for concurrent + remote SSH `--bind-dev`, live-verified in `virtual` `TC-WR-01` E2E at `c2fdf6d`):
  - `Iperf3Runner.run_bidirectional()` (`src/netlab/traffic/iperf3.py:105`) starts `iperf3 -s` in `wan_ns` via `_start_server()` (`src/netlab/traffic/iperf3.py:77`, polling TCP port with `ss`), builds `-u -b <rate> -l <982> -t <dur> -O <omit> -w <buf> [-R] -J` via `_build_client_argv()` (`src/netlab/traffic/iperf3.py:22`), selects `NetnsRunner` or `SshRunner` via `_make_client_runner()` (`src/netlab/traffic/iperf3.py:57`), runs `sequential` or `concurrent` (`ThreadPoolExecutor(max_workers=2)`), and guarantees server teardown in `finally`.
- `[VERIFIED]` **Scorecard Evaluation & Terminal Card** (unit tests + live `virtual` E2E at `c2fdf6d`):
  - `parse_iperf3_udp_json()` (`src/netlab/eval/wire_rate.py:35`) parses `end.sum`, falls back to `end.sum_received`, then time-weighted `intervals` aggregation, and supports `udp_engine` summary JSON seamlessly.
  - `evaluate_unicast_bidirectional()` (`src/netlab/eval/wire_rate.py:144`) enforces `packets > 0`, `lost_percent <= max_loss_pct`, and `throughput_mbps >= min_throughput_ratio * target_mbps` per direction.
  - `evaluate_multicast()` (`src/netlab/eval/wire_rate.py:230`) requires `unique_received >= expected_packets` at `0%` loss while preserving `duplicate_packets` and `out_of_order_packets` in `Scorecard.metrics`.
  - `Scorecard.write_json_atomic()` (`src/netlab/eval/scorecard.py:72`) writes `schema_version=1` JSON (`0o644`, `preserve_sudo_owner`).
  - `render_terminal_card()` (`src/netlab/eval/terminal_card.py:33`) detects TTY/`NO_COLOR` via `_should_use_color()` (`src/netlab/eval/terminal_card.py:18`) and degrades cleanly to plain ASCII when non-TTY.
- `[STATIC]` **Untested Live Paths:** Live remote SSH `--remote` execution and live behind-NAT `--engine python` handshake on hardware DUT are verified by unit tests/source inspection only.

## 2. Data Structures & Memory Ownership
- `class MulticastStatsTracker` (`src/netlab/traffic/udp_engine.py:52`): Single-thread receiver accumulator storing `seen_seqs: set[int]`; returns immutable summary dict via `finalize()` (`src/netlab/traffic/udp_engine.py:93`).
- `class IperfUdpStats` (`src/netlab/eval/wire_rate.py:14`): Frozen parsed metric snapshot.
- `class Verdict` (`src/netlab/eval/scorecard.py:19`): Enum (`PASS`, `FAIL`, `WARN`, `INCONCLUSIVE`, `INVALID`).
- `class CheckItem` (`src/netlab/eval/scorecard.py:28`) & `class Scorecard` (`src/netlab/eval/scorecard.py:48`): Frozen evaluation artifacts (`schema_version=1`).
- `class Iperf3Runner` (`src/netlab/traffic/iperf3.py:15`): Stateless orchestrator borrowing `CommandRunner` and `ProcessSupervisor`.

## 3. Branching Points & Function Pointer Callbacks
- `Iperf3Runner._make_client_runner()` (`src/netlab/traffic/iperf3.py:57`): Branches between local `NetnsRunner` and remote `SshRunner` (`--bind-dev`).
- `Iperf3Runner.run_bidirectional()` (`src/netlab/traffic/iperf3.py:105`): Branches on `unicast_mode` (`sequential` vs `concurrent`).
- `parse_iperf3_udp_json()` (`src/netlab/eval/wire_rate.py:35`): 4-way parser dispatch (`udp_engine` -> `end.sum` -> `end.sum_received` -> `intervals.fallback` -> `empty`).

## 4. Symbol Coordinates
### Public API:
- `pack_header()` (`src/netlab/traffic/protocol.py:28`)
- `unpack_header()` (`src/netlab/traffic/protocol.py:33`)
- `udp_payload_for_l2_frame()` (`src/netlab/traffic/protocol.py:18`)
- `spin_sleep_until()` (`src/netlab/traffic/protocol.py:43`)
- `run_unicast_recv()` (`src/netlab/traffic/udp_engine.py:166`)
- `run_unicast_send()` (`src/netlab/traffic/udp_engine.py:238`)
- `run_mcast_recv()` (`src/netlab/traffic/udp_engine.py:284`)
- `run_mcast_send()` (`src/netlab/traffic/udp_engine.py:315`)
- `run_forwarder()` (`src/netlab/traffic/mcast_forwarder.py:13`)
- `run_bidirectional()` (`src/netlab/traffic/iperf3.py:105`)
- `parse_iperf3_udp_json()` (`src/netlab/eval/wire_rate.py:35`)
- `evaluate_unicast_bidirectional()` (`src/netlab/eval/wire_rate.py:144`)
- `evaluate_multicast()` (`src/netlab/eval/wire_rate.py:230`)
- `write_json_atomic()` (`src/netlab/eval/scorecard.py:72`)
- `render_terminal_card()` (`src/netlab/eval/terminal_card.py:33`)

### Internal / Static:
- `_receive_perf_loop()` (`src/netlab/traffic/udp_engine.py:129`) [internal]
- `_send_paced_packets()` (`src/netlab/traffic/udp_engine.py:194`) [internal]
- `_build_client_argv()` (`src/netlab/traffic/iperf3.py:22`) [internal]
- `_make_client_runner()` (`src/netlab/traffic/iperf3.py:57`) [internal]
- `_start_server()` (`src/netlab/traffic/iperf3.py:77`) [internal]
- `_run_client()` (`src/netlab/traffic/iperf3.py:93`) [internal]
- `_should_use_color()` (`src/netlab/eval/terminal_card.py:18`) [internal]
