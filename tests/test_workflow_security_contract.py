"""Offline source contracts for publication trust and credential lifetimes."""

from collections import Counter
from collections.abc import Iterator
import glob
import hashlib
import os
from pathlib import Path
import re
import subprocess
from typing import NoReturn

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def workflow(name):
    return yaml.load(
        (ROOT / ".github/workflows" / f"{name}.yml").read_text(),
        Loader=yaml.BaseLoader,
    )


def step(job, name):
    """The one step with this name or this id."""
    found = [
        item for item in job["steps"] if name in (item.get("name"), item.get("id"))
    ]
    names = [item.get("name") for item in job["steps"]]
    assert len(found) == 1, f"expected one step {name!r}, the job has {names}"
    return found[0]


def workflows() -> dict[str, dict]:
    """Every workflow file, because GitHub runs both spellings of the suffix."""
    return {
        path.stem: yaml.load(path.read_text(), Loader=yaml.BaseLoader)
        for path in sorted((ROOT / ".github/workflows").glob("*.y*ml"))
    }


# The last part takes any other character, which `evaluate` then refuses.
TOKEN = re.compile(
    r"'(?:[^']|'')*'|&&|\|\||[=!]=|\d+(?![\w.])|[A-Za-z_][\w.-]*(?:\(\))?|\S"
)


def unwrap(condition: str) -> str:
    """An `if` may hold its expression with or without the outer ${{ }}."""
    whole = re.fullmatch(r"\s*\$\{\{((?:(?!\}\}).)*)\}\}\s*", condition, re.DOTALL)
    return whole[1] if whole else condition


def evaluate(expression: str, contexts: dict) -> object:
    """Evaluate the part of the expression language that these workflows use.

    Any other form, and a context without a value here, fails with a message.
    """

    def refuse(problem: str) -> NoReturn:
        pytest.fail(f"{problem} in the workflow expression: {expression.strip()}")

    tokens = TOKEN.findall(expression)

    def take(*wanted: str) -> str | None:
        return tokens.pop(0) if tokens and tokens[0] in wanted else None

    def either() -> object:
        value = both()
        while take("||"):
            other = both()
            value = value or other
        return value

    def both() -> object:
        value = comparison()
        while take("&&"):
            other = comparison()
            value = value and other
        return value

    def comparison() -> object:
        value = single()
        while operator := take("==", "!="):
            other = single()
            if type(value) is not type(other):
                refuse(f"cannot compare {value!r} with {other!r}")
            if isinstance(value, str):  # GitHub ignores the case.
                value, other = value.lower(), str(other).lower()
            value = (value == other) is (operator == "==")
        return value

    def single() -> object:
        if take("!"):
            return not single()
        if take("("):
            value = either()
            if not take(")"):
                refuse("missing )")
            return value
        token = tokens.pop(0) if tokens else "the end"
        if token.startswith("'") and len(token) > 1:
            return token[1:-1].replace("''", "'")
        if token.isdigit():
            return int(token)
        if token in ("true", "false"):
            return token == "true"
        if token not in contexts:
            refuse(f"unexpected {token}")
        return contexts[token]

    result = either()
    if tokens:
        refuse(f"unexpected {tokens[0]}")
    return result


def fill(template: str, contexts: dict) -> str:
    def value(match: re.Match) -> str:
        result = evaluate(match[1], contexts)
        return str(result).lower() if isinstance(result, bool) else str(result)

    return re.sub(r"\$\{\{(.*?)\}\}", value, template, flags=re.DOTALL)


def environment(document: dict, job: dict, item: dict, contexts: dict) -> dict:
    """The variables a step receives from its workflow, its job and itself."""
    settings = {**document.get("env", {}), **job.get("env", {}), **item.get("env", {})}
    return {name: fill(value, contexts) for name, value in settings.items()}


def would_run(item: dict, contexts: dict, *, failed: bool = False) -> bool:
    condition = unwrap(item.get("if", "success()"))
    if not re.search(r"\b(always|success|failure|cancelled)\(\)", condition):
        condition = f"success() && ({condition})"
    status = {
        "always()": True,
        "success()": not failed,
        "failure()": failed,
        "cancelled()": False,
    }
    return bool(evaluate(condition, {**contexts, **status}))


