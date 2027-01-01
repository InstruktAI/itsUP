#!/usr/bin/env python3

"""Orchestrated startup of complete itsUP stack"""

import subprocess
import sys

import click

from bin.write_artifacts import write_proxy_artifacts
from commands.common import fail, guard_schema_version, ok, step, warn
from lib import supervisor
from lib.data import get_env_with_secrets
from lib.paths import root
from lib.supervisor import Unit


@click.command()
def run() -> None:
    """
    🚀 Run itsUP stack: dns, proxy and monitor (needs sudo)

    Starts all infrastructure components in the correct order:

    \b
    1. DNS stack (creates proxynet network)
    2. Proxy stack (Traefik + dockerproxy)
    3. API server (Python process)
    4. Container security monitor (blocking unless set to report-only)

    This is different from individual stack commands (dns up, proxy up)
    as it orchestrates the complete startup sequence including monitoring.

    The monitor keeps the mode last set with `itsup monitor start`; with none
    set it blocks. Switch with: itsup monitor start [--report-only]

    \b
    Examples:
        itsup run    # Start everything including monitor
    """
    guard_schema_version()
    step("🚀 Running itsUP complete stack...")

    # Step 0: Regenerate proxy artifacts (in case config changed)
    step("  🔧 Regenerating proxy artifacts...")
    try:
        write_proxy_artifacts()
        ok("  Proxy artifacts regenerated")
    except Exception as e:
        fail(f"  Failed to regenerate proxy artifacts: {e}")
        sys.exit(1)

    # Get environment with infrastructure secrets (itsup.txt)
    env = get_env_with_secrets()

    # Step 1: Start DNS stack (creates network)
    step("  📡 Starting DNS stack...")
    try:
        # No --pull at boot: the Pi's own DNS may not be working yet (chicken-and-egg
        # with AdGuard). Use cached images. Pulls happen via itsup-apply.timer / manual apply.
        subprocess.run(
            ["docker", "compose", "-f", str(root() / "dns" / "docker-compose.yml"), "up", "-d"], env=env, check=True
        )
        ok("  DNS stack started")
    except subprocess.CalledProcessError as e:
        fail("  Failed to start DNS stack")
        sys.exit(e.returncode)

    # Step 2: Start proxy stack
    step("  🔀 Starting proxy stack...")
    try:
        subprocess.run(
            ["docker", "compose", "-f", str(root() / "proxy" / "docker-compose.yml"), "up", "-d"], env=env, check=True
        )
        ok("  Proxy stack started")
    except subprocess.CalledProcessError as e:
        fail("  Failed to start proxy stack")
        sys.exit(e.returncode)

    # Step 3: Start API server
    step("  🌐 Starting API server...")
    try:
        supervisor.start(Unit.API)
        ok("  API server started")
    except subprocess.CalledProcessError as e:
        fail("  Failed to start API server")
        sys.exit(e.returncode)

    # Step 4: Start container security monitor in the operator's mode (default: blocking)
    step("  🛡️  Starting container security monitor...")
    if not supervisor.supports(Unit.MONITOR):
        warn("  Container security monitor is supported on Linux only; skipping")
    else:
        try:
            flags = supervisor.ensure_monitor_flags([])
            supervisor.restart(Unit.MONITOR)
            mode = "report-only" if "--report-only" in flags else "blocking"
            ok(f"  Monitor started in {mode} mode")
        except subprocess.CalledProcessError as e:
            fail("  Failed to start monitor")
            sys.exit(e.returncode)

    ok("Complete stack running")
