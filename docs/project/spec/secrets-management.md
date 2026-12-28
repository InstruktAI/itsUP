---
description: 'How itsUP stores, loads, and injects secrets — SOPS/age encrypted files, .enc.txt-over-.txt auto-detection, per-context (non-merged) loading, and ${VAR} passthrough expanded by Docker Compose at deploy.'
---

# Secrets Management — Spec

## What it is

Secrets are `KEY=value` env files under `secrets/`, stored **encrypted** with
SOPS (age) for git, decrypted **to memory only** at load time (never written as
plaintext by the load path), and injected into Docker Compose as process env.

Values referenced in compose files stay as `${VAR}` placeholders all the way
through generation; **Docker Compose expands them at deploy** using the injected
env. Generated Traefik configuration is the exception: Traefik resolves no
`${VAR}` in its static or file-provider dynamic configuration, so a value one of
those artifacts needs is rendered into it at generation time, and generation
fails closed on any placeholder left behind.


## Canonical fields

### File organization

- `secrets/itsup.{enc.txt|txt}` — itsUP **infrastructure** secrets (DNS, proxy,
  API, backup; e.g. `TRAEFIK_ADMIN`).
- `secrets/{project}.{enc.txt|txt}` — **per-project** secrets, one file per
  project.
- `secrets/.sops.yaml` — SOPS `creation_rules` holding the age recipient public
  key(s); every SOPS call passes `--config secrets/.sops.yaml`
  (`lib/sops.py:80,121,164`).

### Encryption / decryption (`lib/sops.py`)

- **age-based SOPS.** `itsup sops-key` generates/rotates the age key and writes
  the recipient into `.sops.yaml` (`commands/sops_key.py`).
- **`encrypt_file`** skips re-encryption when the decrypted content already
  matches the plaintext (SHA256 compare), unless `force=True` — this keeps git
  hashes stable for unchanged secrets (`lib/sops.py:63-76`).
- **Decrypt-to-memory.** `decrypt_to_memory` / `load_encrypted_env` decrypt to
  stdout and parse `KEY=value` without writing plaintext to disk
  (`lib/sops.py:135-169,206-234`). `itsup decrypt` / `itsup edit-secret` are the
  surfaces that do touch disk for editing.

### Loading (`lib/data.py:load_secrets`, `:27-85`)

<!-- planned-change:apply-without-secrets-reports-success -->
- **Per-file auto-detection:** try `{name}.enc.txt` (SOPS) first; fall back to
  plaintext `{name}.txt`. If plaintext is used under `PYTHON_ENV=production`, a
  warning is logged (`lib/data.py:54-71`).
<!-- change:apply-without-secrets-reports-success -->
- **Per-file auto-detection:** try `{name}.enc.txt` (SOPS) first; fall back to
  plaintext `{name}.txt` when the encrypted file is absent or cannot be
  decrypted. If plaintext is used under `PYTHON_ENV=production`, a warning is
  logged.
- **No file, no values, unreadable.** A project without a secrets file, and a
  file that holds no variables, both load as no values. An encrypted file that
  cannot be decrypted, with no plaintext file beside it, raises
  `SecretsUnreadableError` naming the file. `itsup apply` then reports that
  target as failed before Compose runs, and its containers stay as they are.
- **Callers that need no values** pass `allow_unreadable=True` and go on without
  them: stopping containers, API authentication (which then refuses every
  request), the failure alert, and `itsup svc`, `itsup dns` and `itsup proxy`
  with a Compose command that only stops or inspects
  (`COMPOSE_COMMANDS_WITHOUT_SECRETS` in `commands/common.py`). Any other Compose
  command exits with status 1. The proxy stack is the exception: its Compose file
  marks a value as required, so Compose itself refuses to stop or inspect it
  without its secrets.
<!-- /planned-change:apply-without-secrets-reports-success -->
- **Per-context, NOT merged.** `load_secrets(None)` loads **only** `itsup`;
  `load_secrets(project)` loads **only** that project's file
  (`lib/data.py:76-81`). A project does **not** inherit `itsup` infrastructure
  secrets — each project's file must be self-contained.
- **Env assembly.** `get_env_with_secrets(project)` returns
  `{**os.environ, **secrets}` (secrets override ambient env) and is passed as
  `env=` to every compose/rollout subprocess (`lib/data.py:88-105`).

### `${VAR}` passthrough


Generated **Compose** files keep `${VAR}` literally (`lib/data.py:157,201`);
Docker Compose substitutes them at `up`/`rollout` time from the injected env.
Compose replaces a variable the env does not hold by a blank string, with a
warning and a successful exit. Only a reference written as `${VAR?message}` or
`${VAR:?message}` makes it an error; the second form also rejects an empty value.

Generated **Traefik** configuration — the static `proxy/traefik/traefik.yml` and
the file-provider artifacts under `proxy/traefik/dynamic/` — carries no
placeholders. Traefik expands nothing in either, so a literal `${VAR}` there
reaches the consumer as its own text: a credential option receives the token
instead of the credential, and no liveness signal observes it. Values those
artifacts need are rendered at generation time from the loaded secrets (e.g.
`TRAEFIK_ADMIN`, the ACME contact address), and generation refuses to produce an
artifact still holding a `${VAR}`, naming the artifact and the placeholder.


### Non-interactive round-trip (decrypt → edit → encrypt → commit)

The editing path for non-interactive callers: `itsup decrypt <name>` writes
`secrets/<name>.txt` and reports each written path in a form usable from the
caller's cwd (absolute when the caller is not standing in the install root — a
universal CLI guarantee, see `project/itsup/spec/cli`); the caller edits the
plaintext with its own tools; `itsup encrypt --delete`
re-encrypts and removes the plaintext; `itsup commit` pushes. `commit` closes
the loop fail-safe: plaintext `secrets/*.txt` files still present at commit
time are encrypted in-process (plaintext deleted on success) before the commit,
and when SOPS is unavailable while plaintext exists the commit refuses (exit 1)
— an edit left in plaintext is never silently lost to the `secrets/` gitignore.
`edit-secret` is the interactive human equivalent and refuses without a TTY.


## Known caveats

- **No cross-file inheritance.** The per-context (non-merged) loading above is
  easy to misread as layered; it is not. (Prior docs claimed an
  `itsup → project` override order that the code does not implement.)
- **Plaintext `.txt` is development-only** — production should use `.enc.txt`;
  the load path warns otherwise.

## See Also

- [project/itsup/spec/environment-variables](environment-variables.md)
- [project/itsup/design/deployment-orchestration](../design/deployment-orchestration.md)
