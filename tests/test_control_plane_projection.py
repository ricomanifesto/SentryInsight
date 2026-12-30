"""History projection of finished report runs: snapshot, request and delivery."""

import hashlib
import json

import httpx
import pytest

from src.control_plane import projection, run_snapshot
from src.control_plane.admission import (
    ADMISSION_LIMITS,
    PROJECTION_LIMITS,
    AdmissionRefused,
    admission_body,
    checked_record,
)
from src.core.source_review import PLAN_KEY, prepare_source_review


def sha(data):
    return hashlib.sha256(data).hexdigest()


def article(n, **overrides):
    record = {
        "title": f"Article {n}",
        "link": f"https://example.test/{n}",
        "source": "Example",
        "summary": "Summary.",
        "published": "Sun, 08 Nov 2026 15:43:08 GMT",
        "date": "2026-11-09",
        "content": f"Full text {n}.",
        "content_kind": "article",
        "source_links": [],
    }
    record.update(overrides)
    return record


def state(**overrides):
    value = {
        "status": "completed",
        "articles": [article(1), article(2, content_kind="feed")],
        "filtered_articles": [article(1)],
    }
    value.update(overrides)
    return value


def generated(articles, filtered, **overrides):
    """The final state of a run that generated a report from a real plan."""
    packet = prepare_source_review(filtered).packet
    return state(
        articles=articles,
        filtered_articles=filtered,
        report_generated=True,
        source_review_plan=packet,
        analysis_results={PLAN_KEY: packet, "exploitation_report": "# R"},
        **overrides,
    )


COMMIT = "a" * 40
FILES = {
    "index.md": b"# Report\n",
    "current-findings.json": b'{"report_date": "2026-11-08"}\n',
    "reports/2026-11-08.md": b"# Dated\n",
}


def test_publication_time_is_the_feed_time_in_utc_or_unknown():
    assert (
        run_snapshot.published_at("Sun, 08 Nov 2026 15:43:08 GMT")
        == "2026-11-08T15:43:08Z"
    )
    assert (
        run_snapshot.published_at("2026-11-08T10:43:08-05:00") == "2026-11-08T15:43:08Z"
    )
    for unknown in ("", None, "yesterday", "2026-11-08T10:43:08", 7):
        assert run_snapshot.published_at(unknown) is None


def test_snapshot_keeps_accepted_fields_and_never_invents_a_time():
    snapshot = run_snapshot.build_run_snapshot(
        state(articles=[article(1), article(2, published="not a date")])
    )
    first, second = snapshot["articles"]
    assert first["published_at"] == "2026-11-08T15:43:08Z"
    assert "published_at" not in second, "the fallback 'date' is never used"
    assert "date" not in first and "published" not in first
    assert snapshot["source_outcomes"] is None, "no generated report, no outcomes"


ELIGIBLE = article(10, content="An advisory.")
REJECTED = article(11, content="Affected versions:")
HELD = article(
    12,
    content="An attack vector targets instances running version 3.2 or earlier.",
)
UNFILTERED = article(13, content="An unrelated story.")


def test_outcomes_come_from_the_plan_the_model_used_not_the_filtered_list():
    # The reported defect: a source rejected for an empty affected-version
    # list was filtered in but never reached the model.
    snapshot = run_snapshot.build_run_snapshot(
        generated([ELIGIBLE, REJECTED, HELD, UNFILTERED], [ELIGIBLE, REJECTED, HELD])
    )
    assert snapshot["source_outcomes"] == {
        ELIGIBLE["link"]: "executed",
        REJECTED["link"]: "source_rejected",
        HELD["link"]: "review_required",
        UNFILTERED["link"]: "filtered",
    }


