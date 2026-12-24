# CWMP (TR-069) & GenieACS Troubleshooting Guide

A self-service debugging playbook for diagnosing TR-069 / GenieACS failures across `netlab`'s Docker + NGINX Pure L3 stack (and comparing against native host installs). Work through the layers **bottom-up** so each command rules out one layer in seconds.

Related docs:
- Operational guide: [CWMP Operational Guide](README.md)
- System architecture & packet flow: [CWMP Architecture](architecture.md)

---

## 1. The 5-Layer Triage Ladder

When a CWMP session, RPC, or UI action fails, **do not jump straight to SOAP XML**. Check layers 1 to 5 in order:

```mermaid
flowchart TD
    L1["Layer 1: L2/L3 Connectivity & Routing\n(DUT <-> ns-wan <-> host <-> br-netlab-cwmp)"] --> L2["Layer 2: Firewall & NAT Bypass\n(NETLAB_CWMP_RAW/FWD/NO_NAT/NS_FWD)"]
    L2 --> L3["Layer 3: Reverse Proxy & Listening Ports\n(NGINX 10.20.0.10 vs GenieACS 10.20.0.11)"]
    L3 --> L4["Layer 4: GenieACS Runtime, MongoDB & Limits\n(auth, debug logs, disk, RPC cap)"]
    L4 --> L5["Layer 5: TR-069 / TR-181 Protocol & DUT\n(Inform, Digest, CR, Download, Faults)"]
```

| Layer | Question It Answers | Fast Check |
| :--- | :--- | :--- |
| **1. L2/L3 Routing** | Can packets traverse both directions with real IPs? | `ip netns exec ns-wan ip route`, `ping` |
| **2. Firewall / NAT** | Is Docker dropping or masquerading traffic? | `iptables -S NETLAB_CWMP_FWD`, `iptables -t nat -S NETLAB_CWMP_NO_NAT` |
| **3. Proxy & Ports** | Is NGINX actually listening on the port the DUT called? | `curl -sI` from `ns-wan`, `nginx -t`, `cwmp_error.log` |
| **4. GenieACS / DB** | Are containers healthy, faults clear, auth & limits OK? | `docker ps`, NBI `GET /faults`, `mongosh` `db.config.find()` |
| **5. Protocol / DUT** | What exact HTTP/SOAP message failed and why? | `genieacs-cwmp-access.log`, `genieacs-debug.yaml`, `tcpdump` |

---

## 2. Quick 60-Second Health Check

Run these first whenever something feels broken:

```bash
# 1. Runtime & Pure L3 interconnect state
netlab --profile physical cwmp status --backend genieacs --json
sudo netlab status

# 2. Container health
docker ps --filter name=netlab-genieacs --format "table {{.Names}}\t{{.Status}}\t{{.Ports}}"

# 3. Active faults and queued tasks in GenieACS NBI
curl -s http://127.0.0.1:7557/faults | python3 -m json.tool
curl -s http://127.0.0.1:7557/tasks  | python3 -m json.tool

# 4. Recent CWMP access, proxy errors, and SOAP trace
tail -n 30 logs/cwmp/genieacs/genieacs-cwmp-access.log
tail -n 30 logs/cwmp/nginx/cwmp_error.log
ls -lh logs/cwmp/genieacs/genieacs-debug.yaml logs/cwmp/nginx/cwmp_access.log
```

---

## 3. Layer-by-Layer Commands Cheat Sheet

### Layer 1: Routing & IP Verification

```bash
# Host -> WAN subnet (expect via 100.64.251.2 dev v-cwmp-host)
ip route show 10.10.0.0/24

# ns-wan -> GenieACS core subnet (expect via 100.64.251.1 dev eth-cwmp)
sudo ip netns exec ns-wan ip route show 10.20.0.0/24

# Reach both NGINX proxy (10.20.0.10) and GenieACS directly (10.20.0.11) from ns-wan
sudo ip netns exec ns-wan ping -c 2 10.20.0.10
sudo ip netns exec ns-wan ping -c 2 10.20.0.11

# Check DUT WAN lease and LAN client leases
sudo ip netns exec ns-pc -br addr
```

### Layer 2: Firewall & No-NAT Bypass

