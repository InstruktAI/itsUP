---
description: 'How itsUP deploys generated artifacts — zero-downtime rollout via the docker-rollout plugin, volume-inferred statelessness, config-hash change detection, and the apply/run/down stack orchestration with egress-topological ordering.'
---

# Deployment & Orchestration — Design

## Purpose

itsUP deploys the artifacts produced by `project/itsup/design/artifact-generation`
with two goals: **zero downtime** for replaceable services and **idempotence**
(skip work when nothing changed). It also orchestrates the multi-stack lifecycle
(DNS, proxy, API, monitor, upstream projects) in a dependency-correct order.

## Inputs/Outputs

**Inputs** — generated `upstream/{project}/`, `proxy/`, `dns/` compose files;
per-context secrets via `get_env_with_secrets` (`lib/data.py:88`).
**Outputs** — running/updated/stopped containers.
**Surfaces** — `itsup apply [project]`, `itsup run`, `itsup down [--clean]`,
`itsup svc <project> <cmd>`. Core engine: `lib/deploy.py:smart_deploy`.

## Invariants

1. **Rollout is delegated to the external `docker rollout` plugin.**
   `rollout_service` runs `docker rollout <service>` (`lib/deploy.py:167`); the
   scale-up→health-check→kill-old→scale-down sequence is the plugin's, not
   itsUP's.
2. **Statelessness is inferred from volume absence — not a config flag.**
   `deploy_upstream_project` treats a service as stateless iff it declares no
   `volumes` (or is named `traefik`) (`lib/deploy.py:360-364`). The
   `Service.stateless` model field (`lib/models.py:151`) is **never read** (dead;
   see `project/itsup/spec/project-config`). Infra stacks hardcode their lists: proxy
   `["traefik"]` (`:299`), DNS `[]` (`:281`).
<!-- planned-change:fix-stateless-rollout-after-image-change -->
3. **Rollout fires only when needed.** A stateless service is rolled out only if
   it was running **before** this deploy (`:252`) **and** either its config hash
   changed (`:257`) **or** the deploy forces its rollout. First-time deploy =
   plain `up -d`, no rollout. A rollout failure is logged and recorded while
   remaining stateless services still get their turn; after the loop finishes,
   any failed rollout raises so the deploy and `itsup apply` end as failed naming
   the failed service(s). The proxy deploy forces a `traefik` rollout whenever
   either its regenerated bind-mounted static config (`proxy/traefik/traefik.yml`)
   or its bind-mounted local CrowdSec plugin release
   (`data/traefik/plugins-local/current`) changed — or differs from the startup
   stamps recorded inside the running Traefik container — content invariant 4's
   Docker-native hash cannot see, since both are bind-mounted rather than part
   of the compose definition
   (`project/itsup/spec/feature/deployment/mounted-config-propagation`).
   Traefik's healthcheck (`bin/traefik-healthcheck.sh`) probes `/tmp/drain` and
   this container's unshared loopback `selfcheck` entrypoint (executing a live
   `/ping` through the full middleware chain and verifying via `api@internal`
   that both `web` and `web-secure` health routers are `enabled` without
   errors); a broken replacement container therefore stays unhealthy and fails
   `docker rollout` even while an older healthy replica shares the host ports.

4. **Change detection is Docker-native.** `service_needs_update` compares
   `docker compose config --hash <service>` against the running container's
   `com.docker.compose.config-hash` label (`:73-134`); no running container, or
   any error, ⇒ assume update.
