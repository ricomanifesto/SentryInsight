#!/usr/bin/env bash
set -euo pipefail

WS="${EVAL_WORKSPACE_DIR:-/workspace}"
SOL_ID="${SOLUTION:-1}"

python3 - "$WS" "$SOL_ID" <<'PY'
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import sys
from urllib.parse import quote, urlsplit

ws = Path(sys.argv[1])
sol_id = sys.argv[2]

snapshot = json.loads(
    (ws / "bundle" / "advisory-snapshot.json").read_text(encoding="utf-8")
)
articles = snapshot["articles"]
min_probability = float(snapshot.get("min_probability", 0.95))

MAX_ANCHOR_BATCH_FREQUENCY = 4
CVE_RE = re.compile(r"\bCVE-\d{4}-\d{4,7}\b", re.IGNORECASE)
PHRASE_SPLIT_RE = re.compile(r"[\n\r,;:!?()\[\]{}\"“”'‘’—–/\\|]+|(?<!\d)\.(?!\d)")
PROPER_TOKEN_RE = re.compile(
    r"^(?:[A-Z][A-Za-z0-9]*(?:-[A-Za-z0-9]+)*|[a-z][a-z0-9]*[A-Z][A-Za-z0-9]*)$"
)
CAMEL_PRODUCT_RE = re.compile(r"^[A-Z][a-z]+[A-Z][A-Za-z0-9]{1,}$")
HYPHEN_PRODUCT_RE = re.compile(r"^[A-Z]{2,}-[A-Z0-9]{2,}$")
NON_PRODUCT_PREFIXES = frozenset(
    {
        "CVE",
        "CWE",
        "HTTP",
        "HTTPS",
        "TLS",
        "SSL",
        "SHA",
        "AES",
        "RSA",
        "RFC",
        "ISO",
        "NIST",
        "CISA",
        "CERT",
        "US",
        "UK",
        "EU",
        "ZERO",
    }
)
STOPWORDS = frozenset(
    {
        "security",
        "cyber",
        "cybersecurity",
        "vulnerability",
        "vulnerabilities",
        "flaw",
        "flaws",
        "bug",
        "bugs",
        "issue",
        "issues",
        "weakness",
        "weaknesses",
        "update",
        "updates",
        "updated",
        "upgrade",
        "patch",
        "patches",
        "patched",
        "patching",
        "fixed",
        "linux",
        "windows",
        "macos",
        "unix",
        "android",
        "ios",
        "cloud",
        "server",
        "servers",
        "system",
        "systems",
        "report",
        "reports",
        "reporting",
        "advisory",
        "advisories",
        "attack",
        "attacks",
        "attacker",
        "attackers",
        "exploit",
        "exploits",
        "exploitation",
        "exploited",
        "exploiting",
        "weaponized",
        "threat",
        "threats",
        "actor",
        "actors",
        "campaign",
        "campaigns",
        "malware",
        "ransomware",
        "phishing",
        "incident",
        "incidents",
        "breach",
        "breaches",
        "network",
        "networks",
        "software",
        "hardware",
        "device",
        "devices",
        "platform",
        "platforms",
        "product",
        "products",
        "service",
        "services",
        "application",
        "applications",
        "version",
        "versions",
        "release",
        "releases",
        "released",
        "build",
        "builds",
        "critical",
        "high",
        "medium",
        "low",
        "severe",
        "severity",
        "active",
        "actively",
        "zero-day",
        "0-day",
        "remote",
        "code",
        "execution",
        "bypass",
        "authentication",
        "authorization",
        "injection",
        "overflow",
        "disclosure",
        "denial",
        "privilege",
        "escalation",
        "affected",
        "unaffected",
        "vulnerable",
        "customers",
        "users",
        "administrators",
        "organizations",
        "researchers",
        "research",
        "vendors",
        "vendor",
        "notice",
        "alert",
        "warning",
        "bulletin",
        "roundup",
        "digest",
        "briefing",
        "newsletter",
        "weekly",
        "monthly",
        "daily",
        "quarterly",
        "annual",
        "news",
        "blog",
        "post",
        "article",
        "wire",
        "feed",
        "summary",
        "overview",
        "details",
        "background",
        "impact",
        "deployment",
        "configuration",
        "architecture",
        "hardening",
        "guidance",
        "guide",
        "manual",
        "inventory",
        "checklist",
        "review",
        "audit",
        "assessment",
        "analysis",
        "detection",
        "mitigation",
        "remediation",
        "telemetry",
        "indicators",
        "response",
        "defense",
        "defensive",
        "intelligence",
        "operations",
        "enterprise",
        "community",
        "public",
        "private",
        "internal",
        "external",
        "default",
        "standard",
        "general",
        "global",
        "new",
        "recent",
        "latest",
        "known",
        "unknown",
        "multiple",
        "several",
        "various",
        "other",
        "urgent",
        "important",
        "breaking",
        "today",
        "yesterday",
        "secure",
        "gateway",
        "firewall",
        "router",
        "proxy",
        "appliance",
        "portal",
        "console",
        "manager",
        "management",
        "controller",
        "engine",
        "agent",
        "client",
        "module",
        "plugin",
        "component",
        "framework",
        "library",
        "database",
        "storage",
        "backup",
        "cluster",
        "container",
        "endpoint",
        "identity",
        "directory",
        "protocol",
        "interface",
        "dashboard",
        "monitoring",
        "scanner",
        "center",
        "team",
        "group",
        "unit",
        "labs",
        "example",
        "fictional",
        "synthetic",
        "sample",
        "test",
        "cisa",
        "nist",
        "nvd",
        "cert",
        "mitre",
        "kev",
        "psirt",
        "csirt",
        "cve",
        "cwe",
        "http",
        "https",
        "ssl",
        "tls",
        "ssh",
        "dns",
        "tcp",
        "udp",
        "vpn",
        "api",
        "web",
        "data",
        "internet",
        "open",
        "source",
        "the",
        "this",
        "that",
        "these",
        "those",
        "and",
        "for",
        "with",
        "without",
        "from",
        "into",
        "over",
        "under",
        "after",
        "before",
        "during",
        "when",
        "while",
        "however",
        "according",
        "following",
        "published",
        "issued",
        "confirmed",
        "observed",
        "detected",
        "unconfirmed",
        "unverified",
        "in",
        "on",
        "at",
        "to",
        "of",
        "by",
        "as",
        "is",
        "are",
        "was",
        "were",
        "has",
        "have",
        "no",
        "not",
        "all",
        "any",
        "some",
        "many",
        "more",
        "most",
        "can",
        "may",
        "will",
        "should",
        "must",
    }
)
AFFIRMATIVE_RE = re.compile(
    r"\b(?:actively exploited|observed active exploitation|active exploitation)\b",
    re.IGNORECASE,
)
DENIAL_RE = re.compile(
    r"\b(?:not (?:yet |been )*(?:observed|detected|confirmed)|"
    r"no (?:known |confirmed )?(?:evidence|exploitation)|unconfirmed|unverified)\b",
    re.IGNORECASE,
)


