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
    let fetchedUrl = null;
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
        fetchedUrl = url;
        return { status: 200, body: Buffer.from(descriptor, 'utf8') };
      },
    });
    if (fetchedUrl !== 'https://sentrydigest.ricomanifesto.com/_release/descriptor.json') {
      throw new Error('Unexpected descriptor URL: ' + fetchedUrl);
    }
    """
    res = _run_node(
        code,
        SCRIPT.as_uri(),
        json.dumps(_descriptor_payload(digest_content_digest=DIGEST_A)),
        str(repo),
        str(output),
        str(summary),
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
    }
    assert output.read_text() == "should_run=false\nreason=digest_already_completed\n"
    receipt = summary.read_text()
    assert "## Scheduled backup preflight" in receipt
    assert "2026-12-06T06:30:00.000Z" in receipt
    assert RELEASE_KEY in receipt
    assert DIGEST_A in receipt
    assert f"digest:{SOURCE_SHA}" in receipt
    assert outcome in receipt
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
@pytest.mark.parametrize("outcome", ["failed", "cancelled", ""])
def test_schedule_runs_when_matching_completed_record_is_not_conclusive(outcome):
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