```bash
sudo iptables -t raw -S NETLAB_CWMP_RAW
sudo iptables -S NETLAB_CWMP_FWD
sudo iptables -t nat -S NETLAB_CWMP_NO_NAT
sudo ip netns exec ns-wan iptables -S NETLAB_CWMP_NS_FWD
```

What you must see for Pure L3 (zero NAT):
- `NETLAB_CWMP_RAW`: accepts `v-cwmp-host` traffic to `10.20.0.0/24` (bypasses Docker 28+ raw `DROP`).
- `NETLAB_CWMP_FWD`: accepts `v-cwmp-host <-> br-netlab-cwmp`.
- `NETLAB_CWMP_NO_NAT`: accepts `10.20.0.0/24 -> 10.10.0.0/24` on `v-cwmp-host` (prevents Docker `MASQUERADE`).
- `NETLAB_CWMP_NS_FWD`: accepts `eth0 <-> eth-cwmp` inside `ns-wan`.

### Layer 3: NGINX Reverse Proxy & Ports

```bash
# Validate syntax and see every listen port actually loaded
docker exec netlab-genieacs-tls-proxy nginx -t
grep -n "listen " state/cwmp/nginx.conf

# Reload safely without restarting GenieACS or MongoDB
docker exec netlab-genieacs-tls-proxy nginx -s reload

# Probe each endpoint from ns-wan (same vantage as DUT)
for p in 7547 8080 7567 3000 7557; do
  echo "=== port $p ==="
  sudo ip netns exec ns-wan curl -sI --max-time 3 "http://10.20.0.10:$p/" | head -n 2
done
```

### Layer 4: GenieACS DB, Config, Auth & Fault Cleanup

```bash
# Inspect all GenieACS runtime config (cwmp.auth, cwmp.debug, UI config)
docker exec netlab-genieacs-mongo mongosh --quiet genieacs --eval 'printjson(db.config.find().toArray())'

# Toggle SOAP YAML tracing on/off/status
netlab --profile physical cwmp debug status
netlab --profile physical cwmp debug on
netlab --profile physical cwmp debug off

# Clear one fault (URL-encode the colon in "<deviceId>:<channel>")
curl -X DELETE "http://127.0.0.1:7557/faults/<device-id>%3A<task-id>"

# Truncate oversized logs without breaking container file descriptors
netlab --profile physical cwmp logs clean
```

### Layer 5: Packet Capture & RPC Latency

```bash
# Watch CWMP + Connection Request traffic on ns-wan in real time
sudo ip netns exec ns-wan tcpdump -i eth0 -n "port 7547 or port 40443 or port 7567 or port 30005"

# Summarize per-RPC counts and latency from genieacs-debug.yaml
netlab --profile physical cwmp latency

# Count RPC types inside a single time window
awk '/2026-12-21T06:(50:5[6-9]|51:[01])/ && /ACS request/ {
  match($0, /acsRequestName="[^"]+"/); print substr($0, RSTART, RLENGTH)
}' logs/cwmp/genieacs/genieacs-cwmp-access.log | sort | uniq -c
```

> Tip: If `grep` prints `binary file matches` on a log file (for example after log truncation), pass `grep -a` or use Python/awk.

---

## 4. Common Faults & Root-Cause Playbook

