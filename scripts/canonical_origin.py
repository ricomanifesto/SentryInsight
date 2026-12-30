"""Fetch a canonical artifact from one origin and tell a refusal from an outage."""

from __future__ import annotations

from functools import partial
from http.client import HTTPException
import importlib.util
from io import BytesIO
from pathlib import Path
from queue import Empty, SimpleQueue
import threading
import time
from types import ModuleType
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from urllib.response import addinfourl

from src.core.retry_after import (
    MAX_REQUESTED_WAIT_SECONDS,
    MAX_TOTAL_REQUESTED_WAIT_SECONDS,
    requested_wait,
)

UNAVAILABLE_EXIT_CODE = 2
REFUSED_EXIT_CODE = 4

# Client errors that ask for another try: a timeout, a request sent too early and
# a rate limit. The origin may still serve the file, so these count as an outage.
RETRY_STATUSES = frozenset({408, 425, 429})


def is_refusal(status: int) -> bool:
    """Return whether the origin answered that it will not serve the file."""
    return 400 <= status < 500 and status not in RETRY_STATUSES


def _read_complete(request: Request, timeout: float, max_bytes: int) -> addinfourl:
    """Read one response and fail unless the whole file arrived."""
    try:
        with urlopen(request, timeout=timeout) as response:  # noqa: S310
            status, headers = response.status, response.headers
            if status not in (None, 200) or "Content-Range" in headers:
                raise OSError("The origin did not send the whole file")
            # An encoded file is not the file that was asked for.
            encodings = headers.get_all("Content-Encoding", [])
            if any(value.strip().lower() != "identity" for value in encodings):
                raise OSError("The origin sent the file in another encoding")
            content = response.read(max_bytes + 1)
            # A chunked response has its own end mark, which the read has checked.
            lengths = headers.get_all("Content-Length", [])
            chunked = headers.get("Transfer-Encoding", "").lower() == "chunked"
            if lengths != ([] if chunked else [str(len(content))]):
                raise OSError("The download may be cut short")
            return addinfourl(BytesIO(content), headers, response.url, status)
    except HTTPException as error:
        raise OSError("The HTTP response is broken") from error


def open_complete(request: Request, *, timeout: float, max_bytes: int) -> addinfourl:
    """Open a file for a verifier, with all of its content read and checked.

    Not every verifier checks for a partial file. The time limit covers the whole
    download. ``urlopen`` alone starts it again for each part that arrives, so a
    slow origin could hold up the job without end.
    """
    answers: SimpleQueue[addinfourl | Exception] = SimpleQueue()

    def download() -> None:
        try:
            answers.put(_read_complete(request, timeout, max_bytes))
        except Exception as error:  # noqa: BLE001 - raised again by the caller
            answers.put(error)

    threading.Thread(target=download, daemon=True).start()
    try:
        answer = answers.get(timeout=timeout)
    except Empty:
        raise TimeoutError("The download took too long") from None
    if isinstance(answer, Exception):
        raise answer
    return answer


def load_verifier(path: Path) -> ModuleType:
    """Load the owner's verifier from its file and check its downloads."""
    spec = importlib.util.spec_from_file_location("canonical_verifier", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"{path} is not a Python file")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    vars(module)["urlopen"] = partial(
        open_complete, max_bytes=module.MAX_ARTIFACT_BYTES
    )
    return module


def fetch_from_origin(
    verifier: ModuleType,
    artifact: str,
    url: str,
    output: Path,
    *,
    rounds: int,
    attempts: int,
    backoff_seconds: float,
    timeout_seconds: float,
) -> int:
    """Try the verifier's download until it succeeds and return an exit code.

    There are at most ``rounds * attempts`` requests. Each one reports its own
    status, so a refusal counts even if every later try meets an outage. Only a
    complete download clears it.

    The next request waits for the usual backoff or for the time that the origin
    asked for, whichever is longer. If the origin asks for too long a wait, it
    gets no more requests. The requested wait is known only within this call: a
    fetch of another file from the same origin does not wait for it.
    """
    if attempts < 1:
        raise ValueError("attempts must be positive")
    refused = False
    total_requested = 0.0
    tries = rounds * attempts
    for index in range(tries):
        round_index, attempt = divmod(index, attempts)
        try:
            content: bytes = verifier.fetch_canonical_artifact(
                url, timeout_seconds, attempts=1
            )
        except verifier.CanonicalArtifactUnavailable as error:
            cause = error.__cause__
        else:
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(content)
            print(
                f"Canonical {verifier.ARTIFACT_LABELS[artifact]} fetched: "
                f"SHA-256 {verifier.sha256(content)}"
            )
            return 0

        wait = 0.0
        if isinstance(cause, HTTPError):
            refused = refused or is_refusal(cause.code)
            wait = requested_wait(cause.headers.get_all("Retry-After", []))
            cause.close()
        total_requested += wait
        stop = (
            index + 1 == tries
            or wait > MAX_REQUESTED_WAIT_SECONDS
            or total_requested > MAX_TOTAL_REQUESTED_WAIT_SECONDS
        )
        round_ends = attempt + 1 == attempts
        if stop or round_ends:
            verifier.report_unavailable(artifact)
        if stop:
            break
        backoff = backoff_seconds * 2**round_index if round_ends else 2.0**attempt
        if max(wait, backoff) > 0:
            time.sleep(max(wait, backoff))
    return REFUSED_EXIT_CODE if refused else UNAVAILABLE_EXIT_CODE
