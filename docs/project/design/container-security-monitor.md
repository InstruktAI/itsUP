---
description: 'The host-process monitor that detects compromised containers by correlating outbound TCP connections against DNS history — its three run modes, the iptables-LOG + journalctl + dnsmasq-honeypot detection pipeline, blacklist/whitelist enforcement, optional OpenSnitch cross-reference, and the threat-actor report.'
---

# Container Security Monitor — Design

## Purpose

The monitor detects a compromised container that connects outbound to a
**hardcoded IP** — an IP it never resolved through DNS, the signature of malware
talking to C2 infrastructure. The premise: legitimate services resolve a domain
before connecting, so a container's outbound TCP destination should always have
prior DNS history. A destination with no DNS history is flagged as a hardcoded IP
and (in blocking modes) dropped.

It runs as a **host Python process**, not a container (itsUP's own code is never
containerized). The entry point is `bin/monitor.py`, which constructs
`monitor.core.ContainerMonitor` and calls `.run()`. It requires root
(`os.geteuid() != 0` exits) because it reads kernel logs and writes iptables
rules. `monitor/README.md`, `docs/operations/monitoring.md`, and `docs/security.md`
record the incident history that motivated it.

## Inputs/Outputs

**Inputs**

- **dnsmasq honeypot logs** — `docker logs -f dns-honeypot`, parsed for
  `reply|cached <domain> is <ipv4>` lines to build the IP→domains DNS cache
  (`monitor/core.py:monitor_honeypot`, regex at `core.py:472`). IPv6 (`::`) is
  skipped.
- **Kernel TCP connection logs** — `journalctl -kf` lines prefixed
  `[CONTAINER-TCP]`, parsed for `SRC/DST/SPT/DPT`
  (`core.py:monitor_direct_connections`, pattern at `core.py:514`). These exist
  because the monitor inserts an iptables LOG rule (below).
- **Docker** — `docker ps` / `docker inspect` for container IP→name mapping
  (`core.py:update_container_mapping`) and `docker events` for live
  start/stop updates (`core.py:monitor_docker_events`).
- **Persistent DNS registry** — `data/dns-registry.json`, loaded on startup so
  DNS history survives restarts; bootstrapped from 48h of honeypot logs on first
  run (`core.py:_load_dns_registry`, `DNS_CACHE_WINDOW_HOURS = 48` in
  `monitor/constants.py:30`).
- **IP lists** — the operator's whitelist `data/whitelist/whitelist-outbound-ips.txt`,
  the curated known-good list `data/whitelist/known-good-ips.txt`, and the blacklist
  `data/blacklist/blacklist-outbound-ips.txt`, one IPv4 per line with optional
  `# comment` (`monitor/constants.py`; `monitor.lists.IPList`). The known-good
  list is the one file under `data/` that git tracks, so an update replaces it.
  It holds IPs every installation trusts, such as public DNS resolvers, which
  never have a forward lookup of their own and would otherwise always count as
  hardcoded. The monitor only reads it, and local entries belong in the
  operator's whitelist. OpenSnitch's whitelist rule reads the whole
  `data/whitelist/` directory, so it sees both files.
- **OpenSnitch DB** (optional, `--use-opensnitch`) —
  `/var/lib/opensnitch/opensnitch.sqlite3`, **SELECT-only** (`monitor/opensnitch.py`).

**Outputs**

- **Blacklist file** — detected hardcoded IPs appended
  (`core.py:add_to_blacklist`).
- **iptables chain `ITSUP-EGRESS`** — owned by the monitor
  (`MONITOR_CHAIN` in `constants.py`). `DOCKER-USER` jumps to it for traffic
  entering from every Docker bridge interface (`docker0` and `br-+`,
  `CONTAINER_INTERFACES`), so containers are covered whatever address pool the
  Docker daemon gave their networks (`iptables.py:ensure_monitor_chain`). Its
  first rule logs NEW outbound TCP, the source of the `[CONTAINER-TCP]` kernel
  lines. In blocking mode a DROP rule per blacklisted IP follows it
  (`iptables.py:add_drop_rule`), so a blocked attempt is still logged and
  reported. Setting up the chain removes the rules older versions put straight
  into `DOCKER-USER`, which matched only `172.0.0.0/8`.
- **Restart watermark** — `logs/monitor.log` (`constants.py:17`): a `[<ts>]
  Started` marker the entry point appends on each start and
  `core.py:_get_last_processed_timestamp` reads back to resume connection
  processing. It is application state, not a log. The daemon's diagnostics go to
  its stdout, which the supervisor captures.
- **Threat-actor CSV** — `reports/potential_threat_actors.csv`, produced by the
  separate `bin/analyze_threats.py` (reverse-DNS, RDAP whois, optional AbuseIPDB
  enrichment of blacklist IPs), invoked via `itsup monitor report`.

**Governing code**

