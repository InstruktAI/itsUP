---
description: 'The container security monitor blocks by default, and itsup run keeps the mode the operator last set instead of forcing report-only at every boot, because report-only at boot meant the deployment never blocked anything, while detection on the honeypot-correlated traffic it watched raised no new false positives.'
date: '2026-12-19'
number: 10
---

# The Container Security Monitor Blocks by Default Across Restarts — ADR

## Context

The monitor has two modes. Report-only detects and blacklists hardcoded-IP
destinations but blocks nothing. Blocking also drops container traffic to
blacklisted IPs. `itsup run` wrote `--report-only` into the monitor's flags file
before starting it, for safe operation during infrastructure startup. Every
boot runs `itsup run`, so an operator who switched to blocking with
`itsup monitor start` was put back in report-only at the next reboot.

On the production host the monitor had therefore never blocked: its iptables
chain held no DROP rule. Its blacklist had grown to hundreds of entries without
being reviewed under blocking, and almost all of them turned out to be
legitimate cloud services. From November onward, the traffic the monitor could
see was correlated against honeypot DNS thousands of times, and the detector
raised no new hardcoded-IP finding.

## Decision

Blocking is the default mode. `itsup run` keeps the flags file the operator
last wrote with `itsup monitor start` and writes the blocking default only when
the file is absent (`lib/supervisor.py:ensure_monitor_flags`). Report-only
remains an explicit operator choice, and it survives reboots the same way.

A start in blocking mode applies the whole blacklist as DROP rules, because
iptables rules do not survive a reboot. A start in report-only mode lifts them,
so the mode the monitor reports is the mode it enforces.

## Consequences

- A blacklisted IP is dropped for every container from the first start, and
  stays dropped across reboots.
- A false positive now costs traffic, not just a log line. Blacklist entries
  need positive evidence, a service whose DNS does not go through the honeypot
  needs its destinations whitelisted, and wider monitoring coverage is observed
  in report-only before blocking is switched back on.
- Switching modes is one command, `itsup monitor start [--report-only]`, and it
  holds until the next such command.
- An installation upgraded from a version whose `itsup run` forced report-only
  still holds `--report-only` in its flags file, which is indistinguishable from
  an operator's choice, so it stays in report-only until an operator runs
  `itsup monitor start`.

## Alternatives Considered

**Keep report-only at boot.** Rejected: protection that a reboot switches off
is not protection. On this deployment it meant none at all.

**Force blocking at every boot.** Rejected: that is the same override in the
other direction. An operator who chose report-only, for example to observe new
coverage, would be put into blocking without deciding to.