def test_outcomes_match_rows_by_the_reporting_identity_not_the_raw_link():
    raw = article(14, content="An advisory.", link="https://Example.TEST:443/a/../14")
    snapshot = run_snapshot.build_run_snapshot(generated([raw], [raw]))
    plan_url = prepare_source_review([raw]).packet["sources"][0]["url"]
    assert plan_url != raw["link"], "the plan holds the normalized URL"
    assert snapshot["source_outcomes"] == {raw["link"]: "executed"}


@pytest.mark.parametrize(
    "ending",
    [
        # The plan was built and written, then analysis stopped before any
        # model call (budget or model check): a plan is not evidence.
        {
            "report_generated": False,
            "status": "failed",
            "analysis_results": "pre-inference error",
        },
        {"report_generated": False, "status": "review_required"},
        {"analysis_results": "skipped"},
        {"analysis_results": "other plan"},
        {"source_review_plan": None},
        {"filtered_articles": [ELIGIBLE]},
    ],
)
def test_outcomes_are_unreported_unless_a_generated_report_establishes_them(ending):
    value = generated([ELIGIBLE, REJECTED], [ELIGIBLE, REJECTED])
    packet = value[PLAN_KEY]
    replacements = {
        "pre-inference error": {
            PLAN_KEY: packet,
            "error": "Model budget exceeded",
            "error_class": "analysis_exception",
        },
        "skipped": {PLAN_KEY: packet, "skipped": True},
        "other plan": {PLAN_KEY: {**packet, "plan_id": "0" * 64}},
    }
    for key, item in ending.items():
        if item is None:
            value.pop(key)
        else:
            value[key] = replacements.get(item, item) if isinstance(item, str) else item
    assert run_snapshot.build_run_snapshot(value)["source_outcomes"] is None


def test_snapshot_drops_unrecordable_or_duplicate_sources_and_counts_them():
    snapshot = run_snapshot.build_run_snapshot(
        state(
            articles=[
                article(1),
                article(1),
                article(3, link="not a url"),
                article(4, content=[{"value": "x"}]),
            ],
            filtered_articles=None,
        )
    )
    assert [a["link"] for a in snapshot["articles"]] == [
        "https://example.test/1",
        "https://example.test/4",
    ]
    assert snapshot["articles"][1]["content"] == ""
    assert snapshot["dropped_articles"] == 2
    assert snapshot["source_outcomes"] is None


def test_snapshot_omission_warning_exposes_only_fixed_categories_and_counts(caplog):
    snapshot = run_snapshot.build_run_snapshot(
        state(
            articles=[
                article(1),
                article(1),
                article(2, link="private invalid URL"),
                article(3, source_links=["é" * 1000] * 60),
            ]
        )
    )
    assert snapshot["dropped_articles"] == 3
    assert caplog.messages == [
        "Run snapshot omitted 3 article(s): invalid=1, too_large=1, "
        "duplicate=1, count_limit=0"
    ]


def test_writing_the_snapshot_never_raises(tmp_path, monkeypatch):
    monkeypatch.delenv(run_snapshot.ENV_PATH, raising=False)
    assert run_snapshot.write_run_snapshot(state()) is False
    target = tmp_path / "snapshot.json"
    assert run_snapshot.write_run_snapshot(state(), str(target)) is True
    assert json.loads(target.read_text())["schema"] == run_snapshot.SCHEMA
    assert run_snapshot.write_run_snapshot(state(), str(tmp_path / "no" / "x")) is False
    assert run_snapshot.write_run_snapshot(None, str(target)) is True


def plan(outcome="published", **kwargs):
    first = article(1, content="An advisory.")
    default = generated([first, article(2, content_kind="feed")], [first])
    return projection.plan_run(
        run_snapshot.build_run_snapshot(kwargs.pop("state", default)),
        workflow_outcome=outcome,
        run_id="123",
        run_attempt="2",
        source_commit=kwargs.pop("source_commit", COMMIT),
        files=kwargs.pop("files", FILES),
        **kwargs,
    )


