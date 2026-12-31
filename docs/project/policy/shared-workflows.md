---
description: 'Shared CI workflows and Renovate posture for itsUP, and why the repository keeps its deployment, validation, and fleet-image workflows local.'
delivered_by:
  - adopt-shared-workflows
---

# Shared Workflows — Policy

## Rules

- **Compose generic CI from `InstruktAI/workflows` at released `@v1`.** `itsUP` belongs to the `InstruktAI` organisation, so `InstruktAI/workflows` is its within-organisation shared home under `sdlc/policy/ci-pipeline-conventions`. Python checks and dependency audits compose in `.github/workflows/test.yml`, CodeQL code scanning in `.github/workflows/codeql.yml`, and Renovate dependency PR review in `.github/workflows/dep-review.yml`. Generic CI improvements belong in `InstruktAI/workflows`, not local copies.
- **Keep GitHub's default CodeQL setup off.** `.github/workflows/codeql.yml` owns CodeQL scanning for the repository's analysed languages because GitHub refuses workflow-uploaded results while default setup is active.
- **Route all repository dependency updates through Renovate with auto-merge disabled.** `renovate.json` extends `github>InstruktAI/workflows//renovate/default#v1` and disables auto-merge across all packages while labelling pull requests `needs-agent`, because every merge to `main` triggers a live host self-update (`.github/workflows/deploy.yml` -> `.github/workflows/reconcile.yml` -> `/update-upstream/itsUP`) and `itsUP` holds no unit test corpus (`project/itsup/adr/0004-remove-the-test-corpus`). Green `needs-agent` updates, failing updates, and stalled updates reach the standing integrator through `ci.dependency_branch_prefixes`. Dependabot version updates stay absent so one bot manages updates, while repository vulnerability alerts stay enabled so Renovate receives advisory signals.
- **Keep `renovate/desired-state.json` independent of the shared auto-merge preset.** Desired-state repositories deploy directly on merge and follow `project/itsup/adr/0011-image-updates-arrive-as-reviewed-pull-requests`, so their preset defines its own non-auto-merging rules.
- **Keep four itsUP-owned workflows local.** Each encodes itsUP's own domain or fleet operations rather than generic CI craft, so `InstruktAI/workflows` does not fit:
  - `.github/workflows/reconcile.yml` (with `.github/workflows/client.ovpn`) owns the OpenVPN, SSH, and loopback API deployment plumbing for itsUP hosts; `InstruktAI/workflows` explicitly leaves itsUP deployment plumbing in this repository.
  - `.github/workflows/deploy.yml` owns itsUP's post-CI self-update trigger, invoking `./.github/workflows/reconcile.yml` after `Test` succeeds on `main` (push or manual dispatch).
  - `.github/workflows/validate.yml` is the reusable check for itsUP desired-state repositories, running `itsup validate` against the caller's configuration — domain validation owned by this repository.
  - `.github/workflows/build.yml` is the reusable ARM64 container image build-and-push hub for the containerized fleet; `InstruktAI/workflows` provides no generic container image build-and-push workflow.

## Rationale

- Composing generic CI from `InstruktAI/workflows` keeps pipeline fixes, security-gate updates, and provenance checks shared across the organisation without drifting local copies (`sdlc/policy/ci-pipeline-conventions`).
- Because `deploy.yml` deploys every successful push to `main` directly onto the live container host and `itsUP` carries no automated unit-test net (`project/itsup/adr/0004-remove-the-test-corpus`), unattended auto-merge would push unreviewed runtime dependencies and container images straight to production; routing every update via `needs-agent` keeps the integrator in the loop without manual triage.
- Keeping domain-specific workflows (`reconcile.yml`, `deploy.yml`, `validate.yml`, `build.yml`) local avoids leaking itsUP deployment and fleet-image knowledge into the generic shared workflows repository.

## Scope

- All GitHub Actions workflows and Renovate configuration in `InstruktAI/itsUP`.

## Enforcement

- Independent review applies `sdlc/policy/ci-pipeline-conventions` and this policy to every workflow, `Makefile`, and Renovate change in this repository.

## Exceptions

- None.

## See Also

- [project/itsup/adr/0004-remove-the-test-corpus](../adr/0004-remove-the-test-corpus.md)
- [project/itsup/adr/0011-image-updates-arrive-as-reviewed-pull-requests](../adr/0011-image-updates-arrive-as-reviewed-pull-requests.md)
- [project/itsup/spec/api-surface](../spec/api-surface.md)
