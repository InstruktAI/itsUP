"""
General-purpose deployment with zero-downtime rollout support

This module provides smart deployment functionality that works for any Docker Compose stack:
- DNS stack (dns/)
- Proxy stack (proxy/)
- Upstream projects (upstream/{project}/)

Key features:
- Config hash and image comparison to detect changes
- Zero-downtime rollout for stateless services
- Skip deployment if nothing changed
"""

import hashlib
import json
import os
import subprocess
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import yaml
from instrukt_ai_logging import get_logger

from bin.write_artifacts import write_proxy_artifacts, write_upstream
from lib.data import (
    edge_network_name,
    get_env_with_secrets,
    load_itsup_config,
    load_project,
)
from lib.paths import root
from lib.traefik_plugin import (
    current_plugin_release_id,
    prune_superseded_plugin_releases,
)

logger = get_logger(f"itsup.{__name__}")

# One line per container: the definition and image it runs, and the reference that image came from.
CONTAINER_IDENTITY_FORMAT = '{{index .Config.Labels "com.docker.compose.config-hash"}} {{.Image}} {{.Config.Image}}'
LOCAL_ONLY_PULL_POLICIES = frozenset({"never", "build"})
ALWAYS_PULL_POLICY = "always"
SUBPROCESS_ERROR_MAX_CHARS = 240
SECRET_REDACTED_PLACEHOLDER = "[REDACTED]"


@dataclass(frozen=True)
class _PullFailure:
    """Recorded registry pull failure with secret-safe image and diagnostic detail."""

    service: str
    display_image: str | None
    detail: str


@dataclass(frozen=True)
class _ReplacementSpec:
    """What decides whether a new container can take over while the old one still runs."""

    replicas: int
    can_run_twice: bool
    restarts_with: tuple[str, ...]


@dataclass(frozen=True)
class _ComposeServiceSpec:
    """Resolved per-service metadata used to classify pulls, dependencies and rollouts."""

    name: str
    image: str | None
    display_image: str | None
    has_build: bool
    pull_policy: str
    depends_on: tuple[str, ...]
    replacement: _ReplacementSpec


@dataclass
class _ConvergeFailures:
    """What went wrong while the services of one stack were started and rolled out."""

    probe_error: str | None = None
    up_error: str | None = None
    failed_rollouts: list[str] = field(default_factory=list)
    deferred: dict[str, list[str]] = field(default_factory=dict)


def _read_raw_service_images(compose_path: Path) -> dict[str, str]:
    """Read unexpanded ``image`` literals from YAML so diagnostics never leak secrets."""
    try:
        parsed = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    services = parsed.get("services")
    if not isinstance(services, dict):
        return {}
    raw_images: dict[str, str] = {}
    for service_name, service_cfg in services.items():
        if isinstance(service_cfg, dict):
            image = service_cfg.get("image")
            if isinstance(image, str) and image.strip():
                raw_images[str(service_name)] = image.strip()
    return raw_images


def _injected_secret_values(env: Optional[Dict[str, str]]) -> list[str]:
    """Return non-empty secret values injected via ``env`` (plus URL-encoded forms), longest first."""
    if not env:
        return []
    tokens: set[str] = set()
    for key, value in env.items():
        if value and os.environ.get(key) != value:
            tokens.add(value)
            encoded = quote(value, safe="")
            if encoded:
                tokens.add(encoded)
    return sorted(tokens, key=len, reverse=True)


def _safe_display_image(
    raw_image: str | None,
    resolved_image: str | None,
    env: Optional[Dict[str, str]],
) -> str | None:
    """Return a secret-safe image reference for logs and failure diagnostics."""
    if raw_image:
        return raw_image
    if not resolved_image:
        return None
    for secret in _injected_secret_values(env):
        if secret in resolved_image:
            return None
    return resolved_image


