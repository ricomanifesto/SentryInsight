import time
import pytest

from src.core.article_prompt import canonical_source_article
from src.core.exploitation_decisions import decision_state
from src.core.reporting import build_reporting_catalog
from src.core.version_references import build_version_reference_context
from src.services.article_content import (
    extract_article_content,
    normalize_extracted_text,
    normalize_feed_content,
)
from src.services.source_tables import source_tables
from src.core.analyze import format_article_summary


def test_article_owned_content_keeps_late_facts_and_excludes_sidebar():
    result = extract_article_content(
        '<html><nav>actively exploited</nav><div id="articlebody"><p>CVE-2026-1234 allows mailbox access.</p><p>'
        + "Context. " * 100
        + '</p><p>No exploitation observed in the wild.</p><ul><li>Example 2016 CU23</li><li>Example 2019 CU15</li></ul><p>Hosted customers need no action.</p><a href="https://example.test/vendor">Vendor</a></div><aside>Other flaw actively exploited</aside></html>',
        "https://example.test/news",
    )
    assert "No exploitation observed" in result.text
    assert "Example 2019 CU15" in result.text
    assert "Hosted customers" in result.text
    assert result.links == ("https://example.test/vendor",)
    assert "Other flaw" not in result.text
    assert "actively exploited" not in result.text


@pytest.mark.parametrize(
    "href", ["http://[bad", "hxxps://evil[.]com/path", "http://evil[.]com/path"]
)
def test_a_malformed_link_does_not_discard_the_article(href):
    result = extract_article_content(
        f'<article><p>CVE-2026-1234 is exploited via <a href="{href}">this host</a>.</p>'
        '<p>Fixed in 2.3. <a href="https://example.test/vendor">Vendor</a></p></article>',
        "https://example.test/news",
    )
    assert "CVE-2026-1234 is exploited via this host." in result.text
    assert "Fixed in 2.3." in result.text
    assert result.links == ("https://example.test/vendor",)


def test_no_article_container_is_not_misrepresented_as_full_content():
    assert (
        extract_article_content(
            "<html><nav>News</nav></html>", "https://example.test"
        ).text
        == ""
    )


def test_article_and_feed_extraction_preserve_heading_depth_for_detail_ownership():
    markup = "<article><h1>Advisory</h1><h2>CVE-2026-1234</h2><h3>Affected versions</h3><p>Example Server 2.3</p><h5>Deployment notes</h5><h6>Exceptions</h6><p>Hosted users need no action.</p></article>"
    for text in [
        extract_article_content(markup, "https://example.test").text,
        normalize_feed_content(markup),
    ]:
        assert "# Advisory" in text
        assert "## CVE-2026-1234" in text
        assert "### Affected versions" in text
        assert "##### Deployment notes" in text
        assert "###### Exceptions" in text


def test_feed_content_list_and_prompt_keep_qualifications():
    text = normalize_feed_content(
        [
            {
                "value": "<p>Intro</p><p>"
                + "Context. " * 100
                + "</p><p>No evidence of exploitation.</p>"
            }
        ]
    )
    prompt = format_article_summary({"title": "Example", "content": text})
    assert "No evidence of exploitation." in prompt
    assert "'value':" not in prompt


