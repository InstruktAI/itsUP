"""
General-purpose deployment with zero-downtime rollout support

This module provides smart deployment functionality that works for any Docker Compose stack:
- DNS stack (dns/)
- Proxy stack (proxy/)
- Upstream projects (upstream/{project}/)

Key features:
- Config hash comparison to detect changes
- Zero-downtime rollout for stateless services
- Skip deployment if nothing changed
"""

import hashlib
import json
import os
import subprocess
from collections import deque
from dataclasses import dataclass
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

# The container-name probe: `docker ps` filtered to one project's service, printing
# bare names. Split around the filter value so the argv stays a named owner.
DOCKER_PS_ARGV_HEAD = ("docker", "ps", "--filter")
DOCKER_PS_ARGV_TAIL = ("--format", "{{.Names}}")
CONTAINER_NAME_FILTER = "name=%s-%s"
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
class _ComposeServiceSpec:
    """Resolved per-service metadata used to classify pulls and dependencies."""

    name: str
    image: str | None
    display_image: str | None
    has_build: bool
    pull_policy: str
    depends_on: tuple[str, ...]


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
    depends_on = (
        tuple(str(dep) for dep in depends_on_raw if str(dep) in known_services)
        if isinstance(depends_on_raw, dict)
        else ()
    )
    return _ComposeServiceSpec(
        name=name,
        image=resolved_image,
        display_image=_safe_display_image(raw_images.get(name), resolved_image, env),
        has_build=bool(cfg.get("build")),
        pull_policy=pull_policy,
        depends_on=depends_on,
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
    failed_pull_set: set[str],
) -> dict[str, list[str]]:
    """Return services in ``target_services`` that transitively depend on any failed pull."""
    blocked: dict[str, list[str]] = {}
    for service in target_services:
        if service in failed_pull_set:
            continue
        blocking: set[str] = set()
        visited: set[str] = {service}
        queue: deque[str] = deque(all_specs[service].depends_on)
        while queue:
            dep = queue.popleft()
            if dep in visited:
                continue
            visited.add(dep)
            if dep in failed_pull_set:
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
    probe_error: str | None,
    up_error: str | None,
    failed_rollouts: list[str],
) -> str:
    """Assemble one concise, secret-safe failure summary across deploy stages."""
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
    if deferred_dependents:
        deferred_items = ", ".join(f"{svc} (requires {', '.join(deps)})" for svc, deps in deferred_dependents.items())
        parts.append(f"Deployment deferred for {deferred_items}")
    if probe_error:
        parts.append(f"Running-state probe failed: {probe_error}")
    if up_error:
        parts.append(f"Container start failed: {up_error}")
    if failed_rollouts:
        parts.append(f"Rollout failed for service(s): {', '.join(failed_rollouts)}")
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


def _start_and_rollout_eligible(
    compose_dir: str,
    compose_path: Path,
    *,
    eligible_services: list[str],
    stateless_targets: list[str],
    has_stateless_config: bool,
    has_pull_failures: bool,
    has_excluded_services: bool,
    service_filter: Optional[str],
    force_rollout: set[str],
    env: Optional[Dict[str, str]],
) -> tuple[str | None, str | None, list[str]]:
    """Run running-state probes, ``up -d``, and conditional rollouts for eligible services."""
    services_running_before: dict[str, bool] = {}
    if stateless_targets:
        try:
            for service in stateless_targets:
                services_running_before[service] = service_is_running(compose_dir, service)
        except (subprocess.CalledProcessError, OSError) as exc:
            if not has_pull_failures:
                raise
            return str(exc), None, []

    up_cmd = ["docker", "compose", "-f", str(compose_path), "up", "-d"]
    if has_excluded_services:
        up_cmd.extend(eligible_services)
    elif service_filter:
        up_cmd.append(service_filter)

    logger.info(f"Starting services in {compose_dir}...")
    try:
        subprocess.run(up_cmd, env=env, check=True)
    except (subprocess.CalledProcessError, OSError) as exc:
        if not has_pull_failures:
            raise
        return None, str(exc), []

    if stateless_targets:
        logger.info(f"Checking stateless services for rollout: {', '.join(stateless_targets)}")
        failed_rollouts = _rollout_eligible_services(
            compose_dir, stateless_targets, services_running_before, force_rollout, env
        )
        return None, None, failed_rollouts

    if not has_stateless_config:
        logger.debug(f"No stateless services configured for {compose_dir}")
    return None, None, []


