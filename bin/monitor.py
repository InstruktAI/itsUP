"""
Container Security Monitor - Entry Point

Real-time monitoring of container network activity to detect and block malicious connections.

See monitor/ package for implementation details.
"""

import json
import os
import re
import subprocess
import sys
from datetime import datetime

# Add parent directory to path for monitor package import
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib.log_setup import configure_daemon_logging
from monitor import (
    DNS_REGISTRY_FILE,
    HONEYPOT_CONTAINER,
    LOG_FILE,
    OPENSNITCH_DB,
    WHITELIST_FILE,
)
from monitor.core import ContainerMonitor
from monitor.iptables import IptablesManager
from monitor.opensnitch import OpenSnitchIntegration


def clear_iptables_rules() -> None:
    """
    Clear all iptables rules created by this monitor.

    This removes:
    - The LOG rule for CONTAINER-TCP connections
    - All DROP rules for blacklisted IPs
    """
    print("🧹 Clearing iptables rules...")

    # Use IptablesManager to clear rules
    manager = IptablesManager()
    manager.clear_monitor_rules()

    print("\n✅ iptables cleanup complete")
    print("ℹ️  Note: Blacklist file unchanged, only iptables rules removed")


def cleanup_blacklist() -> None:
    """
    Cleanup mode: move blacklisted IPs with forward-DNS evidence to the whitelist.

    Only positive evidence proposes a move: a recorded forward DNS lookup (the
    persistent DNS registry or the honeypot logs). An IP whose reverse lookup
    OpenSnitch denied stays blacklisted. Absence from OpenSnitch proves nothing,
    because OpenSnitch history expires and only covers hosts running it.
    """
    print("🧹 Cleanup mode: Analyzing blacklist for false positives...")

    # Reuse the monitor's IP helpers; skip_sync skips loading the DNS registry
    # and the blacklist, so the blacklist is loaded explicitly
    monitor = ContainerMonitor(skip_sync=True, report_only=True, use_opensnitch=False)
    monitor.blacklist.load()
    blacklisted = monitor.blacklist.get_all()
    print(f"📋 Found {len(blacklisted)} IPs in blacklist")

    # Confirmed threats: IPs whose reverse lookup OpenSnitch denied
    opensnitch_blocked_ips: set[str] = set()
    if os.path.exists(OPENSNITCH_DB):
        for dst_host, _ in OpenSnitchIntegration().get_all_arpa_blocks():
            ip = OpenSnitchIntegration.extract_ip_from_arpa(dst_host or "")
            if ip and monitor.is_valid_ip(ip) and not monitor.is_private_ip(ip):
                opensnitch_blocked_ips.add(ip)
        print(f"✅ Found {len(opensnitch_blocked_ips)} IPs with OpenSnitch reverse-DNS denials (confirmed threats)")
    else:
        print("ℹ️  OpenSnitch DB not found - no confirmed-threat source")

    # Forward-DNS evidence: persistent registry, then honeypot logs
    dns_cache: dict[str, set[str]] = {}
    try:
        with open(DNS_REGISTRY_FILE, "r") as f:
            for ip, domains in json.load(f).items():
                dns_cache.setdefault(ip, set()).update(domains)
        print(f"✅ Found {len(dns_cache)} IPs in DNS registry")
    except FileNotFoundError:
        print("ℹ️  No DNS registry yet")
    except (OSError, ValueError) as e:
        print(f"⚠️  Failed to read DNS registry: {e}")

    try:
        result = subprocess.run(["docker", "logs", HONEYPOT_CONTAINER], capture_output=True, text=True, timeout=30)
        reply_pattern = re.compile(r"reply ([\w\.\-]+) is ([\d\.]+)")
        for line in result.stdout.split("\n"):
            match = reply_pattern.search(line)
            if match:
                domain, ip = match.groups()
                if monitor.is_valid_ip(ip) and not monitor.is_private_ip(ip):
                    dns_cache.setdefault(ip, set()).add(domain)
        print(f"✅ {len(dns_cache)} IPs with forward-DNS history in total")
    except Exception as e:
        print(f"⚠️  Failed to get DNS logs: {e}")

    # Analyze blacklist
    to_whitelist: list[tuple[str, set[str]]] = []
    to_keep: list[str] = []

    for ip in sorted(blacklisted):
        domains = dns_cache.get(ip, set())
        if ip in opensnitch_blocked_ips:
            print(f"🚨 {ip} → OpenSnitch denied its reverse lookup (CONFIRMED THREAT)")
            to_keep.append(ip)
        elif domains:
            print(f"✅ {ip} → DNS: {', '.join(sorted(domains)[:3])} (FALSE POSITIVE)")
            to_whitelist.append((ip, domains))
        else:
            print(f"🚨 {ip} → NO DNS history (KEEP IN BLACKLIST)")
            to_keep.append(ip)

    # Summary
    print("\n📊 Summary:")
    print(f"   False positives (move to whitelist): {len(to_whitelist)}")
    print(f"   Kept in blacklist: {len(to_keep)}")

    if not to_whitelist:
        print("\n✅ No false positives found!")
        return

    confirm = input(f"\n❓ Move {len(to_whitelist)} IPs to whitelist? [y/N]: ")
    if confirm.lower() != "y":
        print("❌ Cancelled")
        return

    with open(WHITELIST_FILE, "a") as f:
        for ip, domains in to_whitelist:
            f.write(f"{ip}  # {', '.join(sorted(domains)[:2])}\n")

    # Remove only the moved IPs, keeping anything added to the blacklist meanwhile
    removed = monitor.blacklist.remove_ips({ip for ip, _ in to_whitelist})
    print(f"✅ Moved {len(to_whitelist)} IPs to whitelist ({removed} removed from blacklist)")
    print(f"✅ Kept {len(to_keep)} IPs in blacklist")