def test_a_published_run_names_its_commit_files_and_analyzed_sources():
    snapshot, files, request = plan()
    assert request["source_revision"] == "actions:123:2"
    assert request["snapshot_sha256"] == sha(snapshot)
    assert request["run"] == {
        "execution_id": "actions-run-123-2",
        "source_commit": COMMIT,
        "outcome": "succeeded",
        "reason": None,
        "source_outcomes": {
            "https://example.test/1": "executed",
            "https://example.test/2": "filtered",
        },
    }
    assert "completed_at" not in request["run"], "projection time is not run evidence"
    assert [f["path"] for f in request["artifact"]["files"]] == [
        "current-findings.json",
        "index.md",
        "reports/2026-11-08.md",
    ]
    assert json.loads(snapshot)["articles"][0]["published_at"] == "2026-11-08T15:43:08Z"


def test_failed_runs_keep_their_reason_and_other_outcomes_are_skipped():
    _, files, request = plan(
        "failed", state=state(failure={"codes": ["model_unavailable"]})
    )
    assert files is None and request["artifact"] is None
    assert (request["run"]["outcome"], request["run"]["reason"]) == (
        "failed",
        "model_unavailable",
    )
    assert request["run"]["source_commit"] is None
    assert request["run"]["source_outcomes"] is None
    # Even a snapshot with outcomes reports none for a run that did not publish.
    assert plan("failed")[2]["run"]["source_outcomes"] is None
    assert plan("cancelled")[2]["run"]["reason"] == "generation_cancelled"
    for skipped in ("unchanged", "not-published"):
        assert plan(skipped) is None
    assert plan(state=state(articles=[])) is None
    with pytest.raises(projection.ProjectionError):
        plan(files=None)


@pytest.mark.parametrize("field", ["source_links", "cves"])
@pytest.mark.parametrize("count", [64, 65])
def test_projection_metadata_lists_are_byte_bounded_without_changing_admission(
    field, count
):
    values = (
        [f"https://example.test/advisory/{n}" for n in range(count)]
        if field == "source_links"
        else [f"CVE-2026-{1000 + n}" for n in range(count)]
    )
    value = article(1, **{field: values})
    assert checked_record(value, PROJECTION_LIMITS)[field] == values
    if count <= 64:
        assert checked_record(value, ADMISSION_LIMITS)[field] == values
    else:
        with pytest.raises(AdmissionRefused, match="article_invalid"):
            checked_record(value, ADMISSION_LIMITS)


def test_large_advisory_is_retained_in_snapshot_and_projection_without_drops():
    links = [f"https://example.test/advisory/{n}" for n in range(1366)]
    content = "Full source evidence. " * 7500
    value = article(1, source_links=links, content=content)
    snapshot = run_snapshot.build_run_snapshot(state(articles=[value]))
    assert snapshot["dropped_articles"] == 0
    assert snapshot["articles"][0]["source_links"] == links
    assert snapshot["articles"][0]["content"] == content
    body, files, request = projection.plan_run(
        snapshot,
        workflow_outcome="failed",
        run_id="123",
        run_attempt="1",
        source_commit=None,
        files=None,
    )
    assert json.loads(body)["articles"] == snapshot["articles"]
    assert files is None and request["snapshot_sha256"] == sha(body)


@pytest.mark.parametrize(
    "overrides,reason",
    [
        ({"source_links": ["x" * 2049]}, "article_invalid"),
        ({"source_links": ["🔒" * 1025]}, "article_invalid"),
        ({"source_links": ["x" * 2048] * 160}, "article_too_large"),
        ({"source_links": ["é" * 1000] * 60}, "article_too_large"),
        ({"content": "x" * (256 * 1024 + 1)}, "article_invalid"),
    ],
)
def test_projection_still_rejects_oversized_items_content_and_escaped_records(
    overrides, reason
):
    with pytest.raises(AdmissionRefused, match=reason):
        checked_record(article(1, **overrides), PROJECTION_LIMITS)