def service_is_running(compose_dir: str, service: str) -> bool:
    """Check if a service has running containers

    Args:
        compose_dir: Directory containing docker-compose.yml
        service: Service name to check

    Returns:
        True if service has running containers, False otherwise

    Raises:
        OSError: the probe could not be run at all.
        subprocess.CalledProcessError: the probe ran and failed — an unreachable
            daemon, not an absent service. `docker ps` exits zero with empty
            output when nothing matches, so a non-zero exit never carries the
            meaning "not running".

        Neither is reported as False. The caller skips a zero-downtime rollout on
        a False, so a probe that failed must not be indistinguishable from a
        service that is genuinely absent.
    """
    # Get project name from compose_dir (for container naming)
    project_name = Path(compose_dir).name

    # Find running containers for this service. Docker exposes no Python API this
    # project depends on — there is no docker SDK in its dependencies — so the CLI
    # is the only available interface to daemon state.
    container_filter = CONTAINER_NAME_FILTER % (project_name, service)
    result = subprocess.run(
        [*DOCKER_PS_ARGV_HEAD, container_filter, *DOCKER_PS_ARGV_TAIL],
        capture_output=True,
        text=True,
        check=True,
    )

    containers = [c for c in result.stdout.splitlines() if c]
    return len(containers) > 0


