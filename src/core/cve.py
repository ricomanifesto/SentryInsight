"""CVE identifier extraction."""

import re

CVE_ID_PATTERN = re.compile(r"CVE[-\s]?(\d{4})[-\s]?(\d{1,})", re.IGNORECASE)


def extract_cve_ids(text: str) -> list[str]:
    """Extract normalized CVE IDs in source order without duplicates."""
    cve_ids = (
        f"CVE-{match.group(1)}-{match.group(2)}"
        for match in CVE_ID_PATTERN.finditer(text)
    )
    return list(dict.fromkeys(cve_ids))


def extract_complete_cve_ids(text: str) -> list[str]:
    """Extract only IDs long enough to name a record, not cut-off or mistyped ones."""
    return [cve for cve in extract_cve_ids(text) if len(cve) >= len("CVE-2026-1234")]
