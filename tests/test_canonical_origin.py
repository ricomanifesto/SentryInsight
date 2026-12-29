"""A saved contract copy may cover an outage, but never the owner's refusal."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import threading

import pytest
import yaml

from scripts import fetch_portfolio_primitives, fetch_reporting_identity
from scripts.canonical_origin import REFUSED_EXIT_CODE

FETCHERS = {
    "portfolio primitives": fetch_portfolio_primitives,
    "reporting identity": fetch_reporting_identity,
}
LIVE = b'{"live": true}\n'
PRIMITIVES = fetch_portfolio_primitives.PINNED_ARTIFACTS["contract"][0].read_bytes()


@dataclass
class Origin:
    """A local origin. Each path gives its answers in order and repeats the last."""

    base: str
    answers: dict[str, list[int | str | bytes]] = field(default_factory=dict)
    requests: list[str] = field(default_factory=list)
    agents: list[str | None] = field(default_factory=list)

    def url(self, name: str, *answers: int | str | bytes) -> str:
        self.answers[f"/{name}"] = list(answers)
        return f"{self.base}/{name}"


@pytest.fixture
def origin() -> Iterator[Origin]:
    stopped = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            served.requests.append(self.path)
            served.agents.append(self.headers.get("User-Agent"))
            answers = served.answers[self.path]
            answer = answers.pop(0) if len(answers) > 1 else answers[0]
            if answer == "silent":
                stopped.wait(30)
            elif answer == "cut short":
                self.send_response(200)
                self.send_header("Content-Length", str(len(LIVE) + 1))
                self.end_headers()
                self.wfile.write(LIVE)
            elif isinstance(answer, int):
                self.send_response(answer)
                self.send_header("Content-Length", "0")
                self.end_headers()
            elif isinstance(answer, bytes):
                self.send_response(200)
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

        def log_message(self, *_args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    served = Origin(f"http://127.0.0.1:{server.server_port}")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield served
    stopped.set()
    server.shutdown()
    server.server_close()
    thread.join(timeout=5)


def fetch(fetcher, output: Path, url: str, **options: object) -> int:
    settings: dict[str, object] = {
        "rounds": 1,
        "backoff_seconds": 0,
        "attempts": 1,
        "timeout_seconds": 20.0,
    }
    return fetcher.fetch_with_fallback(
        artifact="contract",
        canonical_output=output,
        canonical_url=url,
        **(settings | options),
    )


@pytest.mark.parametrize("name", FETCHERS)
def test_only_an_outage_lets_the_pinned_copy_stand_in(name, origin, tmp_path, capsys):
    fetcher = FETCHERS[name]
    pinned = fetcher.PINNED_ARTIFACTS["contract"][0].read_bytes()

    for status in (408, 425, 429, 500, 503):
        output = tmp_path / f"outage-{status}.json"
        assert fetch(fetcher, output, origin.url(f"{status}", status)) == 0, status
        assert output.read_bytes() == pinned
        assert "Falling back to digest-verified pinned copy" in capsys.readouterr().err

    for status in (400, 401, 403, 404, 410, 451):
        output = tmp_path / f"refused-{status}.json"
        url = origin.url(f"{status}", status)
        assert fetch(fetcher, output, url) == REFUSED_EXIT_CODE, status
        assert not output.exists()
        captured = capsys.readouterr()
        assert f"{url} refused the file" in captured.err
        assert "pinned_local" not in captured.out


@pytest.mark.parametrize("name", FETCHERS)
def test_an_origin_that_stops_answering_is_an_outage(name, origin, tmp_path):
    fetcher = FETCHERS[name]
    output = tmp_path / "canonical.json"
    url = origin.url("silent", "silent")
    assert fetch(fetcher, output, url, timeout_seconds=0.2) == 0
    assert output.read_bytes() == fetcher.PINNED_ARTIFACTS["contract"][0].read_bytes()


def test_a_download_cut_short_is_an_outage(origin, tmp_path):
    output = tmp_path / "canonical.json"
    url = origin.url("cut", "cut short")
    assert fetch(fetch_portfolio_primitives, output, url) == 0
    assert output.read_bytes() == PRIMITIVES


@pytest.mark.parametrize("name", FETCHERS)
def test_a_refusal_does_not_block_a_later_successful_attempt(
    name, origin, tmp_path, capsys
):
    # The first round meets a refusal twice: the download, then the status check.
    output = tmp_path / "canonical.json"
    url = origin.url("recovers", 404, 404, LIVE)
    assert fetch(FETCHERS[name], output, url, rounds=2) == 0
    assert output.read_bytes() == LIVE
    assert origin.requests == ["/recovers"] * 3
    assert "pinned_local" not in capsys.readouterr().out


@pytest.mark.parametrize("name", FETCHERS)
def test_a_refusal_followed_by_an_outage_still_blocks(name, origin, tmp_path):
    output = tmp_path / "canonical.json"
    url = origin.url("fades", 404, 404, 503)
    assert fetch(FETCHERS[name], output, url, rounds=2) == REFUSED_EXIT_CODE
    assert not output.exists()


def test_an_origin_that_serves_again_clears_its_refusal(origin, tmp_path, capsys):
    # The file is back, but the last download breaks off. That is an outage.
    output = tmp_path / "canonical.json"
    url = origin.url("returns", 404, 404, "cut short")
    assert fetch(fetch_portfolio_primitives, output, url, rounds=2) == 0
    assert output.read_bytes() == PRIMITIVES
    assert "pinned_local" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("primary", "secondary", "served_by"),
    [
        (404, PRIMITIVES, "secondary"),
        (404, LIVE, None),
        (404, 503, None),
        (404, 404, None),
        (503, PRIMITIVES, "secondary"),
        (503, LIVE, "pinned"),
        (503, 403, "pinned"),
        (503, 404, "pinned"),
    ],
    ids=[
        "refused-mirror-serves",
        "refused-mirror-stale",
        "refused-mirror-down",
        "refused-mirror-refuses",
        "down-mirror-serves",
        "down-mirror-stale",
        "down-mirror-denies",
        "down-mirror-lacks-the-file",
    ],
)
def test_only_the_primary_origin_can_refuse_the_pinned_copy(
    primary, secondary, served_by, origin, tmp_path, capsys
):
    output = tmp_path / "canonical.json"
    code = fetch(
        fetch_portfolio_primitives,
        output,
        origin.url("primary", primary),
        secondary_url=origin.url("secondary", secondary),
    )
    assert code == (REFUSED_EXIT_CODE if served_by is None else 0)
    assert "/secondary" in origin.requests
    assert (output.read_bytes() if output.exists() else None) == (
        None if served_by is None else PRIMITIVES
    )
    captured = capsys.readouterr()
    assert ("pinned_local" in captured.out) == (served_by == "pinned")
    assert ("/primary refused the file" in captured.err) == (served_by is None)


@pytest.mark.parametrize("name", FETCHERS)
def test_the_status_check_looks_like_the_verifiers_own_download(name, origin, tmp_path):
    fetch(FETCHERS[name], tmp_path / "canonical.json", origin.url("down", 503))
    download, status_check = origin.agents
    assert download
    assert status_check == download


def test_the_status_check_asks_the_verifiers_own_origin():
    def canonical_urls(path: Path) -> dict[str, str]:
        spec = importlib.util.spec_from_file_location("canonical_verifier", path)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.CANONICAL_URLS

    assert fetch_portfolio_primitives.PRIMARY_CANONICAL_URLS == canonical_urls(
        fetch_portfolio_primitives.DEFAULT_VERIFIER
    )
    assert fetch_reporting_identity.CANONICAL_URLS == canonical_urls(
        fetch_reporting_identity.DEFAULT_VERIFIER
    )


WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"
FETCH_STEPS = [
    pytest.param(step["run"], id=f"{workflow}-{step['name'].split(' ', 2)[2]}")
    for workflow in ("validate", "generate-report")
    for job in yaml.safe_load((WORKFLOWS / f"{workflow}.yml").read_text())[
        "jobs"
    ].values()
    for step in job.get("steps", [])
    if step.get("name", "").startswith("Fetch canonical ")
]

# Python loads this first in every process of a step. It sends the two public
# origins to the local one and skips the waits between attempts.
LOCAL_ORIGIN = """
import os, time, urllib.request
real_urlopen = urllib.request.urlopen
def urlopen(request, **options):
    name = request.full_url.rsplit("/", 1)[1]
    side = {"raw.githubusercontent.com": "primary", "sentrydigest.ricomanifesto.com": "mirror"}
    url = f"{os.environ['LOCAL_ORIGIN']}/{side[request.host]}/{name}"
    return real_urlopen(urllib.request.Request(url, headers=request.headers), **options)
