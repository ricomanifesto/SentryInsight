"""Offline execution tests for Generate Exploitation Report workflow steps."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import threading
from urllib.parse import parse_qs, urlsplit

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "generate-report.yml"
_RUNTIME_ENV_KEYS = (
    "LD_LIBRARY_PATH",
    "DYLD_LIBRARY_PATH",
    "DYLD_FALLBACK_LIBRARY_PATH",
    "PYTHONHOME",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)


def _load_generate_report_job():
    document = yaml.load(WORKFLOW_PATH.read_text(), Loader=yaml.BaseLoader)
    return document["jobs"]["generate-report"]


def _step(name: str) -> dict:
    job = _load_generate_report_job()
    return next(item for item in job["steps"] if item.get("name") == name)


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    env = {
        "PATH": os.environ["PATH"],
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    }
    subprocess.run(
        ["git", "init", "-q", "--initial-branch=main"],
        cwd=repo,
        env=env,
        check=True,
    )
    subprocess.run(
        ["git", "commit", "--allow-empty", "-qm", "Fixture commit"],
        cwd=repo,
        env=env,
        check=True,
    )
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture(scope="module")
def _git_repo(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, str]:
    repo = tmp_path_factory.mktemp("validate-repo")
    return repo, _init_git_repo(repo)


def _container_like_bin_dir(tmp_path: Path) -> Path:
    """Expose git and python3 without gh or curl, matching the Playwright container."""
    bin_dir = tmp_path / "container-bin"
    bin_dir.mkdir(exist_ok=True)
    git_path = shutil.which("git")
    assert git_path, "git is required"
    python_path = Path(sys.executable).resolve()
    for name, target in (("git", Path(git_path)), ("python3", python_path)):
        link = bin_dir / name
        if not link.exists():
            link.symlink_to(target)
    return bin_dir


class _LoopbackGitHubAPI:
    def __init__(
        self,
        *,
        status: int = 200,
        body: bytes = b"{}",
        headers: dict[str, str] | None = None,
        block_event: threading.Event | None = None,
    ):
        self.status = status
        self.body = body
        self.extra_headers = headers or {}
        self.block_event = block_event
        self.requests: list[dict] = []
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):  # noqa: N802
                parsed = urlsplit(self.path)
                fixture.requests.append(
                    {
                        "path": parsed.path,
                        "query": parse_qs(parsed.query),
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                    }
                )
                if fixture.block_event is not None:
                    fixture.block_event.wait(timeout=5.0)
                try:
                    self.send_response(fixture.status)
                    self.send_header("Content-Type", "application/json")
                    for key, value in fixture.extra_headers.items():
                        self.send_header(key, value)
                    self.send_header("Content-Length", str(len(fixture.body)))
                    self.end_headers()
                    self.wfile.write(fixture.body)
                except BrokenPipeError:
                    pass

            def log_message(self, format, *args):  # noqa: A002
                return

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        if self.block_event is not None:
            self.block_event.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


def _run_find_validate_step(
    tmp_path: Path,
    *,
    repo_dir: Path,
    github_sha: str,
    api_url: str,
    token: str | None = "fixture-secret-token-marker",
    repository: str = "fixture/report",
    timeout_seconds: str | None = None,
) -> tuple[subprocess.CompletedProcess[str], str]:
    script = _step("Find Validate result for this commit")["run"]
    output_file = tmp_path / "github-output"
    if output_file.exists():
        output_file.unlink()
    bin_dir = _container_like_bin_dir(tmp_path)
    env = {key: value for key in _RUNTIME_ENV_KEYS if (value := os.environ.get(key))}
    env.update(
        {
            "PATH": str(bin_dir),
            "GITHUB_SHA": github_sha,
            "GITHUB_REPOSITORY": repository,
            "GITHUB_OUTPUT": str(output_file),
            "GITHUB_API_URL": api_url,
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
    )
    if token is not None:
        env["GH_TOKEN"] = token
    if timeout_seconds is not None:
        env["VALIDATE_LOOKUP_TIMEOUT_SECONDS"] = timeout_seconds
    bash_path = shutil.which("bash") or "/bin/bash"
    result = subprocess.run(
        [bash_path, "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
        cwd=repo_dir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    output_text = output_file.read_text() if output_file.exists() else ""
    if token:
        assert token not in result.stdout
        assert token not in result.stderr
        assert token not in output_text
    return result, output_text


def _matching_run(sha: str, repository: str = "fixture/report") -> dict:
    return {
        "head_sha": sha,
        "head_branch": "main",
        "event": "push",
        "conclusion": "success",
        "head_repository": {"full_name": repository},
    }


def test_find_validate_step_contract_avoids_gh_and_curl_and_keeps_token_in_env():
    step = _step("Find Validate result for this commit")
    assert step["id"] == "validated"
    assert step["env"] == {"GH_TOKEN": "${{ github.token }}"}
    script = step["run"]
    assert "gh api" not in script
    assert not re.search(r"(^|[^\w-])gh\s+", script, flags=re.MULTILINE)
    assert "curl " not in script
    assert "${{" not in script
    assert "urllib.request" in script

    local_validation = _step("Run local validation")
    assert local_validation["if"] == "steps.validated.outputs.passed != 'true'"
    smoke = _step("Smoke-check committed report and site")
    assert smoke["if"] == "steps.validated.outputs.passed == 'true'"


def test_find_validate_reuses_matching_push_main_success_without_gh(
    tmp_path, _git_repo
):
    repo_dir, head_sha = _git_repo
    payload = {
        "total_count": 2,
        "workflow_runs": [
            {**_matching_run(head_sha), "head_branch": "feature"},
            _matching_run(head_sha),
        ],
    }
    with _LoopbackGitHubAPI(body=json.dumps(payload).encode()) as api:
        result, output = _run_find_validate_step(
            tmp_path,
            repo_dir=repo_dir,
            github_sha=head_sha,
            api_url=api.base_url,
        )
    assert result.returncode == 0, result.stderr
    assert output.splitlines() == ["passed=true"]
    assert len(api.requests) == 1
    req = api.requests[0]
    assert req["path"] == "/repos/fixture/report/actions/workflows/validate.yml/runs"
    assert req["query"]["head_sha"] == [head_sha]
    assert req["query"]["event"] == ["push"]
    assert req["query"]["branch"] == ["main"]
    assert req["query"]["status"] == ["success"]
    assert req["headers"]["authorization"] == "Bearer fixture-secret-token-marker"
    assert req["headers"]["accept"] == "application/vnd.github+json"


def test_find_validate_helper_preserves_runtime_loader_env_and_isolates_context(
    tmp_path, _git_repo, monkeypatch
):
    repo_dir, head_sha = _git_repo
    existing_ld = os.environ.get("LD_LIBRARY_PATH", "")
    expected_ld = (
        f"{existing_ld}{os.pathsep}/fixture/python/lib"
        if existing_ld
        else "/fixture/python/lib"
    )
    monkeypatch.setenv("LD_LIBRARY_PATH", expected_ld)
    monkeypatch.setenv("SSL_CERT_DIR", "/fixture/ssl/certs")
    monkeypatch.setenv("GH_TOKEN", "ambient-host-token")
    monkeypatch.setenv("GITHUB_SHA", "f" * 40)
    monkeypatch.setenv("GITHUB_REPOSITORY", "ambient/repo")
    monkeypatch.setenv("UNRELATED_HOST_VAR", "ambient-secret")

    real_run = subprocess.run
    captured_envs: list[dict[str, str]] = []

    def spy_run(*args, **kwargs):
        captured_envs.append(dict(kwargs["env"]))
        return real_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy_run)

    payload = {"workflow_runs": [_matching_run(head_sha)]}
    with _LoopbackGitHubAPI(body=json.dumps(payload).encode()) as api:
        result_ok, output_ok = _run_find_validate_step(
            tmp_path,
            repo_dir=repo_dir,
            github_sha=head_sha,
            api_url=api.base_url,
        )
        result_no_token, output_no_token = _run_find_validate_step(
            tmp_path,
            repo_dir=repo_dir,
            github_sha=head_sha,
            api_url=api.base_url,
            token=None,
        )

    assert result_ok.returncode == 0, result_ok.stderr
    assert output_ok.splitlines() == ["passed=true"]
    assert result_no_token.returncode == 0, result_no_token.stderr
    assert output_no_token.splitlines() == ["passed=false"]

    ok_env, no_token_env = captured_envs
    assert ok_env.get("LD_LIBRARY_PATH") == expected_ld
    assert ok_env.get("SSL_CERT_DIR") == "/fixture/ssl/certs"
    assert ok_env["GH_TOKEN"] == "fixture-secret-token-marker"
    assert ok_env["GITHUB_SHA"] == head_sha
    assert ok_env["GITHUB_REPOSITORY"] == "fixture/report"
    assert "UNRELATED_HOST_VAR" not in ok_env
    assert "GH_TOKEN" not in no_token_env
    assert shutil.which("gh", path=ok_env["PATH"]) is None
    assert shutil.which("curl", path=ok_env["PATH"]) is None
    assert os.readlink(Path(ok_env["PATH"]) / "python3") == str(
        Path(sys.executable).resolve()
    )


def test_find_validate_helper_forwards_all_dynamic_linker_and_tls_env_keys(
    tmp_path, _git_repo, monkeypatch
):
    repo_dir, head_sha = _git_repo
    expected = {
        "LD_LIBRARY_PATH": "/fixture/ld/lib",
        "DYLD_LIBRARY_PATH": "/fixture/dyld/lib",
        "DYLD_FALLBACK_LIBRARY_PATH": "/fixture/dyld/fallback",
        "PYTHONHOME": "/fixture/python/home",
        "SSL_CERT_FILE": "/fixture/ssl/ca.pem",
        "SSL_CERT_DIR": "/fixture/ssl/certs",
    }
    for key, value in expected.items():
        monkeypatch.setenv(key, value)

    captured: dict[str, str] = {}

    def fake_run(*args, **kwargs):
        captured.update(kwargs["env"])
        return subprocess.CompletedProcess(args[0], 0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    _run_find_validate_step(
        tmp_path,
        repo_dir=repo_dir,
        github_sha=head_sha,
        api_url="http://127.0.0.1:9",
    )
    for key, value in expected.items():
        assert captured.get(key) == value


@pytest.mark.parametrize(
    ("label", "payload_builder"),
    [
        (
            "empty_runs_even_with_total_count",
            lambda sha: {"total_count": 1, "workflow_runs": []},
        ),
        (
            "wrong_head_sha",
            lambda sha: {
                "workflow_runs": [{**_matching_run(sha), "head_sha": "0" * 40}]
            },
        ),
        (
            "wrong_branch",
            lambda sha: {
                "workflow_runs": [{**_matching_run(sha), "head_branch": "feature"}]
            },
        ),
        (
            "wrong_event",
            lambda sha: {
                "workflow_runs": [{**_matching_run(sha), "event": "pull_request"}]
            },
        ),
        (
            "failed_conclusion",
            lambda sha: {
                "workflow_runs": [{**_matching_run(sha), "conclusion": "failure"}]
            },
        ),
        (
            "missing_conclusion",
            lambda sha: {"workflow_runs": [{**_matching_run(sha), "conclusion": None}]},
        ),
        (
            "wrong_repository",
            lambda sha: {
                "workflow_runs": [
                    {
                        **_matching_run(sha),
                        "head_repository": {"full_name": "fork/report"},
                    }
                ]
            },
        ),
        (
            "missing_head_repository",
            lambda sha: {
                "workflow_runs": [{**_matching_run(sha), "head_repository": None}]
            },
        ),
        ("null_workflow_runs", lambda sha: {"workflow_runs": None}),
    ],
)
def test_find_validate_fails_closed_on_non_matching_run_metadata(
    tmp_path, _git_repo, label, payload_builder
):
    repo_dir, head_sha = _git_repo
    payload = payload_builder(head_sha)
    with _LoopbackGitHubAPI(body=json.dumps(payload).encode()) as api:
        result, output = _run_find_validate_step(
            tmp_path,
            repo_dir=repo_dir,
            github_sha=head_sha,
            api_url=api.base_url,
        )
    assert result.returncode == 0, f"{label}: {result.stderr}"
    assert output.splitlines() == ["passed=false"], label


def test_find_validate_fails_closed_without_request_on_sha_mismatch(
    tmp_path, _git_repo
):
    repo_dir, _ = _git_repo
    different_sha = "a" * 40
    payload = {"workflow_runs": [_matching_run(different_sha)]}
    with _LoopbackGitHubAPI(body=json.dumps(payload).encode()) as api:
        result, output = _run_find_validate_step(
            tmp_path,
            repo_dir=repo_dir,
            github_sha=different_sha,
            api_url=api.base_url,
        )
    assert result.returncode == 0, result.stderr
    assert output.splitlines() == ["passed=false"]
    assert api.requests == []


@pytest.mark.parametrize("token", [None, ""])
def test_find_validate_fails_closed_without_request_when_token_missing(
    tmp_path, _git_repo, token
):
    repo_dir, head_sha = _git_repo
    payload = {"workflow_runs": [_matching_run(head_sha)]}
    with _LoopbackGitHubAPI(body=json.dumps(payload).encode()) as api:
        result, output = _run_find_validate_step(
            tmp_path,
            repo_dir=repo_dir,
            github_sha=head_sha,
            api_url=api.base_url,
            token=token,
        )
    assert result.returncode == 0, result.stderr
    assert output.splitlines() == ["passed=false"]
    assert api.requests == []


def test_find_validate_fails_closed_on_invalid_repository_or_non_loopback_http(
    tmp_path, _git_repo
):
    repo_dir, head_sha = _git_repo
    with _LoopbackGitHubAPI(
        body=json.dumps({"workflow_runs": [_matching_run(head_sha)]}).encode()
    ) as api:
        result_repo, output_repo = _run_find_validate_step(
            tmp_path,
            repo_dir=repo_dir,
            github_sha=head_sha,
            api_url=api.base_url,
            repository="../escape/repo",
        )
        assert result_repo.returncode == 0, result_repo.stderr
        assert output_repo.splitlines() == ["passed=false"]
        assert api.requests == []

    result_http, output_http = _run_find_validate_step(
        tmp_path,
        repo_dir=repo_dir,
        github_sha=head_sha,
        api_url="http://example.invalid",
    )
    assert result_http.returncode == 0, result_http.stderr
    assert output_http.splitlines() == ["passed=false"]


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (401, b'{"message":"Bad credentials"}'),
        (403, b'{"message":"API rate limit exceeded"}'),
        (404, b'{"message":"Not Found"}'),
        (500, b'{"message":"Internal Server Error"}'),
        (200, b"not-json"),
        (200, b"[]"),
    ],
)
def test_find_validate_fails_closed_on_http_error_or_malformed_json(
    tmp_path, _git_repo, status, body
):
    repo_dir, head_sha = _git_repo
    with _LoopbackGitHubAPI(status=status, body=body) as api:
        result, output = _run_find_validate_step(
            tmp_path,
            repo_dir=repo_dir,
            github_sha=head_sha,
            api_url=api.base_url,
        )
    assert result.returncode == 0, result.stderr
    assert output.splitlines() == ["passed=false"]


def test_find_validate_fails_closed_on_redirect_without_forwarding_token(
    tmp_path, _git_repo
):
    repo_dir, head_sha = _git_repo
    with _LoopbackGitHubAPI(
        body=json.dumps({"workflow_runs": [_matching_run(head_sha)]}).encode()
    ) as target:
        with _LoopbackGitHubAPI(
            status=302,
            body=b"",
            headers={"Location": f"{target.base_url}/redirected"},
        ) as api:
            result, output = _run_find_validate_step(
                tmp_path,
                repo_dir=repo_dir,
                github_sha=head_sha,
                api_url=api.base_url,
            )
    assert result.returncode == 0, result.stderr
    assert output.splitlines() == ["passed=false"]
    assert target.requests == []


def test_find_validate_fails_closed_on_timeout_and_connection_error(
    tmp_path, _git_repo
):
    repo_dir, head_sha = _git_repo
    release = threading.Event()
    with _LoopbackGitHubAPI(
        body=json.dumps({"workflow_runs": [_matching_run(head_sha)]}).encode(),
        block_event=release,
    ) as api:
        result, output = _run_find_validate_step(
            tmp_path,
            repo_dir=repo_dir,
            github_sha=head_sha,
            api_url=api.base_url,
            timeout_seconds="0.2",
        )
    assert result.returncode == 0, result.stderr
    assert output.splitlines() == ["passed=false"]

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        closed_port = sock.getsockname()[1]
    result_conn, output_conn = _run_find_validate_step(
        tmp_path,
        repo_dir=repo_dir,
        github_sha=head_sha,
        api_url=f"http://127.0.0.1:{closed_port}",
        timeout_seconds="1",
    )
    assert result_conn.returncode == 0, result_conn.stderr
    assert output_conn.splitlines() == ["passed=false"]


def test_post_generation_screenshot_upload_and_summary_contracts():
    validate = _step("Validate report content before publishing")
    validate_id = validate.get("id")
    assert validate_id, "Validate report content before publishing needs a step id"
    run_script = validate["run"]
    assert "rm -rf test-results/screenshots" in run_script
    assert run_script.index("rm -rf test-results/screenshots") < run_script.index(
        "scripts/validate_report.py index.md"
    )
    assert run_script.index("scripts/validate_report.py index.md") < run_script.index(
        "scripts/build_site.py --check"
    )
    assert run_script.index("scripts/build_site.py --check") < run_script.index(
        "npm run test:browser"
    )

    upload = _step("Upload rendered report evidence")
    assert upload["id"] == "generated-report-evidence"
    assert upload["with"]["name"] == "generated-report-screenshots-${{ github.run_id }}"
    assert upload["with"]["path"] == "test-results/screenshots"
    assert upload["with"]["if-no-files-found"] == "ignore"
    assert "always()" in upload["if"]
    assert "steps.admission.outputs.decision == 'admitted'" in upload["if"]
    assert "steps.generate.outputs.report_generated == 'true'" in upload["if"]
    assert f"steps.{validate_id}.outcome != 'skipped'" in upload["if"]

    summary = _step("Add rendered report review summary")
    assert "always()" in summary["if"]
    assert "steps.admission.outputs.decision == 'admitted'" in summary["if"]
    assert "steps.generate.outputs.report_generated == 'true'" in summary["if"]
    assert "steps.generated-report-evidence.outcome == 'success'" in summary["if"]
    assert "steps.generated-report-evidence.outputs.artifact-url != ''" in summary["if"]
    assert (
        summary["env"]["ARTIFACT_URL"]
        == "${{ steps.generated-report-evidence.outputs.artifact-url }}"
    )


def _run_post_gen_validate(
    tmp_path: Path,
    *,
    fail_on_uv_arg: str | None = None,
    browser_writes_screenshot: bool = False,
    browser_exit_code: int = 0,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    workdir = tmp_path / "workspace"
    workdir.mkdir()
    screenshots = workdir / "test-results" / "screenshots"
    screenshots.mkdir(parents=True)
    (screenshots / "stale-pregen.png").write_bytes(b"stale")

    stub_bin = tmp_path / "stub-bin"
    stub_bin.mkdir()
    uv_stub = stub_bin / "uv"
    uv_stub.write_text(
        "#!/bin/sh\n"
        'if [ -n "$FAIL_ON_UV_ARG" ]; then\n'
        '  for arg in "$@"; do\n'
        '    if [ "$arg" = "$FAIL_ON_UV_ARG" ]; then exit 1; fi\n'
        "  done\n"
        "fi\n"
        "exit 0\n"
    )
    uv_stub.chmod(0o700)

    npm_stub = stub_bin / "npm"
    npm_stub.write_text(
        "#!/bin/sh\n"
        'if [ "$BROWSER_WRITES_SCREENSHOT" = "1" ]; then\n'
        "  mkdir -p test-results/screenshots\n"
        '  printf "fresh" > test-results/screenshots/fresh-postgen.png\n'
        "fi\n"
        'exit "${BROWSER_EXIT_CODE:-0}"\n'
    )
    npm_stub.chmod(0o700)

    script = _step("Validate report content before publishing")["run"]
    env = {
        "PATH": str(stub_bin) + os.pathsep + os.environ["PATH"],
        "FAIL_ON_UV_ARG": fail_on_uv_arg or "",
        "BROWSER_WRITES_SCREENSHOT": "1" if browser_writes_screenshot else "0",
        "BROWSER_EXIT_CODE": str(browser_exit_code),
    }
    bash_path = shutil.which("bash") or "/bin/bash"
    result = subprocess.run(
        [bash_path, "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
        cwd=workdir,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return result, screenshots


def test_post_gen_validate_clears_stale_screenshots_before_early_failure(tmp_path):
    result, screenshots = _run_post_gen_validate(
        tmp_path, fail_on_uv_arg="scripts/validate_report.py"
    )
    assert result.returncode != 0
    assert not screenshots.exists()


def test_post_gen_validate_keeps_fresh_screenshots_on_partial_browser_failure(tmp_path):
    result, screenshots = _run_post_gen_validate(
        tmp_path,
        browser_writes_screenshot=True,
        browser_exit_code=1,
    )
    assert result.returncode != 0
    assert sorted(p.name for p in screenshots.iterdir()) == ["fresh-postgen.png"]


def test_post_gen_validate_succeeds_with_fresh_screenshots_and_rejects_empty_success(
    tmp_path,
):
    ok_dir = tmp_path / "ok"
    ok_dir.mkdir()
    result_ok, screenshots_ok = _run_post_gen_validate(
        ok_dir,
        browser_writes_screenshot=True,
        browser_exit_code=0,
    )
    assert result_ok.returncode == 0, result_ok.stderr
    assert sorted(p.name for p in screenshots_ok.iterdir()) == ["fresh-postgen.png"]

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    result_empty, screenshots_empty = _run_post_gen_validate(
        empty_dir,
        browser_writes_screenshot=False,
        browser_exit_code=0,
    )
    assert result_empty.returncode != 0
    assert not screenshots_empty.exists()


def test_rendered_report_summary_step_skips_when_artifact_url_is_empty(tmp_path):
    script = _step("Add rendered report review summary")["run"]
    empty_summary = tmp_path / "summary-empty.md"
    result_empty = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
        cwd=tmp_path,
        env={
            "PATH": os.environ["PATH"],
            "ARTIFACT_URL": "",
            "GITHUB_STEP_SUMMARY": str(empty_summary),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result_empty.returncode == 0, result_empty.stderr
    assert not empty_summary.exists() or empty_summary.read_text() == ""

    populated_summary = tmp_path / "summary-populated.md"
    url = "https://github.com/fixture/report/actions/runs/42/artifacts/99"
    result_ok = subprocess.run(
        ["bash", "--noprofile", "--norc", "-e", "-o", "pipefail", "-c", script],
        cwd=tmp_path,
        env={
            "PATH": os.environ["PATH"],
            "ARTIFACT_URL": url,
            "GITHUB_STEP_SUMMARY": str(populated_summary),
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert result_ok.returncode == 0, result_ok.stderr
    body = populated_summary.read_text()
    assert "## Rendered report review" in body
    assert f"({url})" in body
