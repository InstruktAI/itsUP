"""
iptables management for Container Security Monitor.

This module handles all iptables operations for monitoring and blocking
container network traffic.

All monitor rules live in a chain of their own (MONITOR_CHAIN). DOCKER-USER
sends it the traffic of every Docker bridge interface, so containers are
covered whatever address pool their networks were given. The chain holds the
LOG rule first and the per-IP DROP rules after it, so a blocked attempt is
still logged.
"""

import subprocess

from instrukt_ai_logging import get_logger

from .constants import (
    CONTAINER_INTERFACES,
    IPTABLES_CHAIN,
    IPTABLES_LOG_PREFIX,
    LEGACY_DOCKER_NETWORK_CIDR,
    MONITOR_CHAIN,
)

logger = get_logger(f"itsup.{__name__}")

_LOG_RULE = [
    "-p",
    "tcp",
    "-m",
    "conntrack",
    "--ctstate",
    "NEW",
    "-j",
    "LOG",
    "--log-prefix",
    IPTABLES_LOG_PREFIX,
    "--log-level",
    "4",
]


def _drop_rule(ip: str) -> list[str]:
    return ["-d", ip, "-j", "DROP"]


def _jump_rule(interface: str) -> list[str]:
    return ["-i", interface, "-j", MONITOR_CHAIN]


class IptablesManager:
    """Manages iptables rules for container traffic monitoring and blocking."""

    def __init__(self) -> None:
        """Initialize iptables manager."""
        self.rule_added = False

    def _run_command(self, cmd: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
        """
        Run iptables command.

        Args:
            cmd: Command and arguments to run
            check: Whether to raise exception on non-zero return code

        Returns:
            CompletedProcess instance
        """
        return subprocess.run(cmd, capture_output=True, text=True, check=check)

    def _exists(self, chain: str, rule: list[str]) -> bool:
        return self._run_command(["iptables", "-C", chain, *rule], check=False).returncode == 0

    def ensure_monitor_chain(self) -> bool:
        """
        Create the monitor chain, its DOCKER-USER jumps and its LOG rule (idempotent).

        Also removes the rules older versions put straight into DOCKER-USER, which
        only matched the 172.0.0.0/8 range.

        Returns:
            True if the chain and LOG rule are in place
        """
        try:
            self._remove_legacy_rules()
            self._run_command(["iptables", "-N", MONITOR_CHAIN], check=False)
            for interface in CONTAINER_INTERFACES:
                if not self._exists(IPTABLES_CHAIN, _jump_rule(interface)):
                    self._run_command(["iptables", "-I", IPTABLES_CHAIN, "1", *_jump_rule(interface)])
            if self._exists(MONITOR_CHAIN, _LOG_RULE):
                logger.info("✅ iptables LOG rule already exists (persistent across restarts)")
            else:
                self._run_command(["iptables", "-I", MONITOR_CHAIN, "1", *_LOG_RULE])
                logger.info(
                    f"✅ Added iptables LOG rule for NEW outbound TCP from {', '.join(CONTAINER_INTERFACES)} "
                    f"(chain {MONITOR_CHAIN})"
                )
            self.rule_added = True
            return True
        except Exception as e:
            logger.error(f"❌ Failed to set up iptables chain {MONITOR_CHAIN}: {e}")
            return False

    def add_drop_rule(self, ip: str, log: bool = True) -> None:
        """
        Add iptables DROP rule for IP (idempotent).

        Appended below the LOG rule, so a blocked attempt is still logged.

        Args:
            ip: IP address to block
            log: Whether to log the action
        """
        if self.is_ip_blocked(ip):
            if log:
                logger.debug(f"✅ {ip} already blocked in iptables")
            return

        try:
            self._run_command(["iptables", "-A", MONITOR_CHAIN, *_drop_rule(ip)])
            if log:
                logger.info(f"🚫 Blocked {ip} in iptables")
        except Exception as e:
            logger.error(f"❌ Failed to block {ip} in iptables: {e}")

    def remove_drop_rule(self, ip: str) -> None:
        """
        Remove iptables DROP rule for IP.

        Args:
            ip: IP address to unblock
        """
        try:
            self._run_command(["iptables", "-D", MONITOR_CHAIN, *_drop_rule(ip)], check=False)
            logger.info(f"✅ Unblocked {ip} in iptables")
        except Exception as e:
            logger.error(f"⚠️ Failed to unblock {ip} in iptables: {e}")

    def is_ip_blocked(self, ip: str) -> bool:
        """
        Check if IP already has a DROP rule.

        Args:
            ip: IP address to check

        Returns:
            True if IP is blocked
        """
        try:
            return self._exists(MONITOR_CHAIN, _drop_rule(ip))
        except Exception:
            return False

    def clear_drop_rules(self) -> int:
        """Remove every DROP rule from the monitor chain, keeping its LOG rule.

        Returns:
            Number of DROP rules removed
        """
        result = self._run_command(["iptables", "-S", MONITOR_CHAIN], check=False)
        removed = 0
        for line in result.stdout.splitlines():
            parts = line.split()
            if parts[:2] == ["-A", MONITOR_CHAIN] and parts[-2:] == ["-j", "DROP"]:
                self._run_command(["iptables", "-D", *parts[1:]], check=False)
                removed += 1
        return removed

    def _remove_legacy_rules(self) -> int:
        """Remove the LOG and DROP rules older versions put straight into DOCKER-USER.

        Returns:
            Number of legacy rules removed
        """
        result = self._run_command(["iptables", "-S", IPTABLES_CHAIN], check=False)
        removed = 0
        for line in result.stdout.splitlines():
            parts = line.split()
            if parts[:2] != ["-A", IPTABLES_CHAIN] or "-s" not in parts:
                continue
            if parts[parts.index("-s") + 1] != LEGACY_DOCKER_NETWORK_CIDR:
                continue
            is_drop = parts[-2:] == ["-j", "DROP"]
            is_log = "LOG" in parts and IPTABLES_LOG_PREFIX.strip() in line
            if not (is_drop or is_log):
                continue
            if is_log:
                # -S quotes the prefix, so delete by the exact original spec
                cmd = ["iptables", "-D", IPTABLES_CHAIN, "-s", LEGACY_DOCKER_NETWORK_CIDR, *_LOG_RULE]
            else:
                cmd = ["iptables", "-D", *parts[1:]]
            if self._run_command(cmd, check=False).returncode == 0:
                removed += 1
        if removed:
            logger.info(f"🧹 Removed {removed} legacy monitor rules from {IPTABLES_CHAIN}")
        return removed

    def clear_monitor_rules(self) -> None:
        """Remove everything the monitor added: its chain, the jumps to it, and legacy rules."""
        jumps = 0
        for interface in CONTAINER_INTERFACES:
            while self._run_command(["iptables", "-D", IPTABLES_CHAIN, *_jump_rule(interface)], check=False).returncode == 0:
                jumps += 1
        drops = self.clear_drop_rules()
        self._run_command(["iptables", "-F", MONITOR_CHAIN], check=False)
        self._run_command(["iptables", "-X", MONITOR_CHAIN], check=False)
        legacy = self._remove_legacy_rules()
        print(f"✅ Removed {jumps} jump rules, {drops} DROP rules and the {MONITOR_CHAIN} chain")
        if legacy:
            print(f"✅ Removed {legacy} legacy rules from {IPTABLES_CHAIN}")
