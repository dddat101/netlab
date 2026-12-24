# Wire-Rate Scenarios, Capture & Artifact Schemas

This guide documents the Phase 1 Wire-Rate Forwarding test suite (`tests/scenarios/test_wire_rate.py`), the internal `PERF` binary UDP protocol, multi-point packet capture, and all versioned JSON schemas (`schema_version: 1`).

---

## 1. `TC-WR-01`: Bidirectional Unicast Wire-Rate Forwarding

- **Test function:** `test_tc_wr_01_bidirectional_unicast_wire_rate`
- **Markers:** `@pytest.mark.scenario`, `@pytest.mark.wire_rate`, `@pytest.mark.unicast`
- **Frame geometry:** `packet_size` (default `1024B`) represents the **L2 Ethernet frame size** (excluding 4B FCS). Subtracting 42 bytes of L2/IPv4/UDP overhead (14B Ethernet + 20B IPv4 + 8B UDP) produces a **`982B` UDP payload** (`UDP_PAYLOAD_1024B_L2`).

### Execution Flow

1. Tunes host socket buffers (`sysctl -w net.core.rmem_max=67108864`, `net.core.wmem_max=67108864`).
2. Starts synchronized `tcpdump --immediate-mode` captures on `ns-wan:eth0` and `ns-pc:eth0` (skipping `ns-pc` capture when `--remote` is enabled) with BPF `udp port <forward_port> or udp port <reverse_port>`.
3. Runs bidirectional UDP streams:
   - **`iperf3` engine (`auto` default when installed, or `--engine iperf3`):**
     - Spawns `iperf3 -s` inside `ns-wan` on `forward_port` (`5002`) and `reverse_port` (`5012`), waiting for TCP control-port readiness via `ss -ltnH`.
     - Forward stream (**WAN -> LAN**): client runs with `-u -b <bitrate> -l 982 -t <duration> -O <omit> -w <socket_buffer> -R -J` against `forward_port`.
     - Reverse stream (**LAN -> WAN**): client runs with the same per-direction bitrate without `-R` against `reverse_port`.
     - In `sequential` mode, forward completes before reverse starts. In `concurrent` mode, both streams run simultaneously (`ThreadPoolExecutor(max_workers=2)`), with `--bitrate` applied **per direction**.
     - Under `--remote`, client commands run on `remote.host` via `SshRunner` (`ssh -o BatchMode=yes ...`) with `--bind-dev <remote.lan_dev>`. Phase 1 supports `iperf3` only in remote mode (no remote Python fallback, remote `sysctl`, or remote `tcpdump`).
   - **Pure-Python fallback (`--engine python`):**
     - Uses `python3 -m netlab.traffic.udp_engine`.
     - For the forward (WAN -> LAN) stream, `ns-pc` sends 5 `HANDSHAKE_STREAM_ID` (`0xFFFFFFFF`) NAT hole-punch datagrams to `ns-wan` so `ns-wan` learns the translated NAT peer `(src_ip, src_port)` before transmitting paced UDP frames.
4. Stops captures, parses raw outputs (`iperf3_forward.json` / `iperf3_reverse.json`) with interval-aggregation fallback (time-weighted by `seconds`) if `end.sum` is empty, writes `scorecard.json`, prints the Terminal Card, and asserts the verdict.

### Pass Criteria

Both **forward** and **reverse** directions must satisfy all three checks:
1. `packets > 0`
2. `lost_percent <= max_loss_pct` (default `0.0%`)
3. `throughput_mbps >= min_throughput_ratio * target_mbps` (default ratio `0.85` in `base.yaml`, `0.70` in `virtual.yaml`). This floor prevents a CPU-starved sender achieving `0%` loss at low throughput from falsely passing.

### Example Runs

