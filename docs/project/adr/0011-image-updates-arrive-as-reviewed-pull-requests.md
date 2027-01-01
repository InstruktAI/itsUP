---
description: 'Image updates reach a deployment as Renovate pull requests on the desired-state repository that an agent assesses and merges, with images pinned by digest, because a merge deploys and a tag can be moved by its publisher.'
date: '2026-12-28'
number: 11
---

# Image Updates Arrive as Reviewed Pull Requests — ADR

## Context

A deployment ages without anyone changing it. Versions in the desired state
stay behind while their publishers fix vulnerabilities and end support. At the
same time a service that names a floating tag changes without anyone deciding
it: every apply pulls whatever that tag points at.

Something has to discover updates, something has to decide about them, and the
desired state has to say precisely what was decided. A push to the main branch of
the desired-state repository deploys it, so whoever merges there operates the
deployment.

## Decision

Renovate runs as the hosted app on the desired-state repository and opens a pull
request for each update. itsUP supplies the preset that knows the desired-state
format. Images from outside are pinned by digest beside their tag. Nothing merges
automatically. An agent works through the open pull requests every night,
merges what it finds fit, and verifies the result on the host. An image that our
own pipeline releases through a floating tag stays floating, because that
pipeline is where it was reviewed.

## Alternatives Considered

**Let the host update itself,** by a tool that pulls new images when they appear.
Rejected: it deploys what nobody assessed, leaves the desired state unaware of
what runs, and has no way back.

**Look up versions in itsUP** and keep the open updates in its own record.
Rejected: finding successors, avoiding duplicates, grouping, and remembering
declined updates are what Renovate already does, and a private record would hide
the open work from the repository it concerns.

**Merge small updates automatically,** as is customary for build dependencies.
Rejected: tests stand between those merges and a release. Here the merge is the
release, and version numbers do not show whether data migrates or whether the
last backup succeeded.

**Keep floating tags and assess what was pulled afterwards.** Rejected: the
assessment would follow the deployment, and the previous image has no name to go
back to.

## Consequences

- The reference in the desired state names one exact image, before and after an
  update, so reverting a merge restores the previous one.
- The first run pins every image, which recreates each container once.
- Updates depend on a hosted service. When it stops, nothing breaks, but updates
  stop arriving, and the nightly round has to notice.
- An assessment costs an agent's attention every night, in proportion to how many
  images a deployment runs and how often their tags move.
