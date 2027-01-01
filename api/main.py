#!/usr/bin/env python3
import os
import platform
import shutil
import signal
import subprocess
import sys
from functools import cache
from http import HTTPStatus
from pathlib import Path
from typing import List
from urllib.parse import urlparse

import dotenv
import uvicorn
from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException
from fastapi.responses import FileResponse, RedirectResponse
from instrukt_ai_logging import get_logger

# Add parent directory to path for imports
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from lib import supervisor
from lib.alerting import (
    DRIFT_UNITS_CSV_SEPARATOR,
    DRIFT_UNITS_FLAG,
    UPDATE_UNIT_IDENTITY_PREFIX,
    notify_deploy_failure,
)
from lib.auth import verify_apikey
from lib.data import list_projects
from lib.log_setup import configure_daemon_logging
from lib.paths import root
from lib.reconcile import reconcile
from lib.supervisor import Unit

dotenv.load_dotenv()

app = FastAPI(title="itsUP API", version="2.0")
logger = get_logger(f"itsup.{__name__}")

LINUX_PLATFORM = "Linux"
CHECK_DRIFT_FLAG = "--check-drift"
INSTALL_BRINGUP_SCRIPT_RELATIVE_PATH = "bin/install-bringup.sh"
ALERT_SCRIPT_RELATIVE_PATH = "bin/alert.py"
VENV_PYTHON_RELATIVE_PATH = ".venv/bin/python"
UNIT_DRIFT_DISPLAY_SEPARATOR = ", "

UNIT_DRIFT_LINUX_ONLY_LOG = "Unit-drift check is Linux-only; skipping on %s"
UNIT_DRIFT_CHECK_FAILED_LOG = "Unit-drift check failed: %s"
UNIT_DRIFT_DETECTED_LOG = (
    "Unit-template drift detected (%s); run `make install-runtime` to install the delivered templates"
)
UNIT_DRIFT_CHECK_RAISED_LOG = "Unit-drift check raised: %s"
ITSUP_PUBLIC_REPO_URL = "https://github.com/InstruktAI/itsUP.git"
GIT_FETCH_TIMEOUT_SECONDS = 60
GIT_RESET_TIMEOUT_SECONDS = 30
ALLOWED_FILE_CONTENT_TYPES = {".lsrules": "application/json"}
ALLOWED_FILE_EXTENSIONS = set(ALLOWED_FILE_CONTENT_TYPES)


@cache
def _uv_bin() -> str:
    """Resolve uv's absolute path once. This process runs under systemd/launchd
    supervision with a minimal PATH that may omit ~/.local/bin — the default
    install location of the standalone Astral installer — so a bare "uv" name
    is not reliable here, unlike every other subprocess call in this module."""
    uv_path = shutil.which("uv")
    if uv_path is None:
        raise RuntimeError("uv not found on PATH; required to sync dependencies during self-update")
    return uv_path


def _run_itsup_apply(env: dict[str, str], project: str | None = None) -> None:
    """Run `itsup apply [project]`, logging output and preserving stderr on failure."""
    cmd = [str(root() / ".venv" / "bin" / "itsup"), "apply"]
    if project is not None:
        cmd.append(project)
    result = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
    if result.stdout and result.stdout.strip():
        logger.info("apply stdout:\n%s", result.stdout.strip())
    if result.returncode != 0:
        if result.stderr and result.stderr.strip():
            logger.error("apply stderr:\n%s", result.stderr.strip())
        raise subprocess.CalledProcessError(result.returncode, cmd, output=result.stdout, stderr=result.stderr)
    if result.stderr and result.stderr.strip():
        logger.info("apply stderr:\n%s", result.stderr.strip())


def _failure_detail(exc: Exception) -> str:
    if isinstance(exc, subprocess.CalledProcessError) and exc.stderr and exc.stderr.strip():
        return exc.stderr.strip()
    return str(exc)


def _handle_update_upstream(project: str, service: str = None) -> None:
    """Handle incoming requests to update the upstream - delegates to itsup apply command"""
    target = f"{project}/{service}" if service else project
    try:
        logger.info(f"Updating {target} via webhook...")
        # Use the CLI command which has all the logic. Pass ITSUP_ROOT so the
        # child itsup resolves the same install root regardless of the API's env.
        env = {**os.environ, "ITSUP_ROOT": str(root())}
        _run_itsup_apply(env, project)
        logger.info(f"✓ {target} updated successfully")
    except Exception as e:
        detail = _failure_detail(e)
        logger.error("✗ Failed to update %s: %s", target, detail)
        notify_deploy_failure(
            f"image update for {target}",
            detail,
            unit_identity=f"{UPDATE_UNIT_IDENTITY_PREFIX}{project}",
        )
        raise


