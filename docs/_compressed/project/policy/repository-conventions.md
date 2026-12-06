---
source_sha256: ca8dfc9d7cfde5a6e3a338f2b2cc4ab5ec57b11410b1fa20aa9b5b82992940ab
model: gemini-4-neon
---
- container host = machine whose own LAN IP equals `SSH_HOST` in `.env`.
- MUST run runtime-mutating commands (`run`, `apply`, `down`, `dns`, `proxy`, `svc`, `monitor`) and `make install-runtime` only on the container host -- off-host would spin up the entire stack locally.
- host gate = fail-closed, not self-grantable: `itsup` CLI refuses `run`, `apply`, `down`, `dns`, `proxy`, `svc`, `monitor` when detected LAN IP != `SSH_HOST` (unset, empty, or non-matching denies) and `make install-runtime` refuses off-host before touching systemd/launchd; a runtime-mutating command reaching its work off-host is a gate failure, not a convention breach.
- MAY run `make uninstall-runtime` off-host as recovery exception to remove stale local systemd/launchd integration and local remnants from the current checkout; NEVER invokes the host-only `itsup down` path there.
- MAY run GitOps, config, secrets, and read commands anywhere: `pull`, `commit`, `status`, `create`, `init`, `validate`, `migrate`, `encrypt`, `decrypt`, `diff-secrets`, `edit-secret`, `sops-key`.
- command-level contract = `project/itsup/spec/cli`; operational detail = `project/itsup/spec/runtime-operations`.
- MUST operate from the repository root and NEVER stay `cd`'d into a subdirectory; use `(cd <dir> && <command>)` with relative paths for directory-scoped work -- subdir-relative commands drift.
- NEVER containerize itsUP's own code (Python CLI `itsup`, API server, monitoring, DNS honeypot-management, proxy-config run on host; only upstream project services are containerized) -- containerizing any itsUP code path is a defect.
- MUST follow fixed pre-commit order `bin/format.sh` -> `bin/lint.sh` and run `bin/format.sh` before committing -- avoids format-then-fail loops in pre-commit hook.
- scope = all agents and developers in the itsUP repository; no other exceptions.
