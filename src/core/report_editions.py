"""UTC publication identity shared by rotation, packaging and promotion."""

import re
from datetime import datetime, timezone


def edition_stem(generated_at: datetime) -> str:
    return (
        generated_at.astimezone(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
        .replace(":", "")
    )


def is_edition_source(name: str) -> bool:
    """Only a real, second-precision UTC edition may enter the public package."""
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{6}Z\.md", name):
        return False
    try:
        datetime.strptime(name, "%Y-%m-%dT%H%M%SZ.md")
    except ValueError:
        return False
    return True
