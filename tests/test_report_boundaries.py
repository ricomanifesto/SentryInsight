"""Contracts between the report pipeline and its parsing and rendering modules."""

from pathlib import Path

import pytest

from scripts import build_site
from src.core import finding_evidence, report_validation
from test_report_validation import VALID_REPORT


def test_renderer_changes_invalidate_archive_cache(monkeypatch):
    from src.core import report_rendering

    renderer = Path(report_rendering.__file__)
    read_bytes = Path.read_bytes

    def digest():
        return build_site._archive_cache_base_digest(
            template_path=Path("site"), asset_version="fixed"
        )

    before = digest()

    def changed_renderer(path):
        data = read_bytes(path)
        return data + b"\n# renderer change" if path == renderer else data

    monkeypatch.setattr(Path, "read_bytes", changed_renderer)
    assert digest() != before


def test_non_affected_clause_preserves_public_error_and_field():
    from src.core import version_grammar

    for parse in (finding_evidence._version_entries, version_grammar._version_entries):
        with pytest.raises(finding_evidence.EvidenceError) as caught:
            parse("users of Example Server 2.4 are not affected")
        assert caught.value.code == "non_affected_version_clause"
        assert caught.value.field == "Affected Versions"


def test_code_example_does_not_hide_active_content_after_fence():
    from src.core import markdown_code

    example = "\n```html\n<script>example()</script>\n```\n"
    live = "<script>live()</script>"
    assert report_validation.validate_report_content(VALID_REPORT + example) == []
    assert markdown_code.strip_markdown_code(example + live).strip() == live
    issues = report_validation.validate_report_content(VALID_REPORT + example + live)
    assert "active_content" in {issue.code for issue in issues}


def test_existing_imports_share_the_rendering_and_evidence_grammars():
    from src.core import (
        exploitation_statements,
        finding_sanitization,
        report_rendering,
        version_grammar,
    )

    assert build_site.BADGE_DESCRIPTIONS is report_rendering.BADGE_DESCRIPTIONS
    assert finding_evidence.CONFIRMED is exploitation_statements.CONFIRMED
    assert (
        finding_evidence.VENDOR_LINKS_FIELD is finding_sanitization.VENDOR_LINKS_FIELD
    )
    assert finding_evidence.VERSION_LIST_CUE == version_grammar.VERSION_LIST_CUE
