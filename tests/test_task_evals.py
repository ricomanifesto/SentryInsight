"""Unit and integration tests for the zero-dependency evaluation task harness."""

from __future__ import annotations

from contextlib import redirect_stdout
import io
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

from evals.task_harness import (
    compare_assembly_ablation,
    copy_filtered_tree,
    evaluate_rubric_alignment,
    lint_task,
    load_evalignore,
    main as harness_main,
    prepare_pairwise_comparison,
    record_pairwise_preference,
    regrade_trial,
    run_oracle_trial,
    transfer_sanitized_artifacts,
    validate_reward_payload,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
TASKS_DIR = REPO_ROOT / "evals" / "tasks"
COHORTS_TASK = TASKS_DIR / "exploitation-grounding-cohorts"
HISTORY_TASK = TASKS_DIR / "multi-day-cve-history"
PINNED_IMAGE = "python:3.11-slim@sha256:" + "a" * 64


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _create_minimal_task(root: Path, *, multi_step: bool = False) -> Path:
    task = root / "sample-task"
    if not multi_step:
        _write(
            task / "task.toml",
            "schema_version = 1\n"
            'name = "sample-task"\n'
            'artifacts = ["/workspace/output/report.json"]\n'
            "[environment]\n"
            'network_mode = "no-network"\n'
            "[agent]\n"
            'user = "agent"\n'
            "[verifier]\n"
            'environment_mode = "separate"\n'
            "[verifier.environment]\n"
            'network_mode = "no-network"\n',
        )
        _write(task / "instruction.md", "# Sample\n")
        _write(
            task / "environment" / "Dockerfile", f"FROM {PINNED_IMAGE}\nUSER agent\n"
        )
        _write(
            task / "solution" / "solve.sh",
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'WS="${EVAL_WORKSPACE_DIR:-/workspace}"\n'
            'mkdir -p "$WS/output"\n'
            'echo \'{"ok": true}\' > "$WS/output/report.json"\n',
        )
        _write(task / "tests" / "Dockerfile", f"FROM {PINNED_IMAGE}\n")
        _write(
            task / "tests" / "test.sh",
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'LOGS="${EVAL_VERIFIER_LOGS_DIR:-/logs/verifier}"\n'
            'mkdir -p "$LOGS"\n'
            'cat > "$LOGS/reward.json" <<EOF\n'
            '{"schema_version": 1, "reward": 1, "blocking_failures": 0, '
            '"checks_passed": 1, "checks_total": 1, "failures": []}\n'
            "EOF\n",
        )
        return task

    _write(
        task / "task.toml",
        "schema_version = 1\n"
        'name = "sample-multistep"\n'
        'multi_step_reward_strategy = "mean"\n'
        'artifacts = ["/workspace/output/step1.txt", "/workspace/output/step2.txt"]\n'
        "[environment]\n"
        'network_mode = "no-network"\n'
        "[agent]\n"
        'user = "agent"\n'
        "[verifier]\n"
        'environment_mode = "separate"\n'
        "[verifier.environment]\n"
        'network_mode = "no-network"\n'
        "[[steps]]\n"
        'id = "step-1"\n'
        'path = "steps/step-1"\n'
        'artifacts = ["/workspace/output/step1.txt"]\n'
        "min_reward = { reward = 1.0, checks_passed = 1 }\n"
        "[[steps]]\n"
        'id = "step-2"\n'
        'path = "steps/step-2"\n'
        'artifacts = ["/workspace/output/step2.txt"]\n',
    )
    _write(task / "environment" / "Dockerfile", f"FROM {PINNED_IMAGE}\nUSER agent\n")
    for idx in (1, 2):
        step = task / "steps" / f"step-{idx}"
        _write(step / "instruction.md", f"# Step {idx}\n")
        _write(
            step / "solution" / "solve.sh",
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'WS="${EVAL_WORKSPACE_DIR:-/workspace}"\n'
            'mkdir -p "$WS/output"\n'
            f'echo "${{SOLUTION:-1}}" > "$WS/output/step{idx}.txt"\n',
        )
        _write(step / "tests" / "Dockerfile", f"FROM {PINNED_IMAGE}\n")
        _write(
            step / "tests" / "test.sh",
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'WS="${EVAL_WORKSPACE_DIR:-/workspace}"\n'
            'LOGS="${EVAL_VERIFIER_LOGS_DIR:-/logs/verifier}"\n'
            'mkdir -p "$LOGS"\n'
            f'VAL="$(cat "$WS/output/step{idx}.txt")"\n'
            'if [ "$VAL" = "fail" ]; then\n'
            '  echo \'{"schema_version": 1, "reward": 0, "blocking_failures": 1, '
            '"checks_passed": 0, "checks_total": 1, "failures": ["forced"]}\' '
            '> "$LOGS/reward.json"\n'
            "else\n"
            '  echo \'{"schema_version": 1, "reward": 1, "blocking_failures": 0, '
            '"checks_passed": 1, "checks_total": 1, "failures": []}\' '
            '> "$LOGS/reward.json"\n'
            "fi\n",
        )
    return task


class TaskEvalsTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)

    def test_canonical_tasks_pass_lint(self) -> None:
        for task_dir in (COHORTS_TASK, HISTORY_TASK):
            with self.subTest(task=task_dir.name):
                report = lint_task(task_dir)
                self.assertTrue(report.ok, report.to_dict())
                self.assertEqual(report.issues, ())

    def test_lint_detects_missing_and_invalid_toml_and_schema_errors(self) -> None:
        empty = self.root / "empty"
        empty.mkdir()
        self.assertFalse(lint_task(empty).ok)

        bad_toml = self.root / "bad-toml"
        _write(bad_toml / "task.toml", "schema_version = [unterminated\n")
        report = lint_task(bad_toml)
        self.assertFalse(report.ok)
        self.assertEqual(report.issues[0].rule, "schema-version")

        task = _create_minimal_task(self.root)
        _write(
            task / "task.toml",
            (task / "task.toml")
            .read_text(encoding="utf-8")
            .replace("schema_version = 1", "schema_version = 2"),
        )
        rules = {issue.rule for issue in lint_task(task).issues}
        self.assertIn("schema-version", rules)

    def test_lint_enforces_all_security_and_boundary_rules(self) -> None:
        task = _create_minimal_task(self.root)
        _write(
            task / "task.toml",
            "schema_version = 1\n"
            'artifacts = ["/workspace/output", "/workspace/output/sub", '
            '"/logs/verifier/x", "../escape"]\n'
            "[environment]\n"
            'network_mode = "bridge"\n'
            "[environment.env]\n"
            'MODEL = "openai/gpt-4o:online"\n'
            "[agent]\n"
            'user = "root"\n'
            "[agent.env]\n"
            'PRESET = "@preset/fast"\n'
            "[verifier]\n"
            'environment_mode = "shared"\n',
        )
        _write(
            task / "environment" / "Dockerfile",
            "FROM python:3.11-slim\n"
            "COPY tests/ /workspace/tests/\n"
            'ADD ["solution/solve.sh", "/workspace/"]\n',
        )
        _write(task / "tests" / "Dockerfile", "RUN echo missing-from\n")
        _write(task / ".evalignore", "secret.txt\n")
        _write(task / "environment" / "bundle" / "helper.py", "print(1)\n")
        _write(task / "environment" / "deploy-receipt.json", "{}\n")
        _write(task / "environment" / "claude.md", "private\n")
        _write(
            task / "environment" / "promo.txt",
            "&amp;#91;Virtual Event&amp;#93; Register Now\n",
        )
        (task / "instruction.md").unlink()

        report = lint_task(task)
        rules = {issue.rule for issue in report.issues}
        expected_rules = {
            "required-files",
            "separate-verifier",
            "verifier-no-network",
            "non-root-agent",
            "pinned-base-image",
            "agent-image-test-leak",
            "artifact-hygiene",
            "evalignore-scope",
            "zero-price-route-safety",
            "public-artifact-boundary",
        }
        self.assertTrue(
            expected_rules.issubset(rules), f"Missing rules: {expected_rules - rules}"
        )
        self.assertFalse(lint_task(task, contract_path=self.root / "missing.json").ok)

    def test_lint_supports_multistage_dockerfiles_and_catches_bad_strategy(
        self,
    ) -> None:
        task = _create_minimal_task(self.root, multi_step=True)
        _write(
            task / "environment" / "Dockerfile",
            f"FROM --platform=linux/amd64 {PINNED_IMAGE} AS builder\n"
            "FROM builder\n"
            "FROM scratch\n"
            "RUN echo ok \\\n"
            "  && echo done\n",
        )
        self.assertTrue(lint_task(task).ok)

        _write(
            task / "task.toml",
            (task / "task.toml")
            .read_text(encoding="utf-8")
            .replace(
                'multi_step_reward_strategy = "mean"',
                'multi_step_reward_strategy = "bad"',
            ),
        )
        rules = {issue.rule for issue in lint_task(task).issues}
        self.assertIn("schema-version", rules)

    def test_evalignore_filtering_excludes_selftest_files(self) -> None:
        patterns = load_evalignore(COHORTS_TASK / "tests")
        self.assertIn("selftest_verifier.py", patterns)
        self.assertEqual(load_evalignore(self.root), [])

        dest = self.root / "copied-tests"
        copied = copy_filtered_tree(COHORTS_TASK / "tests", dest)
        self.assertIn("grade.py", copied)
        self.assertIn("test.sh", copied)
        self.assertNotIn("selftest_verifier.py", copied)
        self.assertFalse((dest / "selftest_verifier.py").exists())
        self.assertFalse((dest / ".evalignore").exists())

    def test_sanitized_artifact_transfer_filters_symlinks_fifos_and_setuid(
        self,
    ) -> None:
        agent_ws = self.root / "agent-ws"
        verifier_ws = self.root / "verifier-ws"
        out_dir = agent_ws / "output"
        out_dir.mkdir(parents=True)

        good = out_dir / "report.json"
        good.write_text('{"ok": true}\n', encoding="utf-8")
        os.chmod(good, 0o6755)

        secret = self.root / "outside-secret.txt"
        secret.write_text("do-not-leak", encoding="utf-8")
        (out_dir / "escape-link").symlink_to(secret)
        (out_dir / "internal-link").symlink_to("report.json")
        os.mkfifo(out_dir / "named-pipe")

        report = transfer_sanitized_artifacts(
            agent_ws,
            ["/workspace/output", "/workspace/missing-file.json"],
            verifier_ws,
        )
        self.assertIn("output/report.json", report.transferred_files)
        self.assertIn("output/report.json", report.manifest)
        self.assertFalse((verifier_ws / "output" / "escape-link").exists())
        self.assertFalse((verifier_ws / "output" / "named-pipe").exists())

        extracted_mode = stat.S_IMODE(
            os.lstat(verifier_ws / "output" / "report.json").st_mode
        )
        self.assertEqual(extracted_mode & (stat.S_ISUID | stat.S_ISGID), 0)
        reasons = {entry["reason"] for entry in report.skipped_entries}
        self.assertIn("symlink_outside_root", reasons)
        self.assertIn("special_file", reasons)
        self.assertIn("missing", reasons)
        self.assertEqual(len(report.sanitized_modes), 1)

        with self.assertRaises(ValueError):
            transfer_sanitized_artifacts(agent_ws, ["/workspace"], verifier_ws)
        with self.assertRaises(ValueError):
            transfer_sanitized_artifacts(agent_ws, ["../escape"], verifier_ws)

    def test_validate_reward_payload_enforces_schema_and_blocking_semantics(
        self,
    ) -> None:
        valid = validate_reward_payload(
            {
                "schema_version": 1,
                "reward": 1,
                "blocking_failures": 0,
                "checks_passed": 3,
                "checks_total": 3,
                "diagnostics": {"latency_ms": 12.5},
                "failures": [],
            }
        )
        self.assertEqual(valid["reward"], 1)

        invalid_payloads: list[object] = [
            "not-a-dict",
            {"schema_version": 2, "reward": 1, "blocking_failures": 0},
            {"schema_version": 1, "reward": 2, "blocking_failures": 0},
            {"schema_version": 1, "reward": 1, "blocking_failures": 1},
            {
                "schema_version": 1,
                "reward": 1,
                "blocking_failures": 0,
                "checks_passed": 5,
                "checks_total": 3,
            },
            {
                "schema_version": 1,
                "reward": 1,
                "blocking_failures": 0,
                "diagnostics": {"bad": float("nan")},
            },
        ]
        for payload in invalid_payloads:
            with self.subTest(payload=payload), self.assertRaises(ValueError):
                validate_reward_payload(payload)

    def test_oracle_and_regrade_on_exploitation_grounding_cohorts_both_solutions(
        self,
    ) -> None:
        for sol_id in ("1", "2"):
            with self.subTest(solution_id=sol_id):
                trial_dir = self.root / f"cohorts-sol-{sol_id}"
                result = run_oracle_trial(COHORTS_TASK, trial_dir, solution_id=sol_id)
                self.assertTrue(result.passed, result.to_dict())
                self.assertEqual(result.reward, 1.0)
                self.assertEqual(result.blocking_failures, 0)
                self.assertTrue((trial_dir / "result.json").is_file())
                self.assertTrue((trial_dir / "artifacts" / "manifest.json").is_file())

                with self.assertRaises(FileExistsError):
                    run_oracle_trial(COHORTS_TASK, trial_dir, solution_id=sol_id)

                regrade_dir = self.root / f"cohorts-regrade-{sol_id}"
                regraded = regrade_trial(COHORTS_TASK, trial_dir, regrade_dir)
                self.assertTrue(regraded.passed, regraded.to_dict())
                self.assertEqual(regraded.regraded_from, trial_dir.name)
                self.assertEqual(regraded.artifacts_manifest, result.artifacts_manifest)

        # Tampering with saved trial artifacts must be rejected during regrade.
        tampered = (
            self.root / "cohorts-sol-1" / "artifacts" / "output" / "cohort-review.json"
        )
        tampered.write_text('{"tampered": true}\n', encoding="utf-8")
        with self.assertRaises(ValueError):
            regrade_trial(
                COHORTS_TASK,
                self.root / "cohorts-sol-1",
                self.root / "cohorts-tampered-out",
            )

    def test_oracle_and_regrade_on_multi_day_cve_history_both_solutions(
        self,
    ) -> None:
        for sol_id in ("1", "2"):
            with self.subTest(solution_id=sol_id):
                trial_dir = self.root / f"history-sol-{sol_id}"
                result = run_oracle_trial(HISTORY_TASK, trial_dir, solution_id=sol_id)
                self.assertTrue(result.passed, result.to_dict())
                self.assertEqual(result.reward, 1.0)
                self.assertEqual(len(result.steps), 2)
                self.assertFalse(result.stopped_early)
                day1_sha_step1 = result.steps[0].artifacts_manifest[
                    "output/reports/2026-12-01.md"
                ]
                day1_sha_step2 = result.steps[1].artifacts_manifest[
                    "output/reports/2026-12-01.md"
                ]
                self.assertEqual(day1_sha_step1, day1_sha_step2)

                regrade_dir = self.root / f"history-regrade-{sol_id}"
                regraded = regrade_trial(HISTORY_TASK, trial_dir, regrade_dir)
                self.assertTrue(regraded.passed, regraded.to_dict())
                self.assertEqual(len(regraded.steps), 2)

    def test_multistep_early_stopping_and_mean_strategy(self) -> None:
        task = _create_minimal_task(self.root, multi_step=True)
        out_early = self.root / "early-stop"
        res_early = run_oracle_trial(task, out_early, solution_id="fail")
        self.assertTrue(res_early.stopped_early)
        self.assertEqual(len(res_early.steps), 1)
        self.assertEqual(res_early.reward, 0.0)
        self.assertFalse(res_early.passed)

        out_pass = self.root / "multi-pass"
        res_pass = run_oracle_trial(task, out_pass, solution_id="1")
        self.assertFalse(res_pass.stopped_early)
        self.assertEqual(len(res_pass.steps), 2)
        self.assertEqual(res_pass.reward, 1.0)
        self.assertTrue(res_pass.passed)

    def test_isolated_subprocesses_forward_loader_path_and_strip_secrets(
        self,
    ) -> None:
        task = _create_minimal_task(self.root, multi_step=True)
        existing_ld = os.environ.get("LD_LIBRARY_PATH", "")
        expected_ld = (
            f"{existing_ld}:/tmp/eval-loader-lib"
            if existing_ld
            else "/tmp/eval-loader-lib"
        )
        step1 = task / "steps" / "step-1"
        _write(
            step1 / "workdir" / "setup.sh",
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'WS="${EVAL_WORKSPACE_DIR:-/workspace}"\n'
            'mkdir -p "$WS/output"\n'
            'printf "ld=%s\\nsecret=%s\\nsysroot=%s\\n" '
            '"${LD_LIBRARY_PATH:-}" "${TEST_DUMMY_API_TOKEN+set}" '
            '"${SYSTEMROOT+set}" > "$WS/output/setup-env.txt"\n',
        )
        _write(
            step1 / "solution" / "solve.sh",
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'WS="${EVAL_WORKSPACE_DIR:-/workspace}"\n'
            'mkdir -p "$WS/output"\n'
            'printf "ld=%s\\nsecret=%s\\nsysroot=%s\\n" '
            '"${LD_LIBRARY_PATH:-}" "${TEST_DUMMY_API_TOKEN+set}" '
            '"${SYSTEMROOT+set}" > "$WS/output/step1.txt"\n'
            'cat "$WS/output/setup-env.txt" >> "$WS/output/step1.txt"\n',
        )
        _write(
            step1 / "tests" / "test.sh",
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            'LOGS="${EVAL_VERIFIER_LOGS_DIR:-/logs/verifier}"\n'
            'mkdir -p "$LOGS"\n'
            f'if [ "${{LD_LIBRARY_PATH:-}}" = "{expected_ld}" ] '
            '&& [ -z "${TEST_DUMMY_API_TOKEN+set}" ] '
            '&& [ -z "${SYSTEMROOT+set}" ]; then\n'
            '  echo \'{"schema_version": 1, "reward": 1, "blocking_failures": 0, '
            '"checks_passed": 1, "checks_total": 1, "failures": []}\' '
            '> "$LOGS/reward.json"\n'
            "else\n"
            '  echo \'{"schema_version": 1, "reward": 0, "blocking_failures": 1, '
            '"checks_passed": 0, "checks_total": 1, "failures": ["env_mismatch"]}\' '
            '> "$LOGS/reward.json"\n'
            "fi\n",
        )

        env_patch = {
            "LD_LIBRARY_PATH": expected_ld,
            "TEST_DUMMY_API_TOKEN": "dummy-secret-token",
            "SYSTEMROOT": "",
        }
        out_dir = self.root / "env-isolation-trial"
        with mock.patch.dict(os.environ, env_patch, clear=False):
            result = run_oracle_trial(task, out_dir, solution_id="1")

        self.assertTrue(result.passed, result.to_dict())
        recorded = (
            out_dir / "steps" / "step-1" / "artifacts" / "output" / "step1.txt"
        ).read_text(encoding="utf-8")
        expected_block = f"ld={expected_ld}\nsecret=\nsysroot=\n"
        self.assertEqual(recorded, expected_block * 2)

    def test_negative_control_verifier_selftests_all_pass(self) -> None:
        selftests = [
            COHORTS_TASK / "tests" / "selftest_verifier.py",
            HISTORY_TASK / "steps" / "step-1" / "tests" / "selftest_verifier.py",
            HISTORY_TASK / "steps" / "step-2" / "tests" / "selftest_verifier.py",
        ]
        for script in selftests:
            with self.subTest(script=script.relative_to(REPO_ROOT).as_posix()):
                proc = subprocess.run(
                    [sys.executable, "-B", str(script)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_cli_subcommands_lint_oracle_regrade(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            code = harness_main(["lint", str(COHORTS_TASK), "--json"])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(buf.getvalue())["ok"])

        oracle_out = self.root / "cli-oracle"
        buf_oracle = io.StringIO()
        with redirect_stdout(buf_oracle):
            code_oracle = harness_main(
                ["oracle", str(COHORTS_TASK), "--output", str(oracle_out), "--json"]
            )
        self.assertEqual(code_oracle, 0)
        self.assertTrue(json.loads(buf_oracle.getvalue())["passed"])

        regrade_out = self.root / "cli-regrade"
        buf_regrade = io.StringIO()
        with redirect_stdout(buf_regrade):
            code_regrade = harness_main(
                [
                    "regrade",
                    str(COHORTS_TASK),
                    "--trial",
                    str(oracle_out),
                    "--output",
                    str(regrade_out),
                ]
            )
        self.assertEqual(code_regrade, 0)
        self.assertIn("PASS: regraded", buf_regrade.getvalue())

    def test_pairwise_preference_rubric_alignment_and_offline_regrade(self) -> None:
        trial_a = self.root / "pair-sol-1"
        trial_b = self.root / "pair-sol-2"
        run_oracle_trial(COHORTS_TASK, trial_a, solution_id="1")
        run_oracle_trial(COHORTS_TASK, trial_b, solution_id="2")

        packet = prepare_pairwise_comparison(trial_a, trial_b, seed="seed-1")
        self.assertEqual(packet["schema_version"], 1)
        self.assertEqual(packet["task_name"], "exploitation-grounding-cohorts")
        self.assertEqual(packet["blocked_candidates"], [])
        reviewer_json = json.dumps(packet["reviewer_view"])
        self.assertNotIn("solution_id", reviewer_json)
        self.assertNotIn("pair-sol-1", reviewer_json)
        self.assertNotIn("pair-sol-2", reviewer_json)

        shown_left = packet["blind_mapping"]["shown_left"]
        choice_for_b = "right" if shown_left == "a" else "left"

        ledger = self.root / "preferences.jsonl"
        pref_b = record_pairwise_preference(
            ledger,
            packet,
            choice_for_b,
            rationale="Explicitly cites version_scope_id and source keys in rationale",
        )
        self.assertEqual(pref_b["winner"], "b")

        digest_a = packet["blind_mapping"]["trial_a_digest"]
        digest_b = packet["blind_mapping"]["trial_b_digest"]

        # Before minting the scope-citation criterion, both tie (unexplained tie).
        before = evaluate_rubric_alignment(
            [pref_b],
            {
                digest_a: {"blocking_clear": True, "cohorts_held": 1},
                digest_b: {"blocking_clear": True, "cohorts_held": 1},
            },
        )
        self.assertEqual(len(before["unexplained_ties"]), 1)

        # Offline regrade + distilled binary criterion resolves the tie.
        regrade_a = regrade_trial(COHORTS_TASK, trial_a, self.root / "regrade-pair-a")
        regrade_b = regrade_trial(COHORTS_TASK, trial_b, self.root / "regrade-pair-b")
        self.assertTrue(regrade_a.passed and regrade_b.passed)
        report_a = json.loads(
            (
                self.root
                / "regrade-pair-a"
                / "artifacts"
                / "output"
                / "grounding-report.json"
            ).read_text(encoding="utf-8")
        )
        report_b = json.loads(
            (
                self.root
                / "regrade-pair-b"
                / "artifacts"
                / "output"
                / "grounding-report.json"
            ).read_text(encoding="utf-8")
        )
        cites_scope_a = any(
            "version_scope_id=" in item["rationale"] for item in report_a["findings"]
        )
        cites_scope_b = any(
            "version_scope_id=" in item["rationale"] for item in report_b["findings"]
        )
        self.assertFalse(cites_scope_a)
        self.assertTrue(cites_scope_b)

        after = evaluate_rubric_alignment(
            [pref_b],
            {
                digest_a: {"blocking_clear": True, "cites_scope_id": cites_scope_a},
                digest_b: {"blocking_clear": True, "cites_scope_id": cites_scope_b},
            },
        )
        self.assertEqual(after["agreement_rate"], 1.0)
        self.assertEqual(after["reversal_rate"], 0.0)
        self.assertEqual(after["unexplained_ties"], [])

    def test_rubric_alignment_counts_reversals_ties_and_undecided_pairs(self) -> None:
        def pair(pair_id: str, winner: str, digest_b: str = "b") -> dict[str, str]:
            return {
                "pair_id": pair_id,
                "winner": winner,
                "trial_a_digest": "a",
                "trial_b_digest": digest_b,
            }

        scores = {
            "a": {"cites_scope": True},
            "b": {"cites_scope": False},
            "same-as-a": {"cites_scope": True},
        }
        undecided = [pair("tied", "tie"), pair("rejected", "both_reject")]

        mixed = evaluate_rubric_alignment(
            [
                pair("agrees-1", "a"),
                pair("agrees-2", "a"),
                pair("reverses", "b"),
                pair("unexplained", "a", "same-as-a"),
                *undecided,
            ],
            scores,
        )
        self.assertEqual(mixed["total_pairs"], 6)
        self.assertEqual(mixed["decisive_pairs"], 4)
        self.assertEqual((mixed["agreement_count"], mixed["reversal_count"]), (2, 1))
        self.assertEqual((mixed["agreement_rate"], mixed["reversal_rate"]), (0.5, 0.25))
        self.assertEqual(
            [tie["pair_id"] for tie in mixed["unexplained_ties"]], ["unexplained"]
        )

        # With no decided pair there is no rate to report, good or bad.
        none_decided = evaluate_rubric_alignment(undecided, scores)
        self.assertEqual(none_decided["decisive_pairs"], 0)
        self.assertIsNone(none_decided["agreement_rate"])
        self.assertIsNone(none_decided["reversal_rate"])

    def test_verdict_needs_full_reward_no_blocking_failure_and_every_step(self) -> None:
        minimum = "min_reward = { reward = 1.0, checks_passed = 1 }\n"
        # Each case breaks one condition: (failing step, blocking, config edits, expected).
        cases = {
            # The final step alone sets the reward, which can hide a step-one failure.
            "blocking": (
                "step-1",
                1,
                {'"mean"': '"final"', minimum: ""},
                (1.0, 1, False),
            ),
            "reward": ("step-2", 0, {'"mean"': '"final"'}, (0.0, 0, False)),
            "minimum": (
                None,
                0,
                {
                    'id = "step-2"\n': 'id = "step-2"\nmin_reward = { checks_passed = 2 }\n'
                },
                (1.0, 0, True),
            ),
        }
        for name, (failing_step, blocking, edits, expected) in cases.items():
            root = self.root / name
            task = _create_minimal_task(root, multi_step=True)
            config = (task / "task.toml").read_text(encoding="utf-8")
            for old, new in edits.items():
                self.assertIn(old, config)
                config = config.replace(old, new)
            _write(task / "task.toml", config)
            if failing_step is not None:
                step = task / "steps" / failing_step
                solve = (step / "solution" / "solve.sh").read_text(encoding="utf-8")
                _write(
                    step / "solution" / "solve.sh",
                    solve.replace("${SOLUTION:-1}", "fail"),
                )
                grader = (step / "tests" / "test.sh").read_text(encoding="utf-8")
                _write(
                    step / "tests" / "test.sh",
                    grader.replace(
                        '"blocking_failures": 1', f'"blocking_failures": {blocking}'
                    ),
                )

            for result in (
                run_oracle_trial(task, root / "trial"),
                regrade_trial(task, root / "trial", root / "regrade"),
            ):
                with self.subTest(case=name, regraded_from=result.regraded_from):
                    self.assertEqual(
                        (result.reward, result.blocking_failures, result.stopped_early),
                        expected,
                    )
                    self.assertFalse(result.passed)

    def test_assembly_fingerprint_and_single_lever_ablation_check(self) -> None:
        base_dir = self.root / "ablate-base"
        cand_single_dir = self.root / "ablate-single"
        cand_confounded_dir = self.root / "ablate-confounded"

        res_base = run_oracle_trial(COHORTS_TASK, base_dir, solution_id="1")
        self.assertEqual(len(res_base.verifier_sha256), 64)
        self.assertEqual(res_base.assembly["model_route"], "oracle:1")

        # Clean single-lever change: only model_route varies.
        run_oracle_trial(COHORTS_TASK, cand_single_dir, solution_id="2")
        single = compare_assembly_ablation(base_dir, cand_single_dir)
        self.assertEqual(single["varied_axes"], ["model_route"])
        self.assertFalse(single["confounded"])
        self.assertEqual(single["verifier_sha256"], res_base.verifier_sha256)
        self.assertEqual(single["deltas"]["reward"], 0.0)

        # Confounded change: context, tools, and model_route all vary.
        run_oracle_trial(
            COHORTS_TASK,
            cand_confounded_dir,
            solution_id="2",
            context_sha256="b" * 64,
            tools_sha256="c" * 64,
            model_route="candidate/model-b",
        )
        confounded = compare_assembly_ablation(base_dir, cand_confounded_dir)
        self.assertEqual(confounded["varied_axes"], ["context", "tools", "model_route"])
        self.assertTrue(confounded["confounded"])

        # Mismatched verifier_sha256 must be refused.
        mismatch_dir = self.root / "ablate-mismatch"
        shutil.copytree(cand_single_dir, mismatch_dir)
        mismatched = json.loads(
            (mismatch_dir / "result.json").read_text(encoding="utf-8")
        )
        mismatched["verifier_sha256"] = "0" * 64
        (mismatch_dir / "result.json").write_text(
            json.dumps(mismatched), encoding="utf-8"
        )
        with self.assertRaises(ValueError):
            compare_assembly_ablation(base_dir, mismatch_dir)

        buf_json = io.StringIO()
        with redirect_stdout(buf_json):
            self.assertEqual(
                harness_main(
                    ["ablation", str(base_dir), str(cand_single_dir), "--json"]
                ),
                0,
            )
        self.assertFalse(json.loads(buf_json.getvalue())["confounded"])


if __name__ == "__main__":
    unittest.main()