```bash
# Virtual mode (sequential, 200 Mbps per direction, 3s)
sudo pytest tests/scenarios/test_wire_rate.py -m unicast --profile virtual --bitrate 200M --duration 3 -v -s

# Physical mode (concurrent, 950 Mbps per direction, 10s)
sudo pytest tests/scenarios/test_wire_rate.py -m unicast --profile physical --unicast-mode concurrent --bitrate 950M --duration 10 -v -s

# Remote SSH LAN client mode
sudo pytest tests/scenarios/test_wire_rate.py -m unicast --profile physical --remote --remote-dev eno1 -v -s
```

---

## 2. `TC-WR-02`: IPv4 Multicast Forwarding

- **Test function:** `test_tc_wr_02_multicast_forwarding`
- **Markers:** `@pytest.mark.scenario`, `@pytest.mark.wire_rate`, `@pytest.mark.multicast`

### Internal `PERF` Binary Header (`src/netlab/traffic/protocol.py`)

Used strictly between `netlab`'s own UDP sender and receiver (`udp_engine.py`):

| Offset | Size | Type (Big-Endian `!4sIId`) | Description |
| :---: | :---: | :--- | :--- |
| `0` | 4 B | `4s` | Magic signature `b"PERF"` |
| `4` | 4 B | `I` (`uint32`) | `stream_id` (`0xFFFFFFFF` = NAT handshake, `0xFFFFFFFE` = warmup, `1` = data) |
| `8` | 4 B | `I` (`uint32`) | Monotonic sequence number `seq` (`0 .. N-1`) |
| `12` | 8 B | `d` (`float64`) | Sender high-resolution timestamp (`time.perf_counter()`) |

Total header size is **20 bytes**; the remaining bytes of the `982B` UDP payload are padded with `0x5a`.

### Execution Flow

1. Starts synchronized `tcpdump` captures on `ns-wan:eth0` and `ns-stb:eth0` (`udp port <mcast_port>`).
2. **Virtual mode only:** When `ns-dut` is present in `lab_topology.namespaces`, spawns `python3 -m netlab.traffic.mcast_forwarder` inside `ns-dut` joining `mcast_group` (`239.255.0.1`) on `eth-wan` (`10.10.0.100`) and forwarding datagrams out `br-lan` (`192.168.1.1`).
3. Resolves the live IPv4 address on `ns-stb:eth0` via `ip -j -4 addr show dev eth0` (supporting both static and DHCP-assigned leases in `physical` mode) and spawns `udp_engine mcast-recv` inside `ns-stb`.
4. After a brief IGMP join settle delay, runs `udp_engine mcast-send` inside `ns-wan`, sending `mcast_warmup_packets` (`30`, stream ID `0xFFFFFFFE`) to prime ARP/FDB/IGMP state, followed by `mcast_packets` paced at `mcast_rate_mbps` (measured at L2 frame rate).
5. `MulticastStatsTracker` ignores warmup/handshake frames, deduplicates by `seq`, tracks `duplicate_packets` and `out_of_order_packets`, and writes `multicast_recv.json` atomically.

### Pass Criteria

- `expected_packets > 0` and `unique_received > 0`
- When `max_loss_pct == 0.0` (default): `unique_received >= expected_packets` (`0.0%` loss).
- `duplicate_packets` and `out_of_order_packets` are recorded in `Scorecard.metrics` as informational telemetry.

---

## 3. Multi-Point Packet Capture (`CaptureManager`)

`src/netlab/capture/manager.py` spawns one `tcpdump` instance per `CapturePoint` via `ProcessSupervisor`:

```text
tcpdump --immediate-mode -U -n -s <snaplen> -i <interface> -w <stem>_<point>.pcap [bpf...]
```

- Uses standard **`.pcap`** format (no `dumpcap` / `.pcapng` dependency).
- `--immediate-mode -U` ensures packets flush continuously without buffering loss on short tests.
- Stopping captures sends `SIGTERM` and immediately reaps `tcpdump` once its `.pcap` file closes.
- At session end (unless `--no-capture` or `--dry-run`), `CaptureManager.write_manifest()` atomically writes `artifacts/run_<timestamp>/captures/manifest.json`.

---