def _sanitize_subprocess_error(stderr: str, env: Optional[Dict[str, str]]) -> str:
    """Extract a bounded, single-line, secret-redacted cause from subprocess stderr."""
    if not stderr:
        return ""
    redacted = stderr
    for secret in _injected_secret_values(env):
        redacted = redacted.replace(secret, SECRET_REDACTED_PLACEHOLDER)
    lines = [" ".join(line.split()) for line in redacted.splitlines() if line.strip()]
    if not lines:
        return ""
    summary = lines[-1]
    if len(summary) > SUBPROCESS_ERROR_MAX_CHARS:
        return summary[: SUBPROCESS_ERROR_MAX_CHARS - 3].rstrip() + "..."
    return summary


def _can_run_twice(service_cfg: dict[str, Any]) -> bool:
    """Return False when the definition claims something only one container can hold."""
    networks = service_cfg.get("networks") or {}
    has_fixed_address = any(net and (net.get("ipv4_address") or net.get("ipv6_address")) for net in networks.values())
    has_host_port = any(port.get("published") for port in service_cfg.get("ports") or [])
    return not (service_cfg.get("container_name") or has_fixed_address or has_host_port)


def _parse_service_spec(
    name: str,
    service_cfg: Any,
    raw_images: dict[str, str],
    known_services: set[str],
    env: Optional[Dict[str, str]],
) -> _ComposeServiceSpec:
    """Build one ``_ComposeServiceSpec`` from a resolved Compose service object."""
    cfg = service_cfg if isinstance(service_cfg, dict) else {}
    image_val = cfg.get("image")
    resolved_image = image_val.strip() if isinstance(image_val, str) and image_val.strip() else None
    pull_policy_val = cfg.get("pull_policy")
    pull_policy = pull_policy_val.strip().lower() if isinstance(pull_policy_val, str) else ""
    depends_on_raw = cfg.get("depends_on")
    dependencies = (
        {str(dep): dep_cfg for dep, dep_cfg in depends_on_raw.items() if str(dep) in known_services}
        if isinstance(depends_on_raw, dict)
        else {}
    )
    replicas = cfg.get("scale") or (cfg.get("deploy") or {}).get("replicas") or 1
    return _ComposeServiceSpec(
        name=name,
        image=resolved_image,
        display_image=_safe_display_image(raw_images.get(name), resolved_image, env),
        has_build=bool(cfg.get("build")),
        pull_policy=pull_policy,
        depends_on=tuple(dependencies),
        replacement=_ReplacementSpec(
            replicas=int(replicas),
            can_run_twice=_can_run_twice(cfg),
            restarts_with=tuple(dep for dep, dep_cfg in dependencies.items() if dep_cfg.get("restart")),
        ),
    )


def _load_compose_services(
    compose_path: Path,
    env: Optional[Dict[str, str]],
) -> dict[str, _ComposeServiceSpec]:
    """Resolve effective Compose service specs via ``docker compose config --format json``."""
    cmd = ["docker", "compose", "-f", str(compose_path), "config", "--format", "json"]
    try:
        result = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    except OSError as exc:
        raise RuntimeError(f"Failed to resolve compose config for {compose_path}: {exc.strerror or exc}") from exc

    if result.returncode != 0:
        detail = _sanitize_subprocess_error(result.stderr, env)
        reason = f"exit {result.returncode}: {detail}" if detail else f"exit {result.returncode}"
        logger.error("docker compose config failed for %s (%s)", compose_path, reason)
        raise RuntimeError(f"docker compose config failed for {compose_path} ({reason})")

    try:
        parsed = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid docker compose config JSON for {compose_path}") from exc

    if not isinstance(parsed, dict):
        raise RuntimeError(f"Unexpected docker compose config format for {compose_path}")

    services_raw = parsed.get("services") or {}
    if not isinstance(services_raw, dict):
        raise RuntimeError(f"Unexpected services mapping in docker compose config for {compose_path}")

    raw_images = _read_raw_service_images(compose_path)
    known_services = {str(name) for name in services_raw}
    return {
        str(service_name): _parse_service_spec(str(service_name), service_cfg, raw_images, known_services, env)
        for service_name, service_cfg in services_raw.items()
    }


