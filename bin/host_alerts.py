"""Run one host sample and expose the delivery outcome to the supervisor."""

import os
from pathlib import Path

from instrukt_ai_logging import configure_logging, get_logger

from lib.alerting import AlertStatus
from lib.host_alerts import check_host


def main() -> None:
    configure_logging("itsup", source="host-alerts")
    outcome = check_host(Path(os.environ["RUNTIME_DIRECTORY"]))
    if outcome is None:
        return
    logger = get_logger("itsup.host_alerts")
    if outcome.status == AlertStatus.SENT:
        logger.info(outcome.detail)
    else:
        logger.warning(outcome.detail)
    print(outcome.detail, flush=True)


if __name__ == "__main__":
    main()
