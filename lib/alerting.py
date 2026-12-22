"""Failure-alert composition and dispatch, plus the apply deadman assertion.

itsUP composes the alert; the operator's `alert.command` template owns the
transport (see `project/spec/itsup-config#alert-command`). This module never
names a transport and never writes a resolved secret to any diagnostic.
"""

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

from instrukt_ai_logging import get_logger

from lib.data import load_itsup_config, load_secrets
from lib.paths import root

logger = get_logger(f"itsup.{__name__}")

JOURNAL_LINES = 20
JOURNAL_TIMEOUT_SECONDS = 10
DISPATCH_TIMEOUT_SECONDS = 30
DEPLOY_DETAIL_MAX_LINES = 20
ALERT_DIAGNOSTIC_MAX_CHARS = 300
ALERT_DIAGNOSTIC_HEAD_CHARS = 120
ALERT_UNIT_ENV_VAR = "ITSUP_ALERT_UNIT"

DEADMAN_WINDOW_SECONDS = 26 * 60 * 60  # 03:00 cadence plus two hours slack
APPLY_STAMP_FILENAME = "apply-success"
DEADMAN_MARKER_FILENAME = "deadman-alerted"
ALERT_STATE_FILENAME = ".itsup-alert-state.json"
DEADMAN_UNIT_IDENTITY = "itsup-apply-deadman"
DRIFT_UNIT_IDENTITY = "itsup-unit-drift"
RECONCILE_UNIT_IDENTITY = "itsup-reconcile"
UPDATE_UNIT_IDENTITY_PREFIX = "itsup-update-"
TEST_UNIT_IDENTITY = "itsup-alert-test"
DRIFT_UNITS_FLAG = "--drift-units"
DRIFT_UNITS_CSV_SEPARATOR = ","
TEST_ALERT_FLAG = "--test"

DRIFT_ALERT_SUPPRESSED_DETAIL = "alert.command not configured; suppressing drift alert for {units}"
DRIFT_UNIT_LIST_DISPLAY_SEPARATOR = ", "

DRIFT_BODY_TEMPLATE = (
    "itsUP alert: {count} systemd unit(s) drifted from delivered templates\n{units}\n\nRemedy: make install-runtime"
)
DRIFT_BODY_UNIT_BULLET = "  - {unit}"
DRIFT_BODY_UNIT_SEPARATOR = "\n"
TEST_ALERT_BODY = "itsUP alert: test alert\n\nManual test alert sent to verify the configured alert.command route."

DEFAULT_STATE_DIRECTORY = Path("/var/lib/itsup")
DEFAULT_RUNTIME_DIRECTORY = Path("/run/itsup")

_PLACEHOLDER_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


class AlertConfigError(Exception):
    """The `alert.command` boundary rejected the configured value."""


class AlertStatus(StrEnum):
    """Outcome category for a send-alert or deadman-assertion attempt."""

    SUPPRESSED = "suppressed"  # no command configured
    SENT = "sent"  # the command ran and exited zero
    FAILED = "failed"  # the command could not run, or exited non-zero
    SILENT = "silent"  # deadman only: apply is within the window
    SUPPRESSED_REPEAT = "suppressed_repeat"  # deadman only: already alerted for this stale period


class AlertHealthStatus(StrEnum):
    """Read-only health classification for `make status`."""

    OK = "ok"
    UNCONFIGURED = "unconfigured"
    FAILED = "failed"


@dataclass(frozen=True)
class AlertOutcome:
    """Result of a send-alert or deadman-assertion attempt.

    `detail` never carries a resolved argument or a raw exception message —
    see `project/spec/itsup-config#alert-command`.
    """

    status: AlertStatus
    detail: str


@dataclass(frozen=True)
class AlertHealth:
    """Read-only status of the configured alert command and last attempt."""

    status: AlertHealthStatus
    detail: str


@dataclass(frozen=True)
class _AlertCommandConfig:
    """Validated pre-resolution `alert.command` and `alert.env` templates."""

    argv_template: list[str]
    env_template: dict[str, str]


@dataclass(frozen=True)
class _ResolvedAlertInvocation:
    """Resolved subprocess argv, declared env overlay, and secret values to redact."""

    argv: list[str]
    env: dict[str, str]
    resolved_secrets: tuple[str, ...]