def action(item: dict) -> str:
    """The action a step or a job uses, without its version."""
    return item.get("uses", "").split("@")[0].lower()


def uploads(job: dict) -> list[dict]:
    """The steps that store files with one of the usual actions."""
    senders = {
        "actions/upload-artifact",
        "actions/upload-pages-artifact",
        "actions/cache",
        "actions/cache/save",
    }
    return [item for item in job.get("steps", []) if action(item) in senders]


def uploaded_files(item: dict, contexts: dict, workspace: Path) -> set[Path]:
    """The existing files that an upload step would send."""
    found: set[Path] = set()
    for pattern in fill(item["with"]["path"], contexts).split("\n"):
        for name in glob.glob(pattern.strip(), root_dir=workspace, recursive=True):
            path = workspace / name
            found |= set(path.rglob("*")) if path.is_dir() else {path}
    return {path for path in found if path.is_file()}


def triggers(document: dict) -> set[str]:
    started_by = document["on"]
    return {started_by} if isinstance(started_by, str) else set(started_by)


def test_every_external_workflow_action_uses_an_immutable_commit():
    for name, document in workflows().items():
        for job in document["jobs"].values():
            for item in [job, *job.get("steps", [])]:
                reference = item.get("uses", "")
                if reference and not reference.startswith("./"):
                    assert re.fullmatch(r"[^@]+@[0-9a-f]{40}", reference), (
                        name,
                        reference,
                    )


def test_expressions_are_read_as_github_reads_them():
    contexts = {"inputs.keep": False, "github.ref": "refs/heads/main", "always()": True}
    for expression, expected in {
        "!inputs.keep": True,
        "!(github.ref == 'refs/heads/MAIN') || inputs.keep": False,
        "always() && github.ref != 'it''s'": True,
        "inputs.keep && true || 'fallback'": "fallback",
    }.items():
        assert evaluate(expression, contexts) == expected, expression
        assert would_run({"if": f"${{{{ {expression} }}}}"}, contexts) is bool(expected)
    for expression, message in {
        "contains(github.ref, 'main')": "unexpected contains",
        "github.ref == 'a' ${{ inputs.keep }}": r"unexpected \$",
        "vars.OTHER": "unexpected vars.OTHER",
        "inputs.keep == 'true'": "cannot compare",
        "(inputs.keep": r"missing \)",
        "inputs.keep &&": "unexpected the end",
    }.items():
        with pytest.raises(pytest.fail.Exception, match=message):
            evaluate(expression, contexts)


# The steps whose settings may name a credential. The test below reads the
# workflow files, so it sees a credential only where one of them names it.
JOB_TOKEN = "the job token"
CREDENTIALS = {
    "evaluate-xing-synthetic": {
        "evaluate: Evaluate once with at most six sequential requests": [
            "OPENROUTER_API_KEY"
        ],
    },
    "generate-report": {
        "preflight: Check scheduled backup preflight": [JOB_TOKEN],
        "generate-report: Find Validate result for this commit": [JOB_TOKEN],
        "generate-report: Admit generation": [JOB_TOKEN],
        "generate-report: Fail a run held by an unresolved earlier generation": [
            JOB_TOKEN
        ],
        "generate-report: Record generation start": [JOB_TOKEN],
        "generate-report: Generate exploitation report": [
            "LOGFIRE_TOKEN",
            "OPENROUTER_API_KEY",
            JOB_TOKEN,
        ],
        "generate-report: Commit and push updated report": ["PAT_GITHUB"],
        "generate-report: Record generation outcome": [JOB_TOKEN],
        "generate-report: Project run into report history": [
            "CONTROL_PLANE_PROJECT_TOKEN"
        ],
    },
    "publish-production": {
        "authorize: Authorize source": [JOB_TOKEN],
        "publish: Run publisher": [JOB_TOKEN],
    },
    "record-report-history": {
        "observe: Record the serving release": ["CONTROL_PLANE_PROJECT_TOKEN"],
    },
    "site-size": {"headroom: Open an issue when a limit is close": [JOB_TOKEN]},
    "verify-nemotron": {
        "verify: Make one unpublished synthetic trial request": ["OPENROUTER_API_KEY"],
    },
}
# Every job that may write, and what. All other jobs only read.
WRITE_ACCESS = {
    ("deploy-pages", "deploy"): {"id-token", "pages"},
    ("generate-report", "generate-report"): {"contents"},
    ("generate-report", "resume-publication"): {"contents"},
    ("publish-production", "publish"): {"contents"},
    ("site-size", "headroom"): {"issues"},
}