<!-- change:fix-stateless-rollout-after-image-change -->
3. **A stateless service that can run twice is replaced, never restarted.**
   `smart_deploy` decides this per service before Compose converges anything.
   `docker compose up -d` recreates a changed service in place, also when it is
   only a dependency of the service named. A replaceable service that was running
   before the deploy is therefore held back from it. It is rolled out when
   invariant 4 finds a change or the deploy forces it. Otherwise it is left
   alone, also when a service it depends on was recreated. Services that depend
   on a service held back follow after its rollout.

   Compose starts and updates every other service: those with volumes, those that
   were not running, and stateless services of which only one container can exist.
   The resolved Compose model shows which those are: a fixed address on a network,
   a `container_name`, a published host port, or a tie to another service through
   `depends_on` with `restart: true`. Compose resolves a shared network, IPC or
   PID namespace to that same flag. A service that runs with another number of
   containers than it declares goes through Compose too, which restores the
   number and may recreate a container in place.

   A rollout failure is logged and recorded while the remaining services still
   get their turn, except those that depend on the failed one; after the loop
   finishes, any failed rollout raises so the deploy and `itsup apply` end as
   failed naming the failed service(s).

   The proxy deploy forces a `traefik` rollout whenever
   either its regenerated bind-mounted static config (`proxy/traefik/traefik.yml`)
   or its bind-mounted local CrowdSec plugin release
   (`data/traefik/plugins-local/current`) changed — or differs from the startup
   stamps recorded inside the running Traefik container — content invariant 4's
   Docker-native hash cannot see, since both are bind-mounted rather than part
   of the compose definition
   (`project/itsup/spec/feature/deployment/mounted-config-propagation`).
   Traefik's healthcheck (`bin/traefik-healthcheck.sh`) probes `/tmp/drain` and
   this container's unshared loopback `selfcheck` entrypoint (executing a live
   `/ping` through the full middleware chain and verifying via `api@internal`
   that both `web` and `web-secure` health routers are `enabled` without
   errors); a broken replacement container therefore stays unhealthy and fails
   `docker rollout` even while an older healthy replica shares the host ports.

4. **Change detection is Docker-native.** `service_needs_update` compares two
   things for every running container of the service: `docker compose config
   --hash <service>` against its `com.docker.compose.config-hash` label, and the
   image it runs against the image its reference names locally. The hash covers
   the reference only, so it stays equal when a tag moves to a newer image. No
   running container, or any error, ⇒ assume update.
<!-- /planned-change:fix-stateless-rollout-after-image-change -->

5. **`enabled: false` stops, not deploys.** A disabled project is brought down
   (`docker compose down`, `:333-352`); host-only projects skip entirely.
6. **`apply` is gated and ordered.** It runs `check_schema_version()` then the
   fail-closed `validate_all()` — any project error blocks **all** deploys
   (`commands/apply.py:40-51`). All-projects order is `["dns","proxy"]` +
   `list_projects_topo()` (egress targets first; `lib/data.py:220`), run
   **sequentially**, no early termination — failures collected, `exit(1)` at end.
7. **Secrets are injected per subprocess.** Every compose/rollout call gets
   `env=get_env_with_secrets(project)`; `${VAR}` placeholders survive into
   generated files and Compose expands them at runtime
   (see `project/itsup/spec/secrets-management`).

## Primary flows

### `itsup apply` — deploy/update

<!-- planned-change:fix-stateless-rollout-after-image-change -->
Validate gate → for each target in dependency order, `deploy_*` →
`smart_deploy` (resolve Compose config → per-service registry pull → `up -d` on
start-eligible services → conditional rollout of eligible stateless services →
raise aggregated failure if any pull, probe, start, or rollout failed).
<!-- change:fix-stateless-rollout-after-image-change -->
Validate gate → for each target in dependency order, `deploy_*` →
`smart_deploy` (resolve Compose config → per-service registry pull → find the
running replaceable services → `up -d` for the start-eligible services that need
none of them → roll out each replaceable service that changed, dependencies
first → `up -d` for the services that depend on them → raise aggregated failure
if any pull, probe, start, or rollout failed).
<!-- /planned-change:fix-stateless-rollout-after-image-change -->

### `itsup run` — orchestrated boot

`check_schema_version` → regenerate proxy artifacts → DNS `up -d` (creates
`proxynet`) → proxy `up -d` → start the API daemon unit → start the monitor
daemon unit in the operator's persisted mode (blocking by default), both through the host supervisor
(`commands/run.py`). **Divergence:** `run` uses plain `docker compose up -d`,
bypassing `smart_deploy`/rollout — boot is not zero-downtime (it is the
cold-start path).