urllib.request.urlopen = urlopen
time.sleep = lambda _seconds: None
"""


def test_both_workflows_fetch_every_shared_contract():
    assert len(FETCH_STEPS) == 8


@pytest.mark.parametrize("script", FETCH_STEPS)
def test_a_workflow_step_remembers_a_refusal_through_a_later_outage(
    script, origin, tmp_path
):
    (tmp_path / "sitecustomize.py").write_text(LOCAL_ORIGIN)
    python = tmp_path / "bin" / "python3"
    python.parent.mkdir()
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" -B "$@"\n')
    python.chmod(0o700)

    def run(name: str, answers: list[int | str | bytes]) -> tuple[int, list[bytes]]:
        for side, given in (("primary", answers), ("mirror", [503])):
            for artifact in (
                "portfolio-primitives-v4.json",
                "portfolio-primitives-verifier-v4.py",
                "reporting-identity-v1.json",
                "reporting-identity-verifier-v1.py",
            ):
                origin.url(f"{side}/{artifact}", *given)
        saved = tmp_path / name
        saved.mkdir()
        result = subprocess.run(
            ["bash", "-e", "-c", script],
            cwd=WORKFLOWS.parents[1],
            env=os.environ
            | {
                "PATH": f"{python.parent}{os.pathsep}{os.environ['PATH']}",
                "PYTHONPATH": str(tmp_path),
                "LOCAL_ORIGIN": origin.base,
                "RUNNER_TEMP": str(saved),
            },
            capture_output=True,
            text=True,
            check=False,
        )
        return result.returncode, [path.read_bytes() for path in saved.iterdir()]

    pinned = [
        path.read_bytes()
        for fetcher in FETCHERS.values()
        for path, _digest in fetcher.PINNED_ARTIFACTS.values()
    ]
    code, saved = run("outage", [503])
    assert code == 0
    assert len(saved) == 1 and saved[0] in pinned

    # The refusal outlasts one full download and its status check.
    code, saved = run("refusal", [404] * 6 + [503])
    assert (code, saved) == (REFUSED_EXIT_CODE, [])
