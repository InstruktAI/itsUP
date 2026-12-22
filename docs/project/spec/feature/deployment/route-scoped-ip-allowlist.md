---
description: Acceptance scenarios for the route-scoped source-IP allowlist — an ingress
  row carrying allow_source_ips generates a per-route Traefik ipAllowList middleware
  attached only to that router, and external-host routers are disambiguated by a per-route
  ingress-loop index suffix so multiple routes can share one host:port.
---

# Route-Scoped Source-IP Allowlist — Spec

## What it is

<!-- planned-change:enforce-allow-source-ips-on-container-routes -->
itsUP expresses a per-route origin gate at artifact-generation time. An
`Ingress` row carrying `allow_source_ips` (a list of IPs/CIDRs) makes the
generator emit a Traefik v3 `ipAllowList` middleware whose `sourceRange` is that
list, and attach it to that route's dynamic-file HTTP router alone — leaving
every other router, and the shared `web-secure` entrypoint chain, untouched. A
route without the field emits no per-route middleware.

Because each external-host route now gets a per-route-unique router identity —
`{project}-{host}-{port}` plus the route's ingress-loop index — two ingress rows
sharing one external `host:port` (for example an unauthenticated `/redirect` and
an origin-gated `/file` on the same API host) generate two distinct routers
instead of colliding on one router key. The identity is unique by construction
(not derived from the path), so it cannot collide.
<!-- change:enforce-allow-source-ips-on-container-routes -->
itsUP expresses a per-route origin gate at artifact-generation time across
container HTTP routes, external-host HTTP routes, and TCP routes. An `Ingress`
row carrying `allow_source_ips` (a list of IPs/CIDRs) makes the generator emit a
Traefik v3 `ipAllowList` middleware whose `sourceRange` is that list, and attach
it to that route alone — leaving every other router, and the shared `web-secure`
entrypoint chain, untouched. A route without the field emits no per-route
middleware. Route types that Traefik cannot gate with a middleware (`udp`) fail
validation instead of being accepted silently.

External-host HTTP routes carry a per-route index suffix
`{project}-{host}-{port}-{index}`, and container HTTP routes or TCP routes that
share one `(service, port)` or `(host, port)` within a project append a
per-collision index suffix so an unauthenticated route and an origin-gated route
on the same backend target generate distinct routers instead of overwriting one
another.
<!-- /planned-change:enforce-allow-source-ips-on-container-routes -->

The business value is that a single route can be restricted to a fixed origin
without a bespoke firewall and without affecting neighbouring routes: the gate
rides the generated proxy config, so a regression that detaches the gate or
collapses the two routes is caught before it ships. The origin value itself is
evaluated by Traefik against the request's remote address, which under itsUP's
trusted PROXY protocol from `routerIP` is the conveyed client IP.

## Use cases

The scenarios below are bound by functional tests in
`tests/deployment/test_route_scoped_ip_allowlist.py`, which invoke the real
`write_dynamic_routers` generation surface against a temporary external-host
project tree and assert the generated `routers-http.yml` structure, plus two
model-validation tests.

### UC-RSIP1: Two routes on one external host:port render as distinct routers

```gherkin
Given an external-host project with two ingress rows sharing one host and port
When the dynamic Traefik routers are generated
Then the generated routers-http.yml contains two distinct routers with distinct identities
And each router references its own matching service
```

### UC-RSIP2: A route declaring allow_source_ips gets an ipAllowList middleware attached to only that router

```gherkin
Given an ingress row that declares allow_source_ips with one or more IPs or CIDRs
When the dynamic Traefik routers are generated
Then that route's router lists a per-route ipAllowList middleware in its middlewares
And the generated ipAllowList middleware's sourceRange equals the declared allow_source_ips
```

### UC-RSIP3: A malformed allow_source_ips entry is rejected, naming the entry

```gherkin
Given an ingress row whose allow_source_ips contains a value that is not a valid IP or CIDR
When the project configuration is loaded and validated
Then validation fails naming the malformed entry
```

### UC-RSIP4: A route without allow_source_ips carries no per-route ipAllowList

```gherkin
Given an ingress row that does not declare allow_source_ips
When the dynamic Traefik routers are generated
Then that route's router carries no ipAllowList middleware
```

### UC-RSIP5: A present-but-empty allow_source_ips is rejected as an empty allowlist

```gherkin
Given an ingress row whose allow_source_ips is present but an empty list
When the project configuration is loaded and validated
Then validation fails with an empty-allowlist error
```

<!-- planned:enforce-allow-source-ips-on-container-routes -->
### UC-RSIP6: A container HTTP route declaring allow_source_ips restricts only that route

