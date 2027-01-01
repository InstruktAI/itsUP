"""Sample Linux host vitals without depending on Docker or invoking recovery."""

import json
import os
import subprocess
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path

from instrukt_ai_logging import configure_logging, get_logger

from lib.alerting import AlertStatus, send_host_alert

logger = get_logger("itsup.host_alerts")

DISK_WARN_PERCENT = 90
DISK_CLEAR_PERCENT = 88
MEMORY_WARN_PERCENT = 15
MEMORY_CLEAR_PERCENT = 20
SWAP_MIB_PER_SECOND = 1
SWAP_INTERVALS = 2
MIN_INTERVAL_SECONDS = 20
WDIOF_CARDRESET = 0x0020


class Notice(StrEnum):
    BOOT = "boot"
    DISK = "disk"
    MEMORY = "memory"
    SWAP = "swap"


@dataclass(frozen=True)
class Sample:
    """Host readings and cumulative kernel page counters."""

    disk_percent: float
    available_kib: int
    total_kib: int
    pages_in: int
    pages_out: int
    timestamp: float

    @property
    def available_percent(self) -> float:
        return 100 * self.available_kib / self.total_kib


@dataclass
class State:
    """One boot's sampling baseline and successfully notified episodes."""

    timestamp: float = 0
    pages_in: int = 0
    pages_out: int = 0
    hot_intervals: int = 0
    sent: list[str] = field(default_factory=list)

    def clear(self, notice: Notice) -> None:
        if notice in self.sent:
            self.sent.remove(notice)


def _read_sample() -> Sample:
    fs = os.statvfs("/")
    # Match df's denominator: reserved blocks are unavailable to this user.
    used = fs.f_blocks - fs.f_bfree
    memory = Path("/proc/meminfo").read_text(encoding="ascii").splitlines()
    mem = {key: int(value) for key, value, *_ in map(str.split, memory) if key in ("MemTotal:", "MemAvailable:")}
    counters = Path("/proc/vmstat").read_text(encoding="ascii").splitlines()
    swap = {key: int(value) for key, value in map(str.split, counters) if key in ("pswpin", "pswpout")}
    return Sample(
        disk_percent=100 * used / (used + fs.f_bavail),
        available_kib=mem["MemAvailable:"],
        total_kib=mem["MemTotal:"],
        pages_in=swap["pswpin"],
        pages_out=swap["pswpout"],
        timestamp=time.monotonic(),
    )


def _previous_watchdog_shutdown() -> bool:
    # The system journal has no standard-library reader. Ask for the decision
    # only, never forwarding arbitrary journal content into the alert.
    try:
        result = subprocess.run(
            [
                "journalctl",
                "--boot=-1",
                "--unit=watchdog.service",
                "--no-pager",
                "--quiet",
                "--output=cat",
                "--lines=1",
                "--grep=shutting down the system because of error",
            ],
            capture_output=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("Cannot read previous watchdog journal: %s", exc)
        return False
    if result.returncode != 0:
        logger.warning("Previous watchdog decision unavailable: journalctl exited %d", result.returncode)
        return False
    return bool(result.stdout.strip())


def _boot_notice() -> str:
    boot_time = time.time() - time.monotonic()
    started = datetime.fromtimestamp(boot_time, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    prefix = f"Estimated boot time: {started}. "
    for status in Path("/sys/class/watchdog").glob("watchdog[0-9]*/bootstatus"):
        try:
            flags = int(status.read_text(encoding="ascii").strip(), 0)
        except (OSError, ValueError) as exc:
            logger.warning("Cannot read %s boot status: %s", status.parent.name, exc)
            continue
        if flags >= 0 and flags & WDIOF_CARDRESET:
            return prefix + f"Hardware watchdog reset confirmed by {status.parent.name} boot status."

    message = "Reset cause unknown."
    if _previous_watchdog_shutdown():
        message = "Previous boot: watchdog requested shutdown. Hardware reset unconfirmed."
    # The power controller's vendor-specific event is not a Linux WDIOF bitmask.
    for name in ("power_reset", "reset_event"):
        try:
            event = (Path("/proc/device-tree/chosen/power") / name).read_bytes()
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning("Cannot read PMIC %s: %s", name, exc)
            continue
        if len(event) == 4:
            return prefix + f"{message} PMIC reset event: 0x{event.hex()}."
        logger.warning("Unexpected PMIC %s length: %d bytes", name, len(event))
    return prefix + message


def _advance_swap(sample: Sample, state: State) -> str | None:
    """Compare cumulative counters even when the host delays the timer."""
    elapsed = sample.timestamp - state.timestamp
    if state.timestamp and 0 <= elapsed < MIN_INTERVAL_SECONDS:
        return None  # Keep the baseline across closely spaced manual invocations.
    pages_in = sample.pages_in - state.pages_in
    pages_out = sample.pages_out - state.pages_out
    baseline = state.timestamp
    state.timestamp = sample.timestamp
    state.pages_in = sample.pages_in
    state.pages_out = sample.pages_out
    if not baseline or elapsed <= 0 or min(pages_in, pages_out) < 0:
        state.hot_intervals = 0
        return None  # Counter discontinuity gives no evidence of recovery.

    scale = os.sysconf("SC_PAGE_SIZE") / (1024 * 1024 * elapsed)
    incoming, outgoing = pages_in * scale, pages_out * scale
    if min(incoming, outgoing) < SWAP_MIB_PER_SECOND:
        state.hot_intervals = 0
        state.clear(Notice.SWAP)
        return None

    state.hot_intervals += 1
    if Notice.SWAP not in state.sent and state.hot_intervals >= SWAP_INTERVALS:
        return f"Sustained swap churn: {incoming:.1f} MiB/s in, {outgoing:.1f} MiB/s out."
    return None


def _advance(sample: Sample, state: State) -> dict[Notice, str]:
    """Advance the sampling window. Only successful dispatch latches warnings."""
    if sample.disk_percent <= DISK_CLEAR_PERCENT:
        state.clear(Notice.DISK)
    if sample.available_percent >= MEMORY_CLEAR_PERCENT:
        state.clear(Notice.MEMORY)

    messages = {}
    if Notice.BOOT not in state.sent:
        messages[Notice.BOOT] = _boot_notice()
    if Notice.DISK not in state.sent and sample.disk_percent > DISK_WARN_PERCENT:
        messages[Notice.DISK] = f"Root disk usage {sample.disk_percent:.2f}% exceeds {DISK_WARN_PERCENT}%."
    if Notice.MEMORY not in state.sent and sample.available_percent < MEMORY_WARN_PERCENT:
        messages[Notice.MEMORY] = (
            f"Low memory: {sample.available_kib // 1024} MiB ({sample.available_percent:.1f}%) available."
        )
    swap = _advance_swap(sample, state)
    if swap:
        messages[Notice.SWAP] = swap
    return messages


def main() -> None:
    """systemd serializes timer invocations and clears RuntimeDirectory at boot."""
    configure_logging("itsup", source="host-alerts")
    path = Path(os.environ["RUNTIME_DIRECTORY"]) / "state.json"
    try:
        state = State(**json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        state = State()
    sample = _read_sample()
    messages = _advance(sample, state)
    if messages:
        outcome = send_host_alert(list(messages.values()))
        if outcome.status == AlertStatus.SENT:
            state.sent.extend(messages)
            logger.info(outcome.detail)
        else:
            logger.warning(outcome.detail)
        print(outcome.detail, flush=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(asdict(state)), encoding="utf-8")
    temporary.replace(path)


if __name__ == "__main__":
    main()
