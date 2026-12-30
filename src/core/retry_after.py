"""Read the wait that a server asks for in its ``Retry-After`` header.

Only the standard library is used, because the contract downloads run before the
project's packages are installed.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import timezone
from email.utils import parsedate_to_datetime
import re
import time

# A longer wait counts as an outage: stop asking instead of holding up the run.
MAX_REQUESTED_WAIT_SECONDS = 60.0
# The same for all the waits that one origin asks for during one task.
MAX_TOTAL_REQUESTED_WAIT_SECONDS = 120.0


def requested_wait(headers: Iterable[str]) -> float:
    """Return the longest wait in seconds that a response asks for, or 0 for none.

    Pass each header on its own, because joined ones cannot be read.
    """
    return max((_seconds(header.strip()) for header in headers), default=0.0)


def _seconds(value: str) -> float:
    """Read whole seconds or an HTTP date. Anything else asks for no wait."""
    if re.fullmatch(r"[0-9]+", value):
        return float(value)
    try:
        moment = parsedate_to_datetime(value)
    except (IndexError, OverflowError, TypeError, ValueError):
        return 0.0
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return max(0.0, moment.timestamp() - time.time())
