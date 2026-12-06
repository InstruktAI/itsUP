---
source_sha256: 975b207abc84ee608879023153ba8f8e001e31c6c94c53e52b83bf96d65046f5
model: gemini-4-neon
---
- itsUP = GitOps deployment platform; desired state of every deployed service lives as declarative config in git, and one container host reconciles the running stack to match git.
- MUST change deployed services by editing config and committing it; NEVER operate containers directly -- preserves single source of truth and single reconciler.
- desired-state repos = two git repos nested under the itsUP install root, each pushed to its own remote: `projects/` (one directory per deployed project declaring routing and services) and `secrets/` (SOPS/age-encrypted secrets, one encrypted file per project).
- `itsup` CLI = operating surface installed once per machine, runs from any working directory, always resolves its single install root (never current directory) and operates on that one deployment -> agents need not `cd` into the repo to run `itsup`; edited files still live under that install root.
- container host = machine whose own LAN IP equals `SSH_HOST` in `.env`; runs and reconciles the stack; runtime-mutating commands (`apply`, `run`, `down`, ...) run here only.
- any other machine = GitOps only (edit config and secrets, validate, commit); host picks up changes and reconciles -- off-host edits cannot destabilize the running stack and validation catches bad commits before host applies.