def send_alert(unit: str) -> AlertOutcome:
    """Compose and dispatch an alert for a unit that just entered `failed`."""
    return _resolve_and_dispatch(
        load_itsup_config(),
        unit_identity=unit,
        body_factory=lambda: _compose_unit_body(unit),
        suppressed_detail=f"alert.command not configured; suppressing alert for {unit}",
    )


def check_deadman() -> AlertOutcome:
    """Assert the last successful apply is within the expected window.

    Guarded by a runtime-directory marker so one stale period yields exactly
    one alert; the marker is cleared on the next fresh observation so a later
    distinct stale period alerts again.
    """
    state_dir = _state_directory()
    runtime_dir = _runtime_directory()
    stamp = state_dir / APPLY_STAMP_FILENAME
    marker = runtime_dir / DEADMAN_MARKER_FILENAME

    age = _stamp_age_seconds(stamp)

    if age <= DEADMAN_WINDOW_SECONDS:
        marker.unlink(missing_ok=True)
        return AlertOutcome(status=AlertStatus.SILENT, detail="last successful apply is within the expected window")

    if marker.exists():
        return AlertOutcome(
            status=AlertStatus.SUPPRESSED_REPEAT, detail="deadman already alerted for this stale period"
        )

    # Written before dispatch, not after: a failed or crashed attempt must not
    # retry every 5 minutes for the rest of the stale period (D2's "not
    # retried" semantic extended to the deadman path).
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()

    detail_suffix = f"(age={_format_duration(age)}, window={_format_duration(DEADMAN_WINDOW_SECONDS)})"

    return _resolve_and_dispatch(
        load_itsup_config(),
        unit_identity=DEADMAN_UNIT_IDENTITY,
        body_factory=lambda: _compose_deadman_body(age),
        suppressed_detail=f"alert.command not configured; suppressing deadman alert {detail_suffix}",
    )


def send_drift_alert(units: list[str]) -> AlertOutcome:
    """Compose and dispatch an alert for units drifted from their delivered templates."""
    return _resolve_and_dispatch(
        load_itsup_config(),
        unit_identity=DRIFT_UNIT_IDENTITY,
        body_factory=lambda: _compose_drift_body(units),
        suppressed_detail=DRIFT_ALERT_SUPPRESSED_DETAIL.format(units=DRIFT_UNIT_LIST_DISPLAY_SEPARATOR.join(units)),
    )


def send_deploy_alert(operation: str, detail: str, *, unit_identity: str) -> AlertOutcome:
    """Compose and dispatch an alert for a failed background reconcile or update."""
    return _resolve_and_dispatch(
        load_itsup_config(),
        unit_identity=unit_identity,
        body_factory=lambda: _compose_deploy_body(operation, detail),
        suppressed_detail=f"alert.command not configured; suppressing deployment alert for {operation}",
    )


def send_test_alert() -> AlertOutcome:
    """Send one explicit test alert through the configured `alert.command`.

    Unlike failure hooks, an unconfigured `alert.command` returns FAILED so an
    operator testing their alert route never mistakes silence for delivery.
    """
    config = load_itsup_config()
    try:
        alert_config = _resolve_alert_config(config)
    except AlertConfigError as exc:
        _record_alert_attempt(AlertStatus.FAILED, unit_identity=TEST_UNIT_IDENTITY, detail=str(exc))
        raise

    if alert_config is None:
        return AlertOutcome(
            status=AlertStatus.FAILED,
            detail="alert.command is not configured; cannot send test alert",
        )

    secrets = load_secrets(None)
    return _dispatch(alert_config, secrets, unit_identity=TEST_UNIT_IDENTITY, body=TEST_ALERT_BODY)


def notify_deploy_failure(operation: str, detail: str, *, unit_identity: str) -> None:
    """Best-effort deployment failure alert. Never raises or aborts a deploy."""
    try:
        outcome = send_deploy_alert(operation, detail, unit_identity=unit_identity)
        if outcome.status == AlertStatus.FAILED:
            logger.error("alert: %s", outcome.detail)
        else:
            logger.info("alert: %s", outcome.detail)
    except AlertConfigError as exc:
        logger.error("alert: %s", exc)
    except Exception as exc:  # pylint: disable=broad-exception-caught
        logger.warning("alert: failed to dispatch deployment alert for %s: %s", operation, exc)


