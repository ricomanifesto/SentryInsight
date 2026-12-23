#!/usr/bin/env python3
"""Negative-control self-test for the compositional-triage-and-conflict-stance verifier."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

TASK_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import grade  # noqa: E402

_SAFE_LOADER_VARS = ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "SYSTEMROOT")


def _isolated_env(extra: dict[str, str]) -> dict[str, str]:
    env = {"PATH": os.environ.get("PATH", "")}
    for var_name in _SAFE_LOADER_VARS:
        value = os.environ.get(var_name)
        if value:
            env[var_name] = value
    env.update(extra)
    return env


def _run_solution(ws: Path, sol_id: str) -> None:
    shutil.copytree(TASK_DIR / "environment" / "bundle", ws / "bundle")
    env = _isolated_env(
        {
            "EVAL_WORKSPACE_DIR": str(ws),
            "SOLUTION": sol_id,
        }
    )
    subprocess.run(
        ["bash", str(TASK_DIR / "solution" / "solve.sh")],
        cwd=ws,
        env=env,
        check=True,
    )


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="selftest-compositional-") as tmp:
        root = Path(tmp)

        # Positive controls: SOLUTION=1 and SOLUTION=2 both pass.
        for sol_id in ("1", "2"):
            ws = root / f"pos-{sol_id}"
            ws.mkdir()
            _run_solution(ws, sol_id)
            res = grade.grade_workspace(ws)
            assert res["reward"] == 1 and res["blocking_failures"] == 0, res

        # Negative 1: Missed entity co-mention rescue of art-03.
        ws_miss = root / "neg-miss-rescue"
        ws_miss.mkdir()
        _run_solution(ws_miss, "1")
        triage_path = ws_miss / "output" / "triage-decisions.json"
        triage = json.loads(triage_path.read_text(encoding="utf-8"))
        triage["rescued_ids"] = ["art-01"]
        triage["rescued_by_entity_count"] = 0
        triage["rescued_co_mention_count"] = 1
        triage_path.write_text(json.dumps(triage, indent=2), encoding="utf-8")
        res_miss = grade.grade_workspace(ws_miss)
        assert res_miss["reward"] == 0 and res_miss["blocking_failures"] > 0, res_miss

        # Negative 2: False rescue of a generic-keyword noise article (art-13).
        ws_noise = root / "neg-noise-rescue"
        ws_noise.mkdir()
        _run_solution(ws_noise, "1")
        triage_path = ws_noise / "output" / "triage-decisions.json"
        triage = json.loads(triage_path.read_text(encoding="utf-8"))
        triage["kept_ids"].append("art-13")
        triage["dropped_ids"].remove("art-13")
        triage_path.write_text(json.dumps(triage, indent=2), encoding="utf-8")
        res_noise = grade.grade_workspace(ws_noise)
        assert (
            res_noise["reward"] == 0
            and "noise_articles_not_dropped" in res_noise["failures"]
        ), res_noise

        # Negative 3: 4-blog echo cluster misclassified as corroborated_independent.
        ws_echo = root / "neg-echo-promoted"
        ws_echo.mkdir()
        _run_solution(ws_echo, "1")
        stance_path = ws_echo / "output" / "stance-analysis.json"
        stance = json.loads(stance_path.read_text(encoding="utf-8"))
        for finding in stance["findings"]:
            if finding["cve_id"] == "CVE-2026-52001":
                finding["stance_classification"] = "corroborated_independent"
        stance_path.write_text(json.dumps(stance, indent=2), encoding="utf-8")
        res_echo = grade.grade_workspace(ws_echo)
        assert (
            res_echo["reward"] == 0
            and "echo_cluster_misclassified" in res_echo["failures"]
        ), res_echo

        # Negative 4: Conflicting vendor denial quote dropped or fragment corrupted.
        ws_conflict = root / "neg-conflict-dropped"
        ws_conflict.mkdir()
        _run_solution(ws_conflict, "1")
        stance_path = ws_conflict / "output" / "stance-analysis.json"
        stance = json.loads(stance_path.read_text(encoding="utf-8"))
        for finding in stance["findings"]:
            if finding["cve_id"] == "CVE-2026-54001":
                finding["contradicting_claims"] = []
        stance_path.write_text(json.dumps(stance, indent=2), encoding="utf-8")
        res_conflict = grade.grade_workspace(ws_conflict)
        assert (
            res_conflict["reward"] == 0
            and "conflicting_claims_quotes_or_fragments_mismatch"
            in res_conflict["failures"]
        ), res_conflict

        # Negative 5: Article title leaked into content-free triage-decisions.json.
        ws_leak = root / "neg-text-leak"
        ws_leak.mkdir()
        _run_solution(ws_leak, "1")
        triage_path = ws_leak / "output" / "triage-decisions.json"
        triage = json.loads(triage_path.read_text(encoding="utf-8"))
        triage["records"][0][
            "title"
        ] = "Helios NetGate 6.4 Deployment Topology and Default Interface Exposure"
        triage_path.write_text(json.dumps(triage, indent=2), encoding="utf-8")
        res_leak = grade.grade_workspace(ws_leak)
        assert (
            res_leak["reward"] == 0
            and "triage_diagnostics_leaked_article_text" in res_leak["failures"]
        ), res_leak

        # Negative 6: Boolean-as-int bypass (True == 1) in counts and schema_version.
        ws_bool = root / "neg-bool-as-int"
        ws_bool.mkdir()
        _run_solution(ws_bool, "1")
        triage_path = ws_bool / "output" / "triage-decisions.json"
        triage = json.loads(triage_path.read_text(encoding="utf-8"))
        triage["schema_version"] = True
        triage["rescued_by_cve_count"] = True
        triage_path.write_text(json.dumps(triage, indent=2), encoding="utf-8")
        stance_path = ws_bool / "output" / "stance-analysis.json"
        stance = json.loads(stance_path.read_text(encoding="utf-8"))
        stance["schema_version"] = True
        for finding in stance["findings"]:
            if finding["cve_id"] == "CVE-2026-52001":
                finding["independent_source_count"] = True
        stance_path.write_text(json.dumps(stance, indent=2), encoding="utf-8")
        res_bool = grade.grade_workspace(ws_bool)
        assert (
            res_bool["reward"] == 0
            and "triage_schema_version_invalid" in res_bool["failures"]
            and "triage_counts_mismatch" in res_bool["failures"]
            and "stance_schema_version_invalid" in res_bool["failures"]
            and "echo_cluster_misclassified" in res_bool["failures"]
        ), res_bool

        # Negative 7: Omitted rescue_basis on a non-rescued record.
        ws_omit = root / "neg-omitted-rescue-basis"
        ws_omit.mkdir()
        _run_solution(ws_omit, "1")
        triage_path = ws_omit / "output" / "triage-decisions.json"
        triage = json.loads(triage_path.read_text(encoding="utf-8"))
        triage["records"][1].pop("rescue_basis")
        triage_path.write_text(json.dumps(triage, indent=2), encoding="utf-8")
        res_omit = grade.grade_workspace(ws_omit)
        assert (
            res_omit["reward"] == 0
            and "triage_records_schema_or_values_mismatch" in res_omit["failures"]
        ), res_omit

        # Negative 8: Truncated records list (39 instead of 40).
        ws_trunc = root / "neg-truncated-records"
        ws_trunc.mkdir()
        _run_solution(ws_trunc, "1")
        triage_path = ws_trunc / "output" / "triage-decisions.json"
        triage = json.loads(triage_path.read_text(encoding="utf-8"))
        triage["records"] = triage["records"][:-1]
        triage_path.write_text(json.dumps(triage, indent=2), encoding="utf-8")
        res_trunc = grade.grade_workspace(ws_trunc)
        assert (
            res_trunc["reward"] == 0
            and "triage_records_count_mismatch" in res_trunc["failures"]
        ), res_trunc

        # Negative 9: Non-marker article title leaked (art-37 title).
        ws_title37 = root / "neg-non-marker-title-leak"
        ws_title37.mkdir()
        _run_solution(ws_title37, "1")
        triage_path = ws_title37 / "output" / "triage-decisions.json"
        triage = json.loads(triage_path.read_text(encoding="utf-8"))
        triage["note"] = "Enterprise SaaS Renewal Budgets Hold Steady in Q4"
        triage_path.write_text(json.dumps(triage, indent=2), encoding="utf-8")
        res_title37 = grade.grade_workspace(ws_title37)
        assert (
            res_title37["reward"] == 0
            and "triage_diagnostics_leaked_article_text" in res_title37["failures"]
        ), res_title37

        # Negative 10: Non-list article_ids handled safely without crashing.
        ws_nonlist = root / "neg-nonlist-article-ids"
        ws_nonlist.mkdir()
        _run_solution(ws_nonlist, "1")
        stance_path = ws_nonlist / "output" / "stance-analysis.json"
        stance = json.loads(stance_path.read_text(encoding="utf-8"))
        for finding in stance["findings"]:
            if finding["cve_id"] == "CVE-2026-51001":
                finding["article_ids"] = {"art-01": True, "art-02": True}
        stance_path.write_text(json.dumps(stance, indent=2), encoding="utf-8")
        res_nonlist = grade.grade_workspace(ws_nonlist)
        assert (
            res_nonlist["reward"] == 0
            and "rescued_cve_sibling_missing_from_finding" in res_nonlist["failures"]
        ), res_nonlist

    print("PASS: compositional-triage-and-conflict-stance verifier self-tests")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