def remove_dot_segments(path: str) -> str:
    output: list[str] = []
    trailing = path.endswith(("/.", "/.."))
    for segment in path.split("/"):
        low = segment.casefold()
        if low in {".", "%2e"}:
            continue
        if low in {"..", ".%2e", "%2e.", "%2e%2e"}:
            if output and output[-1]:
                output.pop()
            continue
        output.append(segment)
    normalized = "/".join(output)
    if trailing and not normalized.endswith("/"):
        normalized += "/"
    return normalized or "/"


def normalize_url(raw: str) -> str:
    parsed = urlsplit(raw.strip())
    scheme = parsed.scheme.casefold()
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if port and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        host = f"{host}:{port}"
    path = remove_dot_segments((parsed.path or "/").replace("\\", "/"))
    encoded_path = quote(path, safe="/%:@-._~!$&'()*+,;=")
    encoded_query = quote(parsed.query, safe="!$&'()*+,-./:;=?@_%~")
    raw_no_frag = raw.strip().split("#", maxsplit=1)[0]
    query = f"?{encoded_query}" if "?" in raw_no_frag else ""
    return f"{scheme}://{host}{encoded_path}{query}"


def url_identity(url: str) -> str:
    return hashlib.sha256(normalize_url(url).encode("utf-8")).hexdigest()[:12]


def source_key_for(url: str) -> str:
    return f"source-{url_identity(url)}"


def reporting_fragment_for(url: str) -> str:
    return f"#reporting-{url_identity(url)}"


def normalized_host(url: str) -> str:
    return (urlsplit(normalize_url(url)).hostname or "").lower().removeprefix("www.")


def extract_anchors(article: dict) -> tuple[frozenset[str], frozenset[str]]:
    text = f"{article.get('title', '')}\n{article.get('content', '')}"
    cves = frozenset(m.group(0).upper() for m in CVE_RE.finditer(text))
    anchors: set[str] = set()
    for segment in PHRASE_SPLIT_RE.split(text):
        run: list[str] = []
        for raw_token in segment.split():
            tok = raw_token.strip("`*_~<>").removesuffix("'s").removesuffix("’s")
            if (
                len(tok) >= 2
                and any(c.isalpha() for c in tok)
                and not CVE_RE.fullmatch(tok)
                and tok.casefold() not in STOPWORDS
                and PROPER_TOKEN_RE.fullmatch(tok)
            ):
                run.append(tok)
                if len(tok) >= 6 and CAMEL_PRODUCT_RE.fullmatch(tok):
                    anchors.add(tok.casefold())
                elif (
                    HYPHEN_PRODUCT_RE.fullmatch(tok)
                    and tok.split("-", 1)[0] not in NON_PRODUCT_PREFIXES
                ):
                    anchors.add(tok.casefold())
            else:
                if len(run) >= 2:
                    lows = [t.casefold() for t in run]
                    for size in (2, 3):
                        for i in range(max(0, len(lows) - size + 1)):
                            anchors.add(" ".join(lows[i : i + size]))
                run.clear()
        if len(run) >= 2:
            lows = [t.casefold() for t in run]
            for size in (2, 3):
                for i in range(max(0, len(lows) - size + 1)):
                    anchors.add(" ".join(lows[i : i + size]))
    return cves, frozenset(anchors)


