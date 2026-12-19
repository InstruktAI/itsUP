---
description: 'itsUP defense-in-depth: the layered controls (network segmentation, container-security monitor with iptables blocking, reverse-DNS deny, DNS honeypot, SOPS/age secrets, apikey API auth), the threat model they answer, how an exfiltration attempt is detected and blocked, and what defeats each layer.'
---

# Security Architecture — Design

## Purpose

itsUP runs 20+ third-party containerized services on a single Docker host. The
core threat is therefore **a compromised upstream container** — a backdoored
dependency, supply-chain implant, or exploited service — and what it can reach
once inside: other tenants' services (lateral movement) and the outside world
(data/credential exfiltration). A real incident drove this posture: a container
was exfiltrating OpenAI API keys in real time to a hardcoded-IP C2 server, and
key rotation only bought minutes (`docs/security.md`).

The design answer is **defense in depth**: no single control is trusted to hold.
Six layers compose, each closing a gap the others leave open:

1. **Network segmentation** — default-deny reachability between projects so a
   compromised container cannot move laterally (`project/itsup/design/network-segmentation`).
2. **Reverse-DNS deny** — the OpenSnitch rule (`0-deny-arpa-53` in the
   repository, installed on the host as `0-deny-always-arpa-53`) that denies the
   reverse-DNS (`in-addr.arpa`) queries `dockerd` forwards for containers
   (`project/itsup/adr/0002-block-reverse-dns-egress`). It does not interpose on
   a container's connection to a raw IP: that connection completes unless the
   monitor has blocked the IP.
3. **Container-security monitor** — the egress control for direct-IP
   connections. It logs every new outbound TCP connection from every Docker
   bridge, blacklists a destination no container resolved through the honeypot,
   flags the connecting container and, in blocking mode, drops all further
   container traffic to it (`project/itsup/design/container-security-monitor`).
<!-- planned-change:dns-fallback-off-proxynet -->
4. **DNS honeypot** — a logging dnsmasq instance that records every forward DNS
   query, providing the "did anyone resolve this IP?" oracle the monitor needs.
<!-- change:dns-fallback-off-proxynet -->
4. **DNS honeypot** — a logging dnsmasq instance that records every forward DNS
   query, providing the "did anyone resolve this IP?" oracle the monitor needs.
   Oracle coverage depends on the honeypot being *reachable* as every service's
   resolver, never on the service sharing a network with it: it is published on
   the proxynet gateway address, which the host owns and every container network
   can reach. A service given any other reachable resolver still resolves names,
   but its lookups leave no forward-DNS history, so its legitimate outbound
   connections read to the monitor as hardcoded-IP C2.
<!-- /planned-change:dns-fallback-off-proxynet -->
5. **Secrets at rest** — SOPS/age encryption with per-context, non-merged
   loading, so a compromised project never sees infra or sibling secrets
   (`project/itsup/spec/secrets-management`).
6. **API authentication and exposure** — the deploy webhook surface is
   apikey-guarded and carries no public route; the internet-facing router matches
   only the `/redirect` path prefix, under which `GET /redirect` is the sole
   endpoint served (`project/itsup/spec/api-surface`).

This snippet is the overview and threat model only; each layer's mechanism lives
in its own snippet. It restates a layer only where the **interaction between
layers** is the load-bearing fact.

## Inputs/Outputs

**Inputs (the security posture consumes)**

- Per-project `itsup-project.yml` `ingress`/`egress` declarations (drives the
  network-segmentation layer).
- The OpenSnitch rule `opensnitch/0-deny-arpa-53.json` and its SQLite
  `connections` table (drives the reverse-DNS deny and the monitor's
  confirmation and cleanup evidence).
- DNS honeypot forward-query logs (`172.20.0.253`, `dns/docker-compose.yml`).
- Encrypted secret files under `secrets/` and the age key (`secrets/.sops.yaml`).
- The `API_KEY` infra secret (`lib/auth.py`).

**Outputs (the posture produces)**

- Docker network membership enforcing project isolation (generated
  `upstream/{project}/docker-compose.yml`).
- A live iptables DROP set of blacklisted C2 IPs in the monitor's own chain,
  enforced in blocking mode, and an in-memory validation set of
  OpenSnitch-blocked IPs (`monitor/core.py`, `monitor/iptables.py`,
  `monitor/opensnitch.py`).
