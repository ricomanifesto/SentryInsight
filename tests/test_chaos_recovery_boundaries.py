"""Chaos and multi-fault boundary tests for publication recovery, triage, and attempt budgets."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from src.core import analyze
from src.core import exploitation_decisions as decisions
from src.core import exploitation_triage as triage
from src.core import publication_transaction as publication
from src.core.attempt_budget import AttemptBudgetError, MemoryAttemptBudget
from src.core.exploitation_decisions import DecisionClient
from src.core.failure_receipt import (
    finish_receipt,
    make_receipt,
    read_receipt,
    record_request,
    write_receipt,
)
from src.core.opencode_client import parse_model_selection
from src.core.openrouter_client import OpenRouterClient, OpenRouterError

CORE = (
    "index.md",
    "index.html",
    "current-findings.json",
    "llms.txt",
    "robots.txt",
    "sitemap.xml",
    ".sentryinsight-articles-fingerprint",
)
MODEL = parse_model_selection("openrouter/nvidia/nemotron-3-ultra-550b-a55b:free")


def _article(index: int) -> dict:
    return {
        "title": f"Private Headline Marker {index}",
        "source": "Synthetic Advisory Feed",
        "link": f"https://advisory.example.test/items/{index:02d}",
        "content": (
            f"CVE-2026-{52000 + index} private-body-marker-{index} "
            "affects Example Appliance 2.1 and has an available fix."
        ),
        "content_kind": "article",
        "source_links": [],
    }


def _build_multifile_trees(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path / "published"
    staged = tmp_path / "staged"
    for base in (root, staged):
        (base / "reports").mkdir(parents=True)
        (base / "assets").mkdir(parents=True)
    for name in CORE:
        (root / name).write_text(f"prior {name}")
        (staged / name).write_text(f"next {name}")
    (root / "assets/site.css").write_text("/* prior css */")
    (staged / "assets/site.css").write_text("/* next css */")
    (staged / "assets/vendor").mkdir()
    (staged / "assets/vendor/dompurify.min.js").write_text("/* new vendor asset */")
    (root / "reports/2026-12-01.md").write_text("prior archive report")
    (staged / "reports/2026-12-01.md").write_text("updated archive report")
    (staged / "reports/2026-12-02.md").write_text("brand new archive report")
    (staged / "reports/index.json").write_text('{"reports": ["2026-12-02"]}')
    return staged, root


def test_multifile_mid_promotion_crash_restores_prior_tree_and_removes_new_dirs(
    tmp_path, monkeypatch
):
    staged, root = _build_multifile_trees(tmp_path)
    original_copy = publication._atomic_copy
    promoted_before_crash: list[str] = []

    def crash_on_final_index(source: Path, destination: Path, **kwargs) -> None:
        if source.is_relative_to(staged):
            rel = destination.relative_to(root).as_posix()
            if rel == "index.html":
                raise OSError("synthetic mid-promotion disk fault")
            promoted_before_crash.append(rel)
        original_copy(source, destination, **kwargs)

    monkeypatch.setattr(publication, "_atomic_copy", crash_on_final_index)

    with pytest.raises(publication.PublicationError) as caught:
        publication.promote_artifacts(staged, root)

    assert caught.value.code == "publication_rolled_back"
    # Verify multiple files across assets/, reports/, and core had already been replaced.
    assert "assets/site.css" in promoted_before_crash
    assert "assets/vendor/dompurify.min.js" in promoted_before_crash
    assert "reports/2026-12-01.md" in promoted_before_crash
    assert "reports/2026-12-02.md" in promoted_before_crash
    assert "index.md" in promoted_before_crash

    for name in CORE:
        assert (root / name).read_text() == f"prior {name}"
    assert (root / "assets/site.css").read_text() == "/* prior css */"
    assert (root / "reports/2026-12-01.md").read_text() == "prior archive report"
    assert not (root / "reports/2026-12-02.md").exists()
    assert not (root / "reports/index.json").exists()
    assert not (root / "assets/vendor").exists()
    assert not (root / publication.JOURNAL_DIRECTORY).exists()
    assert not (root / publication.COMPLETED_DIRECTORY).exists()
    publication.ensure_no_pending_publication(root)


@pytest.mark.parametrize(
    ("phase", "swap_target"),
    [
        ("promote", "reports"),
        ("promote", "assets"),
        ("promote", "reports/2026-12-01.md"),
        ("promote", "assets/site.css"),
        ("recover", "reports"),
        ("recover", "assets"),
    ],
)
def test_symlink_swap_under_reports_or_assets_fails_closed(
    tmp_path, monkeypatch, phase, swap_target
):
    staged, root = _build_multifile_trees(tmp_path)
    external = tmp_path / "external-target"
    external.mkdir()
    sentinel = external / "sentinel.txt"
    sentinel.write_text("untouched external bytes")

    if phase == "recover":
        # Create a real pending journal by failing all copies during promotion.
        monkeypatch.setattr(
            publication,
            "_atomic_copy",
            lambda *a, **k: (_ for _ in ()).throw(OSError("copy interrupted")),
        )
        with pytest.raises(publication.PublicationError) as caught:
            publication.promote_artifacts(staged, root)
        assert caught.value.code == "publication_recovery_required"
        monkeypatch.undo()

    target = root / swap_target
    if target.is_dir():
        for child in list(target.rglob("*")):
            if child.is_file():
                child.unlink()
        for child in sorted(target.rglob("*"), reverse=True):
            child.rmdir()
        target.rmdir()
        target.symlink_to(external)
    else:
        target.unlink()
        target.symlink_to(sentinel)

    if phase == "promote":
        with pytest.raises(publication.PublicationError) as caught:
            publication.promote_artifacts(staged, root)
        assert caught.value.code == "publication_recovery_required"
        assert not (root / publication.JOURNAL_DIRECTORY).exists()
    else:
        with pytest.raises(publication.PublicationError) as caught:
            publication.recover_publication(root)
        assert caught.value.code == "publication_recovery_required"
        assert (root / publication.JOURNAL_DIRECTORY).exists()

    assert sentinel.read_text() == "untouched external bytes"


@pytest.mark.parametrize(
    "leftover_kind",
    [
        "completed_dir",
        "pending_dir",
        "completed_symlink",
    ],
)
def test_leftover_publication_state_blocks_analyze_before_touching_model_client(
    tmp_path, monkeypatch, leftover_kind
):
    root = tmp_path / "site"
    root.mkdir()
    if leftover_kind == "completed_dir":
        (root / publication.COMPLETED_DIRECTORY).mkdir()
    elif leftover_kind == "pending_dir":
        (root / publication.JOURNAL_DIRECTORY).mkdir()
    else:
        decoy = tmp_path / "decoy"
        decoy.mkdir()
        (root / publication.COMPLETED_DIRECTORY).symlink_to(decoy)

    model_touched = False

    class ForbiddenClient:
        async def generate(self, **kwargs):
            nonlocal model_touched
            model_touched = True
            raise AssertionError(
                "model client must never be called when recovery is pending"
            )

    def forbidden_builder(**kwargs):
        nonlocal model_touched
        model_touched = True
        raise AssertionError(
            "build_model_client must never be called when recovery is pending"
        )

    monkeypatch.setattr(analyze, "build_model_client", forbidden_builder)

    for client in (ForbiddenClient(), None):
        result = asyncio.run(
            analyze.analyze_exploitation(
                [_article(0)],
                {"output_path": str(root / "index.md"), "analysis": {}},
                model_client=client,
            )
        )
        assert result["error_class"] == "source_review_failed"
        assert result["source_review_code"] == "publication_recovery_required"
        assert result["exploitation_report"] == ""

    assert model_touched is False
    assert not (root / ".sentryinsight-review").exists()


class _OverflowStream(httpx.AsyncByteStream):
    def __init__(self, total_bytes: int, chunk_size: int = 16384) -> None:
        self._remaining = total_bytes
        self._chunk_size = chunk_size

    async def __aiter__(self):
        while self._remaining > 0:
            size = min(self._chunk_size, self._remaining)
            self._remaining -= size
            yield b"x" * size
            await asyncio.sleep(0)


@pytest.mark.parametrize(
    ("fault", "expected_reason"),
    [
        ("stream_overflow", "response_limit"),
        ("http_503", "http_error"),
    ],
)
def test_multibatch_triage_fault_cancels_siblings_preserves_all_articles_and_writes_textfree_receipt(
    tmp_path, monkeypatch, fault, expected_reason
):
    articles = [_article(i) for i in range(26)]
    in_flight = 0
    started = 0
    cancelled_siblings = 0
    all_three_started = asyncio.Event()

    async def handle(request: httpx.Request) -> httpx.Response:
        nonlocal in_flight, started, cancelled_siblings
        payload = json.loads(request.content)
        in_flight += 1
        started += 1
        if started == decisions.MAX_IN_FLIGHT:
            all_three_started.set()
        try:
            await all_three_started.wait()
            if "article_12" in payload["state"]:
                if fault == "stream_overflow":
                    return httpx.Response(
                        200, stream=_OverflowStream(decisions.MAX_RESPONSE_BYTES + 1)
                    )
                return httpx.Response(
                    503, text="private-provider-error-body-must-not-leak"
                )
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled_siblings += 1
                raise
        finally:
            in_flight -= 1
        raise AssertionError("unreachable")

    def client_factory(settings: triage.TriageSettings) -> DecisionClient:
        return DecisionClient(
            api_key="private-api-key-marker",
            timeout=settings.timeout_seconds,
            transport=httpx.MockTransport(handle),
        )

    receipt_file = tmp_path / "triage.json"
    monkeypatch.setenv(triage.RECEIPT_ENV_PATH, str(receipt_file))

    async def run():
        outcome = await triage.triage_articles(
            articles,
            {"analysis": {"triage": {"mode": "enabled", "timeout_seconds": 5.0}}},
            client_factory=client_factory,
            estimator=lambda _items: None,
        )
        await asyncio.sleep(0)
        return outcome, len(asyncio.all_tasks())

    outcome, remaining_tasks = asyncio.run(run())

    assert outcome is not None
    assert started == decisions.MAX_IN_FLIGHT
    assert in_flight == 0
    assert cancelled_siblings == decisions.MAX_IN_FLIGHT - 1
    assert remaining_tasks == 1
    assert outcome.kept == articles
    assert outcome.receipt["status"] == "legacy_full"
    assert outcome.receipt["reason"] == expected_reason
    assert outcome.receipt["kept_count"] == len(articles)
    assert outcome.receipt["dispositions"]["legacy_full"] == len(articles)

    triage.record_outcome(outcome)
    assert receipt_file.stat().st_mode & 0o777 == 0o600
    assert triage.read_receipt(receipt_file) == outcome.receipt
    raw_receipt = receipt_file.read_text()
    for secret in (
        "Private Headline Marker",
        "private-body-marker",
        "advisory.example.test",
        "private-provider-error-body",
        "private-api-key-marker",
    ):
        assert secret not in raw_receipt


class _Interrupted200Stream(httpx.AsyncByteStream):
    def __init__(self, exc_factory) -> None:
        self._exc_factory = exc_factory

    async def __aiter__(self):
        yield (
            b'{"model":"nvidia/nemotron-3-ultra-550b-a55b:free",'
            b'"choices":[{"message":{"content":"private-partial-stream-payload'
        )
        raise self._exc_factory()


@pytest.mark.parametrize(
    "fault_kind",
    [
        "interrupted_read_error",
        "interrupted_protocol_error",
        "truncated_json_200",
        "empty_content_200",
    ],
)
def test_interrupted_or_malformed_http_200_holds_attempt_budget_as_reconcile_without_leaks(
    tmp_path, caplog, fault_kind
):
    caplog.set_level("DEBUG")
    receipt_file = tmp_path / "failure-receipt.json"
    write_receipt(receipt_file, make_receipt(None, started=True, environ={}))

    budget = MemoryAttemptBudget()
    calls = 0

    def handle(_request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if fault_kind == "interrupted_read_error":
            return httpx.Response(
                200,
                stream=_Interrupted200Stream(
                    lambda: httpx.ReadError("private-read-error-marker")
                ),
            )
        if fault_kind == "interrupted_protocol_error":
            return httpx.Response(
                200,
                stream=_Interrupted200Stream(
                    lambda: httpx.RemoteProtocolError("private-eof-marker")
                ),
            )
        if fault_kind == "truncated_json_200":
            return httpx.Response(
                200,
                content=b'{"choices":[{"message":{"content":"private-truncated-body',
            )
        return httpx.Response(
            200,
            json={
                "model": MODEL.model_id,
                "choices": [{"finish_reason": "stop", "message": {"content": "   "}}],
                "debug_echo": "private-empty-echo-marker",
            },
        )

    client = OpenRouterClient(
        api_key="private-key-marker",
        attempt_budget=budget,
        on_request=lambda req: record_request(receipt_file, req),
        transport=httpx.MockTransport(handle),
    )

    with pytest.raises(OpenRouterError) as caught:
        asyncio.run(
            client.generate(
                model=MODEL,
                system_prompt="private-system-prompt",
                user_prompt="private-user-prompt",
            )
        )

    # Budget is held in uncertain state; restarting or retrying must be refused without sending.
    assert calls == 1
    assert budget.disposition == "uncertain"
    restarted = OpenRouterClient(
        api_key="private-key-marker",
        attempt_budget=budget,
        transport=httpx.MockTransport(handle),
    )
    with pytest.raises(AttemptBudgetError):
        asyncio.run(
            restarted.generate(
                model=MODEL,
                system_prompt="private-system-prompt",
                user_prompt="private-user-prompt",
            )
        )
    assert calls == 1

    finish_receipt(
        receipt_file,
        {
            "status": "failed",
            "failure": {
                "stage": "analysis",
                "codes": ["analysis_failed", "model_request_failed"],
                "message": "private-exception-detail",
            },
            "analysis_results": {"request_metadata": client.last_request},
        },
    )
    stored = read_receipt(receipt_file)
    assert stored["request"]["state"] == "uncertain"
    assert stored["request"]["attempts"] == 1
    assert stored["retry"]["action"] == "reconcile"
    assert stored["retry"]["action"] != "retry_after"

    combined_output = receipt_file.read_text() + str(caught.value) + caplog.text
    assert "private-" not in combined_output