def check_alert_health() -> AlertHealth:
    """Evaluate `alert.command` and `alert.env` readiness and the last attempt outcome.

    Never emits a resolved secret value in its diagnostic text.
    """
    try:
        alert_config = _resolve_alert_config(load_itsup_config())
    except AlertConfigError as exc:
        return AlertHealth(status=AlertHealthStatus.FAILED, detail=str(exc))

    if alert_config is None:
        return AlertHealth(
            status=AlertHealthStatus.UNCONFIGURED,
            detail="alert.command is not configured; failure alerts will be suppressed",
        )

    secrets = load_secrets(None)
    try:
        invocation = _resolve_alert_invocation(alert_config, secrets)
    except AlertConfigError as exc:
        return AlertHealth(status=AlertHealthStatus.FAILED, detail=str(exc))

    display_exe = alert_config.argv_template[0]
    if not _command_is_runnable(invocation.argv[0]):
        return AlertHealth(
            status=AlertHealthStatus.FAILED,
            detail=f"alert.command executable cannot run ({display_exe})",
        )

    return _check_last_alert_health(display_exe)


def _check_last_alert_health(display_exe: str) -> AlertHealth:
    """Evaluate the recorded last alert attempt for a runnable alert command."""
    state_path = _alert_state_path()
    if not state_path.exists():
        return AlertHealth(
            status=AlertHealthStatus.OK,
            detail=f"alert.command is runnable ({display_exe})",
        )

    last_state = _read_last_alert_state(state_path)
    if last_state is None:
        return AlertHealth(
            status=AlertHealthStatus.FAILED,
            detail="last alert attempt state is unreadable",
        )

    last_status, timestamp, unit, detail = last_state
    if last_status == AlertStatus.FAILED.value:
        return AlertHealth(
            status=AlertHealthStatus.FAILED,
            detail=f"last alert attempt failed at {timestamp} ({unit}): {detail}",
        )

    return AlertHealth(
        status=AlertHealthStatus.OK,
        detail=f"alert.command is runnable ({display_exe}); last alert sent at {timestamp} ({unit})",
    )


def _resolve_and_dispatch(
    config: dict[str, Any],
    *,
    unit_identity: str,
    body_factory: Callable[[], str],
    suppressed_detail: str,
) -> AlertOutcome:
    try:
        alert_config = _resolve_alert_config(config)
    except AlertConfigError as exc:
        _record_alert_attempt(AlertStatus.FAILED, unit_identity=unit_identity, detail=str(exc))
        raise

    if alert_config is None:
        return AlertOutcome(status=AlertStatus.SUPPRESSED, detail=suppressed_detail)

    secrets = load_secrets(None)
    body = body_factory()
    return _dispatch(alert_config, secrets, unit_identity=unit_identity, body=body)


def _resolve_alert_config(config: dict[str, Any]) -> _AlertCommandConfig | None:
    """Extract and boundary-validate `alert.command` and `alert.env`, pre-resolution.

    Returns None only when the `alert` key or `alert.command` value is
    genuinely absent (missing or null) — a clean no-op. A malformed present
    value raises `AlertConfigError` naming the offending key rather than being
    silently treated as unset.
    """
    alert_config = config.get("alert")
    if alert_config is None:
        return None
    if not isinstance(alert_config, dict):
        raise AlertConfigError(f"alert must be a mapping, got {type(alert_config).__name__}")

    template = alert_config.get("command")
    if template is None:
        return None

    if not isinstance(template, str):
        raise AlertConfigError(f"alert.command must be a string, got {type(template).__name__}")

    try:
        argv_template = shlex.split(template)
    except ValueError as exc:
        raise AlertConfigError(f"alert.command is not valid shell syntax: {exc}") from exc

    if not argv_template:
        raise AlertConfigError("alert.command splits to an empty argument vector")

    env_template = _resolve_env_template(alert_config.get("env"))
    return _AlertCommandConfig(argv_template=argv_template, env_template=env_template)