- A compromise signal naming the connecting container when a hardcoded-IP
  connection is observed.

**Governing code**

- Reverse-DNS deny rule: `opensnitch/0-deny-arpa-53.json`.
- Egress LOG and DROP rules: `monitor/iptables.py`.
- Block ingestion + correlation: `monitor/core.py`, `monitor/opensnitch.py`,
  entrypoint `bin/monitor.py`.
- Segmentation: `bin/write_artifacts.py`, `lib/data.py`.
- Secrets: `lib/sops.py`, `lib/data.py`.
- API auth: `lib/auth.py`.

## Invariants

The guarantees the architecture is built to keep — each is one layer's load-bearing
promise.

1. **Default-deny between projects.** A service with neither an ingress row nor an
   egress declaration is reachable only by its own project; cross-project reach is
   per-edge and least-privilege. Lateral movement is the exception, not the
   default. (Network-segmentation Invariants 2–4.)

2. **Hardcoded-IP egress is blocked after first detection.** A container's
   first TCP connection to a raw IP that no container resolved via DNS
   completes. The monitor sees it through the LOG rule, blacklists the IP and
   flags the container; in blocking mode every later connection from any
   container to that IP is dropped and still logged. DNS-resolved traffic is
   unaffected. A *new*, unseen C2 IP therefore gets one connection out.

3. **DNS-history is the trust oracle.** An outbound IP is trusted iff some
   container performed a forward DNS lookup for it (honeypot-logged); the monitor
   keeps that cache for the session and treats no-DNS-history as malware/VPN
   (`monitor/core.py` `_handle_hardcoded_ip_detection`). Trust is earned by
   resolution, not by reputation.

4. **Secrets never cross context.** `load_secrets(None)` loads only infra
   secrets; `load_secrets(project)` loads only that project's file — a compromised
   project container's env contains its own secrets and nothing else. Encrypted
   `.enc.txt` is preferred and decrypted to memory only. (Secrets-management spec.)

5. **Mutating API calls are apikey-gated and unrouted from the internet.** Every
   deploy/webhook endpoint depends on `verify_apikey`; an absent key returns 503,
   a wrong key 401. The key is a deploy credential. The proxy additionally routes
   none of these endpoints publicly, so reaching them at all requires a position
   on the host, the LAN, or the VPN — the API key alone is not a remote deploy
   credential. (API-surface spec.)

## Primary flows

### How an exfiltration attempt is detected and blocked

```mermaid
flowchart TD
    A[Compromised container connects to hardcoded C2 IP] --> B[DOCKER-USER sends bridge traffic<br/>to the monitor chain]
    B --> C{IP blacklisted<br/>and blocking mode?}
    C -- yes --> D[LOG then DROP:<br/>connection fails, attempt reported]
    C -- no --> E[LOG: connection completes]
    E --> F{IP has forward-DNS<br/>history in honeypot cache?}
    F -- no --> G[Hardcoded IP: blacklist + flag container<br/>+ iptables DROP in blocking mode]
    F -- yes --> H[Treat as legit, log normally]
```

1. **Connect.** A compromised container opens an outbound TCP connection to a
   hardcoded C2 IP (skipping DNS to avoid the honeypot).
2. **Log.** `DOCKER-USER` sends traffic from every Docker bridge to the
   monitor's chain, whose first rule logs each new outbound TCP connection as a
   `[CONTAINER-TCP]` kernel line (`monitor/iptables.py`).
3. **Correlate.** The monitor reads those lines and checks the destination
   against the honeypot DNS cache (`check_direct_connections` /
   `_handle_hardcoded_ip_detection` in `monitor/core.py`). An IP with **no**
   forward-DNS history is a hardcoded-IP connection.
4. **Blacklist + attribute.** The monitor blacklists the IP and surfaces the
   connecting container as compromised. In blocking mode it also adds a DROP
   rule below the LOG rule, so later attempts fail and are still reported.

### How a lateral-movement attempt is contained

A compromised container tries to reach a sibling project's service. Because the
two share no Docker network unless an `egress: [project:service]` edge was
declared, name resolution fails at the honeypot (logged `NXDOMAIN`) and no
connection forms. See `project/itsup/design/network-segmentation`.

## Failure modes

Each layer has a defeat condition; depth exists because no single layer is
complete.