| Symptom / Fault Code | Root Cause | How to Confirm | Fix |
| :--- | :--- | :--- | :--- |
| **`too_many_rpcs`** (`Too many RPC requests`) | A task/provision triggered `>= 255` RPCs in one session (commonly `refreshObject` on full `Device.` TR-181 tree). Hardcoded in GenieACS `/opt/genieacs/lib/session.ts:1103`. | Count `ACS request` lines in `genieacs-cwmp-access.log` (expect ~`254-255` `GetParameterValues` + `GetParameterNames`). Check `faults` `provisions` field (`[["refresh","Device"]]`). | Delete the fault and refresh only specific subtrees (`Device.DeviceInfo.`, `Device.ManagementServer.`, `Device.WiFi.`, etc.) or `declare` exact parameters in provisions. |
| **`cwmp.9010`** (`Unable to connect to download server`) | GenieACS built a `Download` URL pointing to `http://<proxy-ip>:7567/...`, while NGINX was not listening on `7567` (or DUT firewall/route blocked it). | Extract `<URL>` from `genieacs-debug.yaml`; run `curl -sI` from `ns-wan` against that exact URL; compare against `grep listen state/cwmp/nginx.conf`. | Ensure `listen @GENIEACS_FS_PORT@;` proxies to `genieacs_fs` in `configs/templates/cwmp/nginx.conf.in` and reload NGINX; verify `200 OK` from `ns-wan`. |
| **HTTP `413 Request Entity Too Large`** on file upload | Uploaded firmware exceeds NGINX `client_max_body_size` (currently `64M` at `http {}` level, `256M` on `:3000`, `:41443`, and `:7567`). | Check `logs/cwmp/nginx/cwmp_error.log` for `client intended to send too large body`. | Raise `client_max_body_size` on the relevant `server {}` block and reload NGINX. |
| **HTTP `504 Gateway Timeout`** / `upstream timed out` | NGINX default `proxy_read_timeout` (60s) expired waiting on GenieACS UI/NBI/CWMP (seen on `GET /status` on `:3000` during heavy load). | Look for `upstream timed out (110: Operation timed out)` in `logs/cwmp/nginx/cwmp_error.log`. | Check GenieACS container CPU/MongoDB load, avoid full-tree `Device.` refreshes, and raise `proxy_read_timeout` only if genuinely needed. |
| **`CPE already in session`** | DUT sent a new `Inform` (e.g., `4 VALUE CHANGE` right after `SetParameterValues`) before GenieACS finished tearing down the prior session (~0.2s gap). | Timestamp in `genieacs-cwmp-access.log`: `204` followed immediately by `Inform` and `[ERROR] CPE already in session`. | Usually self-heals on retry (`RetryCount=1`). If persistent, investigate DUT session-close timing or overlapping `inform` preset writes. |
| **`session_terminated`** | DUT or ACS aborted mid-session (wrong Digest auth, malformed XML, TLS self-signed cert rejection, or oversized TR-181 response truncated by proxy). | Check `genieacs-debug.yaml` for the last HTTP request/response pair before disconnect; inspect `cwmp_access.log` status codes (`401`, `413`, `499`, `502`). | Match `cwmp.auth` in MongoDB with DUT ACS credentials; use HTTP `:7547` if DUT lacks CA cert; verify `client_max_body_size` >= response size. |
| **HTTP `401` loop on Inform** | ACS credentials on DUT do not match `cwmp.auth` in GenieACS MongoDB. | Compare `Authorization: Digest username="..."` in `genieacs-debug.yaml` against `db.config.findOne({_id: "cwmp.auth"})`. | Update `cwmp.auth` via GenieACS UI/MongoDB or update DUT ACS username/password to match. |
| **Connection Request fails (Inform still works)** | Reverse path `10.20.0.11 -> <dut-wan-ip>:<cr-port>` blocked by missing route, Docker NAT, DUT firewall, or wrong CR credentials/URL. | Run `curl -i --digest -u <user>:<pass> <ConnectionRequestURL>` from `ns-wan` and check `NETLAB_CWMP_NO_NAT` + `tcpdump` on `eth0`. | Confirm `NETLAB_CWMP_NO_NAT` is installed (so DUT sees real source `10.20.0.x`), confirm `ConnectionRequestURL` matches DUT WAN IP, and check CR credentials. |
| **LAN clients lose IPv4 after re-running `setup`** | Stale `udhcpc`/`dhclient` survived veth recreation (fixed in `netlab` commit `188ec39`). | Compare PID timestamps in `ps -ef | grep udhcpc` against `state/udhcpc_hook.sh`. | Run `sudo netlab --profile physical dhcp stop && sudo netlab --profile physical dhcp start` (or pull latest `netlab`). |
| **Disk fills up / slow log parsing** | `cwmp.debug = "1"` writes full SOAP XML bodies into `genieacs-debug.yaml` continuously. | `ls -lh logs/cwmp/genieacs/genieacs-debug.yaml` grows into tens/hundreds of MB quickly. | Run `netlab --profile physical cwmp logs clean`, and set `cwmp debug off` during long soak tests. |

---

## 5. Known Config Risks in Current `netlab` Setup

Audit snapshot of `configs/templates/cwmp/nginx.conf.in` and `configs/templates/cwmp/docker-compose.yml.in`:

1. **`proxy_set_header Host $host;` strips the port:** NGINX forwards `Host: 10.20.0.10` instead of `Host: 10.20.0.10:7547`. GenieACS still computes Download URLs using `GENIEACS_FS_PORT` (`7567`), so `:7567` **must** remain proxied on NGINX.
2. **Client upload disk buffering warning on large firmware:** Uploading ~32 MB `.enc.pkgtb` via UI `:3000` still logs a benign NGINX warning (`client request body is buffered to a temporary file`) because `client_body_buffer_size` is `4M`. Response streaming on `@genieacs_fs` (`:41443` and `:7567`) already sets `proxy_buffering off;`.
3. **UI `:3000` default `60s` `proxy_read_timeout`:** `client_max_body_size` is now `256M` on `:3000`, `:41443`, and `:7567`, while UI `:3000` still keeps NGINX's default `60s` `proxy_read_timeout` (can `504` on `/status` under heavy load).
4. **Access log masks real DUT IP behind NGINX:** `genieacs-cwmp-access.log` logs `::ffff:10.20.0.10` (the NGINX IP). Always check `x-real-ip` / `x-forwarded-for` in `genieacs-debug.yaml` or `$remote_addr` in `logs/cwmp/nginx/cwmp_access.log` for the real DUT address.
5. **Unpinned image tag & lab JWT secret:** `docker-compose.yml.in` uses `drumsergio/genieacs:latest` and a static `GENIEACS_UI_JWT_SECRET`. Acceptable for an isolated local lab; pin versions and rotate secrets before any shared deployment.
6. **Port `7567` dual path:** On the host, `127.0.0.1:7567` hits `genieacs` directly (`docker-compose.yml.in` port publish). From `ns-wan`/DUT, `10.20.0.10:7567` hits NGINX and `10.20.0.11:7567` hits `genieacs` directly.

---

## 6. Docker + NGINX vs Installing GenieACS Natively on Host

If you install MongoDB + GenieACS directly on the network host (no Docker, no NGINX):

| Issue | Docker + NGINX (`netlab`) | Native Host (No Proxy) |
| :--- | :---: | :---: |
| Missing proxy port (`cwmp.9010` on `:7567`) | Can happen if proxy misses a port | **Eliminated** (DUT connects directly) |
| NGINX `413` / `504` / temp-file buffering warnings | Possible | **Eliminated** |
| Docker `raw/PREROUTING` drop & `MASQUERADE` (`NO_NAT`) | Must maintain `NETLAB_CWMP_*` chains | **Eliminated** |
| Access log shows proxy IP instead of DUT IP | Yes (use `X-Real-IP`) | **Eliminated** |
| `too_many_rpcs` (255 RPC hard cap) | Happens | **Still happens** (GenieACS code limit) |
| `cwmp.auth` / Digest auth mismatch (`401` loop) | Happens | **Still happens** |
| `CPE already in session` | Happens | **Still happens** |
| `ConnectionRequestURL` routing / firewall / creds | Happens | **Still happens** |
| Self-signed TLS cert trust (`40443`/`41443`) | Handled by NGINX | Needs separate reverse proxy / TLS termination |
| Unbounded `genieacs-debug.yaml` growth | Happens | **Still happens** |
| Host OS dependency / version drift / teardown | Cleanly isolated in Docker volumes | Harder to isolate, upgrade, and reset |

**Rule of thumb:** Keep Docker + NGINX for repeatable lab automation and TLS 1.2 termination; switch to native host only if you want zero proxy/Docker networking overhead for long-lived dedicated lab boxes (and keep the Layer 4-5 checks -- those never go away).

---

## 7. Self-Debug Checklist (Print / Keep Handy)

1. Identify the exact failing layer (Routing / Firewall / Proxy / GenieACS / Protocol).
2. Read the **first** error timestamp in `genieacs-cwmp-access.log` and `cwmp_error.log` (not the last retry).
3. If a URL failed (`cwmp.9010`), test that **exact URL** from `ns-wan` with `curl -sI`.
4. If a session faulted (`too_many_rpcs`, `9003`, `9007`, `401`), inspect `faults.provisions` and count RPCs in that session window before changing anything.
5. Make **one** change, verify with the same command that failed, then clear the old fault and re-run the task.