def _resolve_env_template(raw_env: Any) -> dict[str, str]:
    """Validate optional `alert.env` mapping before placeholder resolution."""
    if raw_env is None:
        return {}
    if not isinstance(raw_env, dict):
        raise AlertConfigError(f"alert.env must be a mapping, got {type(raw_env).__name__}")

    env_template: dict[str, str] = {}
    for key, value in raw_env.items():
        if not isinstance(key, str):
            raise AlertConfigError(f"alert.env keys must be strings, got {type(key).__name__}")
        if not _ENV_NAME_RE.fullmatch(key):
            raise AlertConfigError(f"alert.env contains invalid variable name {key!r}")
        if key == ALERT_UNIT_ENV_VAR:
            raise AlertConfigError(f"alert.env cannot override reserved variable {ALERT_UNIT_ENV_VAR}")
        if not isinstance(value, str):
            raise AlertConfigError(f"alert.env.{key} must be a string, got {type(value).__name__}")
        env_template[key] = value
    return env_template


def _resolve_alert_invocation(
    alert_config: _AlertCommandConfig,
    secrets: dict[str, str],
) -> _ResolvedAlertInvocation:
    """Resolve `${VAR}` placeholders in `alert.command` and `alert.env` fail-closed."""
    resolved_secrets: list[str] = []
    argv = [
        _resolve_token(token, secrets, field_name="alert.command", resolved_secrets=resolved_secrets)
        for token in alert_config.argv_template
    ]
    env = {
        key: _resolve_token(value, secrets, field_name=f"alert.env.{key}", resolved_secrets=resolved_secrets)
        for key, value in alert_config.env_template.items()
    }
    return _ResolvedAlertInvocation(argv=argv, env=env, resolved_secrets=tuple(resolved_secrets))


def _resolve_token(
    token: str,
    secrets: dict[str, str],
    *,
    field_name: str,
    resolved_secrets: list[str],
) -> str:
    """Substitute `${VAR}` placeholders within one template value and record secrets."""

    def _replace(match: "re.Match[str]") -> str:
        name = match.group(1)
        value = secrets.get(name)
        if not value:
            raise AlertConfigError(f"{field_name} references unresolved placeholder ${{{name}}}")
        resolved_secrets.append(value)
        return value

    return _PLACEHOLDER_RE.sub(_replace, token)


def _normalize_single_line(text: str) -> str:
    """Strip ANSI escapes and collapse control characters/whitespace to one line."""
    without_ansi = _ANSI_ESCAPE_RE.sub("", text)
    return " ".join(_CONTROL_CHAR_RE.sub(" ", without_ansi).split())


def _redaction_candidates(resolved_secrets: tuple[str, ...]) -> list[str]:
    """Build deduplicated longest-first secret forms for single-pass redaction."""
    candidates: set[str] = set()
    for secret in resolved_secrets:
        if not secret:
            continue
        normalized = _normalize_single_line(secret)
        if normalized:
            candidates.add(normalized)
        if "\n" in secret or "\r" in secret:
            for line in secret.splitlines():
                line_norm = _normalize_single_line(line)
                if line_norm:
                    candidates.add(line_norm)
        for encoded in (quote(secret, safe=""), quote(secret), quote_plus(secret)):
            if encoded:
                candidates.add(encoded)
        stripped = secret.strip()
        if stripped and stripped != secret:
            for encoded in (quote(stripped, safe=""), quote(stripped), quote_plus(stripped)):
                if encoded:
                    candidates.add(encoded)
    return sorted(candidates, key=len, reverse=True)


def _sanitize_diagnostic(text: str, resolved_secrets: tuple[str, ...]) -> str:
    """Redact all resolved secrets on the full text before bounding length."""
    cleaned = _normalize_single_line(text)
    if not cleaned:
        return ""

    candidates = _redaction_candidates(resolved_secrets)
    if candidates:
        pattern = re.compile("|".join(re.escape(candidate) for candidate in candidates))
        cleaned = pattern.sub("[REDACTED]", cleaned)

    if len(cleaned) <= ALERT_DIAGNOSTIC_MAX_CHARS:
        return cleaned

    ellipsis = " ... "
    tail_chars = ALERT_DIAGNOSTIC_MAX_CHARS - ALERT_DIAGNOSTIC_HEAD_CHARS - len(ellipsis)
    return f"{cleaned[:ALERT_DIAGNOSTIC_HEAD_CHARS].rstrip()}{ellipsis}{cleaned[-tail_chars:].lstrip()}"