def test_projection_retains_its_aggregate_body_bound():
    with pytest.raises(AdmissionRefused, match="request_too_large"):
        admission_body(
            [article(n, content="x" * (100 * 1024)) for n in range(100)],
            pipeline="reports",
            policy_id="production",
            source_revision="actions:1:1",
            limits=PROJECTION_LIMITS,
        )


class Recorder:
    def __init__(self, responses):
        self.responses = list(responses)
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        status, payload = self.responses.pop(0)
        return httpx.Response(status, json=payload)


def client(recorder):
    store = projection.Store("https://store.example.test", "t" * 32)
    return projection.Client(
        store,
        httpx.Client(transport=httpx.MockTransport(recorder)),
        sleep=lambda _: None,
    )


def test_delivery_uploads_every_byte_then_projects_and_verifies_the_operation():
    snapshot, files, request = plan()
    operation_id = sha(
        f"report-control-plane/1\nreports\nproduction\n{sha(snapshot)}".encode()
    )
    recorder = Recorder(
        [(201, {})] * 4
        + [(201, {"operation": {"operation_id": operation_id, "state": "completed"}})]
    )
    result = client(recorder).project(snapshot, files, request)
    assert result == {
        "operation_id": operation_id,
        "created": True,
        "state": "completed",
    }
    paths = [r.url.path for r in recorder.requests]
    assert paths[0] == f"/v1/projections/blobs/{sha(snapshot)}"
    assert sorted(paths[1:4]) == sorted(
        f"/v1/projections/blobs/{sha(d)}" for d in files.values()
    )
    assert paths[4] == "/v1/projections"
    assert all(
        r.headers["authorization"] == "Bearer " + "t" * 32 for r in recorder.requests
    )


def test_observation_only_posts_to_the_publication_projection():
    recorder = Recorder([(202, {"accepted": True})] * 2)
    observed_at = "2026-11-08T15:43:08Z"
    result = client(recorder).observe("reports", COMMIT, "production", observed_at)

    assert result == {"accepted": True}
    assert [(r.method, r.url.path) for r in recorder.requests] == [
        ("POST", "/v1/projections/publications")
    ]
    assert json.loads(recorder.requests[0].content) == {
        "schema": projection.OBSERVATION_SCHEMA,
        "pipeline": "reports",
        "source_commit": COMMIT,
        "target": "production",
        "observed_at": observed_at,
    }


def test_delivery_retries_transient_failures_and_reports_refusals():
    snapshot, files, request = plan("failed")
    recorder = Recorder([(503, {}), (201, {}), (409, {"error": "projection_conflict"})])
    with pytest.raises(projection.ProjectionError, match="projection_conflict"):
        client(recorder).project(snapshot, files, request)
    recorder = Recorder([(503, {})] * 3)
    with pytest.raises(projection.ProjectionError, match="unavailable"):
        client(recorder).project(snapshot, files, request)


@pytest.mark.parametrize("status", [500, 502, 503, 504])
@pytest.mark.parametrize(
    ("asked", "waits"),
    [
        ([["5"], ["5"], []], [5.0, 8.0]),
        ([["60"], ["30"], []], [60.0, 30.0]),
        ([["later"], ["-1"], []], [2.0, 8.0]),
        ([["5", "30", "soon"], [], []], [30.0, 8.0]),
        ([["61"]], []),
    ],
)
def test_a_retry_waits_as_long_as_the_store_asks(asked, waits, status):
    answers = list(asked)

    def answer(_request):
        headers = answers.pop(0) if answers else []
        return httpx.Response(status, headers=[("Retry-After", h) for h in headers])

    slept: list[float] = []
    store = projection.Store("https://store.example.test", "t" * 32)
    http = httpx.Client(transport=httpx.MockTransport(answer))
    with pytest.raises(projection.ProjectionError, match=f"unavailable: {status}"):
        projection.Client(store, http, sleep=slept.append).upload(b"report")
    assert slept == waits
    assert answers == []