def expressions(node, key: str = "") -> Iterator[str]:
    if isinstance(node, dict):
        for name, value in node.items():
            yield from expressions(name)
            yield from expressions(value, name)
    elif isinstance(node, list):
        for value in node:
            yield from expressions(value)
    elif key == "if":
        yield node
    else:
        yield from re.findall(r"\$\{\{(.*?)\}\}", node, re.DOTALL)


def credentials(node) -> set[str]:
    """Name the credentials that these settings use, however they are written."""
    found = set()
    for expression in expressions(node):
        dotted = re.sub(r"\[\s*'([^']*)'\s*\]", r".\1", expression)
        plain = re.sub(r"'[^']*'", "''", dotted)
        for context, name in re.findall(
            r"(?i)(?<![\w.-])(secrets|github)\b(?:\s*\.\s*([\w-]+))?", plain
        ):
            name = name.upper()
            if context.lower() == "secrets":
                found.add(JOB_TOKEN if name == "GITHUB_TOKEN" else name or "all")
            elif name in ("", "TOKEN"):
                # Without a name the whole context is used, token included.
                found.add(JOB_TOKEN)
    return found


def credential_users(document: dict) -> Iterator[tuple[str, set[str]]]:
    settings = {name: value for name, value in document.items() if name != "jobs"}
    yield "every job", credentials(settings)
    for job_name, job in document["jobs"].items():
        settings = {name: value for name, value in job.items() if name != "steps"}
        # A called workflow can receive every secret by the word "inherit".
        inherited = {"all"} if isinstance(job.get("secrets"), str) else set()
        yield f"{job_name}: every step", credentials(settings) | inherited
        for item in job.get("steps", []):
            label = item.get("name") or item.get("uses") or item["run"]
            yield f"{job_name}: {label}", credentials(item)


def test_each_credential_reaches_only_the_steps_that_need_it():
    # Counted, so a second step with the name of a listed one is found as well.
    found = Counter(
        f"{credential} in {name} / {label}"
        for name, document in workflows().items()
        for label, used in credential_users(document)
        for credential in used
    )
    allowed = Counter(
        f"{credential} in {name} / {label}"
        for name, steps in CREDENTIALS.items()
        for label, used in steps.items()
        for credential in used
    )
    unlisted, unused = found - allowed, allowed - found
    assert not unlisted
    assert not unused


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({"env": {"KEY": "${{ secrets.EXAMPLE }}"}}, {"EXAMPLE"}),
        ({"env": {"KEY": "${{ secrets['EXAMPLE'] }}"}}, {"EXAMPLE"}),
        ({"env": {"KEY": "${{ Secrets . Example }}"}}, {"EXAMPLE"}),
        ({"env": {"KEY": "${{ secrets[format('EX{0}', 'AMPLE')] }}"}}, {"all"}),
        ({"with": {"value": "${{ toJSON(secrets) }}"}}, {"all"}),
        ({"run": "tool --key '${{ secrets.EXAMPLE }}'"}, {"EXAMPLE"}),
        ({"with": {"token": "${{ github['token'] }}"}}, {JOB_TOKEN}),
        ({"env": {"KEY": "${{ secrets.GITHUB_TOKEN }}"}}, {JOB_TOKEN}),
        ({"env": {"KEY": "${{ toJSON(github) }}"}}, {JOB_TOKEN}),
        ({"if": "github.token != ''"}, {JOB_TOKEN}),
        ({"if": "github.ref == 'refs/heads/secrets'"}, set()),
        ({"name": "Keep secrets and github.token out"}, set()),
    ],
)
def test_credentials_are_found_in_every_spelling(settings, expected):
    assert credentials(settings) == expected


def write_access(document: dict, job: dict) -> set[str]:
    granted = job.get("permissions", document.get("permissions", "not set"))
    if not isinstance(granted, dict):
        # Only an explicit read-all is known to be read access.
        return set() if granted == "read-all" else {"all"}
    return {name for name, level in granted.items() if level not in ("read", "none")}


