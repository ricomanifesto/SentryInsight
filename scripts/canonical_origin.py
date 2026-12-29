"""Fetch a canonical artifact from one origin and tell a refusal from an outage."""

from __future__ import annotations

from collections.abc import Sequence
from http.client import HTTPException
import subprocess
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

UNAVAILABLE_EXIT_CODE = 2
REFUSED_EXIT_CODE = 4

# Client errors that ask for another try: a timeout, a request sent too early and
# a rate limit. The origin may still serve the file, so these count as an outage.
RETRY_STATUSES = frozenset({408, 425, 429})


def is_refusal(status: int | None) -> bool:
    """Return whether the origin answered that it will not serve the file."""
    return status is not None and 400 <= status < 500 and status not in RETRY_STATUSES


def origin_status(url: str, user_agent: str, timeout_seconds: float) -> int | None:
    """Return the origin's HTTP status, or None when it gives no usable answer."""
    request = Request(url, headers={"User-Agent": user_agent})
    try:
        with urlopen(request, timeout=timeout_seconds) as response:  # noqa: S310
            status: int | None = response.status
            return status
    except HTTPError as error:
        error.close()
        return error.code
    except (HTTPException, OSError, ValueError):
        return None


def fetch_from_origin(
    fetch_command: Sequence[str],
    url: str,
    *,
    user_agent: str,
    rounds: int,
    backoff_seconds: float,
    timeout_seconds: float,
) -> int:
    """Run the verifier's fetch until it succeeds and return its exit code.

    The verifier reports every failed download as unavailable, so ask the origin
    for its status after each failed round. Ask as the verifier does, with its
    user agent, so that the origin treats both requests alike. The last definite
    answer counts: an outage after a refusal does not clear it, and a 200 does.

    A refusal that turns into an outage within one round is not seen, because the
    status check comes after the download attempts of that round.
    """
    refused = False
    for round_index in range(rounds):
        result = subprocess.run([*fetch_command, "--canonical-url", url], check=False)
        if result.returncode != UNAVAILABLE_EXIT_CODE:
            return result.returncode
        status = origin_status(url, user_agent, timeout_seconds)
        if is_refusal(status):
            refused = True
        elif status == 200:
            refused = False
        if round_index + 1 < rounds and backoff_seconds > 0:
            time.sleep(backoff_seconds * (2**round_index))
    return REFUSED_EXIT_CODE if refused else UNAVAILABLE_EXIT_CODE