def _requires_registry_pull(spec: _ComposeServiceSpec, built_images: set[str]) -> bool:
    """Return True when a service should pull from a registry and fail on refusal."""
    if not spec.image:
        return False
    if spec.pull_policy in LOCAL_ONLY_PULL_POLICIES:
        return False
    if spec.pull_policy == ALWAYS_PULL_POLICY:
        return True
    if spec.has_build:
        return False
    if spec.image in built_images:
        return False
    return True


def _format_service_image(service: str, display_image: str | None) -> str:
    return f"{service} ({display_image})" if display_image else service


def _pull_required_images(
    compose_path: Path,
    target_services: list[str],
    all_specs: dict[str, _ComposeServiceSpec],
    env: Optional[Dict[str, str]],
) -> list[_PullFailure]:
    """Pull each registry-backed target service independently and return any failures."""
    built_images = {spec.image for spec in all_specs.values() if spec.has_build and spec.image}
    failed_pulls: list[_PullFailure] = []

    for service in target_services:
        spec = all_specs[service]
        if not _requires_registry_pull(spec, built_images):
            logger.info("Skipping image pull for local/buildable service %s in %s", service, compose_path.parent)
            continue

        pull_cmd = ["docker", "compose", "-f", str(compose_path), "pull", service]
        label = _format_service_image(service, spec.display_image)
        try:
            result = subprocess.run(pull_cmd, env=env, capture_output=True, text=True, check=False)
        except OSError as exc:
            detail = exc.strerror or str(exc)
            logger.error(
                "Image pull failed for %s in %s (%s); continuing remaining services",
                label,
                compose_path.parent,
                detail,
            )
            failed_pulls.append(_PullFailure(service, spec.display_image, detail))
            continue

        if result.returncode != 0:
            detail = _sanitize_subprocess_error(result.stderr, env)
            reason = f"exit {result.returncode}: {detail}" if detail else f"exit {result.returncode}"
            logger.error(
                "Image pull failed for %s in %s (%s); continuing remaining services",
                label,
                compose_path.parent,
                reason,
            )
            failed_pulls.append(_PullFailure(service, spec.display_image, detail or f"exit {result.returncode}"))
        else:
            logger.debug("Pulled image for %s in %s", service, compose_path.parent)

    return failed_pulls


def _find_blocked_dependents(
    target_services: list[str],
    all_specs: dict[str, _ComposeServiceSpec],
    blocking_services: set[str],
) -> dict[str, list[str]]:
    """Return services in ``target_services`` that transitively depend on any blocking service."""
    blocked: dict[str, list[str]] = {}
    for service in target_services:
        if service in blocking_services:
            continue
        blocking: set[str] = set()
        visited: set[str] = {service}
        queue: deque[str] = deque(all_specs[service].depends_on)
        while queue:
            dep = queue.popleft()
            if dep in visited:
                continue
            visited.add(dep)
            if dep in blocking_services:
                blocking.add(dep)
                continue
            dep_spec = all_specs.get(dep)
            if dep_spec is not None:
                queue.extend(dep_spec.depends_on)
        if blocking:
            blocked[service] = sorted(blocking)
    return blocked


def _format_deploy_failures(
    failed_pulls: list[_PullFailure],
    deferred_dependents: dict[str, list[str]],
    failures: _ConvergeFailures,
) -> str:
    """Assemble one concise, secret-safe failure summary across deploy stages; empty when none failed."""
    parts: list[str] = []
    if failed_pulls:
        pull_items = ", ".join(
            (
                f"{_format_service_image(fp.service, fp.display_image)}: {fp.detail}"
                if fp.detail
                else _format_service_image(fp.service, fp.display_image)
            )
            for fp in failed_pulls
        )
        parts.append(f"Image pull failed for {pull_items}")
    deferred = {**deferred_dependents, **failures.deferred}
    if deferred:
        deferred_items = ", ".join(f"{svc} (requires {', '.join(deps)})" for svc, deps in deferred.items())
        parts.append(f"Deployment deferred for {deferred_items}")
    if failures.probe_error:
        parts.append(f"Running-state probe failed: {failures.probe_error}")
    if failures.up_error:
        parts.append(f"Container start failed: {failures.up_error}")
    if failures.failed_rollouts:
        parts.append(f"Rollout failed for service(s): {', '.join(failures.failed_rollouts)}")
    return "; ".join(parts)