## 4. Artifact Directory Layout & JSON Schemas (`schema_version: 1`)

Each live pytest session writes into `artifacts/run_<YYYYMMDDTHHMMSSZ>/`:

```text
artifacts/run_20261202T164853Z/
├── captures/
│   ├── manifest.json
│   ├── tc_wr_01_unicast_wan.pcap
│   ├── tc_wr_01_unicast_lan.pcap
│   ├── tc_wr_02_multicast_wan.pcap
│   └── tc_wr_02_multicast_stb.pcap
├── tc_wr_01/
│   ├── iperf3_forward.json
│   ├── iperf3_reverse.json
│   ├── iperf3_server_forward.log
│   ├── iperf3_server_reverse.log
│   └── scorecard.json
└── tc_wr_02/
    ├── mcast_forwarder.log
    ├── mcast_recv.log
    ├── multicast_recv.json
    ├── multicast_send.json
    └── scorecard.json
```

### 4.1 `state/topology.json`

```json
{
  "schema_version": 1,
  "active": true,
  "mode": "virtual",
  "namespaces": ["ns-wan", "ns-dut", "ns-pc", "ns-stb", "ns-wlan2g", "ns-wlan5g", "ns-wlan6g", "ns-phone1", "ns-phone2"],
  "bridges": ["br-lan"],
  "physical_ifaces": [],
  "created_at": "2026-12-02T16:48:53.123456+00:00"
}
```

### 4.2 `captures/manifest.json`

```json
{
  "schema_version": 1,
  "generated_at": "2026-12-02T16:49:11.633507+00:00",
  "entries": [
    {
      "test_id": "tc_wr_02_multicast",
      "started_at": "2026-12-02T16:49:05.583867+00:00",
      "stopped_at": "2026-12-02T16:49:11.632943+00:00",
      "outcome": "passed",
      "files": {
        "wan": {
          "path": "/.../captures/tc_wr_02_multicast_wan.pcap",
          "netns": "ns-wan",
          "interface": "eth0",
          "bpf": "udp port 5003",
          "snaplen": 96,
          "size_bytes": 59384
        },
        "stb": {
          "path": "/.../captures/tc_wr_02_multicast_stb.pcap",
          "netns": "ns-stb",
          "interface": "eth0",
          "bpf": "udp port 5003",
          "snaplen": 96,
          "size_bytes": 59384
        }
      }
    }
  ]
}
```

### 4.3 `Scorecard` JSON & Verdict Mapping

```json
{
  "schema_version": 1,
  "test_id": "TC-WR-02",
  "title": "IPv4 Multicast Forwarding (1024B L2)",
  "verdict": "PASS",
  "summary": "Multicast: 500/500 unique packets (0.0000% loss, 40.11 Mbps, dup=0, ooo=0)",
  "created_at": "2026-12-02T16:49:11.199402+00:00",
  "checks": [
    {
      "name": "multicast_unique_delivery",
      "passed": true,
      "expected": "500 unique packets (<= 0.0000% loss)",
      "actual": "500/500 unique (0.0000% loss)",
      "severity": "error",
      "detail": ""
    }
  ],
  "metrics": {
    "expected_packets": 500,
    "unique_received": 500,
    "lost_packets": 0,
    "loss_pct": 0.0,
    "duplicate_packets": 0,
    "out_of_order_packets": 0,
    "throughput_mbps": 40.107
  },
  "artifacts": {
    "multicast_recv": "/.../multicast_recv.json",
    "multicast_send": "/.../multicast_send.json",
    "scorecard": "/.../scorecard.json"
  }
}
```

**Verdict-to-`pytest` mapping (`assert_scorecard_verdict`):**
- `Verdict.PASS` -> Test **PASSES**.
- `Verdict.WARN` -> Emits `UserWarning` and **PASSES** by default; **FAILS** when `--strict-warnings` is passed.
- `Verdict.FAIL`, `Verdict.INVALID`, `Verdict.INCONCLUSIVE` -> Test **FAILS** via `pytest.fail()`.