- Orchestration & detection: `monitor/core.py:ContainerMonitor`.
- iptables: `monitor/iptables.py:IptablesManager`.
- OpenSnitch reads: `monitor/opensnitch.py:OpenSnitchIntegration`.
- Entry / cleanup / clear-iptables: `bin/monitor.py`.
- CLI: `commands/monitor.py` (`itsup monitor start|stop|logs|cleanup|clear-iptables|report`).
- Constants: `monitor/constants.py`.

## Invariants

1. **No DNS history ⇒ hardcoded IP.** A non-private destination IP absent from
   the DNS cache is treated as malware-indicative and handled
   (`core.py:check_direct_connections`, `core.py:_handle_hardcoded_ip_detection`).
2. **Whitelist outranks blacklist.** An IP on either whitelist file is never
   blacklisted (`core.py:add_to_blacklist`). A whitelisted IP is removed from
   the blacklist and its DROP rule is lifted when its list file changes, and
   for all whitelisted IPs at every start, so an IP added by an update is
   released too (`core.py:release_whitelisted`, `core.py:check_list_updates`,
   `core.py:run`).
3. **Private IPs are never flagged.** RFC-1918, loopback, and link-local
   destinations are skipped before detection (`core.py:is_private_ip`,
   `monitor_direct_connections` private-IP guard, `constants.py:PRIVATE_IP_RANGES`).
4. **Blocking is mode-gated and follows the blacklist.** A start in blocking
   mode adds a DROP rule for every blacklisted IP, because iptables rules do not
   survive a reboot. A start in report-only mode lifts the monitor's DROP rules.
   Report-only still detects, blacklists (in-file), and logs
   (`core.py:run`, `core.py:add_to_blacklist` final guard).
5. **iptables rules persist past monitor exit.** Shutdown leaves the chain, its
   DROP and LOG rules, and the jumps to it in place; removal is explicit via
   `itsup monitor clear-iptables` (`core.py:_cleanup_and_exit`,
   `bin/monitor.py:clear_iptables_rules`).
6. **DNS history is trusted indefinitely within the registry.** Once an IP has
   any cached domain it is treated as legitimate; there is no expiry
   (`core.py` DNS cache; `_load_dns_registry` re-seeds it on restart).
7. **A 3-second grace period precedes each connection check** so DNS logs can
   arrive first; age is measured from the kernel-log event timestamp, not stream
   arrival (`CONNECTION_GRACE_PERIOD = 3.0` in `constants.py:32`;
   `core.py:check_direct_connections`).
8. **OpenSnitch access is read-only and confined to one rule.** Queries SELECT
   only rows of the reverse-DNS deny rule, under any name listed in
   `OPENSNITCH_ARPA_DENY_RULES` (`monitor/constants.py`): the repository's
   `0-deny-arpa-53` and the host-installed `0-deny-always-arpa-53`, since the DB
   keeps whichever name recorded a block. The DB is never written
   (`monitor/opensnitch.py`). See `project/itsup/policy/opensnitch-database`.

## Primary flows

### Run modes

Selected by flags on `bin/monitor.py` / `itsup monitor start`
(`bin/monitor.py:main`, `commands/monitor.py:start`).

The monitor runs as a supervised daemon unit, so `itsup monitor start` does not
spawn it: it writes the requested flags into the host-local `.itsup-monitor.env`
file at the install root as `MONITOR_FLAGS=<flags>` and restarts the unit, which
reads that file at start. `itsup monitor stop` stops the unit. Restart rather
than start is what makes the command mean "running with *these* flags" — a start
against an already-running unit would keep the previous mode. With the file
absent the unit starts with no flags, i.e. in protection mode. `itsup run` keeps
the file the operator last wrote and writes the no-flags default only when it is
absent (`lib/supervisor.py:ensure_monitor_flags`), so a reboot does not change
the mode. `--cleanup`,
`--clear-iptables` and `report` stay direct one-shot invocations; they are not
the daemon. Supervision is Linux-only, matching the monitor's own root and
`iptables` requirements, so `itsup monitor start|stop` refuse on macOS with a
named reason and `itsup run` skips the monitor step there.

- **Report-only** (`--report-only`) — detect, blacklist in-file, log; **no**
  iptables DROP, and existing DROP rules are lifted at start.
- **Protection** (default, no flags) — detect plus iptables DROP rules for every
  blacklisted IP. This is the mode `itsup run` uses unless the operator chose
  report-only.
- **OpenSnitch cross-reference** (`--use-opensnitch`) — adds a thread that reads
  OpenSnitch's reverse-DNS deny blocks and annotates blacklist entries as
  `CONFIRMED by OpenSnitch` or `needs review`; composes with either mode above.
  Requires the DB to exist or startup exits (`bin/monitor.py:241`).

`--skip-sync` runs memory-only (no file I/O). `--cleanup` and `--clear-iptables`
are one-shot subcommands that run and exit.

### Detection pipeline (real-time)