def test_only_the_listed_jobs_can_write():
    found = {
        (name, job_name): write_access(document, job)
        for name, document in workflows().items()
        for job_name, job in document["jobs"].items()
    }
    assert {job: writes for job, writes in found.items() if writes} == WRITE_ACCESS


# An action can take the job token as a default input, which no workflow file
# shows. So each action has to be allowed here by name, in any version.
ACTIONS = {
    "./.github/workflows/publish-production.yml",
    "actions/checkout",
    "actions/configure-pages",
    "actions/deploy-pages",
    "actions/download-artifact",
    "actions/setup-node",
    "actions/setup-python",
    "actions/upload-artifact",
    "actions/upload-pages-artifact",
    "astral-sh/setup-uv",
}
# The paths each workflow stores with the actions that `uploads` knows. A file
# that a script sends, or a cache that a setup action keeps, is not seen here.
UPLOADS = {
    "deploy-pages": ["_site"],
    "evaluate-xing-synthetic": [
        "${{ runner.temp }}/xing-eval-${{ github.run_id }}/encrypted-review/*.age",
        "${{ runner.temp }}/xing-eval-${{ github.run_id }}/metadata/*.json",
    ],
    "generate-report": [
        "${{ runner.temp }}/failure-diagnostics",
        "${{ runner.temp }}/report-candidate",
        "${{ runner.temp }}/source-review-package",
        "test-results/screenshots",
    ],
    "validate": [
        "${{ runner.temp }}/coverage-${{ matrix.shard }}",
        "${{ runner.temp }}/coverage-timed",
        "test-results/screenshots",
    ],
    "verify-nemotron": ["${{ runner.temp }}/nemotron-verification/*.json"],
}


def test_only_the_listed_actions_run():
    used = {
        (name, action(item))
        for name, document in workflows().items()
        for job in document["jobs"].values()
        for item in [job, *job.get("steps", [])]
        if "uses" in item
    }
    unlisted = sorted(item for item in used if item[1] not in ACTIONS)
    assert not unlisted


def test_only_the_listed_paths_are_uploaded():
    found = {
        name: sorted(
            path.strip()
            for job in document["jobs"].values()
            for item in uploads(job)
            for path in item.get("with", {}).get("path", "no path").splitlines()
        )
        for name, document in workflows().items()
    }
    assert {name: paths for name, paths in found.items() if paths} == UPLOADS


def test_no_checkout_keeps_the_job_token():
    checkouts = [
        (name, item.get("with", {}))
        for name, document in workflows().items()
        for job in document["jobs"].values()
        for item in job.get("steps", [])
        if action(item) == "actions/checkout"
    ]
    assert checkouts
    for name, options in checkouts:
        assert options.get("persist-credentials") == "false", name


def test_pull_requests_never_start_a_workflow_with_the_rights_of_main():
    for name, document in workflows().items():
        assert "pull_request_target" not in triggers(document), name


def test_the_publisher_starts_only_after_validate_by_hand_or_by_a_call():
    document = workflow("publish-production")
    assert triggers(document) == {"workflow_call", "workflow_dispatch", "workflow_run"}
    assert document["on"]["workflow_run"] == {
        "workflows": ["Validate"],
        "branches": ["main"],
        "types": ["completed"],
    }


def test_generation_starts_only_on_a_digest_release_a_schedule_or_by_hand():
    document = workflow("generate-report")
    assert triggers(document) == {
        "repository_dispatch",
        "schedule",
        "workflow_dispatch",
    }
    assert document["on"]["repository_dispatch"] == {"types": ["sentrydigest-updated"]}


