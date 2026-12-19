---
description: 'Host OpenSnitch also lets unidentified senders reach the LAN gateway on UDP 53, 1900 and 5351 and the SSDP multicast group on UDP 1900, because tailscaled sends its DNS forwarding and NAT-PMP/PCP/UPnP port-mapping probes from unconnected sockets proc mode cannot attribute; with that routine traffic allowed, the unidentified-sender deny rule logs again.'
date: '2026-12-19'
number: 9
---

# OpenSnitch Allows Tailscale Port Mapping and Logs Unidentified Denials — ADR

## Context

ADR 0008 (`project/itsup/adr/0008-opensnitch-allows-dns-from-unidentified-senders`)
lets a sender that `proc` mode cannot identify reach only the host's configured
resolvers on port 53. `0-unknown-process-deny` denies it everything else and,
under ADR 0008, does not log, because its routine traffic ran at tens of rows a
minute.

That routine traffic was tailscaled's. A trace of tailscaled during a
`tailscale debug portmap` showed it sending UDP to the LAN gateway on port 53
(DNS forwarding to the gateway resolver), 5351 (NAT-PMP and PCP) and 1900
(UPnP), and to the SSDP multicast group `239.255.255.250` on 1900. Each probe
uses a fresh unconnected socket, so OpenSnitch cannot attribute it, and
`0-unknown-process-deny` dropped all of it. Tailscale could therefore never map
a port on the gateway, so peers that cannot reach the host directly fall back to
relays. The deny log stayed off, so the denials went unreviewed.

## Decision

Host OpenSnitch holds two more persistent `precedence` allow rules with no
process condition, both sorting before `0-unknown-process-deny`:

- `0-gateway-allow-portmap` allows `udp` to the LAN gateway's address on
  `dest.port` `53`, `1900` or `5351`.
- `0-ssdp-allow-1900` allows `udp` to `239.255.255.250` on `dest.port` `1900`.

`0-unknown-process-deny` sets `"nolog": false`, so every denial of an
unidentified sender is recorded.

## Consequences

- Tailscale's port mapper reaches the gateway, and its DNS forwarding to the
  gateway resolver gets answers.
- Any sender, identified or not, may send those UDP ports to the gateway and the
  SSDP group. On a LAN gateway these are discovery and port-mapping services,
  not paths to the internet.
- With the routine traffic allowed, the unidentified-sender deny log is low
  volume and shows what is still being denied, for review.
- The gateway address is pinned in `0-gateway-allow-portmap`. If the gateway
  changes, the rule must follow, or the port-mapping probes are denied again.

## Alternatives Considered

**Keep the deny unlogged and accept relay-only Tailscale.** Rejected: denials
nobody can see are the failure this decision answers.

**Disable Tailscale's port mapper.** Rejected: the gateway is the host's own
LAN router. Port mapping is a standard Tailscale feature that gives peers a
direct path.

**Allow these ports to any destination.** Rejected: only the gateway and the
SSDP group take part in port mapping, so a wider rule would only widen what
unidentified senders can reach.