```gherkin
Given an operator configures a container project with an HTTP route declaring allow_source_ips and a sibling route without allow_source_ips
When upstream compose artifacts are generated
Then the restricted route defines a per-route ipAllowList middleware whose sourceRange equals its declared allow_source_ips
And that middleware is attached to the restricted route and its companion HTTP redirect router
And the sibling route carries no ipAllowList middleware and does not collide with the restricted route
```

### UC-RSIP7: A TCP route declaring allow_source_ips gets a per-route TCP ipAllowList middleware

```gherkin
Given an operator configures a TCP ingress route declaring allow_source_ips
When the dynamic Traefik routers are generated
Then the generated routers-tcp.yml attaches a per-route TCP ipAllowList middleware to that router
And that TCP middleware's sourceRange equals the declared allow_source_ips
```

### UC-RSIP8: A route type that cannot enforce allow_source_ips fails validation

```gherkin
Given an operator configures a UDP ingress route declaring allow_source_ips
When the project configuration is loaded and validated
Then validation fails naming the unsupported router type
```
<!-- /planned:enforce-allow-source-ips-on-container-routes -->

## Canonical fields

<!-- planned-change:enforce-allow-source-ips-on-container-routes -->
- Trigger: an `Ingress` row with a non-empty `allow_source_ips`
  (`project/itsup/spec/project-config`).
- Attachment point: per-route `middlewares` on the route's file-provider HTTP
  router in `proxy/traefik/dynamic/routers-http.yml`, plus the
  `http.middlewares.<router-name>-ipallowlist.ipAllowList.sourceRange` definition
  in the same file. Distinct from the entrypoint-level chain
  (`project/itsup/spec/feature/deployment/http-security-middlewares`), which stays
  global and unchanged.
- Router identity: each external-host route gets a per-route-unique
  (collision-free) router/service identity — `{project}-{host}-{port}` plus the
  route's index within that host's ingress list — so two routes on one
  `host:port` (e.g. an open `/redirect` and a gated `/file`) render as distinct
  routers instead of one overwriting the other. The suffix is unique by
  construction, so no separate uniqueness validation is needed.
- IP strategy: none set — Traefik matches `sourceRange` against the request's
  remote address, which is the PROXY-protocol-conveyed client IP under the
  `routerIP` trust configured on every entrypoint.
<!-- change:enforce-allow-source-ips-on-container-routes -->
- Trigger: an `Ingress` row with `router` in `{http, tcp}` and a non-empty
  `allow_source_ips` (`project/itsup/spec/project-config`); `router: udp` with
  `allow_source_ips` is rejected at validation.
- Attachment points:
  - Container HTTP routes: Docker labels on the service in
    `upstream/<project>/docker-compose.yml` defining
    `traefik.http.middlewares.<router-name>-ipallowlist.ipallowlist.sourcerange`,
    attaching `<router-name>-ipallowlist` to `<router-name>`, and prepending it
    ahead of `redirect@file` on `<router-name>-redirect` when emitted.
  - External-host (and custom-hostport) HTTP routes: per-route `middlewares` on
    the file-provider HTTP router in `proxy/traefik/dynamic/routers-http.yml`,
    plus `http.middlewares.<router-name>-ipallowlist.ipAllowList.sourceRange`.
  - TCP routes (container and external-host): per-route `middlewares` on the
    file-provider TCP router in `proxy/traefik/dynamic/routers-tcp.yml`, plus
    `tcp.middlewares.<router-name>-ipallowlist.ipAllowList.sourceRange`.
  - Distinct from the entrypoint-level chain
    (`project/itsup/spec/feature/deployment/http-security-middlewares`), which
    stays global and unchanged.
- Router identity: external-host HTTP routes use
  `{project}-{host}-{port}-{index}`; container HTTP routes use
  `{project}-{service}-{port}` when unique per `(service, port)` and append
  `-{index}` when multiple HTTP ingress rows share `(service, port)`; TCP
  routes use `{project}-{host}-{port}` when unique per `(host, port)` in a
  project and append `-{index}` on collision.
- IP strategy: none set — Traefik matches `sourceRange` against the request's
  remote address (HTTP `req.RemoteAddr` or TCP `conn.RemoteAddr`), which is the
  PROXY-protocol-conveyed client IP under the `routerIP` trust configured on
  every entrypoint.
<!-- /planned-change:enforce-allow-source-ips-on-container-routes -->

## See Also

- [project/itsup/design/artifact-generation](../../../design/artifact-generation.md)
- [project/itsup/spec/project-config](../../project-config.md)
- [project/itsup/spec/feature/deployment/http-security-middlewares](http-security-middlewares.md)
- [project/itsup/spec/feature/api/gated-file-serving](../api/gated-file-serving.md)