def service_needs_update(  # pylint: disable=too-many-return-statements  # Each probe outcome has a distinct diagnostic.
    compose_dir: str, service: str, env: Optional[Dict[str, str]] = None
) -> bool:
    """Check if a service's image or config changed via hash comparison

    Args:
        compose_dir: Directory containing docker-compose.yml
        service: Service name to check
        env: Environment variables to pass to docker compose

    Returns:
        True if service needs update, False if unchanged
    """
    try:
        # Get current config hash from docker-compose.yml
        result = subprocess.run(
            ["docker", "compose", "config", "--hash", service],
            cwd=compose_dir,
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        output = result.stdout.strip()

        if not output:
            logger.debug(f"No config hash output for {service} in {compose_dir}")
            return True

        # Output format: "service hash"
        parts = output.split()
        if len(parts) < 2:
            logger.debug(f"Unexpected hash output format for {service}: {output}")
            return True

        current_hash = parts[1]

        # Get project name from compose_dir (for container naming)
        project_name = Path(compose_dir).name if compose_dir not in ("proxy", "dns") else compose_dir

        # Find running containers for this service
        container_filter = f"name={project_name}-{service}"
        result = subprocess.run(
            ["docker", "ps", "--filter", container_filter, "--format", "{{.Names}}"],
            capture_output=True,
            text=True,
            check=True,
        )

        containers = [c for c in result.stdout.strip().split("\n") if c]

        if not containers:
            logger.info(f"No running containers for {service} (filter: {container_filter})")
            return True  # Service not running, needs update

        # Get hash from first running container's label
        result = subprocess.run(
            [
                "docker",
                "inspect",
                containers[0],
                "--format",
                '{{index .Config.Labels "com.docker.compose.config-hash"}}',
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        running_hash = result.stdout.strip()

        if not running_hash:
            logger.debug(f"No config hash label on container {containers[0]}")
            return True

        if current_hash != running_hash:
            logger.info(f"{service} config changed: {running_hash[:12]} -> {current_hash[:12]}")
            return True

        logger.info(f"{service} config unchanged ({current_hash[:12]})")
        return False

    except subprocess.CalledProcessError as e:
        logger.warning(f"Error checking {service} update status: {e}")
        return True  # On error, assume update needed
    except Exception as e:  # pylint: disable=broad-exception-caught  # Probe failures intentionally fail safe.
        logger.warning(f"Unexpected error checking {service}: {e}")
        return True


def rollout_service(compose_dir: str, service: str, env: Optional[Dict[str, str]] = None) -> None:
    """Perform zero-downtime rollout for a stateless service

    Uses docker-rollout plugin to:
    1. Scale up to 2x instances
    2. Wait for new instances to be healthy
    3. Kill old instances
    4. Scale back to 1x

    Args:
        compose_dir: Directory containing docker-compose.yml
        service: Service name to rollout
        env: Environment variables to pass to docker rollout

    Raises:
        subprocess.CalledProcessError: If rollout fails
    """
    logger.info(f"Rolling out {service} from {compose_dir} (zero downtime)")

    try:
        subprocess.run(["docker", "rollout", service], cwd=compose_dir, env=env, check=True)
        logger.debug("%s rolled out successfully", service)
    except subprocess.CalledProcessError as e:
        logger.error("%s rollout failed: %s", service, e)
        raise


def _rollout_eligible_services(
    compose_dir: str,
    stateless_targets: list[str],
    services_running_before: dict[str, bool],
    force_rollout: set[str],
    env: Optional[Dict[str, str]],
) -> list[str]:
    """Roll out changed stateless services and return the list of services whose rollout failed."""
    failed_rollouts: list[str] = []
    for service in stateless_targets:
        if not services_running_before.get(service, False):
            logger.info(f"Skipping rollout for {service} (first-time deployment)")
            continue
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
    2. Deploy eligible services with docker compose up -d (keeping pull-failed
       services that already have a usable local image running/updated, while
       excluding only unstartable services and their transitive dependents)
    3. For each eligible stateless service:
       - Check if config changed (hash comparison)
       - If changed: perform zero-downtime rollout
       - If unchanged: skip rollout
    4. Raise one aggregated error if any pull, probe, start, or rollout failed

    Args:
        compose_dir: Directory containing docker-compose.yml
        compose_file: Name of compose file (default: docker-compose.yml)
        stateless_services: List of service names that are stateless and safe for rollout
        env: Environment variables to pass to docker compose
        service_filter: Optional service name to deploy (if None, deploys all)
        force_rollout: Stateless services to roll out even when their compose hash is unchanged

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

    probe_error, up_error, failed_rollouts = (
        _start_and_rollout_eligible(
            compose_dir,
            compose_path,
            eligible_services=eligible_services,
            stateless_targets=[svc for svc in stateless_services if svc in set(eligible_services)],
            has_stateless_config=bool(stateless_services),
            has_pull_failures=bool(failed_pulls),
            has_excluded_services=len(eligible_services) < len(target_services),
            service_filter=service_filter,
            force_rollout=force_rollout,
            env=env,
        )
        if (not failed_pulls or eligible_services)
        else (None, None, [])
    )

    if failed_pulls or probe_error or up_error or failed_rollouts:
        raise RuntimeError(
            _format_deploy_failures(failed_pulls, deferred_dependents, probe_error, up_error, failed_rollouts)
        )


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


def _running_service_containers(compose_dir: str, service: str) -> list[str]:
    """Return running container names for a compose service."""
    project_name = Path(compose_dir).name
    container_filter = CONTAINER_NAME_FILTER % (project_name, service)
    result = subprocess.run(
        [*DOCKER_PS_ARGV_HEAD, container_filter, *DOCKER_PS_ARGV_TAIL],
        capture_output=True,
        text=True,
        check=True,
    )
    return [c for c in result.stdout.splitlines() if c]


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
    containers = _running_service_containers(str(proxy_dir), "traefik")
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
    - Services WITHOUT volumes are stateless (safe for rollout)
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
                env=get_env_with_secrets(project, allow_unreadable=True),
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
