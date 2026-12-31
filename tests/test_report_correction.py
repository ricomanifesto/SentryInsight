import hashlib
from pathlib import Path

import pytest

from scripts.correct_report import apply_correction


def spec(source):
    return {
        "source_sha256": hashlib.sha256(source.encode()).hexdigest(),
        "replacements": [{"before": "wrong claim", "after": "supported claim"}],
    }


def test_correction_is_deterministic_idempotent_and_rejects_other_reports():
    original = "date stays\nwrong claim\nunrelated stays\n"
    correction = spec(original)
    corrected = apply_correction(original, correction)
    assert corrected == "date stays\nsupported claim\nunrelated stays\n"
    assert apply_correction(corrected, correction) == corrected
    with pytest.raises(ValueError, match="fingerprint"):
        apply_correction(original + "new report", correction)


def test_correction_rejects_ambiguous_replacements():
    original = "wrong claim wrong claim"
    with pytest.raises(ValueError, match="exactly once"):
        apply_correction(original, spec(original))


@pytest.mark.parametrize(
    "filename",
    [
        "2026-12-28.md",
        "2026-12-28.html",
        "2026-12-28T152225Z.md",
        "2026-12-28T211830Z.md",
    ],
)
def test_checkout_skimmer_correction_in_retained_reports(filename):
    report = (Path(__file__).resolve().parents[1] / "reports" / filename).read_text()
    assert "nucitrus" not in report.casefold()
    entry = next(
        line for line in report.splitlines() if "KghRtc" in line and "hosted by" in line
    )
    assert "Correction (2026-12-31 UTC)" in entry
    assert "https://ohey.ca/research/christmas-2026-checkout-skimmers/" in entry