def _image_present_locally(image: str | None) -> bool:
    """Return True when ``image`` is already available in the local Docker image store."""
    if not image:
        return False
    try:
        result = subprocess.run(
            ["docker", "image", "inspect", image],
            capture_output=True,
            check=False,
        )
    except OSError:
        return False
    return result.returncode == 0


def _select_eligible_services(
    compose_dir: str,
    target_services: list[str],
    all_specs: dict[str, _ComposeServiceSpec],
    failed_pull_set: set[str],
    service_filter: Optional[str],
) -> tuple[list[str], dict[str, list[str]]]:
    """Partition ``target_services`` into start-eligible services and blocked dependents.

    A pull-failed service whose image is already present locally (unless
    ``pull_policy: always``) stays start-eligible so reboots and config rollouts
    keep it running on its local image while the deploy still fails and alerts.
    Only unstartable services (no local image or ``pull_policy: always``) and
    their transitive dependents are withheld so independent services still run.
    """
    if not failed_pull_set:
        return target_services, {}
    unstartable = {
        svc
        for svc in failed_pull_set
        if all_specs[svc].pull_policy == ALWAYS_PULL_POLICY or not _image_present_locally(all_specs[svc].image)
    }
    if not unstartable:
        return target_services, {}
    if service_filter:
        return [], {}
    deferred_dependents = _find_blocked_dependents(target_services, all_specs, unstartable)
    for dep_svc, blockers in deferred_dependents.items():
        logger.warning(
            "Deferring %s in %s because unstartable service pull failed for %s",
            dep_svc,
            compose_dir,
            ", ".join(blockers),
        )
    eligible_services = [svc for svc in target_services if svc not in unstartable and svc not in deferred_dependents]
    return eligible_services, deferred_dependents


def _with_dependencies(services: list[str], all_specs: dict[str, _ComposeServiceSpec]) -> list[str]:
    """Return ``services`` and everything they depend on, each after its own dependencies."""
    ordered: list[str] = []

    def visit(service: str) -> None:
        if service in ordered:
            return
        for dependency in all_specs[service].depends_on:
            visit(dependency)
        ordered.append(service)

    for service in services:
        visit(service)
    return ordered


def _replaceable_services(stateless: list[str], all_specs: dict[str, _ComposeServiceSpec]) -> list[str]:
    """Return the stateless services whose old and new container can run side by side.

    A service tied to another through ``restart: true`` has to restart together
    with it. Compose resolves shared network, IPC and PID namespaces to that same flag.
    """
    tied = {
        name
        for spec in all_specs.values()
        for dependency in spec.replacement.restarts_with
        for name in (spec.name, dependency)
    }
    return [svc for svc in stateless if all_specs[svc].replacement.can_run_twice and svc not in tied]


def _compose_up(compose_path: Path, services: list[str], env: Optional[Dict[str, str]]) -> None:
    """Let Compose start and update ``services``, together with what they depend on."""
    if not services:
        return
    logger.info(f"Starting services in {compose_path.parent}: {', '.join(services)}")
    subprocess.run(["docker", "compose", "-f", str(compose_path), "up", "-d", *services], env=env, check=True)


