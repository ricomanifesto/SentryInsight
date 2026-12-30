"""Product-side admission requests for the report control plane."""

import hashlib
import json

import pytest

from src.control_plane import admission

PIPELINE = "reports"
POLICY = "standard"


def sha(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def product_article(n, **overrides):
    record = {
        "id": f"feed-{n}",
        "title": f"Synthetic article {n}",
        "link": f"https://example.test/articles/{n}",
        "source": "Example Source",
        "published": "Sat, 08 Nov 2026 12:00:00 GMT",
        "summary": "A feed summary.",
        "content": f"Synthetic article {n} content.",
        "content_kind": "article",
        "source_links": ["https://example.test/advisory"],
        "cves": ["CVE-2026-0001"],
    }
    record.update(overrides)
    return record


def build(articles, revision="articles-1"):
    return admission.admission_body(
        articles, pipeline=PIPELINE, policy_id=POLICY, source_revision=revision
    )


def test_body_keeps_only_accepted_fields_and_unchanged_text():
    body = build([product_article(1, content="Ünïcode text — unchanged.")])
    value = json.loads(body)
    assert list(value) == [
        "schema",
        "pipeline",
        "policy_id",
        "source_revision",
        "articles",
    ]
    assert value["schema"] == "report-control-plane/admission/1"
    (record,) = value["articles"]
    assert sorted(record) == [
        "content",
        "content_kind",
        "cves",
        "link",
        "source",
        "source_links",
        "summary",
        "title",
    ]
    assert record["content"] == "Ünïcode text — unchanged."


def test_absent_optional_fields_are_omitted_not_invented():
    article = {"title": "T", "link": "https://example.test/a", "content": ""}
    (record,) = json.loads(build([article]))["articles"]
    assert record == article


def test_identity_matches_the_control_plane_derivation():
    body = build([product_article(1)])
    fingerprint, operation_id = admission.expected_identity(body, PIPELINE, POLICY)
    assert fingerprint == sha(body)
    assert operation_id == sha(
        f"report-control-plane/1\n{PIPELINE}\n{POLICY}\n{fingerprint}"
    )
    assert build([product_article(1)]) == body, "the same articles give the same bytes"


@pytest.mark.parametrize(
    ("articles", "revision", "reason"),
    [
        ([], "r", "articles_invalid"),
        ([product_article(1)] * 2, "r", "article_duplicate_key"),
        ([product_article(n) for n in range(101)], "r", "articles_invalid"),
        ([product_article(1, link="ftp://example.test/a")], "r", "article_invalid"),
        ([product_article(1, title=" ")], "r", "article_invalid"),
        ([product_article(1, content=None)], "r", "article_invalid"),
        ([product_article(1, content="x" * (256 * 1024 + 1))], "r", "article_invalid"),
        ([product_article(1, cves="CVE-2026-0001")], "r", "article_invalid"),
        ([product_article(1, content="\ud800")], "r", "article_invalid"),
        ([product_article(1, cves=["\ud800"])], "r", "article_invalid"),
        # 300 emoji are 600 UTF-16 units, past the 512-unit title bound.
        ([product_article(1, title="\U0001f512" * 300)], "r", "article_invalid"),
        ([product_article(1)], "schedule:x", "source_revision_reserved"),
        ([product_article(1)], " bad", "source_revision_invalid"),
    ],
)
def test_refuses_locally_what_the_control_plane_refuses(articles, revision, reason):
    with pytest.raises(admission.AdmissionRefused) as refused:
        build(articles, revision)
    assert refused.value.reason == reason


def test_record_bound_counts_ascii_escaped_bytes():
    # 60,000 two-byte characters fit the 256 KiB content bound in UTF-8 but
    # escape to six bytes each, past the 320 KiB record bound.
    wide = "é" * 60_000
    with pytest.raises(admission.AdmissionRefused) as refused:
        build([product_article(1, content=wide, summary="", source_links=[])])
    assert refused.value.reason == "article_too_large"
    assert build([product_article(1, content="é" * 50_000)])
