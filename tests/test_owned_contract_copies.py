"""Local copies of contracts that SentryDigest owns match the version it published."""

from __future__ import annotations

import hashlib
from datetime import date
from pathlib import Path
import subprocess
import sys

import pytest

from src.core.reporting_connections import ConnectionItem, evaluate_connection

CONTRACTS = Path(__file__).resolve().parents[1] / "contracts"
# SHA-256 of each file as SentryDigest published it. A change there needs a new
# copy and a new value here, so an edit to the copy alone is always visible.
OWNER_SHA256 = {
    "reporting-connections-v1.json": (
        "8115ed52cab8318a668bae3b39e93f023bceb22658107d632258568234690844"
    ),
    "reporting-connections-verifier-v1.py": (
        "788a360fabd47fa281ee4fe406ba06e1823cf8f34e7afece0d2a23afe657ee37"
    ),
    "exploitation-signals-v1.json": (
        "8a1934a77a8fc77ff32b088d438bfb74fde727bb1fae77160dbc4b669801faa6"
    ),
    "exploitation-signals-verifier-v1.py": (
        "384886c90e37776d9f59f812620fecce8ad311ac87f16895b2d0281b45ae5aa3"
    ),
}


@pytest.mark.parametrize("name", OWNER_SHA256)
def test_contract_copy_is_the_version_its_owner_published(name):
    local = hashlib.sha256((CONTRACTS / name).read_bytes()).hexdigest()
    assert local == OWNER_SHA256[name], f"{name} differs from the owner's version"


@pytest.mark.parametrize(
    ("contract", "limit", "changed_limit"),
    [
        ("reporting-connections", '"window_days": 30', '"window_days": 31'),
        (
            "exploitation-signals",
            '"burst_window_hours": 24',
            '"burst_window_hours": 48',
        ),
    ],
)
def test_verifier_reports_a_changed_limit_and_never_a_match_without_a_reference(
    tmp_path, contract, limit, changed_limit
):
    published = (CONTRACTS / f"{contract}-v1.json").read_text(encoding="utf-8")
    assert published.count(limit) == 1
    reference = tmp_path / "owner.json"
    reference.write_text(published, encoding="utf-8")
    changed = tmp_path / "changed.json"
    changed.write_text(published.replace(limit, changed_limit), encoding="utf-8")

    def compare(local: Path, canonical: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(CONTRACTS / f"{contract}-verifier-v1.py"),
                "compare",
                "--artifact",
                "contract",
                "--local-artifact",
                str(local),
                "--canonical-artifact",
                str(canonical),
            ],
            capture_output=True,
            text=True,
        )

    same = compare(CONTRACTS / f"{contract}-v1.json", reference)
    assert same.returncode == 0, same.stderr
    assert "verified" in same.stdout

    drift = compare(changed, reference)
    assert drift.returncode == 3
    assert "does not match canonical" in drift.stderr

    unavailable = compare(changed, tmp_path / "missing.json")
    assert unavailable.returncode == 2
    assert "verified" not in unavailable.stdout


def test_reports_connect_at_thirty_days_apart_and_not_at_thirty_one():
    def item(day: date, name: str) -> ConnectionItem:
        return ConnectionItem.from_fields(
            url=f"https://example.com/{name}",
            issue_date=day,
            title=f"Advisory {name} for CVE-2026-77001",
            publisher="Example Security",
            summary="",
        )

    current = item(date(2026, 12, 6), "current")
    at_limit = evaluate_connection(current, item(date(2026, 11, 6), "at-limit"))
    past_limit = evaluate_connection(current, item(date(2026, 11, 5), "past-limit"))
    assert at_limit.connected is True, at_limit
    assert past_limit.connected is False, past_limit