def _check_and_alert_unit_drift(env: dict[str, str]) -> None:
    """Detect systemd-unit drift from the delivered templates and surface it.

    Read-only: `bin/install-bringup.sh --check-drift` never mutates the host.
    Linux-only, and never lets a failure here abort the self-update — a
    checker error or an unexpected exception is logged and swallowed.
    """
    if platform.system() != LINUX_PLATFORM:
        logger.info(UNIT_DRIFT_LINUX_ONLY_LOG, platform.system())
        return

    try:
        result = subprocess.run(
            [str(root() / INSTALL_BRINGUP_SCRIPT_RELATIVE_PATH), CHECK_DRIFT_FLAG],
            cwd=str(root()),
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if result.returncode != 0:
            logger.warning(UNIT_DRIFT_CHECK_FAILED_LOG, result.stderr.strip())
            return

        units = [line for line in result.stdout.splitlines() if line.strip()]
        if not units:
            return

        logger.warning(UNIT_DRIFT_DETECTED_LOG, UNIT_DRIFT_DISPLAY_SEPARATOR.join(units))
        subprocess.run(
            [
                str(root() / VENV_PYTHON_RELATIVE_PATH),
                str(root() / ALERT_SCRIPT_RELATIVE_PATH),
                DRIFT_UNITS_FLAG,
                DRIFT_UNITS_CSV_SEPARATOR.join(units),
            ],
            cwd=str(root()),
            env=env,
            check=False,
        )
    except Exception as e:  # pylint: disable=broad-exception-caught
        logger.warning(UNIT_DRIFT_CHECK_RAISED_LOG, e)


def _git_env(env: dict[str, str]) -> dict[str, str]:
    return {
        **env,
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o ConnectTimeout=15",
    }


def _fetch_itsup_main(env: dict[str, str]) -> None:
    git_env = _git_env(env)
    try:
        subprocess.run(
            ["git", "fetch", "origin", "main"],
            cwd=str(root()),
            env=git_env,
            check=True,
            timeout=GIT_FETCH_TIMEOUT_SECONDS,
        )
        return
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        logger.warning("origin/main fetch failed through origin remote; retrying public HTTPS: %s", exc)

    fallback_env = {**git_env, "GIT_CONFIG_GLOBAL": "/dev/null"}
    subprocess.run(
        ["git", "fetch", ITSUP_PUBLIC_REPO_URL, "main:refs/remotes/origin/main"],
        cwd=str(root()),
        env=fallback_env,
        check=True,
        timeout=GIT_FETCH_TIMEOUT_SECONDS,
    )


def _handle_itsup_update() -> None:
    """Handle updates to itsUP itself (git pull and apply changes)"""
    try:
        # ITSUP_ROOT for every child runtime process,
        # so root() resolves the same install root regardless of the API's env.
        env = {**os.environ, "ITSUP_ROOT": str(root())}

        # Update repository
        if os.environ.get("PYTHON_ENV") == "production":
            logger.info("Updating repository from origin/main")
            _fetch_itsup_main(env)
            subprocess.run(
                ["git", "reset", "--hard", "origin/main"],
                cwd=str(root()),
                env=_git_env(env),
                check=True,
                timeout=GIT_RESET_TIMEOUT_SECONDS,
            )
            logger.info("Repository updated successfully")

            # git reset bypasses the post-merge hook that syncs dependencies,
            # so sync explicitly — a dependency-adding update otherwise leaves
            # the API importing a missing module on restart.
            logger.info("Installing dependencies")
            # uv sync --no-dev re-mints the .venv/bin/itsup console-script (entry
            # point / package layout changes included) and installs runtime-only
            # deps from uv.lock, pruning the venv to exactly that set.
            subprocess.run(
                [_uv_bin(), "sync", "--no-dev"],
                cwd=str(root()),
                check=True,
            )

            # Subprocess is required: this process still runs pre-update code until
            # supervisor.restart(Unit.API), so completion generation must invoke the
            # newly synced generator and .venv/bin/itsup on disk.
            subprocess.run(
                [str(root() / "bin" / "generate-completions.sh")],
                cwd=str(root()),
                env=env,
                check=True,
            )

            _check_and_alert_unit_drift(env)

        # Apply all stacks and upstream projects (dns, proxy, then projects in
        # topological order, collecting failures so every target gets its turn).
        logger.info("Deploying all stacks and upstream projects...")
        _run_itsup_apply(env)
    except Exception as e:
        detail = _failure_detail(e)
        logger.error("✗ Failed to update itsUP: %s", detail)
        notify_deploy_failure(
            "itsUP self-update",
            detail,
            unit_identity=f"{UPDATE_UNIT_IDENTITY_PREFIX}itsUP",
        )
        raise

    # Restart API to pick up new code. Under systemd (KillMode=control-group)
    # and launchd (kickstart -k), restarting this unit sends SIGTERM to the
    # restart subprocess itself; that signal means the restart took effect, not
    # a self-update failure.
    try:
        logger.info("Restarting API server")
        supervisor.restart(Unit.API)
    except subprocess.CalledProcessError as e:
        if e.returncode == -signal.SIGTERM:
            logger.info("API restart signal received; supervisor is replacing this process")
            return
        detail = _failure_detail(e)
        logger.error("✗ Failed to restart API after self-update: %s", detail)
        notify_deploy_failure(
            "itsUP self-update",
            detail,
            unit_identity=f"{UPDATE_UNIT_IDENTITY_PREFIX}itsUP",
        )
        raise
    except Exception as e:
        detail = _failure_detail(e)
        logger.error("✗ Failed to restart API after self-update: %s", detail)
        notify_deploy_failure(
            "itsUP self-update",
            detail,
            unit_identity=f"{UPDATE_UNIT_IDENTITY_PREFIX}itsUP",
        )
        raise


def _handle_hook(project: str, background_tasks: BackgroundTasks, service: str = None) -> None:
    """Handle incoming webhook requests to update projects"""
    if project == "itsUP":
        background_tasks.add_task(_handle_itsup_update)
        return

    # Validate project exists
    projects = list_projects()
    if project not in projects:
        logger.info(f"Project {project} not found. Available: {', '.join(projects)}")
        return

    background_tasks.add_task(_handle_update_upstream, project=project, service=service)


@app.get("/update-upstream/{project}", response_model=None)
@app.get("/update-upstream/{project}/{service}", response_model=None)
def get_hook_handler(
    project: str,
    background_tasks: BackgroundTasks,
    service: str = None,
    _: None = Depends(verify_apikey),
) -> None:
    """Handle requests to update the upstream"""
    _handle_hook(project, background_tasks, service)


@app.post("/reconcile", response_model=None)
def reconcile_handler(
    background_tasks: BackgroundTasks,
    _: None = Depends(verify_apikey),
) -> None:
    """Reconcile the full stack from the projects/secrets config repos.

    Triggered by a webhook when either config repo receives a commit: pulls both
    repos then runs `itsup apply`. Convergent and single-flight — overlapping
    triggers coalesce into one trailing run.
    """
    background_tasks.add_task(reconcile)


@app.get("/projects", response_model=List[str])
@cache
def list_projects_handler(_: None = Depends(verify_apikey)) -> List[str]:
    """Get the list of all projects (V2 - file-based configuration)"""
    return list_projects()


@app.get("/redirect", response_class=RedirectResponse)
def redirect_handler(url: str) -> RedirectResponse:
    """Redirect to the provided url (message:// or imessage:// only)."""
    if not url:
        raise HTTPException(status_code=400, detail="Missing url")

    parsed = urlparse(url)
    if parsed.scheme not in {"message", "imessage"}:
        raise HTTPException(status_code=400, detail="Unsupported url scheme")

    if any(char.isspace() for char in url):
        raise HTTPException(status_code=400, detail="Invalid url")

    return RedirectResponse(url=url, status_code=307)


@app.head("/file", response_class=FileResponse)
@app.get("/file", response_class=FileResponse)
def file_handler(path: str) -> FileResponse:
    """Serve an allowlisted local file through the proxy-gated endpoint.

    HEAD answers with the same headers and no body: Little Snitch asks that way
    whether a subscribed rule file changed, and fetches it only after an answer.
    """
    file_path = Path(path)
    if file_path.suffix not in ALLOWED_FILE_EXTENSIONS:
        raise HTTPException(status_code=HTTPStatus.FORBIDDEN)
    if not file_path.is_file():
        raise HTTPException(status_code=HTTPStatus.NOT_FOUND)
    return FileResponse(file_path, media_type=ALLOWED_FILE_CONTENT_TYPES[file_path.suffix])


if __name__ == "__main__":
    configure_daemon_logging()
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=8888,
        reload_dirs=["."],
        forwarded_allow_ips="*",
        proxy_headers=os.environ.get("PYTHON_ENV", "development") == "production",
    )
