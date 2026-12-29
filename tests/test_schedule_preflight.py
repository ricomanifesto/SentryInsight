"""Unit and integration tests for scripts/check_schedule_preflight.mjs."""

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "check_schedule_preflight.mjs"
DIGEST_A = "a" * 64
DIGEST_B = "b" * 64
RELEASE_KEY = "c" * 64
SOURCE_SHA = "1" * 40


def _run_node(code: str, *args: str, cwd: Path = ROOT, env: dict | None = None):
    merged_env = {**os.environ, **(env or {})}
    return subprocess.run(
        ["node", "--input-type=module", "-e", code, *args],
        cwd=cwd,
        env=merged_env,
        capture_output=True,
        text=True,
        check=False,
    )


def _descriptor_payload(
    *,
    site: str = "SentryDigest",
    kind: str = "release",
    release_key: str = RELEASE_KEY,
    digest_content_digest: str = DIGEST_A,
) -> dict:
    return {
        "schema_version": 1,
        "site": site,
        "kind": kind,
        "release_key": release_key,
        "content_identity": {
            "digest_content_digest": digest_content_digest,
        },
    }


def _head_revision(repo: Path = ROOT) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _live_payload(source_revision: object, *, site: str = "SentryInsight") -> dict:
    return {"site": site, "kind": "release", "source_revision": source_revision}


