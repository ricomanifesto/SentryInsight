#!/usr/bin/env python3
"""Retry canonical portfolio primitives fetches with secondary origin and pinned fallback."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from scripts.canonical_origin import (  # noqa: E402
    REFUSED_EXIT_CODE,
    UNAVAILABLE_EXIT_CODE,
    fetch_from_origin,
)

DEFAULT_VERIFIER = REPO_ROOT / "contracts" / "portfolio_primitives_verifier_v4.py"
DRIFT_EXIT_CODE = 3

# Exact SHA-256 digests of the immutable owner-maintained artifacts pinned in
# this repository. Fallback refuses any file whose digest differs.
PINNED_ARTIFACTS: dict[str, tuple[Path, str]] = {
    "verifier": (
        REPO_ROOT / "contracts" / "portfolio_primitives_verifier_v4.py",
        "04de2703ae13deabd7514ef48632da564c73c69c3cff087e6333b0ca10a113ff",
    ),
    "contract": (
        REPO_ROOT / "contracts" / "portfolio-primitives-v4.json",
        "3e6ceace5edbcc5c134c4f69fd85927dd3059dc49a7c7b42bbf4f7676b12dc90",
    ),
}

CANONICAL_ROOT = (
    "https://raw.githubusercontent.com/ricomanifesto/SentryDigest/main/contracts"
)
# The verifier's own user agent, for the status check that follows its download.
VERIFIER_USER_AGENT = "Sentry-portfolio-primitives-verifier/3"
PRIMARY_CANONICAL_URLS: dict[str, str] = {
    "contract": f"{CANONICAL_ROOT}/portfolio-primitives-v4.json",
    "verifier": f"{CANONICAL_ROOT}/portfolio-primitives-verifier-v4.py",
}
SECONDARY_CANONICAL_URLS: dict[str, str] = {
    "contract": "https://sentrydigest.ricomanifesto.com/contracts/portfolio-primitives-v4.json",
}


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fetch_with_fallback(
    *,
    artifact: str,
    canonical_output: Path,
    verifier: Path = DEFAULT_VERIFIER,
    canonical_url: str | None = None,
    secondary_url: str | None = None,
    pinned_artifact: Path | None = None,
    expected_sha256: str | None = None,
    rounds: int = 3,
    backoff_seconds: float = 5.0,
    attempts: int = 4,
    timeout_seconds: float = 15.0,
) -> int:
    if rounds < 1:
        raise ValueError("rounds must be positive")
    default_pinned, default_digest = PINNED_ARTIFACTS[artifact]
    pinned_path = pinned_artifact or default_pinned
    expected_digest = (expected_sha256 or default_digest).lower()

    fetch_command = [
        sys.executable,
        str(verifier),
        "fetch",
        "--artifact",
        artifact,
        "--canonical-output",
        str(canonical_output),
        "--attempts",
        str(attempts),
        "--timeout-seconds",
        str(timeout_seconds),
    ]
    primary_url = canonical_url or PRIMARY_CANONICAL_URLS[artifact]
    primary_code = fetch_from_origin(
        fetch_command,
        primary_url,
        user_agent=VERIFIER_USER_AGENT,
        rounds=rounds,
        backoff_seconds=backoff_seconds,
        timeout_seconds=timeout_seconds,
    )
    if primary_code not in (UNAVAILABLE_EXIT_CODE, REFUSED_EXIT_CODE):
        return primary_code

    if secondary_url is not None:
        resolved_secondary_url = secondary_url or None
    elif canonical_url is None:
        resolved_secondary_url = SECONDARY_CANONICAL_URLS.get(artifact)
    else:
        resolved_secondary_url = None

    if resolved_secondary_url is not None:
        # A mirror. Its bytes can complete the fetch, but its refusal says nothing
        # about whether the owner still serves the file.
        secondary_result = subprocess.run(
            [*fetch_command, "--canonical-url", resolved_secondary_url], check=False
        )
        if secondary_result.returncode == 0:
            try:
                secondary_digest = sha256_bytes(canonical_output.read_bytes())
            except OSError:
                secondary_digest = ""
            if secondary_digest == expected_digest:
                return 0
            canonical_output.unlink(missing_ok=True)
            print(
                f"::warning title=Secondary portfolio primitives {artifact} stale::"
                f"Secondary origin SHA-256 {secondary_digest or 'unreadable'} does not "
                f"match expected {expected_digest}; it was not used.",
                file=sys.stderr,
            )
        elif secondary_result.returncode != UNAVAILABLE_EXIT_CODE:
            return secondary_result.returncode

    if primary_code == REFUSED_EXIT_CODE:
        print(
            f"::error title=Canonical portfolio primitives {artifact} refused::"
            f"{primary_url} refused the file and no mirror served the expected bytes. "
            "The pinned copy only covers an outage; release remains blocked.",
            file=sys.stderr,
        )
        return REFUSED_EXIT_CODE

    try:
        pinned_bytes = pinned_path.read_bytes()
    except OSError:
        print(
            f"::error title=Pinned portfolio primitives {artifact} unreadable::"
            f"Pinned fallback {pinned_path} could not be read; release remains blocked.",
            file=sys.stderr,
        )
        return DRIFT_EXIT_CODE

    actual_digest = sha256_bytes(pinned_bytes)
    if actual_digest != expected_digest:
        print(
            f"::error title=Pinned portfolio primitives {artifact} digest mismatch::"
            f"Pinned fallback SHA-256 {actual_digest} does not match expected "
            f"{expected_digest}; release remains blocked.",
            file=sys.stderr,
        )
        return DRIFT_EXIT_CODE

    canonical_output.parent.mkdir(parents=True, exist_ok=True)
    canonical_output.write_bytes(pinned_bytes)
    advisory = {
        "code": "canonical_primitives_fetch_fallback",
        "artifact": artifact,
        "fallback": "pinned_local",
        "sha256": actual_digest,
        "rounds": rounds,
    }
    print(
        f"::warning title=Canonical portfolio primitives {artifact} unavailable::"
        f"Falling back to digest-verified pinned copy (SHA-256 {actual_digest}).",
        file=sys.stderr,
    )
    print(f"Portfolio primitives advisory: {json.dumps(advisory, sort_keys=True)}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Retry canonical portfolio primitives artifact fetches with backoff, "
            "trying secondary origins before falling back to a digest-verified "
            "pinned copy during an outage. If the primary origin refuses the file, "
            "only the expected bytes from a secondary origin complete the fetch."
        )
    )
    parser.add_argument("--artifact", choices=sorted(PINNED_ARTIFACTS), required=True)
    parser.add_argument("--canonical-output", type=Path, required=True)
    parser.add_argument("--verifier", type=Path, default=DEFAULT_VERIFIER)
    parser.add_argument("--canonical-url")
    parser.add_argument("--secondary-url")
    parser.add_argument("--pinned-artifact", type=Path)
    parser.add_argument("--expected-sha256")
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--backoff-seconds", type=float, default=5.0)
    parser.add_argument("--attempts", type=int, choices=range(1, 6), default=4)
    parser.add_argument("--timeout-seconds", type=float, default=15.0)
    args = parser.parse_args()
    return fetch_with_fallback(
        artifact=args.artifact,
        canonical_output=args.canonical_output,
        verifier=args.verifier,
        canonical_url=args.canonical_url,
        secondary_url=args.secondary_url,
        pinned_artifact=args.pinned_artifact,
        expected_sha256=args.expected_sha256,
        rounds=args.rounds,
        backoff_seconds=args.backoff_seconds,
        attempts=args.attempts,
        timeout_seconds=args.timeout_seconds,
    )


if __name__ == "__main__":
    raise SystemExit(main())