def test_publication_admits_source_before_a_write_capable_checkout():
    document = workflow("publish-production")
    assert document["on"]["workflow_run"]["branches"] == ["main"]
    assert document["permissions"] == {"contents": "read", "actions": "read"}
    assert "concurrency" not in document
    admission = document["jobs"]["authorize"]
    assert " ".join(admission["if"].split()) == (
        "(github.event_name != 'workflow_run' && "
        "github.ref == 'refs/heads/main' && inputs.invocation != '') || "
        "(github.event_name == 'workflow_run' && "
        "github.event.workflow_run.conclusion == 'success' && "
        "github.event.workflow_run.event == 'push' && "
        "github.event.workflow_run.head_branch == 'main' && "
        "github.event.workflow_run.head_repository.full_name == github.repository)"
    )
    assert all("uses" not in item for item in admission["steps"])
    assert admission["outputs"]["source_sha"] == "${{ steps.source.outputs.sha }}"
    publisher = document["jobs"]["publish"]
    assert publisher["needs"] == "authorize"
    assert publisher["permissions"] == {"contents": "write"}
    assert publisher["concurrency"] == {
        "group": "publish-production",
        "cancel-in-progress": "false",
    }
    checkout = step(publisher, "Checkout source")
    assert checkout["with"]["ref"] == "${{ needs.authorize.outputs.source_sha }}"
    assert checkout["with"]["persist-credentials"] == "false"
    run = step(publisher, "Run publisher")
    assert run["env"]["SOURCE_SHA"] == "${{ needs.authorize.outputs.source_sha }}"
    assert run["env"]["GH_TOKEN"] == "${{ github.token }}"


SELECTED = "a" * 40
MAIN = "b" * 40


def authorize(tmp_path, event, *, invocation="", relation="ahead", validated="true"):
    """Run the real step with the values GitHub would give it for this event.

    The only provider calls are read-only main ancestry and successful push
    validation queries. All responses here come from an offline CLI fixture.
    Returns the result, the admitted commit and the calls.
    """
    document = workflow("publish-production")
    admission = document["jobs"]["authorize"]
    configured = step(admission, "Authorize source")
    shim = tmp_path / "gh"
    shim.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "$*" >> "$CALLS"\n'
        'case "$2" in\n'
        '  */compare/*) printf "%s\\n" "$RELATION" ;;\n'
        '  */actions/*) printf "%s\\n" "$VALIDATED" ;;\n'
        "  *) exit 1 ;;\n"
        "esac\n"
    )
    shim.chmod(0o700)
    output = tmp_path / "output"
    calls = tmp_path / "calls"
    contexts = {
        "github.token": "fixture-token",
        "github.sha": MAIN,
        "github.event.workflow_run.head_sha": "",
        "inputs.source_sha": "",
        "inputs.invocation": invocation,
        **event,
    }
    result = subprocess.run(
        ["bash", "-e", "-o", "pipefail", "-c", configured["run"]],
        env={
            **environment(document, admission, configured, contexts),
            "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
            "GITHUB_EVENT_NAME": event["github.event_name"],
            "GITHUB_SHA": MAIN,
            "GITHUB_REPOSITORY": "fixture/report",
            "GITHUB_OUTPUT": str(output),
            "RELATION": relation,
            "VALIDATED": validated,
            "CALLS": str(calls),
        },
        capture_output=True,
        text=True,
    )
    admitted = output.read_text() if output.exists() else None
    return result, admitted, calls.read_text() if calls.exists() else ""


def by_hand(requested: str) -> dict:
    return {"github.event_name": "workflow_dispatch", "inputs.source_sha": requested}


def after_validate(validated: str) -> dict:
    return {
        "github.event_name": "workflow_run",
        "github.event.workflow_run.head_sha": validated,
    }


@pytest.mark.parametrize(
    ("event", "invocation", "relation", "validated", "expected"),
    [
        (after_validate(SELECTED), "", "", "", True),
        (by_hand(SELECTED), "publish", "ahead", "true", True),
        (by_hand(SELECTED), "publish", "identical", "true", True),
        (by_hand(SELECTED), "publish", "diverged", "true", False),
        (by_hand(SELECTED), "publish", "behind", "true", False),
        (by_hand(SELECTED), "publish", "ahead", "false", False),
        (by_hand(SELECTED), "publish", "ahead", "", False),
        ({"github.event_name": "repository_dispatch"}, "resume", "", "", True),
    ],
)
def test_source_admission_preserves_validated_sha_and_resume(
    tmp_path, event, invocation, relation, validated, expected
):
    admission = workflow("publish-production")["jobs"]["authorize"]
    script = step(admission, "Authorize source")["run"]
    assert "compare/$SOURCE_SHA...$GITHUB_SHA" in script
    assert "head_sha=$SOURCE_SHA&event=push&branch=main&status=success" in script
    for required in (
        ".head_sha == env.SOURCE_SHA",
        ".head_repository.full_name == env.GITHUB_REPOSITORY",
        '.head_branch == "main"',
        '.event == "push"',
        '.conclusion == "success"',
    ):
        assert required in script
    result, admitted, calls = authorize(
        tmp_path, event, invocation=invocation, relation=relation, validated=validated
    )
    assert (result.returncode == 0) is expected, result.stderr
    if expected:
        expected_sha = SELECTED if invocation != "resume" else MAIN
        assert admitted == f"sha={expected_sha}\n"
    else:
        assert admitted is None
    if invocation in ("", "resume"):
        assert not calls


