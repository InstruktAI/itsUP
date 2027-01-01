---
visibility: internal
description: 'Host OpenSnitch evaluates connections whose sender proc mode cannot identify (InterceptUnknown) and lets them reach only the host''s own configured resolvers on port 53, denying everything else from them by a precedence rule, because statically-linked musl resolvers send DNS on unconnected UDP sockets that proc mode cannot attribute and the connected UI silently dropped them.'
date: '2026-12-18'
number: 8
---

# OpenSnitch Allows DNS From Unidentified Senders to the Host Resolvers — ADR

## Status

Superseded in part by ADR-0009.

## Context

Host OpenSnitch runs in `proc` monitor mode on the ARM64 container host
(`project/itsup/adr/0007-opensnitch-proc-monitor-on-arm64`). In that mode
OpenSnitch `1.8.0` finds a packet's sender by matching the full source and
destination tuple against `/proc/net/*` (`daemon/conman/connection.go`). A UDP
socket that sends with `sendto()` and never calls `connect()` records no
destination, so no process is found. glibc's resolver connects its socket first
and is identified; statically-linked musl resolvers do not. The Linux Codex CLI
is one: its DNS queries to each nameserver in `/etc/resolv.conf` went
unattributed, and its app-server failed workspace routing discovery.

With `InterceptUnknown: false`, `conman.Parse` returns no connection for an
unidentified sender and `onPacket` applies the default action without
evaluating any rule (`daemon/main.go`). ADR 0007 describes the host's posture
as default-deny with `DefaultAction: deny`. The configured value is actually
`allow`. Deny comes from the connected UI: while `opensnitch-ui` is connected,
the daemon's effective default is the hard-coded `ui.client.connected` deny rule
(`daemon/ui/client.go`), and the configured `DefaultAction` applies only while
no UI is connected (`daemon/ui/config_utils.go`). `opensnitch-ui` autostarts in
the host's unattended desktop session, so unidentified senders were dropped.

Turning `InterceptUnknown` on by itself would widen the posture in two ways:

- An unidentified sender becomes a placeholder process with `process.id` `0`
  and an empty path (`daemon/procmon/parse.go` `FindProcess`). Every existing
  any-process allow rule (`process.path` regexp `.*`, or no process condition)
  would then also allow unidentified senders.
- An unidentified connection that no rule matches is sent to the UI. With
  popups disabled, the UI answers with its fallback target. For a process with
  no PID that target is "to port X" plus the destination IP
  (`ui/opensnitch/dialogs/prompt/_utils.py` `set_default_target`), which makes a
  process-less `deny-until-restart` rule. Because a matching deny rule ends rule
  evaluation (`daemon/rule/loader.go` `FindFirstMatch`), that rule would block
  every program, identified ones included, from that destination until the
  daemon restarts.

## Decision

Host OpenSnitch sets `"InterceptUnknown": true` and holds two persistent
`precedence` rules in `/etc/opensnitchd/rules/`:

- `0-resolvers-allow-53` allows protocol `tcp`, `udp`, `tcp6` or `udp6` to
  `dest.port` `53` when `dest.ip` is one of the resolvers in the host's
  `/etc/resolv.conf`, with no process condition.
- `0-unknown-process-deny` denies `process.id` `0`, which is the unidentified
  sender.

Rules are evaluated in name order. Both names sort after `0-deny-always-arpa-53`
(`project/itsup/adr/0002-block-reverse-dns-egress`) and before every other rule.
Unidentified senders therefore reach the configured resolvers and nothing else,
without ever reaching the UI or the any-process allow rules. Identified senders'
DNS to those resolvers is allowed before any later deny can match. The reverse-DNS
deny for `dockerd` still matches first.

`ProcMonitorMethod` stays `proc`, `DefaultAction` stays as configured, and
`opensnitch-ui` keeps running.

## Consequences

- Static musl programs, Codex among them, resolve names on the host again. An
  unconnected UDP query to each configured resolver gets an answer.
- Unidentified senders stay denied for every other destination. This now holds
  even while the UI is disconnected, because the deny comes from a rule rather
  than from `ui.client.connected`. Before, a disconnected UI let their traffic
  through under the configured `DefaultAction: allow`.
- `0-unknown-process-deny` carries `"nolog": true`. With logging on, its
  routine traffic (root-owned DNS forwarding to the LAN router and UPnP/NAT-PMP
  port-mapping probes, all denied before as well, unrecorded) ran at tens of
  rows a minute, tens of times the database's usual daily growth. That would
  have undone the bounded-database posture. To see which unidentified senders
  are being denied, set `nolog` to `false` temporarily.
- `0-resolvers-allow-53` pins resolver addresses. When `/etc/resolv.conf`
  changes (Tailscale DNS settings, DHCP, resolvconf), the rule's `dest.ip` must
  be updated, or unidentified senders lose DNS again while identified ones are
  unaffected.
- DNS from any identified program to those resolvers is allowed ahead of
  per-program deny rules, including the UI's temporary `deny-until-restart`
  rules. Only rules that sort before it, like the `dockerd` reverse-DNS deny,
  still win.
- A program that sends to a non-resolver with an unconnected socket gets
  nothing from this change. It needs either a connected socket or `ebpf`
  attribution.

## Alternatives Considered

**`InterceptUnknown: true` plus only the resolver allow rule.** Rejected for
the two widenings described in Context: unidentified senders would also inherit
every any-process allow rule, and unmatched unidentified connections would make
process-less `deny-until-restart` rules through the UI fallback.

**Accept port 53 to the resolvers in OpenSnitch's system firewall, ahead of the
queue rule.** Rejected: those packets would never reach the daemon, so
`0-deny-always-arpa-53` could no longer deny `dockerd`'s reverse lookups, and the
egress block and monitor correlation of ADR 0002 would be lost.

**Return to `ProcMonitorMethod: "ebpf"`.** Rejected. eBPF attributes unconnected
sends, but ADR 0007's mis-attribution of restarted proxies on this host still
applies.

**Per-program allow rules for the affected programs.** Not possible: the
sender's identity is exactly what OpenSnitch lacks for these packets.

## See Also

- [project/itsup/spec/runtime-operations](../spec/runtime-operations.md)
- [project/itsup/design/security-architecture](../design/security-architecture.md)
