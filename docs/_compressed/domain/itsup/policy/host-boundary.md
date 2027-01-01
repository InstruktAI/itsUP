---
source_sha256: 543602ebc80261ba5ad62e722d6d108f44bde2bc2b9a0d7a438662a497abb2ec
model: gemini-4-neon
---
- container host = machine whose own LAN IP equals `SSH_HOST` in `.env`.
- MUST run runtime-mutating commands (`apply`, `run`, `down`, `dns`, `proxy`, `svc`, `monitor`) and host provisioning (`make install-runtime`) only on the container host -- off-host has no remote target and provisions the stack locally on the wrong machine.
- MAY run GitOps, config, secret, and read commands anywhere: `pull`, `commit`, `status`, `create`, `init`, `validate`, `migrate`, `edit-secret`, `encrypt`, `decrypt`, `diff-secrets`, `sops-key` -- operate on git-tracked desired state only.
- MUST change deployments off-host through git only (edit config/secrets, `itsup validate`, `itsup commit`; container host reconciles); NEVER run `apply`, `run`, `down`, or other runtime-mutating commands off-host -- running them off-host is a defect.
- MUST key host boundary on LAN IP matching `SSH_HOST`, NEVER on container or project names -- non-host machines may run same-named stacks locally.
- host identity = location gate, not operational authorization; passing it proves target host only -> command appropriateness still depends on task, observed failure, and runtime-operation contract.
- MAY connect to the container host remotely for read-only diagnosis and evidence-based recovery; runtime commands still execute on the host against its configured stack.
- MUST keep desired-state authoring on the GitOps path unless an observed reconciliation failure triggers operational recovery; remote reachability alone is not failure evidence; MUST use the narrowest runtime action addressing the verified cause.
- MAY use the full command set on the container host for normal automation, troubleshooting, and recovery, still bound by evidence and blast-radius discipline of the runtime-operation contract.
- scope = all agents and operators driving `itsup` CLI on any machine, `itsup` runtime-mutating commands, and `make install-runtime`.