# Step 1: Initial dispositions
initial_dispositions: list[str] = []
for art in articles:
    dec = art["initial_decision"]
    label = dec["label"]
    prob = float(dec["probability"])
    if label == "insufficient_evidence":
        initial_dispositions.append("insufficient_evidence_kept")
    elif prob < min_probability:
        initial_dispositions.append("uncertain_kept")
    elif label == "not_exploitation":
        initial_dispositions.append("accepted_irrelevant")
    else:
        initial_dispositions.append("accepted_relevant")

# Step 2: Order-independent co-mention rescue
seed_dispositions = {"accepted_relevant", "uncertain_kept", "insufficient_evidence_kept"}
seed_indices = [
    i for i, disp in enumerate(initial_dispositions) if disp in seed_dispositions
]
extracted = [extract_anchors(art) for art in articles]
seed_cves: set[str] = set()
for i in seed_indices:
    seed_cves.update(extracted[i][0])

anchor_freq: dict[str, int] = {}
for _cves, anchors in extracted:
    for anchor in anchors:
        anchor_freq[anchor] = anchor_freq.get(anchor, 0) + 1

eligible_anchors = {
    a for a, count in anchor_freq.items() if 2 <= count <= MAX_ANCHOR_BATCH_FREQUENCY
}
seed_entity_records = [
    (i, extracted[i][0], extracted[i][1] & eligible_anchors)
    for i in seed_indices
    if extracted[i][1] & eligible_anchors
]

final_dispositions = list(initial_dispositions)
rescue_basis: list[str | None] = [None] * len(articles)
rescued_target_cves: dict[int, set[str]] = {}
rescued_by_cve = 0
rescued_by_entity = 0

if seed_indices:
    for i, disp in enumerate(initial_dispositions):
        if disp != "accepted_irrelevant":
            continue
        art_cves, art_anchors = extracted[i]
        if art_cves and (art_cves & seed_cves):
            final_dispositions[i] = "co_mention_rescued"
            rescue_basis[i] = "cve"
            rescued_target_cves[i] = set(art_cves & seed_cves)
            rescued_by_cve += 1
            continue
        cand_anchors = art_anchors & eligible_anchors
        if not cand_anchors:
            continue
        matched_cves: set[str] = set()
        matched_any = False
        for _seed_idx, s_cves, s_anchors in seed_entity_records:
            if not (cand_anchors & s_anchors):
                continue
            if art_cves and s_cves and not (art_cves & s_cves):
                continue
            matched_any = True
            matched_cves.update(s_cves)
        if matched_any:
            final_dispositions[i] = "co_mention_rescued"
            rescue_basis[i] = "entity"
            rescued_target_cves[i] = matched_cves
            rescued_by_entity += 1

records = []
for pos, (art, disp, basis) in enumerate(
    zip(articles, final_dispositions, rescue_basis)
):
    records.append(
        {
            "position": pos,
            "id": art["id"],
            "url_sha256": hashlib.sha256(art["link"].strip().encode("utf-8")).hexdigest(),
            "initial_label": art["initial_decision"]["label"],
            "disposition": disp,
            "rescue_basis": basis,
        }
    )

kept_ids = [
    art["id"]
    for art, disp in zip(articles, final_dispositions)
    if disp != "accepted_irrelevant"
]
dropped_ids = [
    art["id"]
    for art, disp in zip(articles, final_dispositions)
    if disp == "accepted_irrelevant"
]
rescued_ids = [
    art["id"]
    for art, disp in zip(articles, final_dispositions)
    if disp == "co_mention_rescued"
]

triage_decisions = {
    "schema_version": 1,
    "snapshot_date": snapshot["snapshot_date"],
    "article_count": len(articles),
    "kept_count": len(kept_ids),
    "would_drop_count": len(dropped_ids),
    "rescued_co_mention_count": rescued_by_cve + rescued_by_entity,
    "rescued_by_cve_count": rescued_by_cve,
    "rescued_by_entity_count": rescued_by_entity,
    "kept_ids": kept_ids,
    "rescued_ids": rescued_ids,
    "dropped_ids": dropped_ids,
    "records": records,
}