### `itsup down` — orchestrated shutdown

monitor unit (stop) → API unit (stop) → all projects in parallel (`down`) →
proxy → DNS (`commands/down.py`). `--clean` additionally `rm -f`s itsUP-managed
stopped containers.

## Failure modes

- **Outdated config schema** — `check_schema_version` errors and exits before
  any command runs; operator must `itsup migrate` (see
  `project/itsup/spec/schema-migration`).
- **Image pull failure** — fatal for registry-backed services while preserving
  locally built services. `smart_deploy` resolves the effective Compose model
  (`docker compose config --format json`) and skips remote pulls for services
  that declare no `image`, set `pull_policy: never` or `pull_policy: build`,
  declare `build:` without explicit `pull_policy: always`, or share an image
  built by another active service in the same Compose file (unless
  `pull_policy: always`). Remaining services are pulled individually so one
  failure does not abort independent services. When a required pull fails, a
  service whose image is already present locally (unless `pull_policy: always`)
  and its dependents still run through `up -d` and conditional rollout so
  reboots and mounted-config rollouts keep them live; only unstartable services
  (missing local image or `pull_policy: always`) and their transitive dependents
  from normalized `depends_on` are withheld so independent services still run.
  After remaining services finish, `smart_deploy` raises naming the failing
  service(s), unexpanded image reference(s), and a bounded secret-redacted cause
  (plus any deferred dependents and rollout failures) so `itsup apply`,
  reconcile, and image-update failure alerting notify the owner without pruning
  proxy plugin releases on a failed proxy deploy.
<!-- planned-change:fix-stateless-rollout-after-image-change -->
- **Running-state probe failure** — fatal for that target. `service_is_running`
  reports only what it determined: `docker ps` exits zero with empty output when
  nothing matches, so any failure of the probe itself — an unreachable daemon, a
  missing binary, a permission error — propagates rather than being reported as
  "not running".
- **Rollout failure** — logged and recorded while remaining stateless services
  still get their turn; after the loop finishes, any failed rollout raises so
  the target deploy and `itsup apply` end as failed naming the failed service(s)
  while the previously running containers stay up.
<!-- change:fix-stateless-rollout-after-image-change -->
- **Running-state probe failure** — fatal for that target. A service without
  containers is a successful probe with empty output, so any failure of the
  probe itself — an unreachable daemon, a missing binary, a permission error —
  propagates rather than being reported as "not running".
- **Rollout failure** — logged and recorded while remaining replaceable services
  still get their turn; after the loop finishes, any failed rollout raises so
  the target deploy and `itsup apply` end as failed naming the failed service(s)
  while the previously running containers stay up. A service that depends on the
  failed one is deferred and named as such, because updating it would make
  Compose recreate the failed service in place. A new container that could not
  be started stays behind, stopped, for inspection; the next rollout of the
  service removes it.
- **Replacement without a healthcheck** — the plugin has nothing to wait for. It
  stops the old container after a fixed pause, whether or not the new one works.
- **Broken update of a service that restarts in place** — the service is down
  until a working version is deployed. The deploy fails only when the process
  cannot be started; a process that starts and then exits ends in success.
<!-- /planned-change:fix-stateless-rollout-after-image-change -->
- **Any project validation error** — `validate_all` blocks the entire `apply`.
- **Egress dependency cycle** — `list_projects_topo` falls back to alphabetical
  with a warning; an external `{target}_default` may not exist yet, failing that
  project's `up` (see `project/itsup/design/network-segmentation`).
<!-- planned:dns-fallback-off-proxynet -->
- **DNS stack on a VM-backed Docker runtime** — the honeypot's resolver is
  published on the proxynet gateway address, which only a host that owns its
  bridges can bind. Under a VM-backed runtime the bridges live inside the virtual
  machine, so the daemon rejects the binding and the DNS stack does not start.
  Such a host is not a supported container host.
<!-- /planned:dns-fallback-off-proxynet -->

## See Also

- [project/itsup/design/artifact-generation](artifact-generation.md)
- [project/itsup/spec/secrets-management](../spec/secrets-management.md)