- **Egress block — DNS-resolving malware defeats it.** The block stops *direct-IP*
  egress only. Malware that first does a forward DNS lookup for an attacker domain
  resolves to an IP, gains DNS history, and is treated as legitimate. The honeypot
  logs the domain, but blocking it is not automatic. (This is the deliberate
  trade-off in ADR 0002.)
- **Egress block — detect-then-block, and only in blocking mode.** The first
  connection to a new hardcoded IP completes before the monitor can blacklist it.
  In report-only mode nothing is blocked at all, and while the monitor is down
  nothing new is detected (existing DROP rules stay).
- **Monitor — trust-on-first-DNS.** The DNS cache trusts an IP forever once any
  container resolves it (until monitor restart); malware that piggybacks on a
  domain a legitimate service already resolved would inherit that trust.
- **Network segmentation — over-broad egress declaration.** Segmentation is only
  as tight as the declared edges; a project that declares egress to a service it
  does not need widens the reachable surface for its own compromise.
- **Secrets — plaintext fallback.** A `.txt` file shadowing a missing `.enc.txt`
  is loaded (with a production warning) — encryption at rest is lost if operators
  leave plaintext in place.
- **API auth — single shared key, network-bounded.** One `API_KEY` guards all
  deploy endpoints, and webhook deploys are `GET`s with side effects. A leaked key
  is a full deploy credential to anyone already on the host, the LAN, or the VPN;
  from the internet it reaches no deploy endpoint, because none is routed. The
  residual is therefore an insider or a client that has already crossed the
  network boundary, not an anonymous remote caller.
- **CrowdSec ingress enforcement — fail-closed at the proxy.** The bouncer
  plugin is attached to both `web` and `web-secure` entrypoints and loaded from
  disk (`data/traefik/plugins-local/`) via `experimental.localPlugins`, so a
  reboot never races DNS or `plugins.traefik.io`. If the local plugin source is
  absent or broken, Traefik refuses every HTTP router rather than serving
  unprotected and `bin/traefik-healthcheck.sh` reports the container unhealthy
  (see `project/itsup/spec/feature/deployment/crowdsec-enforcement`).
- **Host OpenSnitch — process attribution and unattended GUI prompts.** When
  OpenSnitch mis-attributes a restarted proxy or daemon (as observed in `ebpf`
  mode on the ARM64 host) or lacks an explicit host daemon rule, unattended
  desktop prompts under a default-deny `until restart` fallback time out into
  temporary `deny-until-restart` rules that break ingress or remote access until
  cleared and can recur after reboot. A sender `proc` mode cannot identify at
  all, because it sends on an unconnected UDP socket, gets DNS to the host's
  configured resolvers and tailscaled's port-mapping traffic to the LAN gateway,
  and is denied everything else. That rule set must follow
  `/etc/resolv.conf`, or those senders lose name resolution. The host
  configuration posture that mitigates both lives in
  `project/itsup/spec/runtime-operations`.
- **Unresolved residual.** The originally compromised container was never
  positively identified; the architecture *contains* the exfiltration rather than
  removing the implant. The threat is assumed still present.

## See Also

- [project/itsup/design/network-segmentation](network-segmentation.md)
- [project/itsup/design/container-security-monitor](container-security-monitor.md)
- [project/itsup/spec/runtime-operations](../spec/runtime-operations.md)
- [project/itsup/adr/0002-block-reverse-dns-egress](../adr/0002-block-reverse-dns-egress.md)
- [project/itsup/adr/0007-opensnitch-proc-monitor-on-arm64](../adr/0007-opensnitch-proc-monitor-on-arm64.md)
- [project/itsup/adr/0008-opensnitch-allows-dns-from-unidentified-senders](../adr/0008-opensnitch-allows-dns-from-unidentified-senders.md)
- [project/itsup/spec/secrets-management](../spec/secrets-management.md)
- [project/itsup/spec/api-surface](../spec/api-surface.md)
- [project/itsup/adr/0009-opensnitch-allows-tailscale-port-mapping-and-logs-unidentified-denials](../adr/0009-opensnitch-allows-tailscale-port-mapping-and-logs-unidentified-denials.md)
- [project/itsup/adr/0010-monitor-blocks-by-default-across-restarts](../adr/0010-monitor-blocks-by-default-across-restarts.md)
