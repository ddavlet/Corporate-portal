"""Health of the container: `python -m portal_assistant.healthcheck`.

Docker starts it every 30 seconds next to the service, so it imports the standard library only.
"""
from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

HEARTBEAT = Path(tempfile.gettempdir()) / "portal_assistant_heartbeat"
# One cycle of long polling takes up to 65 seconds plus a pause after a failure.
HEARTBEAT_SECONDS = 180


def healthcheck() -> int:
    try:
        age = time.time() - HEARTBEAT.stat().st_mtime
    except FileNotFoundError:
        return 1
    return 0 if age < HEARTBEAT_SECONDS else 1


if __name__ == "__main__":
    sys.exit(healthcheck())