def test_ingestion_retains_feed_when_article_structure_is_unknown(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from src.services import fetch

    class Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def get(self, _url):
            return SimpleNamespace(
                status_code=200, text="<html><nav>Other attacks</nav></html>"
            )

    monkeypatch.setattr(fetch.httpx, "AsyncClient", Client)
    values = asyncio.run(
        fetch.SentryDigestFeedClient("unused").enrich_article_content(
            [
                {
                    "title": "Example",
                    "link": "https://example.test/advisory",
                    "content": [{"value": "No evidence of exploitation."}],
                }
            ]
        )
    )
    assert values[0]["content_kind"] == "feed"
    assert values[0]["content"] == "No evidence of exploitation."


@pytest.mark.parametrize("repeats, over_budget", [(12025, False), (50025, True)])
def test_default_config_budgets_complete_sources_and_evidence_context(
    repeats, over_budget
):
    import asyncio
    import json
    from pathlib import Path
    from test_analyze_guards import import_analyze_with_stubs

    analyze = import_analyze_with_stubs()
    config = json.loads(
        (Path(__file__).resolve().parents[1] / "config/config.json").read_text()
    )
    complete_source = (
        "Source evidence. " * repeats
        + "Final qualification: exploitation has not been observed."
    )
    captured = []

    class CaptureClient:
        async def generate(self, **kwargs):
            captured.append(kwargs["user_prompt"])
            return "# Exploitation Report\n\nTest response."

    result = asyncio.run(
        analyze.analyze_exploitation(
            [
                {
                    "title": "Synthetic",
                    "source": "Synthetic",
                    "link": "https://example.test/long",
                    "content": complete_source,
                }
            ],
            config,
            model_client=CaptureClient(),
        )
    )

    if over_budget:
        assert result["error_class"] == "input_budget_exceeded"
        assert "no source text was truncated" in result["error"]
        assert captured == []
        return
    assert "error" not in result
    assert result["analyzed_article_count"] == 1
    assert len(captured) == 1
    assert len(analyze.tokenizer.encode(captured[0])) > 100000
    assert complete_source in captured[0]


def test_outer_html_list_items_keep_nested_context_and_sibling_boundaries():
    markup = "<article><ul><li>Do not:<ul><li><p>install the update</p></li><li>restart the service</li></ul></li><li>Contact support.</li></ul></article>"
    expected = "Do not: install the update; restart the service\n\nContact support."
    assert extract_article_content(markup, "https://example.test").text == expected
    assert normalize_feed_content(markup) == expected


def test_html_list_breaks_preserve_lines_without_splitting_the_outer_item():
    markup = "<article><ul><li>Affected versions:<br><br>Example Server 2.3<br>Example Server 2.4</li><li>Do not:<br> <br>install the update.</li></ul></article>"
    expected = "Affected versions:\nExample Server 2.3\nExample Server 2.4\n\nDo not:\ninstall the update."
    assert extract_article_content(markup, "https://example.test").text == expected
    assert normalize_feed_content(markup) == expected


def test_repeated_breaks_outside_lists_remain_paragraph_separators():
    for breaks in ["<br><br>", "<br> \n<br>"]:
        markup = f"<article>Background.{breaks}Install the update.</article>"
        expected = "Background.\n\nInstall the update."
        assert extract_article_content(markup, "https://example.test").text == expected
        assert normalize_feed_content(markup) == expected


@pytest.mark.parametrize(
    "markup, expected",
    [
        (
            "<ul><li>Do not:<ul><li>install the update<li>restart the service</ul><li>Contact support.</ul>",
            "Do not: install the update; restart the service\n\nContact support.",
        ),
        (
            "<ol><li>Do not:<ol><li>install the update<li>restart the service</ol><li>Contact support.</ol>",
            "Do not: install the update; restart the service\n\nContact support.",
        ),
        (
            "<ul><li><span>Example Server</span> 2.3<li>Example Server <strong>2.4</strong></ul>",
            "Example Server 2.3\n\nExample Server 2.4",
        ),
        (
            "<ul><li><p>Example Server 2.3<li><p>Example Server 2.4</ul>",
            "Example Server 2.3\n\nExample Server 2.4",
        ),
        (
            "<ul><li>Example Server 2.3<li>Example Server 2.4</ul><p>Hosted users need no action.</p>",
            "Example Server 2.3\n\nExample Server 2.4\n\nHosted users need no action.",
        ),
    ],
)
def test_html_optional_end_tags_preserve_list_ownership(markup, expected):
    markup = f"<article>{markup}</article>"
    assert extract_article_content(markup, "https://example.test").text == expected
    assert normalize_feed_content(markup) == expected


# --- A tag shown in extracted text does not hide the text after it ------------

LATER = "CVE-2026-44444 is fixed in 2.0."
HIDDEN = "CVE-2026-99999 is actively exploited."
# The hidden element has no end tag, as in a feed that was cut short.
MARKUP = f"<p>Visible &amp; plain. {LATER}</p><div hidden>{HIDDEN}"
HIDING = [
    "script",
    "SCRIPT",
    "script src=x.js",
    "style",
    "nav",
    "aside",
    "footer",
    "form",
    "noscript",
    "template",
    "span hidden",
    'span class="related"',
]
OTHER = ["b", "/b", "iframe", "title", "object", "embed", "img src=x onerror=y"]


def article(content, **changes):
    return {
        "title": "Advisory",
        "source": "Publisher",
        "link": "https://example.test/advisory",
        "content": content,
        "source_links": [],
        **changes,
    }


def consumers(record):
    """The article's text as the evidence, the prompt and triage read it."""
    [retained] = build_reporting_catalog([record]).values()
    canonical = canonical_source_article(retained, [])
    return {
        "evidence": retained.content,
        "prompt": format_article_summary(record),
        "prompt from evidence": format_article_summary(canonical),
        "triage": decision_state(record)["text"],
    }


def enrich(record, monkeypatch, page="<html><nav>Other news</nav></html>"):
    import asyncio
    from types import SimpleNamespace
    from src.services import fetch

    class Client:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            pass

        async def get(self, _url):
            return SimpleNamespace(status_code=200, text=page)

    monkeypatch.setattr(fetch.httpx, "AsyncClient", Client)
    client = fetch.SentryDigestFeedClient("unused")
    [enriched] = asyncio.run(client.enrich_article_content([record]))
    return enriched


@pytest.mark.parametrize("tag", [*HIDING, *OTHER])
def test_an_article_that_shows_a_tag_keeps_the_text_after_it(tag, monkeypatch):
    shown = f"The page contained a <{tag}> tag. {LATER}"
    escaped = shown.replace("<", "&lt;").replace(">", "&gt;")
    page = f"<article><p>{escaped}</p><p hidden>{HIDDEN}</p></article>"
    record = enrich(article("Feed text."), monkeypatch, page)
    assert (record["content_kind"], record["content"]) == ("article", shown)
    for name, text in consumers(record).items():
        assert f"The page contained a tag. {LATER}" in text, name
        assert HIDDEN not in text, name
    assert decision_state(record)["cves"] == ["CVE-2026-44444"]


@pytest.mark.parametrize(
    "text",
    [
        "Plain text.\n\nEnd",
        "A <b>bold</b> word.\n\nEnd",
        "Sends <script>x.onerror=alert</script> to 2.3.\n\nEnd",
        "An <iframe> tag if x <limit then 2.0",
        # Reading this again would lose the <b> that the first reading keeps.
        "An <iframe> <b>x</b> </iframe> and a <script> end",
        "Before <2.4 and <v2.4 or <b>later</b>.",
        "<h2>One</h2><p>First.</p><h2>Two</h2><p>Second.</p><script>",
    ],
)
def test_text_that_no_shown_tag_hides_reads_as_before(text):
    assert normalize_extracted_text(text) == normalize_feed_content(text)


@pytest.mark.parametrize(
    "text,expected",
    [
        # The tag can stand in any paragraph, and all paragraphs stay apart.
        ("One.\n\nA <script> tag.\n\nTwo\nlines.", "One.\n\nA tag.\n\nTwo\nlines."),
        ("A <script> or <style> or <b>bold</b> tag", "A or or bold tag"),
        ("A <b>b</b> <script> <script>", "A b"),
        # A later pair still hides its own code, on one line or several.
        ("A <nav> tag. <script>x.onerror=y</script> End", "A tag. End"),
        ("A <nav> tag.\n<script>\nx.onerror=y\n</script>\nEnd", "A tag.\n\nEnd"),
        ("A <script> or <iframe> or <b>bold</b> tag", "A or or bold tag"),
        (
            "Sends <img src=x onerror=alert(1)//\n\nEnd",
            "Sends < img src=x onerror=alert(1)//\n\nEnd",
        ),
        # A version bound that looks like a tag is text, and stays with its product.
        ("Gateway <v2 is affected.\n\nEnd", "Gateway < v2 is affected.\n\nEnd"),
        ("A <script> tag in <b1200 builds.\nEnd", "A tag in < b1200 builds.\nEnd"),
        (
            "Gateway <v12 and Widget Server <v8, fixed in 8.1.",
            "Gateway < v12 and Widget Server < v8, fixed in 8.1.",
        ),
        (
            "A <script> tag. Gateway <v12 and Widget> 3 <beta builds",
            "A tag. Gateway < v12 and Widget> 3 < beta builds",
        ),
        ("See ?a=1&copy=2.\n\nA <script> tag. End", "See ?a=1©=2.\n\nA tag. End"),
        ("A <script> tag, <table> or <math> in it. End", "A tag, or in it. End"),
        ("A <script> tag, not &lt;script&gt;. End", "A tag, not < script>. End"),
        ("A <script> tag. Gate<b>way</b><br>4.1<li>End", "A tag. Gateway 4.1 End"),
    ],
)
def test_text_after_a_tag_with_no_end_is_kept(text, expected):
    assert normalize_extracted_text(text) == expected


def test_a_shown_table_before_a_shown_tag_stays_whole():
    table = (
        "<table><tr><th>Product</th><th>Note</th><th>Fixed</th></tr>"
        "<tr><td>Gateway</td><td></td><td>2.0</td></tr></table>"
    )
    text = f"{table}\n\nA <script> tag."
    assert normalize_extracted_text(text) == normalize_feed_content(text)


def test_a_shown_tag_does_not_mix_two_products():
    """The version after the tag belongs to its own CVE, as without the tag."""
    page = """<article><h2>CVE-2026-1234</h2>
        <p>CVE-2026-1234 is a cross-site scripting flaw in Gateway.</p>
        <h2>CVE-2026-5678</h2><p>CVE-2026-5678 is a stored flaw in Console.</p>
        <p>An attacker stores a {} tag in the name field.</p>
        <p>Affected versions: Console before 4.1.</p></article>"""

    def scopes(tag):
        text = extract_article_content(page.format(tag), "").text
        record = article(text, content_kind="article")
        catalog = build_reporting_catalog([record])
        return [
            (scope["cves"], scope["blocked"], [c["text"] for c in scope["constraints"]])
            for scope in build_version_reference_context(catalog)
        ]

    assert scopes("&lt;script&gt;") == scopes("script")
    assert scopes("&lt;script&gt; or &lt;h1&gt;") == scopes("script or h1")
    assert scopes("&lt;h1&gt; or &lt;script&gt;") == scopes("script or h1")
    assert scopes("&lt;script&gt; or &lt;li&gt;") == scopes("script or li")
    assert (["CVE-2026-5678"], False, ["Console before 4.1"]) in scopes("script")


@pytest.mark.parametrize(
    "repeated, length",
    [("<script> ", 400_000), ("hidden ", 60_000), ("class ", 60_000)],
)
def test_a_shown_tag_costs_little_more_than_parsing_the_text(repeated, length):
    def seconds(read, text):
        start = time.process_time()
        read(text)
        return time.process_time() - start

    text = "<a " + repeated * (length // len(repeated))
    parsing = min(seconds(normalize_feed_content, text) for _ in range(3))
    # Reading the rest of the text again at every tag takes far longer.
    assert seconds(normalize_extracted_text, f"<script> {text}") < 8 * parsing


@pytest.mark.parametrize(
    "changes",
    [
        {},
        {"content": ""},
        {"content": "", "content_kind": "article"},
        {"content_kind": "feed"},
        {"content_kind": "other"},
        {"content": [{"value": MARKUP}], "content_kind": "feed"},
    ],
)
def test_text_still_in_feed_markup_is_parsed_before_any_use(changes):
    record = article(**{"content": MARKUP, "summary": MARKUP, **changes})
    for name, text in consumers(record).items():
        assert f"Visible & plain. {LATER}" in text, name
        assert HIDDEN not in text and "<p" not in text, name


def test_a_table_beside_a_shown_tag_is_carried_unchanged(monkeypatch):
    page = (
        "<article><p>Send a &lt;script&gt; tag.</p><table>"
        "<tr><th>Product</th><th>Flaw</th><th>Status</th></tr>"
        "<tr><td>Gateway</td><td>CVE-2026-44444</td><td>&lt;style&gt; &lt;2.0</td></tr>"
        f"</table><p>A &lt;style&gt; tag too. {LATER}</p></article>"
    )
    record = enrich(article("Feed text."), monkeypatch, page)
    [retained] = build_reporting_catalog([record]).values()
    [table] = source_tables(retained.content)
    assert table.rows[1] == ("Gateway", "CVE-2026-44444", "<style> <2.0")
    assert retained.content.startswith("Send a tag.\n\n")
    assert retained.content.endswith(f"\n\nA tag too. {LATER}")