@pytest.mark.parametrize("event", [by_hand, after_validate])
@pytest.mark.parametrize(
    "source", ["main", "v1.0", "a" * 7, "A" * 40, "a" * 64, f"{SELECTED}\nmain"]
)
def test_only_a_full_commit_id_can_be_published(tmp_path, event, source):
    # GitHub would accept every one of these names in the later checks.
    invocation = "publish" if event is by_hand else ""
    result, admitted, calls = authorize(tmp_path, event(source), invocation=invocation)
    assert result.returncode != 0
    assert admitted is None
    assert "requires a full source commit SHA" in result.stdout
    assert not calls


def test_only_a_publish_uses_the_requested_commit(tmp_path):
    offered = workflow("publish-production")["on"]["workflow_dispatch"]["inputs"]
    others = [name for name in offered["invocation"]["options"] if name != "publish"]
    assert others
    for invocation in others:
        directory = tmp_path / invocation
        directory.mkdir()
        result, admitted, calls = authorize(
            directory, by_hand(SELECTED), invocation=invocation
        )
        assert result.returncode == 0, result.stderr
        assert (admitted, calls) == (f"sha={MAIN}\n", ""), invocation


def test_generation_keeps_the_pat_only_in_the_guarded_report_push():
    document = workflow("generate-report")
    assert document["permissions"] == {"contents": "read", "actions": "read"}
    job = document["jobs"]["generate-report"]
    assert job["permissions"] == {"contents": "write", "actions": "read"}
    checkout = step(job, "Checkout code")["with"]
    assert checkout["persist-credentials"] == "false"
    assert "token" not in checkout
    assert "PAT_GITHUB" not in str(document.get("env", {})) + str(job.get("env", {}))
    holders = [item["name"] for item in job["steps"] if "PAT_GITHUB" in str(item)]
    assert holders == ["Commit and push updated report"]
    push = step(job, holders[0])
    assert "github.ref == 'refs/heads/main'" in push["if"]
    assert push["env"]["GH_TOKEN"] == "${{ secrets.PAT_GITHUB }}"
    assert "secrets." not in push["run"]
    assert "git push origin HEAD:main" in push["run"]
    assert (
        "git config"
        not in push["run"].split("max_attempts=")[0].split("git commit", 1)[-1]
    )
    assert step(job, "Find Validate result for this commit")["env"]["GH_TOKEN"] == (
        "${{ github.token }}"
    )
    for name in (
        "Admit generation",
        "Record generation start",
        "Generate exploitation report",
        "Record generation outcome",
    ):
        assert step(job, name)["env"]["SENTRYINSIGHT_ADMISSION_GITHUB_TOKEN"] == (
            "${{ github.token }}"
        )


def test_report_generation_receives_only_the_secrets_it_uses():
    document = workflow("generate-report")
    job = document["jobs"]["generate-report"]
    # Workflow and job settings, including env, also reach the step.
    shared = {key: value for key, value in job.items() if key != "steps"}
    visible = [
        document.get("env", {}),
        shared,
        step(job, "Generate exploitation report"),
    ]
    # Match any use of the context so indexed or whole-context access also fails.
    assert sorted(re.findall(r"\bsecrets\b[^\s}]*", str(visible))) == [
        "secrets.LOGFIRE_TOKEN",
        "secrets.OPENROUTER_API_KEY",
    ]


