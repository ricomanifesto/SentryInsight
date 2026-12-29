"""Contracts between the report pipeline and its parsing and rendering modules."""

from pathlib import Path


from scripts import build_site
from src.core import report_validation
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


def test_code_example_does_not_hide_active_content_after_fence():
    from src.core import markdown_code

    example = "\n```html\n<script>example()</script>\n```\n"
    live = "<script>live()</script>"
    assert report_validation.validate_report_content(VALID_REPORT + example) == []
    assert markdown_code.strip_markdown_code(example + live).strip() == live
    issues = report_validation.validate_report_content(VALID_REPORT + example + live)
    assert "active_content" in {issue.code for issue in issues}