```mermaid
flowchart TD
    A[container outbound TCP] --> B[LOG rule in ITSUP-EGRESS<br/>via DOCKER-USER bridge jumps]
    B --> C["journalctl -kf parses [CONTAINER-TCP]"]
    C --> D{src port a server port<br/>or dst private?}
    D -- yes --> X[ignore]
    D -- no --> E[queue with event timestamp]
    E --> F{age >= 3s grace?}
    F -- no --> E
    F -- yes --> G{dst in blacklist?}
    G -- yes --> R[report compromise]
    G -- no --> H{dst in whitelist?}
    H -- yes --> X
    H -- no --> I{dst has DNS history?}
    I -- yes --> J[log OK]
    I -- no --> K[hardcoded IP: blacklist + report<br/>+ iptables DROP if not report-only]
```

In parallel, `monitor_honeypot` continuously updates the DNS cache from dnsmasq
replies and persists new entries to `data/dns-registry.json`.

### Startup sequence (`core.py:run`)

1. Map containers (`update_container_mapping`) and ensure the monitor chain,
   its jumps and its LOG rule exist (`_setup_iptables`).
2. Release whitelisted IPs from the blacklist, then enforce the blacklist as
   DROP rules in protection mode or lift the DROP rules in report-only mode.
3. If `--use-opensnitch`, load historical reverse-DNS deny blocks for
   cross-reference (`_load_opensnitch_blocks`).
4. Historical scan: parse `journalctl -k` since the last processed timestamp
   (read from `logs/monitor.log`) and flag any past hardcoded IPs
   (`collect_historical_data`, `_detect_hardcoded_ips`).
5. Start daemon threads: docker events, honeypot, direct-connection capture,
   connection checker, periodic tasks (every 5s: list reload + container
   remap) — plus the OpenSnitch thread when enabled
   (`_start_monitoring_threads`).

### Manual list management

Operators edit the whitelist/blacklist files directly; `periodic_tasks` reloads
them every 5s (`PERIODIC_TASK_INTERVAL = 5`), syncing iptables for added/removed
IPs (`check_list_updates`). `itsup monitor cleanup` (`bin/monitor.py:cleanup_blacklist`)
reviews the blacklist for false positives and decides each IP on positive
evidence only. An IP whose reverse lookup OpenSnitch denied stays blacklisted
as a confirmed threat. An IP with a recorded forward DNS lookup, in the
persistent registry or the honeypot logs, is proposed for the whitelist. Any
other IP stays. Absence from OpenSnitch never counts as evidence of innocence,
because its history expires and can be missing. Confirmed moves are appended
to the whitelist and removed from the blacklist without rewriting entries
added meanwhile.

## Failure modes

- **DNS log lag flags a legitimate IP.** If a connection is checked before its
  DNS reply is cached, a legitimate destination looks hardcoded. The 3s grace
  period and the persistent registry mitigate this; residual false positives are
  resolved via `itsup monitor cleanup` or by whitelisting
  (`core.py:check_direct_connections`).
- **Honeypot container absent.** `monitor_honeypot` / `_parse_dns_logs` shell out
  to `docker logs dns-honeypot`; if the `dns-honeypot` container
  (`HONEYPOT_CONTAINER` in `constants.py:24`) is not running the DNS cache stays
  empty and every non-whitelisted outbound IP is flagged. Ensure the DNS stack is
  up (`itsup dns up` / `itsup run`).
- **iptables rules outlive the monitor.** Stopping the monitor does not remove
  DROP rules; a stale blacklist keeps IPs blocked until
  `itsup monitor clear-iptables` (`iptables.py:clear_monitor_rules`) or a start
  in report-only mode.
- **Services without honeypot DNS read as hardcoded.** A container whose
  lookups do not reach the honeypot (a resolver of its own, or the default
  bridge, which uses the host's resolvers) has no forward-DNS history, so every
  connection it makes is flagged and, in protection mode, blocked. Whitelist its
  legitimate destinations or give it the honeypot as resolver.
- **`--use-opensnitch` without the DB.** Startup exits with an error if
  `/var/lib/opensnitch/opensnitch.sqlite3` is missing (`bin/monitor.py:241`).
- **VPN containers self-exclude.** Containers whose name starts with
  `vpn-vpn-openvpn-` are skipped from detection by a hardcoded guard
  (`core.py:_handle_hardcoded_ip_detection`), since their hardcoded-IP behavior is
  expected.
- **IPv6 / UDP / host-networked traffic is invisible.** Only IPv4 TCP entering
  from a Docker bridge interface is monitored (`constants.py:CONTAINER_INTERFACES`,
  IPv6 skip in honeypot and connection parsing); other traffic is not detected.
  A bridge not named `docker0` or `br-*` is not covered.

## See Also

- [project/itsup/design/security-architecture](security-architecture.md)
- [project/itsup/policy/opensnitch-database](../policy/opensnitch-database.md)
- [project/itsup/adr/0010-monitor-blocks-by-default-across-restarts](../adr/0010-monitor-blocks-by-default-across-restarts.md)
