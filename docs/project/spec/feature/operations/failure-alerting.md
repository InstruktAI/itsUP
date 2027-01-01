---
description: Acceptance scenarios for itsUP's transport-agnostic ops failure alerting — the supervisor failure hook that announces a failed unit exactly once through an operator-configured command, the clean no-op when no command is configured, and the deadman assertion that catches a nightly apply that never succeeded.
binding_reservations:
  UC-OFA7: alert-on-failed-deployments
  UC-OFA8: alert-on-failed-deployments
  UC-OFA9: alert-on-failed-deployments
  UC-OFA10: alert-on-failed-deployments
  UC-OFA11: alert-on-failed-deployments
  UC-OFA12: alert-command-secret-env-and-diagnostics
  UC-OFA13: alert-command-secret-env-and-diagnostics
  UC-OFA14: alert-on-failed-image-pulls
  UC-OFA15: alert-on-failed-image-pulls
---

# Failure Alerting — Spec

## What it is

An unattended failure that nobody sees is indistinguishable from health. itsUP's
scheduled and supervised units announce their own failures: the supervisor's
failure hook runs an alert composer that gathers the failed unit's identity and
its recent journal context and hands the result to a command the operator
configures. itsUP emits the event; the operator owns the transport, so no
transport or product name appears in this repository.

The failure hook cannot see the failure class where the unit never ran at all — a
masked unit, or a timer that never fired. A deadman assertion covers that class by
asserting the age of the last successful nightly apply.

Supervisor `OnFailure=` hooks and the apply deadman are Linux/systemd
capabilities; background deployment failures triggered through the management
API (reconciles and image updates), failed registry image pulls and failed
zero-downtime rollouts surfaced through apply, host runtime status checks of
the alert route, and explicit operator test alerts all use the same single
instance-wide `alert.command`.
Alerting failures never abort a deployment. The configuration surface and the
alert command contract are specified in `project/itsup/spec/itsup-config`; the
operations it covers are listed in `project/itsup/spec/runtime-operations`.

## Use cases

### UC-OFA1: A failed unit alerts exactly once through the configured command

```gherkin
Given an alert command is configured
When a covered unit fails once
Then the configured command runs exactly once
And it receives the alert body on standard input
And the body identifies the failed unit and carries its recent journal context
```

### UC-OFA2: No configured alert command is a clean no-op

```gherkin
Given no alert command is configured
When a covered unit fails
Then no external command runs
And the composer records the suppressed alert in the journal
And it exits successfully
```

### UC-OFA3: A successful run produces no alert

```gherkin
Given an alert command is configured
When a covered unit completes successfully
Then no alert is composed and the configured command does not run
```

### UC-OFA4: A secret value in the command template cannot inject arguments

```gherkin
Given an alert command template references a secret placeholder
And the secret's value contains shell metacharacters and whitespace
When the composer runs the command
Then the value arrives as a single argument of the invoked command
And no additional argument or command is produced from it
```

### UC-OFA5: A stale last-successful-apply trips the deadman assertion

```gherkin
Given the recorded last successful nightly apply is older than the expected window
When the deadman assertion runs
Then an alert is composed naming the stale apply and the age observed
And a repeat assertion within the same stale period composes no further alert
```

### UC-OFA6: A fresh last-successful-apply keeps the deadman silent

```gherkin
Given the recorded last successful nightly apply is within the expected window
When the deadman assertion runs
Then no alert is composed
```

### UC-OFA7: A failed API deployment alerts once naming what failed

```gherkin
Given an alert command is configured
When a reconcile or image update started through the management API fails
Then the configured command runs once
And the alert body names what failed
And a failure of the alert command does not abort or suppress deployment work
```

### UC-OFA8: A config change arriving during a failing reconcile still runs

```gherkin
Given a reconcile is in progress and will fail
When another configuration change trigger arrives before that reconcile finishes
Then the failed reconcile alerts once
And a follow-up reconcile still runs for the newer configuration
```

### UC-OFA9: A failed zero-downtime rollout fails the apply after remaining services run

```gherkin
Given an apply updates multiple services and one zero-downtime rollout fails
When the apply completes its pass
Then every remaining service still gets its update attempt
And the apply ends as failed naming the failed service
```

### UC-OFA10: Host runtime status fails when the alert route is broken

```gherkin
Given an alert command is configured
When the configured command cannot run or the last alert attempt failed
Then host runtime status reports a failure for alerting
```

### UC-OFA11: An operator sends one test alert to verify the alert route

```gherkin
Given a runnable alert command is configured
When an operator sends a test alert
Then the configured command runs once with a test alert body
And a successful test alert clears a previously failed alert status
```

### UC-OFA12: An alert command receives referenced secrets through declared environment variables instead of process arguments

```gherkin
Given an operator configures an alert command with declared environment variables referencing infrastructure secrets
When an alert is dispatched
Then the command receives those declared environment variables with their resolved secret values
And no resolved secret value appears in the command's process arguments
And unreferenced infrastructure secrets are not injected into the command's environment
```

### UC-OFA13: A failed alert command surfaces bounded failure diagnostics without exposing resolved secrets

```gherkin
Given an alert command is configured with referenced infrastructure secrets
When the alert command fails and emits error output containing a resolved secret value
Then the composer records and surfaces a bounded failure diagnostic
And no resolved secret value appears in logs, journal output, host runtime status, or the alert state record
And the alert failure does not abort deployment work
```

### UC-OFA14: A failed registry image pull fails the apply after remaining services and targets run

```gherkin
Given an apply deploys a stack with a registry-backed service whose image pull fails alongside independent services
When the apply completes its pass
Then every independent service and remaining target still gets its update attempt
And any pull-failed service with a usable local image still starts and updates while an unstartable service without one is withheld
And the apply ends as failed naming the failing service, image, and redacted cause
```

### UC-OFA15: Locally built services keep deploying without failing image pulls

```gherkin
Given a project defines a locally built service or declares a pre-built local-only service with a non-pulling policy
When an apply deploys that project
Then its locally built image is not failed for having no remote registry image
And the project deploys cleanly
```

## Canonical fields

This spec pins the acceptance scenarios only. The `alert` configuration key, its
command-template contract, and the placeholder-resolution rules are specified in
`project/itsup/spec/itsup-config`. The units covered by the failure hook, the deadman's
expected window, and the operator's first checks are specified in
`project/itsup/spec/runtime-operations`.

## See Also

- [project/itsup/spec/itsup-config](../../itsup-config.md)
- [project/itsup/spec/runtime-operations](../../runtime-operations.md)
- [project/itsup/spec/environment-variables](../../environment-variables.md)