def _converge_services(
    compose_path: Path,
    *,
    eligible_services: list[str],
    stateless_services: list[str],
    all_specs: dict[str, _ComposeServiceSpec],
    force_rollout: set[str],
    env: Optional[Dict[str, str]],
) -> _ConvergeFailures:
    """Roll out the services that can be replaced live and let Compose update the rest.

    ``docker compose up`` recreates a changed service in place, also when it is
    only a dependency of a service named. So Compose never meets a service that
    still has to be rolled out: the services that depend on one follow after its
    rollout, and are deferred when that failed. Leaving the dependency out with
    ``--no-deps`` is no alternative, because ``depends_on`` is part of the config
    hash.

    A service that runs with another number of containers than it declares goes
    through Compose, which restores the number.
    """
    failures = _ConvergeFailures()
    compose_dir = str(compose_path.parent)
    services = _with_dependencies(eligible_services, all_specs)
    replaceable = _replaceable_services([svc for svc in services if svc in stateless_services], all_specs)
    try:
        running = {svc: len(_running_service_containers(compose_dir, svc, env)) for svc in replaceable}
    except (subprocess.CalledProcessError, OSError) as exc:
        failures.probe_error = str(exc)
        return failures

    held_back = {svc for svc in replaceable if running[svc] == all_specs[svc].replacement.replicas}
    dependents = list(_find_blocked_dependents(services, all_specs, held_back))
    try:
        _compose_up(compose_path, [svc for svc in services if svc not in held_back and svc not in dependents], env)
        failures.failed_rollouts = _rollout_changed_services(
            compose_dir, [svc for svc in replaceable if running[svc]], force_rollout, env
        )
        failures.deferred = _find_blocked_dependents(dependents, all_specs, set(failures.failed_rollouts))
        # One at a time: Compose may recreate everything between two services it updates together.
        for service in dependents:
            if service not in failures.deferred:
                _compose_up(compose_path, [service], env)
    except (subprocess.CalledProcessError, OSError) as exc:
        failures.up_error = str(exc)
    return failures