def test_the_waits_of_all_uploads_count_together():
    answers = [(503, "60"), (201, "0"), (503, "60"), (201, "0"), (503, "1")]

    def answer(_request):
        status, asked = answers.pop(0) if answers else (201, "0")
        return httpx.Response(status, headers={"Retry-After": asked})

    slept: list[float] = []
    store = projection.Store("https://store.example.test", "t" * 32)
    http = httpx.Client(transport=httpx.MockTransport(answer))
    uploads = projection.Client(store, http, sleep=slept.append)
    uploads.upload(b"one")
    uploads.upload(b"two")
    with pytest.raises(projection.ProjectionError, match="unavailable: 503"):
        uploads.upload(b"three")
    assert slept == [60.0, 60.0]


def test_unconfigured_store_skips_successfully(monkeypatch, capsys):
    monkeypatch.delenv(projection.URL_ENV, raising=False)
    monkeypatch.delenv(projection.TOKEN_ENV, raising=False)
    assert projection.main(["observe", "--source-commit", COMMIT]) == 0
    assert "not configured" in capsys.readouterr().out


def descriptor_client(payload, status=200):
    return httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(status, json=payload)
        )
    )


def test_the_serving_commit_comes_only_from_this_sites_release_descriptor():
    origin, repository = "https://site.example.test/", "owner/site"
    good = {
        "kind": "release",
        "expected_repository": repository,
        "expected_origin": origin,
        "source_revision": COMMIT,
    }
    assert (
        projection.serving_commit(descriptor_client(good), origin, repository) == COMMIT
    )
    for bad in (
        {**good, "expected_repository": "owner/other"},
        {**good, "expected_origin": "https://other.test/"},
        {**good, "kind": "preview"},
        {**good, "source_revision": "main"},
    ):
        with pytest.raises(projection.ProjectionError):
            projection.serving_commit(descriptor_client(bad), origin, repository)
    with pytest.raises(projection.ProjectionError, match="unavailable"):
        projection.serving_commit(descriptor_client({}, 404), origin, repository)


def test_the_origin_is_the_site_configurations_production_origin():
    root = __import__("pathlib").Path(__file__).resolve().parents[1]
    assert projection.site_origin(root / "publication" / "site.json") == (
        "https://sentryinsight.ricomanifesto.com/"
    )


def test_rebuild_refuses_a_commit_name_that_is_not_hexadecimal(tmp_path):
    for name in ("--output=/tmp/x", "HEAD", "main~1", "abc"):
        with pytest.raises(projection.ProjectionError, match="hexadecimal"):
            projection.plan_rebuild(tmp_path, name, lambda url: [])


def test_rebuild_requires_a_retained_commit_addressed_feed():
    retained = "https://raw.githubusercontent.com/ricomanifesto/SentryDigest/42e6/site/feed.xml"
    assert (
        projection.feed_from_message(f"Update\n\nAdmission-Feed: {retained}\n")
        == retained
    )
    for message in (
        "Update\n\nAdmission-Feed: none\n",
        "Update\n",
        "Admission-Feed: https://other.test/feed.xml",
    ):
        assert projection.feed_from_message(message) is None


def test_rebuild_keeps_the_feed_description_as_feed_evidence():
    # SentryDigest items have a description and no content element; the
    # product falls back to the description, and so does a rebuild.
    described = projection.feed_evidence(
        {
            "link": "https://example.test/1",
            "summary": "<p>An advisory &amp; fix.</p>",
            "content": "",
        }
    )
    assert (described["content"], described["content_kind"]) == (
        "An advisory & fix.",
        "feed",
    )
    with_content = projection.feed_evidence(
        {"summary": "Short.", "content": [{"value": "Full feed body."}]}
    )
    assert with_content["content"] == "Full feed body."
    assert projection.feed_evidence({"summary": "", "content": ""})["content"] == ""


