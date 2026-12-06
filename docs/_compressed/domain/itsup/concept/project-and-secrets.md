---
source_sha256: 961ff5c5e42b747c56dc1dc2548e3bc706224811e2f9adb5bc7b99a30c528f6f
model: gemini-4-neon
---
- project = unit of deployment: one directory named for the project in the `projects/` git repo, holding a closed set of files.
- `itsup-project.yml` = routing declaration in itsUP schema: enabled state, ingress (service, router, port, domain), egress, TLS.
- `docker-compose.yml` = raw Docker Compose defining services only; itsUP injects routing, Traefik labels, networks, and DNS when generating the deployable stack.
- `files/` = deployable auxiliary payload mounted by services (scripts, declarative data files); compose references `./files/<name>`; artifact generation mirrors `projects/<project>/files/` into the generated upstream stack so deployed artifacts stay self-contained.
- MUST put multi-line container logic in `files/` as `.sh` source files invoked explicitly through the container's interpreter, mode `0644`; NEVER mark executable and NEVER inline in compose YAML.
- optional bind-mount directories (`config/`, `certs/`, etc.) = project-specific mounted files; MUST bind-mount service state and NEVER use named volumes.
- secret = one file per project in the separate `secrets/` git repo: `<project>.enc.txt` (SOPS/age-encrypted key/value secrets, only tracked form) and `<project>.txt` (transient decrypted plaintext for editing, gitignored).
- NEVER commit `<project>.txt` -- prevents leaking secrets into git history; MUST re-encrypt edits into `<project>.enc.txt` before committing -- gitignored plaintext changes are invisible to git and silently lost.
- closed deployment surface = both `projects/` and `secrets/` live under the itsUP install root; MUST add or change deployed services solely by editing these files at their real paths under that root and committing.