def _make_git_repo_with_admission(tmp_path: Path, records: list[dict]) -> Path:
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    git_env = {
        **os.environ,
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_ALLOW_PROTOCOL": "file",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    }
    subprocess.run(
        ["git", "init", "--bare", "-q", "--initial-branch=main", str(remote)],
        env=git_env,
        check=True,
    )
    subprocess.run(
        ["git", "init", "-q", "--initial-branch=main", str(repo)],
        env=git_env,
        check=True,
    )
    subprocess.run(
        ["git", "remote", "add", "origin", str(remote)],
        cwd=repo,
        env=git_env,
        check=True,
    )
    (repo / "publication").mkdir()
    shutil.copy2(ROOT / "publication" / "site.json", repo / "publication" / "site.json")
    subprocess.run(
        ["git", "add", "publication/site.json"], cwd=repo, env=git_env, check=True
    )
    subprocess.run(
        ["git", "commit", "-q", "-m", "Add site config"],
        cwd=repo,
        env=git_env,
        check=True,
    )
    subprocess.run(
        ["git", "push", "-q", "origin", "HEAD:main"], cwd=repo, env=git_env, check=True
    )

    # Seed publication-admission branch using the canonical publication/kit/store.
    seed_code = """
    import { createRequire } from 'node:module';
    const require = createRequire(import.meta.url);
    const { createGit } = require(process.argv[1] + '/publication/kit/git');
    const { createStore } = require(process.argv[1] + '/publication/kit/store');
    const git = createGit(process.argv[2]);
    const store = createStore({
      git,
      remote: 'origin',
      branch: 'publication-admission',
      site: 'SentryInsight',
    });
    const records = JSON.parse(process.argv[3]);
    await store.append(() => records);
    """
    seeded = _run_node(
        seed_code, str(ROOT), str(repo), json.dumps(records), env=git_env
    )
    assert seeded.returncode == 0, seeded.stdout + seeded.stderr
    return repo


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
@pytest.mark.parametrize("event_name", ["repository_dispatch", "workflow_dispatch"])
def test_non_schedule_events_immediately_proceed_without_network(tmp_path, event_name):
    output = tmp_path / "github_output"
    summary = tmp_path / "step_summary"
    result = subprocess.run(
        [
            "node",
            str(SCRIPT),
            "--event-name",
            event_name,
            "--repo-root",
            str(ROOT),
            "--github-output",
            str(output),
            "--step-summary",
            str(summary),
        ],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    decision = json.loads(result.stdout.strip())
    assert decision["should_run"] is True
    assert decision["reason"] == "event_requires_generation"
    assert decision["event_name"] == event_name
    assert output.read_text() == "should_run=true\nreason=event_requires_generation\n"
    assert not summary.exists()


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
@pytest.mark.parametrize("outcome", ["published", "unchanged", "recovered"])
def test_schedule_skips_when_live_digest_already_conclusively_completed(
    tmp_path, outcome
):
    repo = _make_git_repo_with_admission(
        tmp_path,
        [
            {
                "stage": "admitted",
                "admission_key": f"digest:{SOURCE_SHA}",
                "run_id": "101",
                "digest_content_digest": DIGEST_A,
                "release_key": RELEASE_KEY,
            },
            {
                "stage": "invoked",
                "admission_key": f"digest:{SOURCE_SHA}",
                "run_id": "101",
            },
            {
                "stage": "completed",
                "admission_key": f"digest:{SOURCE_SHA}",
                "run_id": "101",
                "outcome": outcome,
                "digest_content_digest": DIGEST_A,
                "release_key": RELEASE_KEY,
            },
            # A later manual dispatch has no digest_content_digest and must not
            # shadow the earlier conclusively completed digest record.
            {
                "stage": "admitted",
                "admission_key": "run:102",
                "run_id": "102",
            },
            {
                "stage": "invoked",
                "admission_key": "run:102",
                "run_id": "102",
            },
            {
                "stage": "completed",
                "admission_key": "run:102",
                "run_id": "102",
                "outcome": "unchanged",
            },
        ],
    )
    output = tmp_path / "github_output"
    summary = tmp_path / "step_summary"
    code = """
    const { runCli } = await import(process.argv[1]);
    const descriptor = process.argv[2];
    const fetchedUrls = [];
    await runCli({
      argv: [
        '--event-name', 'schedule',
        '--repo-root', process.argv[3],
        '--remote', 'origin',
        '--github-output', process.argv[4],
        '--step-summary', process.argv[5],
      ],
      env: process.env,
      now: () => new Date('2026-12-06T06:30:00.000Z'),
      fetchUrl: async (url) => {
        fetchedUrls.push(url);
        const body = fetchedUrls.length === 1 ? descriptor : process.argv[6];
        return { status: 200, body: Buffer.from(body, 'utf8') };
      },
    });
    const expectedUrls = [
      'https://sentrydigest.ricomanifesto.com/_release/descriptor.json',
      'https://sentryinsight.ricomanifesto.com/_release/descriptor.json',
    ];
    if (JSON.stringify(fetchedUrls) !== JSON.stringify(expectedUrls)) {
      throw new Error('Unexpected descriptor URLs: ' + fetchedUrls);
    }
    """
    res = _run_node(
        code,
        SCRIPT.as_uri(),
        json.dumps(_descriptor_payload(digest_content_digest=DIGEST_A)),
        str(repo),
        str(output),
        str(summary),
        json.dumps(_live_payload(_head_revision(repo))),
        env={
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_ALLOW_PROTOCOL": "file",
        },
    )
    assert res.returncode == 0, res.stdout + res.stderr
    decision = json.loads(res.stdout.strip())
    assert decision == {
        "checked_at": "2026-12-06T06:30:00.000Z",
        "event_name": "schedule",
        "model_tokens_spent": 0,
        "should_run": False,
        "reason": "digest_already_completed",
        "release_key": RELEASE_KEY,
        "digest_content_digest": DIGEST_A,
        "matched_admission_key": f"digest:{SOURCE_SHA}",
        "matched_outcome": outcome,
        "live_source_revision": _head_revision(repo),
    }
    assert output.read_text() == "should_run=false\nreason=digest_already_completed\n"
    receipt = summary.read_text()
    assert "## Scheduled backup preflight" in receipt
    assert "2026-12-06T06:30:00.000Z" in receipt
    assert RELEASE_KEY in receipt
    assert DIGEST_A in receipt
    assert f"digest:{SOURCE_SHA}" in receipt
    assert outcome in receipt
    assert _head_revision(repo) in receipt
    assert "`0` model tokens spent" in receipt


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_schedule_runs_when_live_digest_is_new(tmp_path):
    output = tmp_path / "github_output"
    summary = tmp_path / "step_summary"
    code = """
    const { runCli } = await import(process.argv[1]);
    await runCli({
      argv: [
        '--event-name', 'schedule',
        '--repo-root', process.argv[2],
        '--github-output', process.argv[3],
        '--step-summary', process.argv[4],
      ],
      readAdmissionState: async () => ({
        tip: 'abc',
        records: [
          {
            stage: 'completed',
            admission_key: 'digest:' + '1'.repeat(40),
            outcome: 'published',
            digest_content_digest: 'a'.repeat(64),
          },
        ],
      }),
      fetchUrl: async () => ({
        status: 200,
        body: Buffer.from(process.argv[5], 'utf8'),
      }),
    });
    """
    res = _run_node(
        code,
        SCRIPT.as_uri(),
        str(ROOT),
        str(output),
        str(summary),
        json.dumps(_descriptor_payload(digest_content_digest=DIGEST_B)),
    )
    assert res.returncode == 0, res.stdout + res.stderr
    decision = json.loads(res.stdout.strip())
    assert decision["should_run"] is True
    assert decision["reason"] == "digest_unprocessed"
    assert decision["digest_content_digest"] == DIGEST_B
    assert output.read_text() == "should_run=true\nreason=digest_unprocessed\n"
    assert not summary.exists()


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_schedule_runs_when_unresolved_invocation_exists_even_if_earlier_digest_matched():
    code = """
    const { evaluateSchedulePreflight } = await import(process.argv[1]);
    let fetchCalls = 0;
    const decision = await evaluateSchedulePreflight({
      eventName: 'schedule',
      repoRoot: process.argv[2],
      readAdmissionState: async () => ({
        tip: 'abc',
        records: [
          {
            stage: 'completed',
            admission_key: 'digest:' + '1'.repeat(40),
            outcome: 'published',
            digest_content_digest: 'a'.repeat(64),
          },
          {
            stage: 'admitted',
            admission_key: 'run:999',
            run_id: '999',
          },
          {
            stage: 'invoked',
            admission_key: 'run:999',
            run_id: '999',
          },
        ],
      }),
      fetchUrl: async () => {
        fetchCalls += 1;
        return { status: 200, body: Buffer.from('{}') };
      },
    });
    process.stdout.write(JSON.stringify({ decision, fetchCalls }));
    """
    res = _run_node(code, SCRIPT.as_uri(), str(ROOT))
    assert res.returncode == 0, res.stdout + res.stderr
    payload = json.loads(res.stdout)
    assert payload["fetchCalls"] == 0
    assert payload["decision"]["should_run"] is True
    assert payload["decision"]["reason"] == "unresolved_invocation_present"
    assert payload["decision"]["unresolved_admission_key"] == "run:999"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
@pytest.mark.parametrize(
    "case_name,response_expr",
    [
        ("http_500", "{ status: 500, body: Buffer.from('error') }"),
        ("malformed_json", "{ status: 200, body: Buffer.from('{bad json') }"),
        (
            "wrong_site",
            json.dumps(
                {
                    "status": 200,
                    "body": json.dumps(_descriptor_payload(site="SentryInsight")),
                }
            ),
        ),
        (
            "wrong_kind",
            json.dumps(
                {
                    "status": 200,
                    "body": json.dumps(_descriptor_payload(kind="rollback")),
                }
            ),
        ),
        (
            "bad_release_key",
            json.dumps(
                {
                    "status": 200,
                    "body": json.dumps(_descriptor_payload(release_key="not-hex")),
                }
            ),
        ),
        (
            "bad_digest",
            json.dumps(
                {
                    "status": 200,
                    "body": json.dumps(
                        _descriptor_payload(digest_content_digest="short")
                    ),
                }
            ),
        ),
        ("transport_error", "null"),
    ],
)
def test_schedule_fails_open_when_descriptor_unavailable(case_name, response_expr):
    code = f"""
    const {{ evaluateSchedulePreflight }} = await import(process.argv[1]);
    const response = {response_expr};
    const decision = await evaluateSchedulePreflight({{
      eventName: 'schedule',
      repoRoot: process.argv[2],
      readAdmissionState: async () => ({{
        tip: 'abc',
        records: [
          {{
            stage: 'completed',
            admission_key: 'digest:' + '1'.repeat(40),
            outcome: 'published',
            digest_content_digest: 'a'.repeat(64),
          }},
        ],
      }}),
      fetchUrl: async () => {{
        if (response === null) throw new Error('network failed');
        return response;
      }},
    }});
    process.stdout.write(JSON.stringify(decision));
    """
    res = _run_node(code, SCRIPT.as_uri(), str(ROOT))
    assert res.returncode == 0, res.stdout + res.stderr
    decision = json.loads(res.stdout)
    assert decision["should_run"] is True, case_name
    assert decision["reason"] == "digest_descriptor_unavailable", case_name


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_schedule_fails_open_when_admission_state_unavailable():
    code = """
    const { evaluateSchedulePreflight } = await import(process.argv[1]);
    const decision = await evaluateSchedulePreflight({
      eventName: 'schedule',
      repoRoot: process.argv[2],
      readAdmissionState: async () => {
        throw new Error('git fetch failed');
      },
      fetchUrl: async () => {
        throw new Error('should not fetch when admission failed');
      },
    });
    process.stdout.write(JSON.stringify(decision));
    """
    res = _run_node(code, SCRIPT.as_uri(), str(ROOT))
    assert res.returncode == 0, res.stdout + res.stderr
    decision = json.loads(res.stdout)
    assert decision["should_run"] is True
    assert decision["reason"] == "admission_state_unavailable"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
@pytest.mark.parametrize(
    "outcome", ["not-published", "retained", "failed", "cancelled", "future", ""]
)
def test_schedule_runs_when_matching_completed_record_is_not_skippable(outcome):
    code = """
    const { evaluateSchedulePreflight } = await import(process.argv[1]);
    const decision = await evaluateSchedulePreflight({
      eventName: 'schedule',
      repoRoot: process.argv[2],
      readAdmissionState: async () => ({
        tip: 'abc',
        records: [
          {
            stage: 'completed',
            admission_key: 'digest:' + '1'.repeat(40),
            outcome: process.argv[3],
            digest_content_digest: 'a'.repeat(64),
          },
        ],
      }),
      fetchUrl: async () => ({
        status: 200,
        body: Buffer.from(process.argv[4], 'utf8'),
      }),
    });
    process.stdout.write(JSON.stringify(decision));
    """
    res = _run_node(
        code,
        SCRIPT.as_uri(),
        str(ROOT),
        outcome,
        json.dumps(_descriptor_payload(digest_content_digest=DIGEST_A)),
    )
    assert res.returncode == 0, res.stdout + res.stderr
    decision = json.loads(res.stdout)
    assert decision["should_run"] is True
    assert decision["reason"] == "digest_unprocessed"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_schedule_skips_only_three_of_the_ledger_outcomes():
    # Reads the kit's own set, so a new ledger outcome has to be classified here.
    code = """
    import { createRequire } from 'node:module';
    const require = createRequire(import.meta.url);
    const { CONCLUSIVE_OUTCOMES } = require(process.argv[2] + '/publication/kit/admission');
    const { evaluateSchedulePreflight } = await import(process.argv[1]);
    const decided = {};
    for (const outcome of CONCLUSIVE_OUTCOMES) {
      const decision = await evaluateSchedulePreflight({
        eventName: 'schedule',
        repoRoot: process.argv[2],
        readAdmissionState: async () => ({
          records: [
            {
              stage: 'completed',
              admission_key: 'digest:' + '1'.repeat(40),
              outcome,
              digest_content_digest: 'a'.repeat(64),
            },
          ],
        }),
        fetchUrl: async (url) => ({
          status: 200,
          body: process.argv[url.includes('//sentryinsight.') ? 4 : 3],
        }),
      });
      decided[outcome] = decision.should_run;
    }
    process.stdout.write(JSON.stringify(decided));
    """
    res = _run_node(
        code,
        SCRIPT.as_uri(),
        str(ROOT),
        json.dumps(_descriptor_payload()),
        json.dumps(_live_payload(_head_revision())),
    )
    assert res.returncode == 0, res.stdout + res.stderr
    assert json.loads(res.stdout) == {
        "published": False,
        "unchanged": False,
        "recovered": False,
        "not-published": True,
        "retained": True,
    }


def _release_record(stage: str, **fields) -> dict:
    return {
        "stage": stage,
        "admission_key": f"digest:{SOURCE_SHA}",
        "run_id": "101",
        **fields,
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
@pytest.mark.parametrize(
    "records,reason",
    [
        pytest.param([], "digest_unprocessed", id="no_record"),
        pytest.param(
            [
                _release_record("admitted", digest_content_digest=DIGEST_A),
                _release_record("invoked"),
                _release_record("unresolved", outcome="failed"),
            ],
            "unresolved_invocation_present",
            id="failed",
        ),
        pytest.param(
            [
                _release_record("admitted", digest_content_digest=DIGEST_A),
                _release_record("invoked"),
            ],
            "unresolved_invocation_present",
            id="running",
        ),
        pytest.param(
            [
                _release_record("admitted", digest_content_digest=DIGEST_A),
                _release_record("abandoned", outcome="cancelled"),
            ],
            "digest_unprocessed",
            id="abandoned",
        ),
        pytest.param(
            [
                _release_record(
                    "completed", outcome="published", digest_content_digest=DIGEST_A
                ),
                _release_record("admitted", digest_content_digest=DIGEST_A),
            ],
            "digest_unprocessed",
            id="admitted_again_after_publication",
        ),
        pytest.param(
            [
                _release_record(
                    "completed", outcome="published", digest_content_digest=DIGEST_A
                ),
                _release_record(
                    "completed", outcome="published", digest_content_digest=None
                ),
            ],
            "digest_unprocessed",
            id="malformed_latest_digest",
        ),
        pytest.param(
            [_release_record("completed", digest_content_digest=DIGEST_A)],
            "digest_unprocessed",
            id="missing_outcome",
        ),
        pytest.param({"not": "a list"}, "admission_state_unavailable", id="malformed"),
        pytest.param(None, "admission_state_unavailable", id="missing"),
    ],
)
def test_schedule_runs_when_release_state_is_not_a_success(records, reason):
    code = """
    const { evaluateSchedulePreflight } = await import(process.argv[1]);
    const decision = await evaluateSchedulePreflight({
      eventName: 'schedule',
      repoRoot: process.argv[2],
      readAdmissionState: async () => ({ records: JSON.parse(process.argv[3]) }),
      fetchUrl: async () => ({ status: 200, body: process.argv[4] }),
    });
    process.stdout.write(JSON.stringify(decision));
    """
    res = _run_node(
        code,
        SCRIPT.as_uri(),
        str(ROOT),
        json.dumps(records),
        json.dumps(_descriptor_payload()),
    )
    assert res.returncode == 0, res.stdout + res.stderr
    decision = json.loads(res.stdout)
    assert decision["should_run"] is True
    assert decision["reason"] == reason


def _decide_with_live_response(live_response: dict | None, repo: Path = ROOT) -> dict:
    """Decide for a published release; a None response raises a fetch error."""
    code = """
    const { evaluateSchedulePreflight } = await import(process.argv[1]);
    const live = JSON.parse(process.argv[4]);
    const decision = await evaluateSchedulePreflight({
      eventName: 'schedule',
      repoRoot: process.argv[2],
      readAdmissionState: async () => ({
        records: [
          {
            stage: 'completed',
            outcome: 'published',
            digest_content_digest: 'a'.repeat(64),
          },
        ],
      }),
      fetchUrl: async (url) => {
        if (!url.includes('//sentryinsight.')) {
          return { status: 200, body: process.argv[3] };
        }
        if (live === null) throw new Error('network failed');
        return live;
      },
    });
    process.stdout.write(JSON.stringify(decision));
    """
    res = _run_node(
        code,
        SCRIPT.as_uri(),
        str(repo),
        json.dumps(_descriptor_payload()),
        json.dumps(live_response),
    )
    assert res.returncode == 0, res.stdout + res.stderr
    return json.loads(res.stdout)


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_schedule_skips_when_live_release_was_built_from_head():
    decision = _decide_with_live_response(
        {"status": 200, "body": json.dumps(_live_payload(_head_revision()))}
    )
    assert decision["should_run"] is False
    assert decision["live_source_revision"] == _head_revision()


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_schedule_runs_when_published_report_is_not_live():
    decision = _decide_with_live_response(
        {"status": 200, "body": json.dumps(_live_payload("f" * 40))}
    )
    assert decision["should_run"] is True
    assert decision["reason"] == "live_release_not_current"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
@pytest.mark.parametrize(
    "status,body",
    [
        pytest.param(404, _live_payload("HEAD"), id="http_404"),
        pytest.param(200, "{bad json", id="malformed_json"),
        pytest.param(200, [], id="not_an_object"),
        pytest.param(200, {"site": "SentryInsight"}, id="missing_revision"),
        pytest.param(200, _live_payload("abc123"), id="short_revision"),
        pytest.param(200, _live_payload(None), id="null_revision"),
        pytest.param(200, _live_payload("HEAD", site="SentryDigest"), id="wrong_site"),
        pytest.param(None, None, id="fetch_error"),
    ],
)
def test_schedule_runs_when_live_release_is_unavailable(status, body):
    text = body if isinstance(body, str) else json.dumps(body)
    response = {"status": status, "body": text.replace("HEAD", _head_revision())}
    decision = _decide_with_live_response(response if status else None)
    assert decision["should_run"] is True
    assert decision["reason"] == "live_release_unavailable"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_schedule_runs_when_head_cannot_be_read(tmp_path):
    (tmp_path / "publication").mkdir()
    shutil.copy2(ROOT / "publication" / "site.json", tmp_path / "publication")
    decision = _decide_with_live_response(
        {"status": 200, "body": json.dumps(_live_payload(_head_revision()))}, tmp_path
    )
    assert decision["should_run"] is True


# Runs defaultFetchUrl through the real https.request against a local TLS
# server. A test cannot bind the public address the guard demands, so the wrapper
# records what the production lookup answers, then redirects that same answer
# shape to loopback for Node to connect to.
TLS_HARNESS = """
import fs from 'node:fs';
import https from 'node:https';
const { defaultFetchUrl, evaluateSchedulePreflight } = await import(process.argv[1]);
const [, , repoRoot, tlsDir, descriptor, live] = process.argv;
const cert = fs.readFileSync(tlsDir + '/cert.pem');
const key = fs.readFileSync(tlsDir + '/key.pem');
const url = 'https://sentrydigest.ricomanifesto.com/_release/descriptor.json';
let hits = 0;
let stallLive = false;
const server = https.createServer({ cert, key }, (req, res) => {
  hits += 1;
  if (!req.headers.host.startsWith('sentryinsight.')) res.end(descriptor);
  else if (!stallLive) res.end(live);
});
await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
const loopback = { address: '127.0.0.1', family: 4 };

async function fetchVia(
  answers,
  requestOptions = {},
  { target = url, timeoutMs = 10_000 } = {},
) {
  const seen = { answers: [], resolutions: 0, hits: 0 };
  const before = hits;
  try {
    const response = await defaultFetchUrl(target, {
      timeoutMs,
      lookupAll: async () => answers[seen.resolutions++],
      requestImpl: (options, onResponse) =>
        https.request(
          {
            ...options,
            agent: false,
            port: server.address().port,
            ca: cert,
            ...requestOptions,
            lookup: (host, opts, cb) =>
              options.lookup(host, opts, (err, answer, family) => {
                seen.answers.push({ all: Boolean(opts.all), answer, family });
                if (Array.isArray(answer)) cb(err, answer.map(() => loopback));
                else cb(err, loopback.address, loopback.family);
              }),
          },
          onResponse,
        ),
    });
    seen.response = response;
    seen.status = response.status;
  } catch (error) {
    seen.error = error.code ?? error.message;
  }
  seen.hits = hits - before;
  return seen;
}
"""


@pytest.fixture(scope="module")
def tls_dir(tmp_path_factory):
    directory = tmp_path_factory.mktemp("descriptor-tls")
    subprocess.run(
        [
            *("openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes"),
            *("-days", "2", "-subj", "/CN=sentrydigest.ricomanifesto.com"),
            *("-addext", "subjectAltName=DNS:*.ricomanifesto.com"),
            *("-keyout", str(directory / "key.pem")),
            *("-out", str(directory / "cert.pem")),
        ],
        check=True,
        capture_output=True,
    )
    return directory


def _run_tls(tls_dir: Path, code: str) -> dict | list:
    res = _run_node(
        TLS_HARNESS + code + "\nserver.close();",
        SCRIPT.as_uri(),
        str(ROOT),
        str(tls_dir),
        json.dumps(_descriptor_payload()),
        json.dumps(_live_payload(_head_revision())),
    )
    assert res.returncode == 0, res.stdout + res.stderr
    return json.loads(res.stdout)


PUBLIC_V4 = {"address": "93.184.216.34", "family": 4}
PUBLIC_V6 = {"address": "2606:2800:220:1:248:1893:25c8:1946", "family": 6}


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
@pytest.mark.parametrize("all_addresses", [True, False])
@pytest.mark.parametrize(
    "vetted",
    [[PUBLIC_V4], [PUBLIC_V6], [PUBLIC_V6, PUBLIC_V4]],
    ids=["ipv4", "ipv6", "dual"],
)
def test_descriptor_fetch_over_https_connects_only_to_vetted_addresses(
    tls_dir, vetted, all_addresses
):
    # A second resolution would answer with a private address: the fetch must
    # resolve once and keep the addresses it checked.
    rebound = [{"address": "127.0.0.1", "family": 4}]
    seen = _run_tls(
        tls_dir,
        f"""
        const seen = await fetchVia(
          {json.dumps([vetted, rebound])},
          {{ autoSelectFamily: {json.dumps(all_addresses)} }},
        );
        delete seen.response;
        process.stdout.write(JSON.stringify(seen));
        """,
    )
    expected = (
        {"all": True, "answer": vetted}
        if all_addresses
        else {
            "all": False,
            "answer": vetted[0]["address"],
            "family": vetted[0]["family"],
        }
    )
    assert seen == {"answers": [expected], "resolutions": 1, "hits": 1, "status": 200}


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_descriptor_fetch_over_https_refuses_unvetted_peers(tls_dir):
    private_v4 = {"address": "10.0.0.8", "family": 4}
    private_v6 = {"address": "fd00::8", "family": 6}
    refused = _run_tls(
        tls_dir,
        f"""
        const results = [];
        for (const answer of {json.dumps([
            [private_v4],
            [private_v6],
            [PUBLIC_V4, private_v4],
            [PUBLIC_V6, private_v6],
        ])}) {{
          results.push(await fetchVia([answer]));
        }}
        results.push(await fetchVia([[{json.dumps(PUBLIC_V4)}]], {{ ca: [] }}));
        process.stdout.write(JSON.stringify(results));
        """,
    )
    untrusted_certificate = refused.pop()
    assert refused == [
        {
            "answers": [],
            "resolutions": 1,
            "hits": 0,
            "error": "descriptor host resolved to a non-public address",
        }
    ] * len(refused)
    assert untrusted_certificate["hits"] == 0
    assert untrusted_certificate["error"] == "DEPTH_ZERO_SELF_SIGNED_CERT"


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_schedule_decides_from_descriptors_fetched_over_https(tls_dir):
    decisions = _run_tls(
        tls_dir,
        f"""
        const decisions = {{}};
        for (const outcome of ['published', 'not-published', 'stalled']) {{
          stallLive = outcome === 'stalled';
          const decision = await evaluateSchedulePreflight({{
            eventName: 'schedule',
            repoRoot,
            readAdmissionState: async () => ({{
              records: [
                {{
                  stage: 'completed',
                  outcome: stallLive ? 'published' : outcome,
                  digest_content_digest: {json.dumps(DIGEST_A)},
                }},
              ],
            }}),
            fetchUrl: async (target) => {{
              const seen = await fetchVia([[{json.dumps(PUBLIC_V4)}]], {{}}, {{
                target,
                timeoutMs: stallLive ? 1_000 : 10_000,
              }});
              if (seen.error) throw new Error(seen.error);
              return seen.response;
            }},
          }});
          decisions[outcome] = [decision.should_run, decision.reason];
        }}
        process.stdout.write(JSON.stringify(decisions));
        """,
    )
    assert decisions == {
        "published": [False, "digest_already_completed"],
        "not-published": [True, "digest_unprocessed"],
        "stalled": [True, "live_release_unavailable"],
    }


@pytest.mark.skipif(shutil.which("node") is None, reason="node is required")
def test_public_unicast_https_fetch_guards():
    code = """
    const {
      defaultFetchUrl,
      isPublicUnicastIp,
      validatePublicHttpsUrl,
    } = await import(process.argv[1]);

    const nonPublic = [
      '127.0.0.1',
      '10.0.0.1',
      '169.254.169.254',
      '172.16.0.1',
      '192.168.1.1',
      '100.64.0.1',
      '0.0.0.0',
      '::1',
      'fc00::1',
      'fe80::1',
      '::ffff:127.0.0.1',
      '2001:db8::1',
    ];
    for (const ip of nonPublic) {
      if (isPublicUnicastIp(ip)) throw new Error('Accepted non-public IP: ' + ip);
    }
    for (const ip of ['93.184.216.34', '2606:2800:220:1:248:1893:25c8:1946']) {
      if (!isPublicUnicastIp(ip)) throw new Error('Rejected public IP: ' + ip);
    }

    const badUrls = [
      'http://sentrydigest.ricomanifesto.com/_release/descriptor.json',
      'https://user:pass@sentrydigest.ricomanifesto.com/_release/descriptor.json',
      'https://sentrydigest.ricomanifesto.com:8443/_release/descriptor.json',
      'https://127.0.0.1/_release/descriptor.json',
      'https://localhost/_release/descriptor.json',
      'https://[::1]/_release/descriptor.json',
    ];
    for (const url of badUrls) {
      let rejected = false;
      try {
        validatePublicHttpsUrl(url);
      } catch {
        rejected = true;
      }
      if (!rejected) throw new Error('Accepted bad URL: ' + url);
    }

    // DNS resolving to a private IP must be rejected before any socket connects.
    let dnsRejected = false;
    try {
      await defaultFetchUrl(
        'https://sentrydigest.ricomanifesto.com/_release/descriptor.json',
        {
          lookupAll: async () => [{ address: '169.254.169.254', family: 4 }],
          requestImpl: () => {
            throw new Error('must not connect on non-public DNS answer');
          },
        },
      );
    } catch {
      dnsRejected = true;
    }
    if (!dnsRejected) throw new Error('Accepted non-public DNS answer');
    process.stdout.write('ok');
    """
    res = _run_node(code, SCRIPT.as_uri())
    assert res.returncode == 0, res.stdout + res.stderr
    assert res.stdout == "ok"