def test_pages_concurrency_and_write_permissions_follow_the_trust_guard():
    document = workflow("deploy-pages")
    assert "concurrency" not in document
    assert document["permissions"] == {"contents": "read"}
    deploy = document["jobs"]["deploy"]
    assert deploy["concurrency"] == {
        "group": "sentryinsight-pages",
        "cancel-in-progress": "true",
    }
    assert deploy["permissions"] == {
        "contents": "read",
        "pages": "write",
        "id-token": "write",
    }
    assert (
        step(deploy, "Checkout validated source")["with"]["persist-credentials"]
        == "false"
    )


def test_scoped_git_headers_match_the_canonical_origin():
    for name, job_name, step_name in (
        ("generate-report", "generate-report", "Admit generation"),
        ("generate-report", "generate-report", "Record generation start"),
        ("generate-report", "generate-report", "Commit and push updated report"),
        ("generate-report", "generate-report", "Record generation outcome"),
        ("publish-production", "publish", "Run publisher"),
    ):
        job = workflow(name)["jobs"][job_name]
        script = step(job, step_name)["run"]
        assert (
            'GIT_CONFIG_KEY_1="http.https://github.com/${GITHUB_REPOSITORY}.git.extraheader"'
            in script
        )
        assert "::add-mask::%s" in script
        verify = step(job, "Verify checkout Git access")["run"]
        assert (
            'git remote set-url origin "https://github.com/${GITHUB_REPOSITORY}.git"'
            in verify
        )


# --- The paid synthetic evaluation ---------------------------------------------

EVALUATION = workflow("evaluate-xing-synthetic")
RECIPIENT = "age1" + "q" * 58


def fingerprint(recipient: str) -> str:
    return hashlib.sha256(recipient.encode()).hexdigest()


def evaluation_contexts(temp: Path, *, retain: bool = True, **values) -> dict:
    return {
        "inputs.retain_synthetic_outputs": retain,
        "inputs.review_recipient": values.get("recipient", RECIPIENT),
        "secrets.OPENROUTER_API_KEY": "fixture-model-key",
        "steps.evaluate.outcome": values.get("outcome", "success"),
        "runner.temp": str(temp),
        "github.run_id": "7",
    }