def _running_service_containers(compose_dir: str, service: str, env: Optional[Dict[str, str]] = None) -> list[str]:
    """Return the names of a service's running containers.

    Asks Compose, as ``docker rollout`` does, so both see the same containers.
    Docker has no Python client in this project's dependencies, so the CLI is the
    interface to daemon state.

    Raises:
        OSError: the probe could not be run at all.
        subprocess.CalledProcessError: the probe ran and failed. A service
            without containers is a successful probe with empty output, so a
            failure never carries the meaning "not running".
    """
    result = subprocess.run(
        ["docker", "compose", "ps", "--format", "{{.Name}}", service],
        cwd=compose_dir,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return result.stdout.split()


def service_needs_update(compose_dir: str, service: str, env: Optional[Dict[str, str]] = None) -> bool:
    """Check whether a running service differs from its desired definition or image.

    The config hash covers the image reference only. A tag that points to a newer
    image leaves it unchanged, so the image itself is compared as well.

    Args:
        compose_dir: Directory containing docker-compose.yml
        service: Service name to check
        env: Environment variables to pass to docker compose

    Returns:
        True if any running container differs, if none runs, or if the check failed
    """

    def probe(*cmd: str) -> str:
        return subprocess.run(cmd, cwd=compose_dir, env=env, capture_output=True, text=True, check=True).stdout.strip()

    try:
        _, desired_hash = probe("docker", "compose", "config", "--hash", service).split()
        containers = _running_service_containers(compose_dir, service, env)
        if not containers:
            logger.info(f"No running containers for {service}")
            return True

        for identity in probe("docker", "inspect", "--format", CONTAINER_IDENTITY_FORMAT, *containers).splitlines():
            running_hash, running_image, image_reference = identity.split(" ")
            if running_hash != desired_hash:
                logger.info(f"{service} config changed: {running_hash[:12]} -> {desired_hash[:12]}")
                return True
            desired_image = probe("docker", "image", "inspect", "--format", "{{.Id}}", image_reference)
            if running_image != desired_image:
                logger.info(f"{service} image changed: {running_image[:19]} -> {desired_image[:19]}")
                return True
    except (subprocess.CalledProcessError, OSError, ValueError) as exc:
        logger.warning(f"Error checking {service} update status: {exc}")
        return True

    logger.info(f"{service} unchanged ({desired_hash[:12]})")
    return False


def rollout_service(compose_dir: str, service: str, env: Optional[Dict[str, str]] = None) -> None:
    """Perform zero-downtime rollout for a stateless service

    Uses docker-rollout plugin to:
    1. Scale up to 2x instances
    2. Wait for new instances to be healthy
    3. Kill old instances
    4. Scale back to 1x

    A container left behind by a start that failed would take the place of the
    new one, so stopped containers of the service are removed first.

    Args:
        compose_dir: Directory containing docker-compose.yml
        service: Service name to rollout
        env: Environment variables to pass to docker rollout

    Raises:
        subprocess.CalledProcessError: If rollout fails
    """
    logger.info(f"Rolling out {service} from {compose_dir} (zero downtime)")

    try:
        subprocess.run(["docker", "compose", "rm", "--force", service], cwd=compose_dir, env=env, check=True)
        subprocess.run(["docker", "rollout", service], cwd=compose_dir, env=env, check=True)
        logger.debug("%s rolled out successfully", service)
    except subprocess.CalledProcessError as e:
        logger.error("%s rollout failed: %s", service, e)
        raise


def _rollout_changed_services(
    compose_dir: str,
    services: list[str],
    force_rollout: set[str],
    env: Optional[Dict[str, str]],
) -> list[str]:
    """Roll out changed or forced services and return the list of services whose rollout failed."""
    failed_rollouts: list[str] = []
    for service in services:
        if service not in force_rollout and not service_needs_update(compose_dir, service, env):
            logger.info(f"Skipping rollout for {service} (no changes)")
            continue
        try:
            rollout_service(compose_dir, service, env)
        except (subprocess.CalledProcessError, OSError):
            logger.error("Failed to rollout %s; continuing remaining services", service)
            failed_rollouts.append(service)
    return failed_rollouts


def smart_deploy(  # pylint: disable=too-many-positional-arguments  # Public deploy API mirrors compose inputs.
    compose_dir: str,
    compose_file: str = "docker-compose.yml",
    stateless_services: Optional[List[str]] = None,
    env: Optional[Dict[str, str]] = None,
    service_filter: Optional[str] = None,
    force_rollout: set[str] | None = None,
) -> None:
    """Deploy a Docker Compose stack with smart rollout for stateless services

    Process:
    1. Resolve Compose services and pull registry-backed images individually
       (skipping locally built/local-only services)
    2. Select the services to converge: the eligible ones and their dependencies
       (keeping pull-failed services that already have a usable local image,
       while excluding only unstartable services and their transitive dependents)
    3. Hold back the running stateless services that can run twice, and start or
       update the others with docker compose up -d
    4. For each service held back: roll it out with zero downtime if its config or
       image changed or the rollout is forced, otherwise leave it alone
    5. Start or update the services that depend on a service held back
    6. Raise one aggregated error if any pull, probe, start, or rollout failed

    Args:
        compose_dir: Directory containing docker-compose.yml
        compose_file: Name of compose file (default: docker-compose.yml)
        stateless_services: List of service names that are stateless and safe for rollout
        env: Environment variables to pass to docker compose
        service_filter: Optional service name to deploy (if None, deploys all)
        force_rollout: Stateless services to roll out even when nothing in their definition or image changed

    Example:
        # Deploy proxy stack with traefik as stateless
        smart_deploy(
            "proxy",
            stateless_services=["traefik"],
            env=get_env_with_secrets()
        )

        # Deploy upstream project with web service as stateless
        smart_deploy(
            "upstream/myapp",
            stateless_services=["web"],
            env=get_env_with_secrets("myapp")
        )
    """
    if stateless_services is None:
        stateless_services = []
    if force_rollout is None:
        force_rollout = set()

    logger.info("Deploying %s...%s", compose_dir, f" (service: {service_filter})" if service_filter else "")

    compose_path = Path(compose_dir) / compose_file
    all_specs = _load_compose_services(compose_path, env)

    if service_filter:
        if service_filter not in all_specs:
            raise RuntimeError(f"Service '{service_filter}' not found in {compose_dir}/{compose_file}")
        target_services = [service_filter]
    else:
        target_services = list(all_specs.keys())

    logger.info(f"Pulling images for {compose_dir}...")
    failed_pulls = _pull_required_images(compose_path, target_services, all_specs, env)
    eligible_services, deferred_dependents = _select_eligible_services(
        compose_dir,
        target_services,
        all_specs,
        {fp.service for fp in failed_pulls},
        service_filter,
    )

    failures = (
        _converge_services(
            compose_path,
            eligible_services=eligible_services,
            stateless_services=stateless_services,
            all_specs=all_specs,
            force_rollout=force_rollout,
            env=env,
        )
        if eligible_services
        else _ConvergeFailures()
    )

    summary = _format_deploy_failures(failed_pulls, deferred_dependents, failures)
    if summary:
        raise RuntimeError(summary)


# Stack-specific deployment helpers


def deploy_dns_stack(service: Optional[str] = None) -> None:
    """Deploy DNS stack with smart rollout

    DNS services that are stateless: dns-honeypot (if stateless)
    """
    smart_deploy(
        compose_dir=str(root() / "dns"),
        stateless_services=[],  # DNS services typically not stateless (has state/logs)
        env=get_env_with_secrets(),
        service_filter=service,
    )


def _container_mounted_state_drifted(
    container: str,
    desired_static_sha256: str,
    desired_plugin_release: str,
) -> bool:
    """Return True when one running Traefik container differs from desired mounted state."""
    try:
        probe = subprocess.run(
            [
                "docker",
                "exec",
                container,
                "sh",
                "-c",
                "cat /tmp/traefik-static-sha256 && cat /tmp/traefik-bouncer-release",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError:
        logger.info("Traefik container %s lacks mounted-state stamps; rollout required", container)
        return True

    lines = [line.strip() for line in probe.stdout.splitlines() if line.strip()]
    if len(lines) != 2:
        logger.info("Unexpected mounted-state stamp output from %s; rollout required", container)
        return True

    loaded_static_sha256, loaded_plugin_release = lines
    if loaded_static_sha256 != desired_static_sha256:
        logger.info(
            "Traefik container %s static config drifted (%s -> %s); rollout required",
            container,
            loaded_static_sha256[:12],
            desired_static_sha256[:12],
        )
        return True
    if loaded_plugin_release != desired_plugin_release:
        logger.info(
            "Traefik container %s local plugin drifted (%s -> %s); rollout required",
            container,
            loaded_plugin_release,
            desired_plugin_release,
        )
        return True
    return False


def traefik_mounted_state_drifted() -> bool:
    """Return True when any running Traefik container differs from disk static config or local plugin.

    Compares the container-startup digests recorded by ``bin/traefik-entrypoint.sh``
    against the current ``proxy/traefik/traefik.yml`` and active local CrowdSec
    bouncer release so separate artifact runs or retried failed rollouts never
    leave Traefik running an older bind-mounted config or plugin.
    """
    proxy_dir = root() / "proxy"
    containers = _running_service_containers(str(proxy_dir), "traefik", get_env_with_secrets())
    if not containers:
        return False

    traefik_config_file = proxy_dir / "traefik" / "traefik.yml"
    if not traefik_config_file.is_file():
        return True
    desired_static_sha256 = hashlib.sha256(traefik_config_file.read_bytes()).hexdigest()

    itsup_config = load_itsup_config()
    crowdsec_enabled = bool(itsup_config.get("crowdsec", {}).get("enabled", False))
    desired_plugin_release = (current_plugin_release_id() or "") if crowdsec_enabled else "none"

    return any(
        _container_mounted_state_drifted(container, desired_static_sha256, desired_plugin_release)
        for container in containers
    )


def deploy_proxy_stack(service: Optional[str] = None) -> None:
    """Deploy proxy stack with smart rollout

    Stateless services: traefik
    Stateful services: dockerproxy, dns (fast restart ok)
    """
    # Always regenerate proxy artifacts (templates depend on projects/)
    mounted_changed = write_proxy_artifacts()
    needs_mounted_rollout = mounted_changed
    if not needs_mounted_rollout and (service is None or service == "traefik"):
        needs_mounted_rollout = traefik_mounted_state_drifted()

    # Deploy with rollout for traefik only
    smart_deploy(
        compose_dir=str(root() / "proxy"),
        stateless_services=["traefik"],  # Only traefik is stateless
        env=get_env_with_secrets(),
        service_filter=service,
        force_rollout={"traefik"} if needs_mounted_rollout else set(),
    )

    if service is None or service == "traefik":
        prune_superseded_plugin_releases()


def deploy_upstream_project(project: str, service: Optional[str] = None) -> None:
    """Deploy upstream project with smart rollout

    Automatically detects stateless services using convention:
    - Services WITHOUT volumes are stateless (rolled out when they can run twice)
    - Services WITH volumes are stateful (normal restart)

    If project has enabled: false in itsup-project.yml, stops the project instead.

    Args:
        project: Project name
        service: Optional service name to deploy
    """
    # Load project config to check if it's host-only
    compose, traefik_config = load_project(project)

    # Skip deployment for host-only projects (no docker-compose.yml in projects/)
    if not compose or not compose.get("services"):
        logger.debug("%s is host-only (no services), skipping deployment", project)
        return

    # Regenerate artifacts
    logger.info(f"Regenerating {project} config...")
    write_upstream(project)

    # Fail-closed: verify declared egress edge networks exist before deploying a consumer.
    # Edge networks are created by the provider's compose-up; if absent, the consumer
    # will fail at runtime with an opaque Docker error.
    for egress_spec in traefik_config.egress:
        if not egress_spec or ":" not in egress_spec:
            continue
        provider, svc = egress_spec.split(":", 1)
        net = edge_network_name(project, provider, svc)
        result = subprocess.run(
            ["docker", "network", "inspect", net],
            capture_output=True,
            check=False,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"Edge network '{net}' does not exist. " f"Run 'itsup apply {provider}' first to create it."
            )

    # If project is disabled, stop it instead of deploying
    if not traefik_config.enabled:
        logger.info(f"{project} is disabled (enabled: false) - stopping containers...")
        compose_dir = str(root() / "upstream" / project)

        # Stop all containers for this project
        try:
            subprocess.run(
                ["docker", "compose", "down"],
                cwd=compose_dir,
                env=get_env_with_secrets(project),
                check=True,
                capture_output=True,
                text=True,
            )
            logger.debug("%s stopped", project)
        except subprocess.CalledProcessError as e:
            logger.error(f"Failed to stop {project}: {e.stderr}")
            raise

        return

    # Detect stateless services: those WITHOUT volumes
    # Exception: traefik has volumes (logs/acme/config) but we treat it as stateless
    # for zero-downtime rollouts. Assumptions we accept:
    # - ACME cert conflicts are rare during brief rollout window
    # - Log interleaving is acceptable trade-off for zero downtime
    # - Config files are read-only (safe to share)
    stateless_services = []
    for service_name, service_config in compose.get("services", {}).items():
        volumes = service_config.get("volumes", [])
        if not volumes or service_name == "traefik":
            stateless_services.append(service_name)

    if stateless_services:
        logger.info(f"Stateless services in {project}: {', '.join(stateless_services)}")
    else:
        logger.debug(f"No stateless services in {project}")

    # Deploy with smart rollout
    smart_deploy(
        compose_dir=str(root() / "upstream" / project),
        stateless_services=stateless_services,
        env=get_env_with_secrets(project),
        service_filter=service,
    )
