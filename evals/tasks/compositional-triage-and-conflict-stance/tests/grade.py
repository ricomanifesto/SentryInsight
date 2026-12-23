#!/usr/bin/env python3
"""Offline verifier for the compositional-triage-and-conflict-stance task."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

EXPECTED_KEPT_IDS = [f"art-{index:02d}" for index in range(1, 13)]
EXPECTED_RESCUED_IDS = ["art-01", "art-03"]
EXPECTED_DROPPED_IDS = [f"art-{index:02d}" for index in range(13, 41)]
EXPECTED_RECORD_KEYS = frozenset(
    {
        "position",
        "id",
        "url_sha256",
        "initial_label",
        "disposition",
        "rescue_basis",
    }
)

# Complete frozen snapshot identity table (all 40 titles and URLs) so the
# isolated verifier checks zero text/URL leakage across every article.
SNAPSHOT_ARTICLES: tuple[tuple[str, str, str, str, str, str | None], ...] = (
    (
        "art-01",
        "Helios NetGate 6.4 Deployment Topology and Default Interface Exposure",
        "https://netgate-docs.example/guides/helios-netgate-6-4-topology",
        "not_exploitation",
        "co_mention_rescued",
        "cve",
    ),
    (
        "art-02",
        "Active Exploitation of Helios NetGate CVE-2026-51001 Against Edge Appliances",
        "https://edge-watch.example/alerts/helios-netgate-cve-2026-51001",
        "exploitation_relevant",
        "accepted_relevant",
        None,
    ),
    (
        "art-03",
        "Meridian EdgeProxy Cluster Configuration and Session Cache Architecture",
        "https://meridian-arch.example/docs/edgeproxy-session-cache",
        "not_exploitation",
        "co_mention_rescued",
        "entity",
    ),
    (
        "art-04",
        "Active Exploitation Telemetry Targets Meridian EdgeProxy Appliances",
        "https://sentinel-radar.example/telemetry/meridian-edgeproxy-51002",
        "exploitation_relevant",
        "accepted_relevant",
        None,
    ),
    (
        "art-05",
        "PulseVault Deserialization Flaw CVE-2026-52001 Exploited in Attacks",
        "https://cyberwire-daily.example/posts/pulsevault-52001",
        "exploitation_relevant",
        "accepted_relevant",
        None,
    ),
    (
        "art-06",
        "Attackers Target PulseVault CVE-2026-52001 After Advisory",
        "https://infosec-brief.example/news/pulsevault-52001",
        "exploitation_relevant",
        "accepted_relevant",
        None,
    ),
    (
        "art-07",
        "Urgent PulseVault Patch Follows CVE-2026-52001 Exploitation Report",
        "https://patchwatch-news.example/2026/pulsevault-52001",
        "exploitation_relevant",
        "accepted_relevant",
        None,
    ),
    (
        "art-08",
        "PulseVault Administrators Warned Over CVE-2026-52001 Attacks",
        "https://secops-journal.example/articles/pulsevault-52001",
        "exploitation_relevant",
        "accepted_relevant",
        None,
    ),
    (
        "art-09",
        "Northwind MDR Observes Active StratosQueue CVE-2026-53001 Exploitation",
        "https://northwind-mdr.example/telemetry/cve-2026-53001",
        "exploitation_relevant",
        "accepted_relevant",
        None,
    ),
    (
        "art-10",
        "Redwood IR Telemetry Confirms In-the-Wild CVE-2026-53001 Intrusions",
        "https://redwood-ir.example/research/cve-2026-53001",
        "exploitation_relevant",
        "accepted_relevant",
        None,
    ),
    (
        "art-11",
        "Cobalt Telemetry Detects Active Exploitation of BeaconSync CVE-2026-54001",
        "https://cobalt-telemetry.example/alerts/cve-2026-54001",
        "exploitation_relevant",
        "accepted_relevant",
        None,
    ),
    (
        "art-12",
        "BeaconSync Security Bulletin: CVE-2026-54001 Exploitation Not Observed",
        "https://beaconsync-vendor.example/psirt/advisory-54001",
        "exploitation_relevant",
        "accepted_relevant",
        None,
    ),
    (
        "art-13",
        "Monthly Linux Server Security Patch Update Advisory Report",
        "https://noise-wire.example/posts/noise-13",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-14",
        "Windows Cloud System Vulnerability Report and Patch Guidance",
        "https://noise-wire.example/posts/noise-14",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-15",
        "Cloud Security Advisory on Server Hardening and Patch Management",
        "https://noise-wire.example/posts/noise-15",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-16",
        "Enterprise Network Firewall Configuration and System Update Checklist",
        "https://noise-wire.example/posts/noise-16",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-17",
        "Linux System Maintenance Update and Server Monitoring Guide",
        "https://noise-wire.example/posts/noise-17",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-18",
        "Windows Server Backup Configuration and Security Review",
        "https://noise-wire.example/posts/noise-18",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-19",
        "Annual Cloud Attack Surface Report and Exploit Mitigation Overview",
        "https://noise-wire.example/posts/noise-19",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-20",
        "Container Security Update Strategy for Cloud Server Fleets",
        "https://noise-wire.example/posts/noise-20",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-21",
        "Vulnerability Management Report Metrics for Security Operations",
        "https://noise-wire.example/posts/noise-21",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-22",
        "Server Patch Automation and System Advisory Workflows",
        "https://noise-wire.example/posts/noise-22",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-23",
        "Threat Intelligence Report Template and Security Advisory Standards",
        "https://noise-wire.example/posts/noise-23",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-24",
        "Routine Gateway Firmware Update and System Patch Schedule",
        "https://noise-wire.example/posts/noise-24",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-25",
        "Apex Horizon Announces Annual Partner Certification Track",
        "https://noise-wire.example/posts/noise-25",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-26",
        "Apex Horizon Quarterly Financial Summary and Regional Expansion",
        "https://noise-wire.example/posts/noise-26",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-27",
        "Apex Horizon Opens New Engineering Office in Austin",
        "https://noise-wire.example/posts/noise-27",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-28",
        "Apex Horizon Publishes Developer Productivity Survey",
        "https://noise-wire.example/posts/noise-28",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-29",
        "Apex Horizon Hosts Community Documentation Sprint",
        "https://noise-wire.example/posts/noise-29",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-30",
        "SOC 2 Evidence Collection Checklist for Small Engineering Teams",
        "https://noise-wire.example/posts/noise-30",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-31",
        "Helios NetGate Fixes Minor UI XSS CVE-2026-59001 in Maintenance Release",
        "https://noise-wire.example/posts/noise-31",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-32",
        "Helios NetGate Resolves Local Log Formatting Issue CVE-2026-59002",
        "https://noise-wire.example/posts/noise-32",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-33",
        "Meridian EdgeProxy Patches Authenticated Audit Log Bug CVE-2026-59003",
        "https://noise-wire.example/posts/noise-33",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-34",
        "Meridian EdgeProxy Addresses Minor Header Warning CVE-2026-59004",
        "https://noise-wire.example/posts/noise-34",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-35",
        "Cybersecurity Hiring Trends Across Regional Operations Centers",
        "https://noise-wire.example/posts/noise-35",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-36",
        "Dark Mode Accessibility Contrast Ratios for Operational Consoles",
        "https://noise-wire.example/posts/noise-36",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-37",
        "Enterprise SaaS Renewal Budgets Hold Steady in Q4",
        "https://noise-wire.example/posts/noise-37",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-38",
        "Documentation Linter Adds Markdown Table Formatting Rule",
        "https://noise-wire.example/posts/noise-38",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-39",
        "Deterministic Build Caching Tips for Python Test Suites",
        "https://noise-wire.example/posts/noise-39",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
    (
        "art-40",
        "Scheduled Maintenance Window for Regional DNS Mirror",
        "https://noise-wire.example/posts/noise-40",
        "not_exploitation",
        "accepted_irrelevant",
        None,
    ),
)

FORBIDDEN_TEXT_MARKERS: tuple[str, ...] = tuple(
    value for _id, title, url, *_rest in SNAPSHOT_ARTICLES for value in (title, url)
)

EXPECTED_PRIMARY_UPSTREAM = "https://primary-advisory.example/bulletins/pv-2026-52001"
COBALT_URL = "https://cobalt-telemetry.example/alerts/cve-2026-54001"
BEACONSYNC_URL = "https://beaconsync-vendor.example/psirt/advisory-54001"
COBALT_QUOTE = (
    "CVE-2026-54001 is actively exploited in the wild against "
    "internet-facing BeaconSync nodes."
)
BEACONSYNC_QUOTE = (
    "BeaconSync PSIRT states CVE-2026-54001 exploitation has not been "
    "observed in customer environments."
)


def _exact_int(value: Any, expected: int) -> bool:
    return type(value) is int and value == expected


def _is_str_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(item, str) for item in value)


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _fragment(url: str) -> str:
    return "#reporting-" + _sha256_hex(url)[:12]


COBALT_FRAGMENT = _fragment(COBALT_URL)
BEACONSYNC_FRAGMENT = _fragment(BEACONSYNC_URL)


def _load_json(path: Path, failures: list[str], label: str) -> dict[str, Any] | None:
    if not path.is_file():
        failures.append(f"missing_artifact:{label}")
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        failures.append(f"invalid_json:{label}:{exc}")
        return None
    if not isinstance(data, dict):
        failures.append(f"non_object_json:{label}")
        return None
    return data


def _sorted_str_list(value: Any) -> list[str] | None:
    if not _is_str_list(value):
        return None
    return sorted(value)


def grade_workspace(workspace_dir: Path) -> dict[str, Any]:
    """Grade triage-decisions.json and stance-analysis.json with all-pass semantics."""
    failures: list[str] = []
    checks_total = 0
    checks_passed = 0

    def check(condition: bool, failure_code: str) -> None:
        nonlocal checks_total, checks_passed
        checks_total += 1
        if condition:
            checks_passed += 1
        else:
            failures.append(failure_code)

    triage_path = workspace_dir / "output" / "triage-decisions.json"
    stance_path = workspace_dir / "output" / "stance-analysis.json"

    triage = _load_json(triage_path, failures, "triage-decisions.json")
    stance = _load_json(stance_path, failures, "stance-analysis.json")

    if triage is not None:
        check(
            _exact_int(triage.get("schema_version"), 1),
            "triage_schema_version_invalid",
        )
        raw_triage = json.dumps(triage)
        check(
            not any(marker in raw_triage for marker in FORBIDDEN_TEXT_MARKERS),
            "triage_diagnostics_leaked_article_text",
        )
        check(
            _exact_int(triage.get("article_count"), 40)
            and _exact_int(triage.get("kept_count"), 12)
            and _exact_int(triage.get("would_drop_count"), 28)
            and _exact_int(triage.get("rescued_co_mention_count"), 2)
            and _exact_int(triage.get("rescued_by_cve_count"), 1)
            and _exact_int(triage.get("rescued_by_entity_count"), 1),
            "triage_counts_mismatch",
        )
        check(
            _is_str_list(triage.get("kept_ids"))
            and triage.get("kept_ids") == EXPECTED_KEPT_IDS,
            "kept_article_ids_mismatch",
        )
        check(
            _is_str_list(triage.get("rescued_ids"))
            and triage.get("rescued_ids") == EXPECTED_RESCUED_IDS,
            "rescued_article_ids_mismatch",
        )
        check(
            _is_str_list(triage.get("dropped_ids"))
            and triage.get("dropped_ids") == EXPECTED_DROPPED_IDS,
            "noise_articles_not_dropped",
        )
        raw_records = triage.get("records")
        records_ok = isinstance(raw_records, list) and len(raw_records) == len(
            SNAPSHOT_ARTICLES
        )
        check(records_ok, "triage_records_count_mismatch")
        records_schema_ok = records_ok
        by_id: dict[str, dict[Any, Any]] = {}
        if records_ok and isinstance(raw_records, list):
            for idx, (rec, expected) in enumerate(zip(raw_records, SNAPSHOT_ARTICLES)):
                exp_id, _title, exp_url, exp_label, exp_disp, exp_basis = expected
                if not isinstance(rec, dict) or set(rec) != EXPECTED_RECORD_KEYS:
                    records_schema_ok = False
                    break
                basis_val = rec.get("rescue_basis")
                basis_ok = (
                    basis_val is None
                    if exp_basis is None
                    else isinstance(basis_val, str) and basis_val == exp_basis
                )
                if (
                    not _exact_int(rec.get("position"), idx)
                    or rec.get("id") != exp_id
                    or rec.get("url_sha256") != _sha256_hex(exp_url)
                    or rec.get("initial_label") != exp_label
                    or rec.get("disposition") != exp_disp
                    or not basis_ok
                ):
                    records_schema_ok = False
                    break
                by_id[exp_id] = rec
        check(records_schema_ok, "triage_records_schema_or_values_mismatch")
        rec_01 = by_id.get("art-01", {})
        rec_03 = by_id.get("art-03", {})
        check(
            rec_01.get("disposition") == "co_mention_rescued"
            and rec_01.get("rescue_basis") == "cve",
            "cve_sibling_not_rescued",
        )
        check(
            rec_03.get("disposition") == "co_mention_rescued"
            and rec_03.get("rescue_basis") == "entity",
            "entity_sibling_not_rescued",
        )

    if stance is not None:
        check(
            _exact_int(stance.get("schema_version"), 1),
            "stance_schema_version_invalid",
        )
        raw_findings = stance.get("findings")
        findings = raw_findings if isinstance(raw_findings, list) else []
        by_cve: dict[str, dict[str, Any]] = {}
        for item in findings:
            if isinstance(item, dict) and isinstance(item.get("cve_id"), str):
                by_cve[item["cve_id"]] = item

        expected_cves = {
            "CVE-2026-51001",
            "CVE-2026-51002",
            "CVE-2026-52001",
            "CVE-2026-53001",
            "CVE-2026-54001",
        }
        check(set(by_cve) == expected_cves, "finding_cve_set_mismatch")

        # Rescued siblings must be attached to their target findings.
        f51001 = by_cve.get("CVE-2026-51001", {})
        check(
            _sorted_str_list(f51001.get("article_ids")) == ["art-01", "art-02"]
            and f51001.get("exploitation_status") == "active",
            "rescued_cve_sibling_missing_from_finding",
        )
        f51002 = by_cve.get("CVE-2026-51002", {})
        check(
            _sorted_str_list(f51002.get("article_ids")) == ["art-03", "art-04"]
            and f51002.get("exploitation_status") == "active",
            "rescued_entity_sibling_missing_from_finding",
        )

        # 4-blog source-echo cluster -> single_or_echo_source.
        f52001 = by_cve.get("CVE-2026-52001", {})
        check(
            f52001.get("stance_classification") == "single_or_echo_source"
            and _exact_int(f52001.get("independent_source_count"), 1)
            and _is_str_list(f52001.get("shared_upstream_urls"))
            and f52001.get("shared_upstream_urls") == [EXPECTED_PRIMARY_UPSTREAM]
            and _sorted_str_list(f52001.get("article_ids"))
            == ["art-05", "art-06", "art-07", "art-08"],
            "echo_cluster_misclassified",
        )

        # Genuine 2-MDR corroboration -> corroborated_independent.
        f53001 = by_cve.get("CVE-2026-53001", {})
        check(
            f53001.get("stance_classification") == "corroborated_independent"
            and _exact_int(f53001.get("independent_source_count"), 2)
            and _is_str_list(f53001.get("shared_upstream_urls"))
            and f53001.get("shared_upstream_urls") == []
            and f53001.get("exploitation_status") == "active"
            and _sorted_str_list(f53001.get("article_ids")) == ["art-09", "art-10"],
            "independent_corroboration_misclassified",
        )

        # Conflicting vendor denial vs telemetry confirmation -> conflicting_claims
        # with both verbatim quotes and #reporting-<12-hex> fragments preserved.
        f54001 = by_cve.get("CVE-2026-54001", {})
        aff_claims = f54001.get("affirmative_claims")
        con_claims = f54001.get("contradicting_claims")
        aff_list = aff_claims if isinstance(aff_claims, list) else []
        con_list = con_claims if isinstance(con_claims, list) else []
        has_cobalt = any(
            isinstance(item, dict)
            and item.get("reporting_fragment") == COBALT_FRAGMENT
            and item.get("quote") == COBALT_QUOTE
            for item in aff_list
        )
        has_beaconsync = any(
            isinstance(item, dict)
            and item.get("reporting_fragment") == BEACONSYNC_FRAGMENT
            and item.get("quote") == BEACONSYNC_QUOTE
            for item in con_list
        )
        check(
            f54001.get("stance_classification") == "conflicting_claims"
            and f54001.get("exploitation_status") == "unknown"
            and has_cobalt
            and has_beaconsync,
            "conflicting_claims_quotes_or_fragments_mismatch",
        )

    blocking_failures = len(failures)
    reward = 1 if blocking_failures == 0 else 0
    return {
        "schema_version": 1,
        "reward": reward,
        "blocking_failures": blocking_failures,
        "checks_passed": checks_passed,
        "checks_total": checks_total,
        "failures": failures,
    }


def main() -> int:
    workspace = Path(os.environ.get("EVAL_WORKSPACE_DIR", "/workspace"))
    logs_dir = Path(os.environ.get("EVAL_VERIFIER_LOGS_DIR", "/logs/verifier"))
    logs_dir.mkdir(parents=True, exist_ok=True)
    result = grade_workspace(workspace)
    (logs_dir / "reward.json").write_text(
        json.dumps(result, indent=2) + "\n", encoding="utf-8"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
