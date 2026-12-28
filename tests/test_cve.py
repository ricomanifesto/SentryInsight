import random

from src.core.cve import extract_cve_ids


def test_extract_cve_ids_normalizes_and_deduplicates_in_source_order():
    text = "CVE-2026-1234, cve 2026 1234, and CVE2025-99"

    assert extract_cve_ids(text) == ["CVE-2026-1234", "CVE-2025-99"]


def test_extract_cve_ids_seeded_normalization_dedup_and_malformed_rejection():
    rng = random.Random(20261227)
    prefixes = ("CVE", "cve", "Cve", "cVe")
    separators = ("-", " ", "")
    malformed_tokens = (
        "CVE-26-1234",
        "CVE-202-1234",
        "CVE-2026-",
        "CVE-ABCD-1234",
        "CVX-2026-1234",
    )

    for _ in range(500):
        count = rng.randint(1, 6)
        chosen: list[tuple[int, int]] = [
            (rng.randint(1999, 2030), rng.randint(1, 999999)) for _ in range(count)
        ]
        # Repeat some CVEs with varied casing/separators plus malformed noise.
        tokens: list[str] = []
        expected_order: list[str] = []
        for year, seq in chosen:
            canonical = f"CVE-{year}-{seq}"
            if canonical not in expected_order:
                expected_order.append(canonical)
            prefix = rng.choice(prefixes)
            sep1 = rng.choice(separators)
            sep2 = rng.choice(separators)
            tokens.append(f"{prefix}{sep1}{year}{sep2}{seq}")
            if rng.random() < 0.5:
                tokens.append(
                    f"{rng.choice(prefixes)}{rng.choice(separators)}"
                    f"{year}{rng.choice(separators)}{seq}"
                )
            if rng.random() < 0.4:
                tokens.append(rng.choice(malformed_tokens))

        text = " ; ".join(tokens)
        extracted = extract_cve_ids(text)
        assert extracted == expected_order
        assert len(extracted) == len(set(extracted))
        assert all(
            item == item.upper() and item.startswith("CVE-") for item in extracted
        )