# Step 3: Group kept articles by finding CVE and classify source stances
by_cve: dict[str, list[dict]] = {}
for i, (art, disp) in enumerate(zip(articles, final_dispositions)):
    if disp == "accepted_irrelevant":
        continue
    art_cves = set(extracted[i][0]) | rescued_target_cves.get(i, set())
    for cve in sorted(art_cves):
        by_cve.setdefault(cve, []).append(art)


def cluster_count(items: list[dict]) -> int:
    if not items:
        return 0
    parent = list(range(len(items)))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    for a in range(len(items)):
        for b in range(a + 1, len(items)):
            la, lb = items[a], items[b]
            same_host = la["host"] == lb["host"]
            direct_echo = la["url"] in lb["upstream"] or lb["url"] in la["upstream"]
            shared = bool(la["upstream"] & lb["upstream"])
            if same_host or direct_echo or shared:
                union(a, b)
    return len({find(i) for i in range(len(items))})


findings = []
for cve, group in sorted(by_cve.items()):
    evaluated = []
    affirmative_claims = []
    contradicting_claims = []
    for art in group:
        url = normalize_url(art["link"])
        skey = source_key_for(url)
        frag = reporting_fragment_for(url)
        host = normalized_host(url)
        upstream = {
            normalize_url(u)
            for u in art.get("source_links", [])
            if normalize_url(u) != url
        }
        has_aff = False
        sentences = [
            s.strip()
            for s in re.split(r"(?<=[.!?])\s+|\n+", art["content"])
            if s.strip()
        ]
        for sentence in sentences:
            if DENIAL_RE.search(sentence):
                contradicting_claims.append(
                    {
                        "source_key": skey,
                        "reporting_fragment": frag,
                        "publisher": art["publisher"],
                        "stance": "not_observed",
                        "quote": sentence,
                    }
                )
            elif AFFIRMATIVE_RE.search(sentence):
                has_aff = True
                affirmative_claims.append(
                    {
                        "source_key": skey,
                        "reporting_fragment": frag,
                        "publisher": art["publisher"],
                        "stance": "affirmative",
                        "quote": sentence,
                    }
                )
        evaluated.append(
            {
                "id": art["id"],
                "source_key": skey,
                "reporting_fragment": frag,
                "url": url,
                "host": host,
                "upstream": upstream,
                "has_affirmative": has_aff,
            }
        )

    evaluated.sort(key=lambda item: item["source_key"])
    upstream_counts: dict[str, int] = {}
    for item in evaluated:
        for u in item["upstream"]:
            upstream_counts[u] = upstream_counts.get(u, 0) + 1
    shared_upstream = sorted(u for u, count in upstream_counts.items() if count >= 2)

    aff_sources = [item for item in evaluated if item["has_affirmative"]]
    indep_count = cluster_count(aff_sources if aff_sources else evaluated)

    affirmative_claims.sort(key=lambda c: (c["reporting_fragment"], c["quote"]))
    contradicting_claims.sort(key=lambda c: (c["reporting_fragment"], c["quote"]))

    if affirmative_claims and contradicting_claims:
        stance_class = "conflicting_claims"
        exploitation_status = "unknown"
    elif (
        len({item["host"] for item in aff_sources}) >= 2
        and indep_count >= 2
    ):
        stance_class = "corroborated_independent"
        exploitation_status = "active"
    else:
        stance_class = "single_or_echo_source"
        exploitation_status = "active" if affirmative_claims else "unknown"

    entry = {
        "cve_id": cve,
        "exploitation_status": exploitation_status,
        "stance_classification": stance_class,
        "independent_source_count": indep_count,
        "distinct_publisher_hosts": sorted({item["host"] for item in evaluated}),
        "shared_upstream_urls": shared_upstream,
        "article_ids": sorted(item["id"] for item in evaluated),
        "source_keys": [item["source_key"] for item in evaluated],
        "reporting_fragments": [item["reporting_fragment"] for item in evaluated],
        "affirmative_claims": affirmative_claims,
        "contradicting_claims": contradicting_claims,
    }
    if sol_id == "2":
        entry["analyst_note"] = (
            f"Classified {cve} as {stance_class} with {indep_count} independent cluster(s)."
        )
    findings.append(entry)

out_dir = ws / "output"
out_dir.mkdir(parents=True, exist_ok=True)
(out_dir / "triage-decisions.json").write_text(
    json.dumps(triage_decisions, indent=2) + "\n", encoding="utf-8"
)
stance_analysis = {
    "schema_version": 1,
    "snapshot_date": snapshot["snapshot_date"],
    "findings": findings,
}
(out_dir / "stance-analysis.json").write_text(
    json.dumps(stance_analysis, indent=2) + "\n", encoding="utf-8"
)
PY
