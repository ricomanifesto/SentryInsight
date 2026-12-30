"""A saved contract copy may cover an outage, but never the owner's refusal."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from email.message import Message
from email.utils import formatdate
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
from queue import SimpleQueue
import shlex
import subprocess
import sys
import threading
import time
from urllib.error import HTTPError

import pytest
import yaml

from scripts import (
    canonical_origin,
    fetch_portfolio_primitives,
    fetch_reporting_identity,
)
from scripts.canonical_origin import REFUSED_EXIT_CODE, load_verifier
from src.core.analyze import analysis_timeout_budget
from src.core.report_repair import REPAIR_WALL_CLOCK_SECONDS
from src.core.retry_after import (
    MAX_REQUESTED_WAIT_SECONDS,
    MAX_TOTAL_REQUESTED_WAIT_SECONDS,
    requested_wait,
)

FETCHERS = {
    "portfolio primitives": fetch_portfolio_primitives,
    "reporting identity": fetch_reporting_identity,
}
# A number is a bare status. A tuple adds what its Retry-After headers ask for.
Answer = int | tuple[int | str, ...] | str | bytes
LIVE = b'{"live": true}\n'
# Headers that some answers add to a response with status 200 and the whole of LIVE.
EXTRA_HEADERS = {
    "one range": ("Content-Range", f"bytes 0-{len(LIVE) - 1}/{len(LIVE)}"),
    "encoded": ("Content-Encoding", "gzip"),
    "not encoded": ("Content-Encoding", "Identity"),
}
TOO_LARGE = b" " * 1_000_001
PRIMITIVES = fetch_portfolio_primitives.PINNED_ARTIFACTS["contract"][0].read_bytes()


@dataclass
class Origin:
    """A local origin. Each path gives its answers in order and repeats the last."""

    base: str
    answers: dict[str, list[Answer]] = field(default_factory=dict)
    requests: list[str] = field(default_factory=list)
    agents: list[str | None] = field(default_factory=list)
    # Requests that the server gave up on because the client did not.
    outlasted: list[str] = field(default_factory=list)

    def url(self, name: str, *answers: Answer) -> str:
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
                if not stopped.wait(20):
                    served.outlasted.append(self.path)
            elif answer == "cut short":
                self.send_response(200)
                self.send_header("Content-Length", str(len(LIVE) + 1))
                self.end_headers()
                self.wfile.write(LIVE)
            elif answer == "one part":
                self.send_response(206)
                self.send_header("Content-Length", str(len(LIVE)))
                self.end_headers()
                self.wfile.write(LIVE)
            elif answer in ("chunked", "chunk cut short", "too large"):
                body = TOO_LARGE if answer == "too large" else LIVE
                self.send_response(200)
                self.send_header("Transfer-Encoding", "Chunked")
                self.end_headers()
                self.wfile.write(b"%x\r\n%b\r\n" % (len(body), body))
                if answer != "chunk cut short":
                    self.wfile.write(b"0\r\n\r\n")
            elif answer in EXTRA_HEADERS:
                self.send_response(200)
                self.send_header(*EXTRA_HEADERS[str(answer)])
                self.send_header("Content-Length", str(len(LIVE)))
                self.end_headers()
                self.wfile.write(LIVE)
            elif answer == "no length":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(LIVE[:5])
            elif answer == "slow":
                self.send_response(200)
                self.send_header("Content-Length", "600")
                self.end_headers()
                for _part in range(600):
                    stopped.wait(0.1)
                    self.wfile.write(b" ")
                if not stopped.is_set():
                    served.outlasted.append(self.path)
            elif answer == "garbled":
                self.wfile.write(b"not an HTTP response\r\n\r\n")
            elif isinstance(answer, int | tuple):
                status, *asked = answer if isinstance(answer, tuple) else (answer,)
                self.send_response(int(status))
                for header in asked:
                    self.send_header("Retry-After", str(header))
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


@dataclass
class Clock:
    """A clock that only moves when the code waits, and records each wait."""

    now: float = 1_800_000_000.0
    waits: list[float] = field(default_factory=list)

    def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(time, "sleep", fake.sleep)
    monkeypatch.setattr(time, "time", lambda: fake.now)
    return fake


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
def test_an_origin_that_stops_answering_is_an_outage(name, origin, clock, tmp_path):
    # The server hangs up after 20 seconds, so without a time limit the test fails
    # instead of waiting without end.
    fetcher = FETCHERS[name]
    output = tmp_path / "canonical.json"
    url = origin.url("silent", "silent")
    assert fetch(fetcher, output, url, attempts=2, timeout_seconds=0.2) == 0
    assert origin.outlasted == []
    # A slow server may see a request only after the client has given up on it.
    pause = threading.Event()
    for _check in range(300):
        if len(origin.requests) == 2:
            break
        pause.wait(0.1)
    assert origin.requests == ["/silent"] * 2
    assert output.read_bytes() == fetcher.PINNED_ARTIFACTS["contract"][0].read_bytes()


INCOMPLETE = [
    "cut short",
    "chunk cut short",
    "no length",
    "too large",
    "one part",
    "one range",
    "encoded",
    204,
    "garbled",
]


@pytest.mark.parametrize("name", FETCHERS)
@pytest.mark.parametrize("answer", INCOMPLETE)
def test_only_a_complete_download_counts(answer, name, origin, tmp_path):
    # On its own it is an outage, and it does not clear an earlier refusal.
    fetcher = FETCHERS[name]
    output = tmp_path / "canonical.json"
    assert fetch(fetcher, output, origin.url("broken", answer)) == 0
    assert output.read_bytes() == fetcher.PINNED_ARTIFACTS["contract"][0].read_bytes()

    output = tmp_path / "refused.json"
    url = origin.url("returns", 404, answer)
    assert fetch(fetcher, output, url, rounds=2) == REFUSED_EXIT_CODE
    assert not output.exists()


@pytest.mark.parametrize("name", FETCHERS)
@pytest.mark.parametrize("answer", ["chunked", "not encoded"])
def test_a_complete_download_clears_a_refusal(answer, name, origin, tmp_path):
    output = tmp_path / "canonical.json"
    url = origin.url("live", 404, answer)
    assert fetch(FETCHERS[name], output, url, rounds=2) == 0
    assert output.read_bytes() == LIVE


@pytest.mark.parametrize("name", FETCHERS)
def test_the_time_limit_covers_the_whole_download(name, origin, tmp_path):
    # A byte arrives every 0.1 seconds, but the whole file takes 60.
    output = tmp_path / "canonical.json"
    url = origin.url("slow", "slow")
    assert fetch(FETCHERS[name], output, url, timeout_seconds=0.3) == 0
    pinned = FETCHERS[name].PINNED_ARTIFACTS["contract"][0].read_bytes()
    assert output.read_bytes() == pinned


@pytest.mark.parametrize("name", FETCHERS)
def test_a_refusal_does_not_block_a_later_successful_attempt(
    name, origin, tmp_path, capsys
):
    output = tmp_path / "canonical.json"
    url = origin.url("recovers", 404, LIVE)
    assert fetch(FETCHERS[name], output, url, rounds=2) == 0
    assert output.read_bytes() == LIVE
    assert origin.requests == ["/recovers"] * 2
    assert "pinned_local" not in capsys.readouterr().out


@pytest.mark.parametrize("name", FETCHERS)
@pytest.mark.parametrize("refused_try", range(4))
def test_one_refused_try_blocks_whatever_the_others_meet(
    refused_try, name, origin, clock, tmp_path
):
    answers: list[Answer] = [503] * 4
    answers[refused_try] = 404
    output = tmp_path / "canonical.json"
    url = origin.url("fades", *answers)
    code = fetch(FETCHERS[name], output, url, rounds=2, attempts=2)
    assert code == REFUSED_EXIT_CODE
    assert not output.exists()
    assert len(origin.requests) == 4


@pytest.mark.parametrize("name", FETCHERS)
def test_the_number_of_tries_and_the_usual_waits(name, origin, clock, tmp_path):
    def tries(path: str, **options: int) -> tuple[int, list[float]]:
        origin.requests.clear()
        clock.waits.clear()
        code = FETCHERS[name].fetch_with_fallback(
            artifact="contract",
            canonical_output=tmp_path / path,
            canonical_url=origin.url(path, 503),
            **options,
        )
        assert code == 0
        return len(origin.requests), list(clock.waits)

    # The waits within a round double, and so do the waits between rounds.
    assert tries("few", rounds=3, attempts=2) == (6, [1, 5, 1, 10, 1])
    within = [1, 2, 4] if name == "portfolio primitives" else [1, 2, 4, 8]
    assert tries("default") == (
        3 * (len(within) + 1),
        [*within, 5, *within, 10, *within],
    )
    # Only the waits that an origin asks for have a limit.
    long = tries("long", rounds=4, attempts=1, backoff_seconds=100)
    assert long == (4, [100, 200, 400])


@pytest.mark.parametrize("name", FETCHERS)
def test_the_next_request_waits_as_long_as_the_origin_asks(
    name, origin, clock, tmp_path
):
    # Any error may ask for a wait, in seconds or until a date. The usual wait
    # stays when it is longer: 1 second within a round and 5 between the rounds.
    date = formatdate(clock.now + 9 + 5 + 20, usegmt=True)
    url = origin.url("busy", (503, "9"), (500, "2"), (404, date), LIVE)
    output = tmp_path / "canonical.json"
    options = {"rounds": 2, "attempts": 2, "backoff_seconds": 5}
    assert fetch(FETCHERS[name], output, url, **options) == 0
    assert clock.waits == [9, 5, 20]

    clock.waits.clear()
    url = origin.url("between", (429, "30"), LIVE)
    assert fetch(FETCHERS[name], output, url, rounds=2, backoff_seconds=5) == 0
    assert clock.waits == [30]


@pytest.mark.parametrize("name", FETCHERS)
@pytest.mark.parametrize(("rounds", "attempts"), [(1, 6), (6, 1), (3, 2)])
@pytest.mark.parametrize(
    ("answer", "requests", "waits"),
    [
        ((503, "61"), 1, []),
        ((503, "60"), 3, [60, 60]),
        ((503, "50"), 3, [50, 50]),
        ((503, "40"), 4, [40, 40, 40]),
        ((404, "61"), 1, []),
    ],
    ids=["one-too-long", "longest", "too-long-together", "longest-together", "refused"],
)
def test_an_origin_that_asks_for_too_long_a_wait_gets_no_more_requests(
    answer, requests, waits, rounds, attempts, name, origin, clock, tmp_path
):
    # A long wait counts as an outage, but it does not hide a refusal.
    output = tmp_path / "canonical.json"
    url = origin.url("busy", answer)
    code = fetch(FETCHERS[name], output, url, rounds=rounds, attempts=attempts)
    assert len(origin.requests) == requests
    assert clock.waits == waits
    refused = answer[0] == 404
    assert code == (REFUSED_EXIT_CODE if refused else 0)
    assert output.exists() != refused


def test_a_mirror_has_its_own_waits(origin, clock, tmp_path):
    output = tmp_path / "canonical.json"
    code = fetch(
        fetch_portfolio_primitives,
        output,
        origin.url("primary", (503, "60")),
        secondary_url=origin.url("mirror", (503, "45"), PRIMITIVES),
        attempts=3,
    )
    assert code == 0
    assert output.read_bytes() == PRIMITIVES
    assert origin.requests == ["/primary"] * 3 + ["/mirror"] * 2
    assert clock.waits == [60, 60, 45]


def test_a_mirror_gets_one_round_of_tries(origin, clock, tmp_path):
    fetch(
        fetch_portfolio_primitives,
        tmp_path / "canonical.json",
        origin.url("primary", 503),
        secondary_url=origin.url("mirror", 503),
        rounds=2,
        attempts=3,
    )
    assert origin.requests == ["/primary"] * 6 + ["/mirror"] * 3


def test_a_requested_wait_is_whole_seconds_or_a_later_date(clock):
    # 1_800_000_000 is 15 January 2027, 08:00:00 GMT, a Friday.
    for header, seconds in {
        "0": 0,
        " 7 ": 7,
        "9" * 5000: float("inf"),
        "Fri, 15 Jan 2027 08:00:30 GMT": 30,
        "Friday, 15-Jan-27 08:00:30 GMT": 30,
        "Fri Jan 15 08:00:30 2027": 30,
        "": 0,
        "-5": 0,
        "1.5": 0,
        "+5": 0,
        "soon": 0,
        "\u0665": 0,
        "Fri, 15 Jan 2027 08:00:00 GMT": 0,
        "Fri, 15 Jan 2027 07:59:30 GMT": 0,
        "Fri, 45 Jan 2027 08:00:30 GMT": 0,
    }.items():
        assert requested_wait([header]) == seconds, header[:40]
    assert requested_wait([]) == 0


@pytest.mark.parametrize("name", FETCHERS)
def test_the_longest_of_repeated_waits_counts(name, origin, clock, tmp_path):
    date = formatdate(clock.now + 30, usegmt=True)
    url = origin.url("busy", (503, "5", date, "soon", "7"), LIVE)
    assert fetch(FETCHERS[name], tmp_path / "canonical.json", url, attempts=2) == 0
    assert clock.waits == [30]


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
def test_a_named_verifier_does_the_download(name, origin, tmp_path):
    fetcher = FETCHERS[name]
    verifier = tmp_path / "other-verifier.py"
    source = fetcher.DEFAULT_VERIFIER.read_text()
    assert source.count("-verifier/") == 1
    verifier.write_text(source.replace("-verifier/", "-other-verifier/"))
    output = tmp_path / "canonical.json"
    url = origin.url("live", LIVE)
    assert fetch(fetcher, output, url) == 0
    assert fetch(fetcher, output, url, verifier=verifier) == 0
    own, other = origin.agents
    assert own is not None and other == own.replace("-verifier/", "-other-verifier/")


def test_the_default_origins_are_the_verifiers_own():
    for fetcher, urls in (
        (fetch_portfolio_primitives, fetch_portfolio_primitives.PRIMARY_CANONICAL_URLS),
        (fetch_reporting_identity, fetch_reporting_identity.CANONICAL_URLS),
    ):
        assert urls == load_verifier(fetcher.DEFAULT_VERIFIER).CANONICAL_URLS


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


@pytest.mark.parametrize("name", FETCHERS)
def test_a_fetch_needs_no_installed_package(name, origin, tmp_path):
    # The workflows fetch the contracts before they install anything.
    output = tmp_path / "canonical.json"
    script = [str(FETCHERS[name].__file__), "--artifact", "contract"]
    source = ["--canonical-url", origin.url("live", LIVE)]
    result = subprocess.run(
        [sys.executable, "-I", "-S", "-B", *script, *source]
        + ["--canonical-output", str(output)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert output.read_bytes() == LIVE


def test_the_script_ends_while_an_abandoned_download_goes_on(origin, tmp_path):
    # Both scripts download through the same code, so one is enough. The origin
    # keeps sending for 60 seconds, and the script gives up after 2.
    output = tmp_path / "canonical.json"
    script = [str(fetch_reporting_identity.__file__), "--artifact", "contract"]
    source = ["--canonical-url", origin.url("slow", "slow")]
    limits = ["--rounds", "1", "--attempts", "1", "--timeout-seconds", "2"]
    try:
        result = subprocess.run(
            [sys.executable, "-B", *script, *source, *limits]
            + ["--canonical-output", str(output)],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except subprocess.TimeoutExpired:
        pytest.fail("The script kept running after it had given up on the origin")
    assert result.returncode == 0, result.stderr
    assert "Falling back to digest-verified pinned copy" in result.stderr
    pinned = fetch_reporting_identity.PINNED_ARTIFACTS["contract"][0].read_bytes()
    assert output.read_bytes() == pinned
    assert origin.requests == ["/slow"]
    assert origin.outlasted == []


# Seconds that each job needs besides its downloads.
OTHER_WORK = {
    ("validate.yml", "static"): 10 * 60,
    ("generate-report.yml", "generate-report"): 15 * 60
    + REPAIR_WALL_CLOCK_SECONDS
    + analysis_timeout_budget(
        json.loads((WORKFLOWS.parents[1] / "config/config.json").read_text())[
            "analysis"
        ]["max_tokens"]
    )[1],
}


def test_each_job_has_time_for_its_slowest_downloads(clock, monkeypatch, tmp_path):
    """Run every download step against origins that never serve the file.

    In the worst case each try takes its whole time limit, and each origin asks for
    as much as it may, in place of the shortest usual waits.
    """
    tries: list[tuple[str, int]] = []
    limits: list[float] = []

    def busy(request, timeout):
        tries.append((request.full_url, len(clock.waits)))
        raise HTTPError(request.full_url, 503, "Busy", Message(), BytesIO())

    class Answers(SimpleQueue):
        """Record how long a try may take."""

        def get(self, block=True, timeout=None):
            limits.append(timeout)
            return super().get(block, timeout)

    monkeypatch.setattr(canonical_origin, "urlopen", busy)
    monkeypatch.setattr(canonical_origin, "SimpleQueue", Answers)
    scripts = {Path(module.__file__).name: module for module in FETCHERS.values()}

    def slowest(step: str) -> float:
        tries.clear()
        limits.clear()
        clock.waits.clear()
        command = step.replace("$RUNNER_TEMP", str(tmp_path))
        python, script, *options = shlex.split(command.replace("\\\n", " "))
        assert python == "python3"
        monkeypatch.setattr(sys, "argv", [script, *options])
        assert scripts[Path(script).name].main() == 0
        assert len(limits) == len(tries)
        seconds = sum(limits)
        for origin_url in {url for url, _index in tries}:
            indexes = [index for url, index in tries if url == origin_url]
            usual = sorted(clock.waits[indexes[0] : indexes[-1]])
            asked = int(MAX_TOTAL_REQUESTED_WAIT_SECONDS // MAX_REQUESTED_WAIT_SECONDS)
            seconds += asked * MAX_REQUESTED_WAIT_SECONDS + sum(usual[asked:])
        return seconds

    jobs = {
        (path.name, name): job
        for path in WORKFLOWS.glob("*.yml")
        for name, job in yaml.safe_load(path.read_text())["jobs"].items()
        if any("scripts/fetch_" in step.get("run", "") for step in job.get("steps", []))
    }
    assert set(jobs) == set(OTHER_WORK)
    for name, job in jobs.items():
        steps = [step["run"] for step in job["steps"] if "run" in step]
        downloads = sum(slowest(step) for step in steps if "scripts/fetch_" in step)
        assert downloads == 1658, name
        assert job["timeout-minutes"] * 60 >= downloads + OTHER_WORK[name], name


@pytest.mark.parametrize("script", FETCH_STEPS)
def test_a_workflow_step_remembers_a_refusal_through_a_later_outage(
    script, origin, tmp_path
):
    (tmp_path / "sitecustomize.py").write_text(LOCAL_ORIGIN)
    python = tmp_path / "bin" / "python3"
    python.parent.mkdir()
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" -B "$@"\n')
    python.chmod(0o700)

    def run(name: str, answers: list[Answer]) -> tuple[int, list[bytes]]:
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

    code, saved = run("refusal", [404, 503])
    assert (code, saved) == (REFUSED_EXIT_CODE, [])