def evaluation_command(
    tmp_path: Path, contexts: dict, *, status: int = 0
) -> tuple[list[str], dict]:
    """Run the real evaluation step and return the one command it starts.

    The first call ends with this status and later ones succeed, so a retry
    after a failure is seen too, and a loop that waits for success ends.
    """
    job = EVALUATION["jobs"]["evaluate"]
    item = step(job, "evaluate")
    python = tmp_path / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    python.write_text(
        f"#!/bin/sh\n[ -e calls ] && status=0 || status={status}\n"
        'printf "%s\\n" "a call:" "$@" >> calls\nexit $status\n'
    )
    python.chmod(0o700)
    for other in ("python", "python3", "uv"):
        (tmp_path / other).symlink_to(python)
    variables = environment(EVALUATION, job, item, contexts)
    result = subprocess.run(
        ["bash", "-e", "-c", item["run"]],
        cwd=tmp_path,
        env={
            **variables,
            "PATH": f"{tmp_path}:{os.environ['PATH']}",
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_RUN_ID": "7",
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    calls = (tmp_path / "calls").read_text().split("a call:\n")[1:]
    assert len(calls) == 1, f"the step made {len(calls)} calls"
    assert result.returncode == status, result.stderr
    return calls[0].splitlines(), variables


def option(arguments: list[str], name: str) -> str:
    return arguments[arguments.index(name) + 1]


def test_the_paid_evaluation_starts_only_by_hand_on_main_and_only_once():
    assert triggers(EVALUATION) == {"workflow_dispatch"}
    allowed = {
        "github.repository": "ricomanifesto/SentryInsight",
        "github.event_name": "workflow_dispatch",
        "github.ref": "refs/heads/main",
        "github.run_attempt": 1,
    }
    others = {
        "github.repository": ["fork/SentryInsight"],
        "github.event_name": ["push", "schedule", "pull_request", "workflow_run"],
        "github.ref": ["refs/heads/other", "refs/tags/main", "refs/pull/1/merge"],
        "github.run_attempt": [2, 3],
    }
    for job in EVALUATION["jobs"].values():
        assert "strategy" not in job, "a matrix would run the evaluation repeatedly"
        condition = unwrap(job["if"])
        assert evaluate(condition, allowed)
        for name, values in others.items():
            for value in values:
                assert not evaluate(condition, {**allowed, name: value}), value


@pytest.mark.parametrize("status", [0, 1])
def test_the_evaluation_step_makes_one_paid_run_even_after_a_failure(tmp_path, status):
    contexts = evaluation_contexts(tmp_path)
    arguments, _ = evaluation_command(tmp_path, contexts, status=status)
    assert arguments[:4] == ["-m", "evals.xing_synthetic", "run", "--live"]


def test_the_paid_evaluation_runs_only_its_reviewed_commit(tmp_path):
    checkouts = [
        item["with"]
        for item in EVALUATION["jobs"]["evaluate"]["steps"]
        if action(item) == "actions/checkout"
    ]
    assert len(checkouts) == 1, "expected one checkout"
    checkout = checkouts[0]
    assert set(checkout) == {"ref", "persist-credentials"}
    # A fixed commit, not a branch or a value of the person who starts it.
    assert re.fullmatch(r"[0-9a-f]{40}", checkout["ref"])
    arguments, _ = evaluation_command(tmp_path, evaluation_contexts(tmp_path))
    assert option(arguments, "--expected-commit") == checkout["ref"]


@pytest.mark.parametrize(
    ("recipient", "approved", "accepted"),
    [
        (RECIPIENT, fingerprint(RECIPIENT), True),
        ("age1" + "p" * 58, fingerprint(RECIPIENT), False),
        (RECIPIENT, "", False),
        # A value that is not a public recipient is refused even when approved.
        ("AGE-SECRET-KEY-1EXAMPLE", fingerprint("AGE-SECRET-KEY-1EXAMPLE"), False),
        ("", fingerprint(""), False),
    ],
)
def test_only_the_approved_recipient_passes_the_first_step(
    tmp_path, recipient, approved, accepted
):
    job = EVALUATION["jobs"]["evaluate"]
    contexts = evaluation_contexts(tmp_path, recipient=recipient, outcome="skipped")
    gate = step(job, "Check approved recipient before setup or credential access")
    first, *later = job["steps"]
    assert first is gate, f"{first.get('name')!r} runs before the recipient check"
    # The approval is a constant of the file. An input or a variable that
    # supplied it would be an unexpected context here.
    variables = environment(EVALUATION, job, gate, contexts)
    assert variables["APPROVED_REVIEW_RECIPIENT_SHA256"] != fingerprint(recipient)
    assert would_run(gate, contexts) and "continue-on-error" not in gate
    result = subprocess.run(
        ["bash", "-e", "-c", gate["run"]],
        env={
            **variables,
            "APPROVED_REVIEW_RECIPIENT_SHA256": approved,
            "PATH": os.environ["PATH"],
        },
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) is accepted, result.stdout + result.stderr
    # After a refusal none of the other steps runs.
    assert not [
        item.get("name") for item in later if would_run(item, contexts, failed=True)
    ]


@pytest.mark.parametrize("retain", [False, True])
def test_evaluation_answers_leave_only_encrypted_for_the_recipient(tmp_path, retain):
    contexts = evaluation_contexts(tmp_path, retain=retain)
    arguments, variables = evaluation_command(tmp_path, contexts)
    if retain:
        assert "--review-outputs" in arguments
        assert option(arguments, "--review-recipient") == RECIPIENT
        assert (
            option(arguments, "--review-recipient-sha256")
            == variables["APPROVED_REVIEW_RECIPIENT_SHA256"]
        )
    else:
        assert not [name for name in arguments if name.startswith("--review")]
    output = Path(option(arguments, "--output"))
    for name in (
        *("metadata/run.json", "metadata/answer.txt", "answers.json"),
        *("encrypted-review/case.age", "encrypted-review/case.txt"),
    ):
        (output / name).parent.mkdir(parents=True, exist_ok=True)
        (output / name).touch()
    sent = {
        str(path.relative_to(output))
        for item in uploads(EVALUATION["jobs"]["evaluate"])
        if would_run(item, contexts)
        for path in uploaded_files(item, contexts, tmp_path)
    }
    encrypted = {"encrypted-review/case.age"} if retain else set()
    assert sent == {"metadata/run.json"} | encrypted