def _coerce_subprocess_text(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _format_failure_diagnostic(
    stderr: str | bytes | None,
    stdout: str | bytes | None,
    resolved_secrets: tuple[str, ...],
) -> str:
    primary = _coerce_subprocess_text(stderr)
    raw = primary if primary.strip() else _coerce_subprocess_text(stdout)
    return _sanitize_diagnostic(raw, resolved_secrets)


def _command_is_runnable(executable: str) -> bool:
    """Return True when `executable` resolves to an existing executable file."""
    if os.sep in executable or (os.altsep is not None and os.altsep in executable):
        candidate = Path(executable)
        if not candidate.is_absolute():
            candidate = root() / candidate
        return candidate.is_file() and os.access(candidate, os.X_OK)
    return shutil.which(executable) is not None


def _alert_state_path() -> Path:
    """Host-local record of the last alert delivery attempt."""
    return root() / ALERT_STATE_FILENAME


def _record_alert_attempt(status: AlertStatus, *, unit_identity: str, detail: str) -> None:
    """Atomically record the last alert attempt outcome; best-effort only."""
    if status not in (AlertStatus.SENT, AlertStatus.FAILED):
        return

    payload = {
        "status": status.value,
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "unit": unit_identity,
        "detail": detail,
    }
    state_path = _alert_state_path()
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=state_path.parent,
            prefix=f"{ALERT_STATE_FILENAME}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            json.dump(payload, handle)
            handle.write("\n")
        os.replace(tmp_path, state_path)
    except OSError as exc:
        logger.warning("alert: failed to record last alert state: %s", exc)
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _read_last_alert_state(state_path: Path) -> tuple[str, str, str, str] | None:
    """Read and validate the recorded last alert attempt, or None if unreadable."""
    try:
        raw = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None

    if not isinstance(raw, dict):
        return None
    status = raw.get("status")
    timestamp = raw.get("timestamp")
    unit = raw.get("unit")
    detail = raw.get("detail")
    if status not in (AlertStatus.SENT.value, AlertStatus.FAILED.value):
        return None
    if not isinstance(timestamp, str) or not timestamp:
        return None
    if not isinstance(unit, str) or not unit or not isinstance(detail, str):
        return None
    return status, timestamp, unit, detail


def _record_failure(unit_identity: str, base: str, diagnostic: str) -> AlertOutcome:
    detail = f"{base}: {diagnostic}" if diagnostic else base
    outcome = AlertOutcome(status=AlertStatus.FAILED, detail=detail)
    _record_alert_attempt(AlertStatus.FAILED, unit_identity=unit_identity, detail=outcome.detail)
    return outcome


def _dispatch(
    alert_config: _AlertCommandConfig,
    secrets: dict[str, str],
    *,
    unit_identity: str,
    body: str,
) -> AlertOutcome:
    """Resolve placeholders and run the operator's command, body on stdin.

    Never reports a resolved secret value in any diagnostic — only the
    pre-resolution executable token, exit/timeout/OS status, and bounded
    secret-redacted diagnostic detail.
    """
    try:
        invocation = _resolve_alert_invocation(alert_config, secrets)
    except AlertConfigError as exc:
        _record_alert_attempt(AlertStatus.FAILED, unit_identity=unit_identity, detail=str(exc))
        raise

    env = {**os.environ, **invocation.env, ALERT_UNIT_ENV_VAR: unit_identity}
    display_exe = alert_config.argv_template[0]

    try:
        # The operator's configured transport is an arbitrary external
        # executable named only in projects/itsup.yml; there is no Python-
        # native alternative to running it.
        result = subprocess.run(
            invocation.argv,
            input=body,
            capture_output=True,
            text=True,
            env=env,
            shell=False,
            check=False,
            timeout=DISPATCH_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        diagnostic = _format_failure_diagnostic(exc.stderr, exc.stdout, invocation.resolved_secrets)
        return _record_failure(
            unit_identity,
            f"alert.command ({display_exe}) timed out after {DISPATCH_TIMEOUT_SECONDS}s",
            diagnostic,
        )
    except OSError as exc:
        diagnostic = _sanitize_diagnostic(exc.strerror or "", invocation.resolved_secrets)
        return _record_failure(unit_identity, f"alert.command ({display_exe}) failed to execute", diagnostic)

    if result.returncode != 0:
        diagnostic = _format_failure_diagnostic(result.stderr, result.stdout, invocation.resolved_secrets)
        return _record_failure(
            unit_identity,
            f"alert.command ({display_exe}) exited with status {result.returncode}",
            diagnostic,
        )

    outcome = AlertOutcome(status=AlertStatus.SENT, detail=f"alert dispatched for {unit_identity}")
    _record_alert_attempt(AlertStatus.SENT, unit_identity=unit_identity, detail=outcome.detail)
    return outcome


def _read_journal(unit: str) -> tuple[str, bool]:
    """Return the unit's last journal lines, and whether the read degraded."""
    try:
        # journalctl is systemd's own journal reader; no Python-native API
        # reads the systemd journal without adding a new dependency.
        result = subprocess.run(
            ["journalctl", "-u", unit, "-n", str(JOURNAL_LINES), "--no-pager"],
            capture_output=True,
            text=True,
            timeout=JOURNAL_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("alert: journal read failed for %s: %s", unit, exc)
        return "", True

    if result.returncode != 0:
        logger.warning("alert: journalctl exited %s for %s", result.returncode, unit)
        return "", True

    return result.stdout, False


def _compose_unit_body(unit: str) -> str:
    """Compose the alert body for a failed unit: identity plus journal context.

    The failure event must still escape even when journal context is
    unavailable — an alert without context beats no alert — so a degraded
    read composes an explicit marker rather than a shorter, unmarked body.
    """
    journal_text, degraded = _read_journal(unit)
    lines = [f"itsUP alert: unit {unit} failed", ""]
    if degraded:
        lines.append("(journal context unavailable — see the alert composer's diagnostic log)")
    else:
        lines.append(f"Last {JOURNAL_LINES} journal lines:")
        lines.append(journal_text)
    return "\n".join(lines)


def _compose_drift_body(units: list[str]) -> str:
    unit_lines = DRIFT_BODY_UNIT_SEPARATOR.join(DRIFT_BODY_UNIT_BULLET.format(unit=unit) for unit in units)
    return DRIFT_BODY_TEMPLATE.format(count=len(units), units=unit_lines)


def _compose_deploy_body(operation: str, detail: str) -> str:
    lines = [f"itsUP alert: {operation} failed"]
    cleaned = detail.strip()
    if cleaned:
        lines.append("")
        lines.extend(cleaned.splitlines()[-DEPLOY_DETAIL_MAX_LINES:])
    return "\n".join(lines)


def _compose_deadman_body(age_seconds: float) -> str:
    return (
        f"itsUP alert: deadman assertion tripped\n"
        f"Last successful apply is stale: age={_format_duration(age_seconds)}, "
        f"window={_format_duration(DEADMAN_WINDOW_SECONDS)}"
    )


def _format_duration(seconds: float) -> str:
    if seconds == float("inf"):
        return "unknown (no successful apply recorded)"
    return f"{seconds / 3600:.1f}h"


def _state_directory() -> Path:
    """Resolve the state directory from the supervisor's exported environment."""
    value = os.environ.get("STATE_DIRECTORY")
    return Path(value) if value else DEFAULT_STATE_DIRECTORY


def _runtime_directory() -> Path:
    """Resolve the runtime directory from the supervisor's exported environment."""
    value = os.environ.get("RUNTIME_DIRECTORY")
    return Path(value) if value else DEFAULT_RUNTIME_DIRECTORY


def _stamp_age_seconds(stamp: Path) -> float:
    """Age of the last-successful-apply stamp; a missing stamp counts as stale."""
    try:
        mtime = stamp.stat().st_mtime
    except FileNotFoundError:
        return float("inf")
    return time.time() - mtime