def main() -> None:
    """Main entry point."""
    if os.geteuid() != 0:
        print("Run as root: sudo python3 bin/monitor.py")
        sys.exit(1)

    configure_daemon_logging()

    # Parse command-line flags
    skip_sync = False
    report_only = False
    use_opensnitch = False

    for arg in sys.argv[1:]:
        if arg == "--cleanup":
            cleanup_blacklist()
            sys.exit(0)
        elif arg == "--clear-iptables":
            clear_iptables_rules()
            sys.exit(0)
        elif arg == "--skip-sync":
            skip_sync = True
        elif arg == "--report-only":
            report_only = True
        elif arg == "--use-opensnitch":
            use_opensnitch = True
        else:
            print(f"Unknown flag: {arg}")
            print("\nUsage:")
            print("  sudo python3 bin/monitor.py                       # Detection + iptables blocking (default)")
            print("  sudo python3 bin/monitor.py --report-only         # Detection only, no blocking")
            print("  sudo python3 bin/monitor.py --use-opensnitch      # Blocking + OpenSnitch integration")
            print("  sudo python3 bin/monitor.py --report-only --use-opensnitch  # Detection-only with OpenSnitch")
            print("  sudo python3 bin/monitor.py --skip-sync           # Memory-only mode (no file I/O)")
            print("  sudo python3 bin/monitor.py --cleanup             # Validate blacklist with OpenSnitch")
            print("  sudo python3 bin/monitor.py --clear-iptables      # Remove iptables rules")
            sys.exit(1)

    # Design by contract: If --use-opensnitch is used, DB must exist
    if use_opensnitch and not os.path.exists(OPENSNITCH_DB):
        print(f"❌ OpenSnitch DB not found: {OPENSNITCH_DB}")
        print("   Either install OpenSnitch or run without --use-opensnitch flag")
        sys.exit(1)

    # Initialize log file
    try:
        with open(LOG_FILE, "a") as f:
            ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
            f.write(f"[{ts}] Started\n")
        print(f"✓ Restart marker: {LOG_FILE} (diagnostics: journalctl -u itsup-monitor)")
    except Exception as e:
        print(f"Failed to create log: {e}")
        sys.exit(1)

    # Create and run monitor
    monitor = ContainerMonitor(skip_sync=skip_sync, report_only=report_only, use_opensnitch=use_opensnitch)
    monitor.run()


if __name__ == "__main__":
    main()