@pytest.mark.parametrize(
    "bad_date",
    ["../../.env", "../secrets", "2026-02-30", "2026/11/08", "2026-11-08/../x"],
)
def test_report_files_blocks_non_iso_or_traversal_report_date(tmp_path, bad_date):
    requested_paths: list[str] = []

    def reader(rel_path: str) -> bytes | None:
        requested_paths.append(rel_path)
        if rel_path == "index.md":
            return b"# Report\n"
        if rel_path == "current-findings.json":
            return json.dumps({"report_date": bad_date}).encode()
        return b"SECRET"

    files = projection.report_files(tmp_path, reader)
    assert requested_paths == ["index.md", "current-findings.json"]
    assert set(files) == {"index.md", "current-findings.json"}


def test_report_files_reads_valid_iso_dated_markdown(tmp_path):
    requested_paths: list[str] = []

    def reader(rel_path: str) -> bytes | None:
        requested_paths.append(rel_path)
        if rel_path == "index.md":
            return b"# Report\n"
        if rel_path == "current-findings.json":
            return b'{"report_date": "2026-11-08"}\n'
        if rel_path == "reports/2026-11-08.md":
            return b"# Dated\n"
        return None

    files = projection.report_files(tmp_path, reader)
    assert requested_paths == [
        "index.md",
        "current-findings.json",
        "reports/2026-11-08.md",
    ]
    assert files["reports/2026-11-08.md"] == b"# Dated\n"


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://remote.example.com",
        "https://user:pass@cp.example.com",
        "https://cp.example.com/v1?x=1",
        "https://cp.example.com/v1#frag",
        "ftp://cp.example.com",
        "https://cp.example.com/\r\nbad",
        "https://cp.example.com/\x00bad",
    ],
)
def test_configured_store_rejects_unsafe_control_plane_urls(bad_url):
    with pytest.raises(projection.ProjectionError, match="invalid CONTROL_PLANE_URL"):
        projection.configured_store(
            {
                projection.URL_ENV: bad_url,
                projection.TOKEN_ENV: "t" * 32,
            }
        )


@pytest.mark.parametrize(
    "good_url,expected",
    [
        ("https://cp.example.com/", "https://cp.example.com"),
        ("http://127.0.0.1:8787/", "http://127.0.0.1:8787"),
        ("http://[::1]:8787/", "http://[::1]:8787"),
        ("http://localhost:8787/", "http://localhost:8787"),
    ],
)
def test_configured_store_accepts_https_and_loopback_http(good_url, expected):
    store = projection.configured_store(
        {
            projection.URL_ENV: good_url,
            projection.TOKEN_ENV: "t" * 32,
        }
    )
    assert store == projection.Store(expected, "t" * 32)


def test_projection_main_disables_ambient_proxy_and_redirects(monkeypatch, capsys):
    captured_kwargs: dict[str, object] = {}

    class SpyClient:
        def __init__(self, **kwargs):
            captured_kwargs.update(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def request(self, _method, _url, **_kwargs):
            return httpx.Response(202, json={"accepted": True})

    monkeypatch.setenv(projection.URL_ENV, "https://cp.example.test")
    monkeypatch.setenv(projection.TOKEN_ENV, "t" * 32)
    monkeypatch.setattr(projection.httpx, "Client", SpyClient)

    exit_code = projection.main(["observe", "--source-commit", COMMIT])
    assert exit_code == 0
    assert captured_kwargs.get("trust_env") is False
    assert captured_kwargs.get("follow_redirects") is False
    assert json.loads(capsys.readouterr().out) == {"accepted": True}

    monkeypatch.setenv(projection.URL_ENV, "http://remote.example.test")
    assert projection.main(["observe", "--source-commit", COMMIT]) == 1
    assert "invalid CONTROL_PLANE_URL" in capsys.readouterr().err
