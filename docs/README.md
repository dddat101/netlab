# netlab Documentation

This directory organizes `netlab` documentation by purpose and subsystem so new guides, verification suites, and subsystems can be added without cluttering the root directory.

## Directory Structure

```text
docs/
├── README.md                  # Documentation hub and layout conventions (this file)
├── architecture/              # System design, layers, and Linux network engineering
│   ├── overview.md            # Package layout, topology modes, IP plan, safety & lifecycle
│   └── topology-engineering.md # Deep dive: veth/bridge/IPv6 RA isolation, NAT, Pure L3, rollback
├── reference/                 # Lookup references
│   ├── configuration.md       # 5-layer precedence, YAML sections, env vars, IPv6 WAN modes
│   └── cli.md                 # netlab CLI subcommands, pytest flags, markers, fixtures
├── guides/                    # Operational & contributor guides
│   └── developer-guide.md     # Custom DUT adapters, adding scenarios, offline unit tests
├── scenarios/                 # Automated verification suites
│   └── wire-rate.md           # TC-WR-01/02 methodology, PERF protocol, capture, JSON schemas
├── subsystems/                # Deep-dive docs for self-contained multi-doc subsystems
│   └── cwmp/
│       ├── README.md          # CWMP (TR-069) operational & verification guide
│       ├── architecture.md    # 4-plane CWMP architecture & Pure L3 packet flow
│       └── troubleshooting.md # Bottom-up CWMP/GenieACS/NGINX/Docker debugging playbook
└── superpowers/               # Historical design specs and implementation plans (archived)
    ├── specs/
    └── plans/
```

## Quick Navigation

### Architecture & Design
- [Architecture Overview](architecture/overview.md) -- Layered package architecture, `virtual`/`physical`/`coex` modes, IP plan, CLI vs `pytest` ownership, and safety guardrails.
- [Topology Engineering](architecture/topology-engineering.md) -- Full multi-plane topology diagrams, Linux primitives (`netns`, `veth`, bridges, `tc` TBF), IPv6 RA leak prevention, double-NAT vs pure L3 firewalls, and troubleshooting playbook.

### Reference
- [Configuration Reference](reference/configuration.md) -- 5-layer merge precedence, profiles, all YAML sections, `NETLAB_*` environment variables, and IPv6 WAN modes.
- [CLI & Pytest Reference](reference/cli.md) -- Complete reference for `netlab` subcommands, `pytest` flags, markers, fixtures, and exit semantics.

### Verification Scenarios
- [Wire-Rate Scenarios](scenarios/wire-rate.md) -- `TC-WR-01` & `TC-WR-02` methodology, `PERF` 20-byte UDP protocol, `.pcap` capture, and `schema_version: 1` JSON schemas.

### Subsystems
- **CWMP (TR-069):** [Operational Guide](subsystems/cwmp/README.md) | [Architecture](subsystems/cwmp/architecture.md) | [Troubleshooting](subsystems/cwmp/troubleshooting.md)

### Guides
- [Developer & Troubleshooting Guide](guides/developer-guide.md) -- Writing custom DUT adapters, adding test scenarios, offline unit testing patterns, and general diagnostics.

## Conventions for Adding New Docs

- **New test suite** (e.g., URL filtering, VoIP, IPv6 compliance): add `docs/scenarios/<suite>.md` and link it under *Verification Scenarios* above.
- **New multi-doc subsystem** (e.g., Wi-Fi, QoS, SNMP): create `docs/subsystems/<name>/` with `README.md` as entry point, plus `architecture.md` and `troubleshooting.md` as needed.
- **New lookup reference** (e.g., error codes, artifact schemas): add `docs/reference/<topic>.md`.
- **New how-to or contributor guide**: add `docs/guides/<topic>.md`.
- **New architectural deep-dive**: add `docs/architecture/<topic>.md`.
- **Style & safety**: write docs in ASCII-safe English, use relative Markdown links inside `docs/`, and never include vendor names, credentials, or host-specific hardware identifiers.
- **Historical specs/plans**: keep archived design specs and plans in `docs/superpowers/` without rewriting their historical paths.
