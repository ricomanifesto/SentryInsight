#!/usr/bin/env python3
"""Zero-dependency version-1 evaluation task harness.

Implements static task linting, sanitized artifact handoff, deterministic
single-step and multi-step oracle execution, offline trial regrading, and
single-source trial error classification using only the Python 3.11+ standard
library.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import fnmatch
import hashlib
import html
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import tomllib
from typing import Any, TypeGuard

TASK_SCHEMA_VERSION = 1
REWARD_SCHEMA_VERSION = 1
DEFAULT_CONTAINER_WORKSPACE = "/workspace"
DEFAULT_CONTAINER_TESTS = "/tests"
DEFAULT_CONTAINER_VERIFIER_LOGS = "/logs/verifier"

NEGATIVE_FIXTURE_ALLOW_MARKER = "eval-lint: allow-negative-fixture"
FORBIDDEN_MODEL_ROUTE_TOKENS = (":online", "@preset/")
RESERVED_LOG_PREFIXES = ("/logs/agent", "/logs/verifier")
SAFE_SUBPROCESS_ENV_VARS: tuple[str, ...] = (
    "LD_LIBRARY_PATH",
    "DYLD_LIBRARY_PATH",
    "SYSTEMROOT",
)
PINNED_IMAGE_RE = re.compile(r"@sha256:[0-9a-f]{64}$")
HTML_TAG_RE = re.compile(r"<[^>]+>")


@dataclass(frozen=True)
class LintIssue:
    """Single lint violation found in an evaluation task package."""

    rule: str
    path: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {
            "rule": self.rule,
            "path": self.path,
            "message": self.message,
        }


@dataclass(frozen=True)
class LintReport:
    """Result of statically linting an evaluation task directory."""

    task_dir: str
    ok: bool
    issues: tuple[LintIssue, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_dir": self.task_dir,
            "ok": self.ok,
            "issues": [issue.to_dict() for issue in self.issues],
        }


@dataclass(frozen=True)
class SanitizationReport:
    """Audit record for sanitized artifact transfer into a verifier workspace."""

    transferred_files: tuple[str, ...]
    skipped_entries: tuple[dict[str, str], ...]
    sanitized_modes: tuple[dict[str, str], ...]
    manifest: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "transferred_files": list(self.transferred_files),
            "skipped_entries": [dict(item) for item in self.skipped_entries],
            "sanitized_modes": [dict(item) for item in self.sanitized_modes],
            "manifest": dict(self.manifest),
        }


@dataclass(frozen=True)
class ErrorClassification:
    """Single-source policy classification for a trial failure exception."""

    error_type: str
    should_retry: bool
    should_grade: bool
    has_valid_reward: bool
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_type": self.error_type,
            "should_retry": self.should_retry,
            "should_grade": self.should_grade,
            "has_valid_reward": self.has_valid_reward,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class StepOutcome:
    """Verification outcome for a single step in an evaluation trial."""

    step_id: str
    agent_exit_code: int
    verifier_exit_code: int
    reward: dict[str, Any]
    artifacts_manifest: dict[str, str]
    skipped_entries: tuple[dict[str, str], ...]
    sanitized_modes: tuple[dict[str, str], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_id": self.step_id,
            "agent_exit_code": self.agent_exit_code,
            "verifier_exit_code": self.verifier_exit_code,
            "reward": dict(self.reward),
            "artifacts_manifest": dict(self.artifacts_manifest),
            "skipped_entries": [dict(item) for item in self.skipped_entries],
            "sanitized_modes": [dict(item) for item in self.sanitized_modes],
        }


@dataclass(frozen=True)
class TrialResult:
    """Complete record of an oracle or regraded evaluation trial."""

    schema_version: int
    task_name: str
    solution_id: str
    strategy: str
    reward: float
    passed: bool
    blocking_failures: int
    steps: tuple[StepOutcome, ...]
    stopped_early: bool
    stop_reason: str | None
    artifacts_manifest: dict[str, str]
    assembly: dict[str, str]
    verifier_sha256: str
    regraded_from: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": self.schema_version,
            "task_name": self.task_name,
            "solution_id": self.solution_id,
            "strategy": self.strategy,
            "reward": self.reward,
            "passed": self.passed,
            "blocking_failures": self.blocking_failures,
            "steps": [step.to_dict() for step in self.steps],
            "stopped_early": self.stopped_early,
            "stop_reason": self.stop_reason,
            "artifacts_manifest": dict(self.artifacts_manifest),
            "assembly": dict(self.assembly),
            "verifier_sha256": self.verifier_sha256,
        }
        if self.regraded_from is not None:
            payload["regraded_from"] = self.regraded_from
        return payload


@dataclass(frozen=True)
class _StepSpec:
    step_id: str
    base_dir: Path
    instruction_path: Path
    solution_dir: Path
    solve_script: Path
    tests_dir: Path
    tests_dockerfile: Path
    test_script: Path
    setup_script: Path | None
    artifacts: tuple[str, ...]
    min_reward: float | dict[str, float] | None


ERROR_POLICY: Mapping[str, ErrorClassification] = {
    "ApiRateLimitError": ErrorClassification(
        error_type="ApiRateLimitError",
        should_retry=True,
        should_grade=False,
        has_valid_reward=False,
        reason="transient_provider_rate_limit",
    ),
    "ServiceUnavailableError": ErrorClassification(
        error_type="ServiceUnavailableError",
        should_retry=True,
        should_grade=False,
        has_valid_reward=False,
        reason="transient_provider_unavailable",
    ),
    "SandboxBuildFailedError": ErrorClassification(
        error_type="SandboxBuildFailedError",
        should_retry=True,
        should_grade=False,
        has_valid_reward=False,
        reason="transient_sandbox_build_failure",
    ),
    "AgentTimeoutError": ErrorClassification(
        error_type="AgentTimeoutError",
        should_retry=False,
        should_grade=True,
        has_valid_reward=True,
        reason="agent_budget_exhausted",
    ),
    "ContextLengthExceededError": ErrorClassification(
        error_type="ContextLengthExceededError",
        should_retry=False,
        should_grade=True,
        has_valid_reward=True,
        reason="agent_context_limit_exceeded",
    ),
    "NonZeroAgentExitCodeError": ErrorClassification(
        error_type="NonZeroAgentExitCodeError",
        should_retry=False,
        should_grade=True,
        has_valid_reward=True,
        reason="agent_exited_nonzero",
    ),
}


def classify_trial_error(error: str | BaseException) -> ErrorClassification:
    """Classify a trial exception name or instance using the single-source policy."""
    error_name = error if isinstance(error, str) else type(error).__name__
    if error_name in ERROR_POLICY:
        return ERROR_POLICY[error_name]
    return ErrorClassification(
        error_type=error_name,
        should_retry=False,
        should_grade=False,
        has_valid_reward=False,
        reason="unclassified_error",
    )


def summarize_trials(trials: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """Aggregate trial outcomes while excluding invalid-reward trials from mean."""
    valid_rewards: list[float] = []
    passed_valid = 0
    invalid_trials = 0
    retryable_trials = 0
    error_counts: dict[str, int] = {}

    for trial in trials:
        error_type = trial.get("error_type")
        if isinstance(error_type, str) and error_type:
            classification = classify_trial_error(error_type)
            error_counts[error_type] = error_counts.get(error_type, 0) + 1
            if classification.should_retry:
                retryable_trials += 1
            default_valid = classification.has_valid_reward
        else:
            default_valid = True

        reward_valid = bool(trial.get("reward_valid", default_valid))
        if not reward_valid:
            invalid_trials += 1
            continue

        raw_reward = trial.get("reward")
        if not _is_finite_number(raw_reward):
            invalid_trials += 1
            continue

        reward_value = float(raw_reward)
        valid_rewards.append(reward_value)
        if bool(trial.get("passed", reward_value >= 1.0)):
            passed_valid += 1

    valid_trials = len(valid_rewards)
    return {
        "planned_trials": len(trials),
        "valid_trials": valid_trials,
        "invalid_trials": invalid_trials,
        "retryable_trials": retryable_trials,
        "mean_reward": (
            round(sum(valid_rewards) / valid_trials, 6) if valid_trials else None
        ),
        "pass_rate": round(passed_valid / valid_trials, 6) if valid_trials else None,
        "error_counts": dict(sorted(error_counts.items())),
    }


def _is_int(value: Any) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> TypeGuard[int | float]:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _default_contract_path() -> Path:
    return (
        Path(__file__).resolve().parents[1]
        / "contracts"
        / "portfolio-primitives-v1.json"
    )


def _normalize_artifact_path(raw: str) -> str | None:
    stripped = raw.strip()
    if not stripped or "\\" in stripped or "\0" in stripped:
        return None
    normalized = stripped if stripped.startswith("/") else f"/{stripped}"
    parts = [part for part in normalized.split("/") if part]
    if not parts or any(part in {".", ".."} for part in parts):
        return None
    return "/" + "/".join(parts)


def _paths_overlap(left: str, right: str) -> bool:
    return left == right or left.startswith(f"{right}/") or right.startswith(f"{left}/")


def _extract_artifact_specs(table: Mapping[Any, Any]) -> list[str]:
    raw = table.get("artifacts")
    if not isinstance(raw, list):
        return []
    result: list[str] = []
    for entry in raw:
        if isinstance(entry, str):
            result.append(entry)
        elif isinstance(entry, dict) and isinstance(entry.get("destination"), str):
            result.append(entry["destination"])
        elif isinstance(entry, dict) and isinstance(entry.get("source"), str):
            result.append(entry["source"])
    return result


def _parse_dockerfile_instructions(dockerfile: Path) -> list[tuple[str, str]]:
    lines = dockerfile.read_text(encoding="utf-8").splitlines()
    instructions: list[tuple[str, str]] = []
    buffer = ""
    for raw_line in lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.endswith("\\"):
            buffer += stripped[:-1] + " "
            continue
        full_line = (buffer + stripped).strip()
        buffer = ""
        parts = full_line.split(None, 1)
        if len(parts) == 2:
            instructions.append((parts[0].upper(), parts[1].strip()))
    if buffer.strip():
        parts = buffer.strip().split(None, 1)
        if len(parts) == 2:
            instructions.append((parts[0].upper(), parts[1].strip()))
    return instructions


def _check_pinned_base_images(
    task_dir: Path, dockerfiles: Sequence[Path], issues: list[LintIssue]
) -> None:
    for dockerfile in dockerfiles:
        if not dockerfile.is_file():
            continue
        rel = dockerfile.relative_to(task_dir).as_posix()
        from_count = 0
        stages: set[str] = set()
        for keyword, rest in _parse_dockerfile_instructions(dockerfile):
            if keyword != "FROM":
                continue
            from_count += 1
            tokens = rest.split()
            while tokens and tokens[0].startswith("--"):
                tokens.pop(0)
            if not tokens:
                issues.append(
                    LintIssue("pinned-base-image", rel, "Malformed FROM instruction")
                )
                continue
            image = tokens[0]
            if len(tokens) >= 3 and tokens[1].upper() == "AS":
                stages.add(tokens[2])
            if image.lower() == "scratch" or image in stages:
                continue
            if not PINNED_IMAGE_RE.search(image):
                issues.append(
                    LintIssue(
                        "pinned-base-image",
                        rel,
                        f"Base image {image!r} must pin @sha256:<64-hex>",
                    )
                )
        if from_count == 0:
            issues.append(
                LintIssue(
                    "pinned-base-image", rel, "Dockerfile has no FROM instruction"
                )
            )


def _extract_copy_sources(rest: str) -> list[str]:
    if rest.startswith("["):
        try:
            parsed = json.loads(rest)
        except json.JSONDecodeError:
            return []
        if isinstance(parsed, list) and len(parsed) >= 2:
            return [str(item) for item in parsed[:-1]]
        return []
    tokens = shlex.split(rest)
    non_flags = [tok for tok in tokens if not tok.startswith("--")]
    return non_flags[:-1] if len(non_flags) >= 2 else []


def _check_agent_image_test_leak(
    task_dir: Path, env_dockerfiles: Sequence[Path], issues: list[LintIssue]
) -> None:
    for dockerfile in env_dockerfiles:
        if not dockerfile.is_file():
            continue
        rel = dockerfile.relative_to(task_dir).as_posix()
        for keyword, rest in _parse_dockerfile_instructions(dockerfile):
            if keyword not in {"COPY", "ADD"}:
                continue
            for source in _extract_copy_sources(rest):
                cleaned = source.strip().lstrip("./").lstrip("/")
                first_segment = cleaned.split("/", 1)[0]
                if (
                    first_segment in {"tests", "solution"}
                    or "/tests" in source
                    or "/solution" in source
                    or ".." in PurePosixPath(source).parts
                ):
                    issues.append(
                        LintIssue(
                            "agent-image-test-leak",
                            rel,
                            f"{keyword} source {source!r} leaks verifier or solution files",
                        )
                    )


def _check_verifier_security(
    config: Mapping[str, Any], issues: list[LintIssue]
) -> None:
    verifier = config.get("verifier")
    verifier_dict = verifier if isinstance(verifier, dict) else {}
    verifier_env = verifier_dict.get("environment")
    verifier_env_dict = verifier_env if isinstance(verifier_env, dict) else {}
    raw_env = config.get("environment")
    env_dict: dict[str, Any] = raw_env if isinstance(raw_env, dict) else {}

    is_separate = verifier_dict.get("environment_mode") == "separate" or bool(
        verifier_env_dict
    )
    if not is_separate:
        issues.append(
            LintIssue(
                "separate-verifier",
                "task.toml",
                "verifier must set environment_mode = 'separate' or [verifier.environment]",
            )
        )

    effective_network = (
        verifier_env_dict.get("network_mode")
        or verifier_dict.get("network_mode")
        or env_dict.get("network_mode")
    )
    if effective_network != "no-network":
        issues.append(
            LintIssue(
                "verifier-no-network",
                "task.toml",
                f"Effective verifier network_mode must be 'no-network', got {effective_network!r}",
            )
        )


def _check_non_root_agent(config: Mapping[str, Any], issues: list[LintIssue]) -> None:
    agent = config.get("agent")
    agent_dict = agent if isinstance(agent, dict) else {}
    user = agent_dict.get("user")
    if isinstance(user, bool) or user is None:
        issues.append(
            LintIssue(
                "non-root-agent", "task.toml", "[agent].user must be explicitly set"
            )
        )
        return
    user_str = str(user).strip().lower()
    primary = user_str.split(":", 1)[0]
    if not primary or primary in {"root", "0"}:
        issues.append(
            LintIssue(
                "non-root-agent",
                "task.toml",
                f"[agent].user must be non-root, got {user!r}",
            )
        )


def _check_artifact_list(
    raw_artifacts: Sequence[str], context_path: str, issues: list[LintIssue]
) -> None:
    if not raw_artifacts:
        issues.append(
            LintIssue(
                "artifact-hygiene", context_path, "artifacts list must be non-empty"
            )
        )
        return
    normalized: list[str] = []
    for raw in raw_artifacts:
        norm = _normalize_artifact_path(raw)
        if norm is None:
            issues.append(
                LintIssue(
                    "artifact-hygiene",
                    context_path,
                    f"Invalid artifact path {raw!r}",
                )
            )
            continue
        for reserved in RESERVED_LOG_PREFIXES:
            if _paths_overlap(norm, reserved):
                issues.append(
                    LintIssue(
                        "artifact-hygiene",
                        context_path,
                        f"Artifact {norm!r} overlaps reserved log path {reserved!r}",
                    )
                )
        for existing in normalized:
            if _paths_overlap(norm, existing):
                issues.append(
                    LintIssue(
                        "artifact-hygiene",
                        context_path,
                        f"Artifact {norm!r} overlaps declared artifact {existing!r}",
                    )
                )
        normalized.append(norm)


def _check_evalignore_scope(task_dir: Path, issues: list[LintIssue]) -> None:
    for path in sorted(task_dir.rglob(".evalignore")):
        rel_parts = path.relative_to(task_dir).parts
        valid_top = len(rel_parts) == 2 and rel_parts[0] in {"tests", "solution"}
        valid_step = (
            len(rel_parts) == 4
            and rel_parts[0] == "steps"
            and rel_parts[2] in {"tests", "solution"}
        )
        if not (valid_top or valid_step):
            issues.append(
                LintIssue(
                    "evalignore-scope",
                    path.relative_to(task_dir).as_posix(),
                    ".evalignore is only allowed inside tests/ or solution/",
                )
            )


def _scan_env_blocks(node: Any, path_label: str, issues: list[LintIssue]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "env" and isinstance(value, dict):
                for env_key, env_val in value.items():
                    text = f"{env_key}={env_val}"
                    for token in FORBIDDEN_MODEL_ROUTE_TOKENS:
                        if token in text:
                            issues.append(
                                LintIssue(
                                    "zero-price-route-safety",
                                    f"{path_label}.env.{env_key}",
                                    f"Forbidden model route token {token!r} in env block",
                                )
                            )
            else:
                _scan_env_blocks(value, f"{path_label}.{key}", issues)
    elif isinstance(node, list):
        for index, item in enumerate(node):
            _scan_env_blocks(item, f"{path_label}[{index}]", issues)


def _normalize_marker_text(text: str) -> str:
    decoded = text
    for _ in range(3):
        next_decoded = html.unescape(decoded)
        if next_decoded == decoded:
            break
        decoded = next_decoded
    return HTML_TAG_RE.sub(" ", decoded)


def _is_explicit_negative_fixture(text: str, suffix: str) -> bool:
    if NEGATIVE_FIXTURE_ALLOW_MARKER in text:
        return True
    if suffix.lower() == ".json":
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return False
        return isinstance(parsed, dict) and parsed.get("allow_negative_fixture") is True
    return False


def _check_public_artifact_boundary(
    task_dir: Path, contract_path: Path, issues: list[LintIssue]
) -> None:
    if not contract_path.is_file():
        issues.append(
            LintIssue(
                "public-artifact-boundary",
                str(contract_path),
                "Missing portfolio-primitives-v1.json contract",
            )
        )
        return
    contract = json.loads(contract_path.read_text(encoding="utf-8"))
    boundary = contract["public_artifact_boundary"]
    private_segments = {name.lower() for name in boundary["private_segment_names"]}
    private_prefixes = tuple(p.lower() for p in boundary["private_path_prefixes"])
    impl_re = re.compile(boundary["implementation_file_pattern"], re.IGNORECASE)
    evidence_re = re.compile(boundary["private_evidence_pattern"], re.IGNORECASE)
    allowed_dots = set(boundary["allowed_dot_files_in_payload"])
    marker_patterns = [
        (entry["id"], re.compile(entry["pattern"], re.IGNORECASE))
        for entry in boundary["excluded_content_markers"]
    ]

    for file_path in sorted(task_dir.rglob("*")):
        if not file_path.is_file():
            continue
        rel = file_path.relative_to(task_dir).as_posix()
        parts = rel.split("/")
        if any(part.lower() in private_segments for part in parts) or any(
            rel.lower().startswith(prefix) for prefix in private_prefixes
        ):
            issues.append(
                LintIssue(
                    "public-artifact-boundary",
                    rel,
                    "Forbidden private path segment or prefix",
                )
            )
        if evidence_re.search(parts[-1]):
            issues.append(
                LintIssue(
                    "public-artifact-boundary",
                    rel,
                    "Forbidden private evidence filename pattern",
                )
            )
        in_bundle = (
            len(parts) >= 3 and parts[0] == "environment" and parts[1] == "bundle"
        )
        if in_bundle and (
            impl_re.search(parts[-1])
            or any(part.startswith(".") and rel not in allowed_dots for part in parts)
        ):
            issues.append(
                LintIssue(
                    "public-artifact-boundary",
                    rel,
                    "Published bundle fixture violates public artifact boundary",
                )
            )
        try:
            text = file_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if _is_explicit_negative_fixture(text, file_path.suffix):
            continue
        normalized = _normalize_marker_text(text)
        for marker_id, pattern in marker_patterns:
            if pattern.search(normalized):
                issues.append(
                    LintIssue(
                        "public-artifact-boundary",
                        rel,
                        f"File contains excluded content marker {marker_id!r}",
                    )
                )


def _resolve_steps(task_dir: Path, config: Mapping[str, Any]) -> list[_StepSpec]:
    top_artifacts = tuple(_extract_artifact_specs(config))
    raw_steps = config.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        return [
            _StepSpec(
                step_id="default",
                base_dir=task_dir,
                instruction_path=task_dir / "instruction.md",
                solution_dir=task_dir / "solution",
                solve_script=task_dir / "solution" / "solve.sh",
                tests_dir=task_dir / "tests",
                tests_dockerfile=task_dir / "tests" / "Dockerfile",
                test_script=task_dir / "tests" / "test.sh",
                setup_script=None,
                artifacts=top_artifacts,
                min_reward=None,
            )
        ]

    specs: list[_StepSpec] = []
    for index, entry in enumerate(raw_steps):
        if not isinstance(entry, dict):
            continue
        step_id = str(entry.get("id") or entry.get("name") or f"step-{index + 1}")
        rel_base = str(entry.get("path") or f"steps/{step_id}")
        base_dir = task_dir / rel_base
        step_artifacts = tuple(_extract_artifact_specs(entry)) or top_artifacts
        setup_rel = entry.get("setup_script")
        if isinstance(setup_rel, str) and setup_rel.strip():
            setup_path: Path | None = task_dir / setup_rel
        else:
            candidate_setup = base_dir / "workdir" / "setup.sh"
            setup_path = candidate_setup if candidate_setup.is_file() else None
        step_tests_dockerfile = base_dir / "tests" / "Dockerfile"
        if (
            not step_tests_dockerfile.is_file()
            and (task_dir / "tests" / "Dockerfile").is_file()
        ):
            step_tests_dockerfile = task_dir / "tests" / "Dockerfile"
        step_solve = base_dir / "solution" / "solve.sh"
        step_solution_dir = base_dir / "solution"
        if not step_solve.is_file() and (task_dir / "solution" / "solve.sh").is_file():
            step_solve = task_dir / "solution" / "solve.sh"
            step_solution_dir = task_dir / "solution"
        raw_min = entry.get("min_reward")
        min_reward: float | dict[str, float] | None = None
        if _is_finite_number(raw_min):
            min_reward = float(raw_min)
        elif isinstance(raw_min, dict):
            min_reward = {
                str(k): float(v) for k, v in raw_min.items() if _is_finite_number(v)
            }
        specs.append(
            _StepSpec(
                step_id=step_id,
                base_dir=base_dir,
                instruction_path=base_dir / "instruction.md",
                solution_dir=step_solution_dir,
                solve_script=step_solve,
                tests_dir=base_dir / "tests",
                tests_dockerfile=step_tests_dockerfile,
                test_script=base_dir / "tests" / "test.sh",
                setup_script=setup_path,
                artifacts=step_artifacts,
                min_reward=min_reward,
            )
        )
    return specs


def _check_required_files(
    task_dir: Path,
    config: Mapping[str, Any],
    steps: Sequence[_StepSpec],
    issues: list[LintIssue],
) -> tuple[list[Path], list[Path]]:
    env_dockerfile = task_dir / "environment" / "Dockerfile"
    env_dockerfiles = [env_dockerfile]
    all_dockerfiles = [env_dockerfile]

    if not env_dockerfile.is_file():
        issues.append(
            LintIssue(
                "required-files",
                "environment/Dockerfile",
                "Missing environment/Dockerfile",
            )
        )

    if config.get("steps"):
        strategy = config.get("multi_step_reward_strategy", "final")
        if strategy not in {"mean", "final"}:
            issues.append(
                LintIssue(
                    "schema-version",
                    "task.toml",
                    f"multi_step_reward_strategy must be 'mean' or 'final', got {strategy!r}",
                )
            )

    for step in steps:
        for required_path in (
            step.instruction_path,
            step.solve_script,
            step.tests_dockerfile,
            step.test_script,
        ):
            if not required_path.is_file():
                rel = required_path.relative_to(task_dir).as_posix()
                issues.append(
                    LintIssue("required-files", rel, f"Missing required file {rel}")
                )
        if step.tests_dockerfile not in all_dockerfiles:
            all_dockerfiles.append(step.tests_dockerfile)
        step_env_df = step.base_dir / "environment" / "Dockerfile"
        if step_env_df.is_file():
            env_dockerfiles.append(step_env_df)
            all_dockerfiles.append(step_env_df)

    return env_dockerfiles, all_dockerfiles


def lint_task(task_dir: Path, *, contract_path: Path | None = None) -> LintReport:
    """Run all static schema, security, and artifact-boundary checks on a task."""
    resolved_dir = task_dir.resolve()
    issues: list[LintIssue] = []
    toml_path = resolved_dir / "task.toml"
    if not toml_path.is_file():
        issues.append(LintIssue("required-files", "task.toml", "Missing task.toml"))
        return LintReport(str(resolved_dir), False, tuple(issues))

    try:
        config = tomllib.loads(toml_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        issues.append(LintIssue("schema-version", "task.toml", f"Invalid TOML: {exc}"))
        return LintReport(str(resolved_dir), False, tuple(issues))

    if (
        not _is_int(config.get("schema_version"))
        or config.get("schema_version") != TASK_SCHEMA_VERSION
    ):
        issues.append(
            LintIssue(
                "schema-version",
                "task.toml",
                f"schema_version must be integer {TASK_SCHEMA_VERSION}, got {config.get('schema_version')!r}",
            )
        )

    steps = _resolve_steps(resolved_dir, config)
    env_dockerfiles, all_dockerfiles = _check_required_files(
        resolved_dir, config, steps, issues
    )
    _check_verifier_security(config, issues)
    _check_non_root_agent(config, issues)
    _check_pinned_base_images(resolved_dir, all_dockerfiles, issues)
    _check_agent_image_test_leak(resolved_dir, env_dockerfiles, issues)

    _check_artifact_list(_extract_artifact_specs(config), "task.toml", issues)
    if config.get("steps"):
        for step in steps:
            _check_artifact_list(
                step.artifacts, f"task.toml#steps.{step.step_id}", issues
            )

    _check_evalignore_scope(resolved_dir, issues)
    _scan_env_blocks(config, "task.toml", issues)
    _check_public_artifact_boundary(
        resolved_dir, contract_path or _default_contract_path(), issues
    )

    return LintReport(str(resolved_dir), len(issues) == 0, tuple(issues))


def load_evalignore(directory: Path) -> list[str]:
    """Load ignore glob patterns from directory/.evalignore when present."""
    ignore_file = directory / ".evalignore"
    if not ignore_file.is_file():
        return []
    patterns: list[str] = []
    for raw_line in ignore_file.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        patterns.append(line)
    return patterns


def _matches_evalignore(rel_posix: str, is_dir: bool, patterns: Sequence[str]) -> bool:
    parts = rel_posix.split("/")
    for pattern in patterns:
        cleaned = pattern.rstrip("/")
        if pattern.endswith("/") and not is_dir:
            if any(fnmatch.fnmatch(part, cleaned) for part in parts[:-1]):
                return True
            continue
        if (
            fnmatch.fnmatch(rel_posix, cleaned)
            or fnmatch.fnmatch(parts[-1], cleaned)
            or any(fnmatch.fnmatch(part, cleaned) for part in parts)
        ):
            return True
    return False


def copy_filtered_tree(source_dir: Path, destination_dir: Path) -> list[str]:
    """Copy a tests/ or solution/ directory while honoring its .evalignore file."""
    patterns = load_evalignore(source_dir)
    destination_dir.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    for root, dirs, files in os.walk(source_dir):
        root_path = Path(root)
        rel_root = root_path.relative_to(source_dir)
        kept_dirs: list[str] = []
        for dirname in sorted(dirs):
            rel_dir = (rel_root / dirname).as_posix()
            if _matches_evalignore(rel_dir, True, patterns):
                continue
            kept_dirs.append(dirname)
        dirs[:] = kept_dirs
        for filename in sorted(files):
            if filename == ".evalignore":
                continue
            rel_file = (rel_root / filename).as_posix()
            if _matches_evalignore(rel_file, False, patterns):
                continue
            target = destination_dir / rel_file
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(root_path / filename, target)
            copied.append(rel_file)
    return copied


def _workspace_relative_artifact(spec: str) -> PurePosixPath:
    norm = _normalize_artifact_path(spec)
    if norm is None:
        raise ValueError(f"Invalid artifact path: {spec!r}")
    prefix = f"{DEFAULT_CONTAINER_WORKSPACE}/"
    if norm == DEFAULT_CONTAINER_WORKSPACE:
        raise ValueError("Artifact path cannot be the entire /workspace root")
    rel_str = norm[len(prefix) :] if norm.startswith(prefix) else norm.lstrip("/")
    rel = PurePosixPath(rel_str)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError(f"Artifact path escapes workspace: {spec!r}")
    return rel


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def _add_sanitized_entry(
    tar: tarfile.TarFile,
    source_path: Path,
    arcname: str,
    artifact_root: Path,
    skipped_entries: list[dict[str, str]],
    sanitized_modes: list[dict[str, str]],
) -> None:
    st = os.lstat(source_path)
    mode = st.st_mode

    if stat.S_ISLNK(mode):
        link_target = os.readlink(source_path)
        resolved = (source_path.parent / link_target).resolve()
        if (
            os.path.isabs(link_target)
            or not _is_within(resolved, artifact_root)
            or not resolved.is_file()
        ):
            skipped_entries.append({"path": arcname, "reason": "symlink_outside_root"})
            return
        tarinfo = tar.gettarinfo(str(source_path), arcname=arcname)
        tar.addfile(tarinfo)
        return

    if (
        stat.S_ISFIFO(mode)
        or stat.S_ISSOCK(mode)
        or stat.S_ISCHR(mode)
        or stat.S_ISBLK(mode)
    ):
        skipped_entries.append({"path": arcname, "reason": "special_file"})
        return

    if stat.S_ISDIR(mode):
        tarinfo = tar.gettarinfo(str(source_path), arcname=arcname)
        tarinfo.mode = (stat.S_IMODE(mode) & 0o755) | 0o700
        tar.addfile(tarinfo)
        return

    if not stat.S_ISREG(mode):
        skipped_entries.append({"path": arcname, "reason": "unsupported_file_type"})
        return

    raw_perm = stat.S_IMODE(mode)
    clean_perm = raw_perm & 0o755
    if raw_perm & (stat.S_ISUID | stat.S_ISGID):
        sanitized_modes.append(
            {
                "path": arcname,
                "original_mode": oct(raw_perm),
                "sanitized_mode": oct(clean_perm),
            }
        )
    data = source_path.read_bytes()
    tarinfo = tar.gettarinfo(str(source_path), arcname=arcname)
    tarinfo.mode = clean_perm
    tar.addfile(tarinfo, io.BytesIO(data))


def _hash_file(file_path: Path) -> str:
    return hashlib.sha256(file_path.read_bytes()).hexdigest()


def transfer_sanitized_artifacts(
    agent_workspace: Path,
    artifact_specs: Sequence[str],
    verifier_workspace: Path,
) -> SanitizationReport:
    """Pack declared artifacts through tarfile sanitization into a verifier root."""
    workspace_root = agent_workspace.resolve()
    verifier_root = verifier_workspace.resolve()
    verifier_root.mkdir(parents=True, exist_ok=True)

    skipped_entries: list[dict[str, str]] = []
    sanitized_modes: list[dict[str, str]] = []
    archive_buf = io.BytesIO()

    with tarfile.open(fileobj=archive_buf, mode="w") as tar:
        for spec in artifact_specs:
            rel = _workspace_relative_artifact(spec)
            target = workspace_root / Path(*rel.parts)
            if not target.exists() and not target.is_symlink():
                skipped_entries.append({"path": rel.as_posix(), "reason": "missing"})
                continue
            artifact_root = (
                target.resolve()
                if target.is_dir() and not target.is_symlink()
                else target.parent.resolve()
            )
            if not _is_within(artifact_root, workspace_root):
                skipped_entries.append(
                    {"path": rel.as_posix(), "reason": "symlink_outside_root"}
                )
                continue
            if target.is_dir() and not target.is_symlink():
                for root, dirs, files in os.walk(target, followlinks=False):
                    root_path = Path(root)
                    rel_dir = root_path.relative_to(workspace_root).as_posix()
                    _add_sanitized_entry(
                        tar,
                        root_path,
                        rel_dir,
                        artifact_root,
                        skipped_entries,
                        sanitized_modes,
                    )
                    for name in sorted(dirs):
                        child = root_path / name
                        if child.is_symlink():
                            _add_sanitized_entry(
                                tar,
                                child,
                                child.relative_to(workspace_root).as_posix(),
                                artifact_root,
                                skipped_entries,
                                sanitized_modes,
                            )
                    for name in sorted(files):
                        child = root_path / name
                        _add_sanitized_entry(
                            tar,
                            child,
                            child.relative_to(workspace_root).as_posix(),
                            artifact_root,
                            skipped_entries,
                            sanitized_modes,
                        )
            else:
                _add_sanitized_entry(
                    tar,
                    target,
                    rel.as_posix(),
                    artifact_root,
                    skipped_entries,
                    sanitized_modes,
                )

    archive_buf.seek(0)
    with tarfile.open(fileobj=archive_buf, mode="r") as tar:
        tar.extractall(path=verifier_root, filter="data")

    manifest: dict[str, str] = {}
    transferred: list[str] = []
    for extracted in sorted(verifier_root.rglob("*")):
        if extracted.is_file() and not extracted.is_symlink():
            rel_posix = extracted.relative_to(verifier_root).as_posix()
            manifest[rel_posix] = _hash_file(extracted)
            transferred.append(rel_posix)

    return SanitizationReport(
        transferred_files=tuple(transferred),
        skipped_entries=tuple(skipped_entries),
        sanitized_modes=tuple(sanitized_modes),
        manifest=manifest,
    )


def validate_reward_payload(payload: Any) -> dict[str, Any]:
    """Validate reward.json against schema_version 1 and all-pass blocking rules."""
    if not isinstance(payload, dict):
        raise ValueError("reward.json must be a JSON object")
    if (
        not _is_int(payload.get("schema_version"))
        or payload["schema_version"] != REWARD_SCHEMA_VERSION
    ):
        raise ValueError(
            f"reward.json schema_version must be integer {REWARD_SCHEMA_VERSION}"
        )
    reward = payload.get("reward")
    if not _is_int(reward) or reward not in {0, 1}:
        raise ValueError("reward.json reward must be integer 0 or 1")
    blocking = payload.get("blocking_failures")
    if not _is_int(blocking) or blocking < 0:
        raise ValueError("reward.json blocking_failures must be a non-negative integer")
    if reward == 1 and blocking != 0:
        raise ValueError(
            "reward.json reward=1 requires blocking_failures=0 under all-pass semantics"
        )
    if blocking > 0 and reward != 0:
        raise ValueError(
            "reward.json blocking_failures>0 requires reward=0 under all-pass semantics"
        )

    for field in ("checks_passed", "checks_total"):
        if field in payload and (not _is_int(payload[field]) or payload[field] < 0):
            raise ValueError(f"reward.json {field} must be a non-negative integer")
    if (
        "checks_passed" in payload
        and "checks_total" in payload
        and payload["checks_passed"] > payload["checks_total"]
    ):
        raise ValueError("reward.json checks_passed cannot exceed checks_total")

    diagnostics = payload.get("diagnostics")
    if diagnostics is not None:
        if not isinstance(diagnostics, dict) or not all(
            isinstance(k, str) and _is_finite_number(v) for k, v in diagnostics.items()
        ):
            raise ValueError(
                "reward.json diagnostics must map strings to finite numbers"
            )

    failures = payload.get("failures")
    if failures is not None:
        if not isinstance(failures, list) or not all(
            isinstance(item, str) for item in failures
        ):
            raise ValueError("reward.json failures must be a list of strings")

    return dict(payload)


def _meets_min_reward(
    reward_payload: Mapping[str, Any], threshold: float | dict[str, float] | None
) -> bool:
    if threshold is None:
        return True
    if isinstance(threshold, dict):
        for key, min_val in threshold.items():
            actual = reward_payload.get(key)
            if not _is_finite_number(actual) or float(actual) < min_val:
                return False
        return True
    return float(reward_payload["reward"]) >= threshold


def _aggregate_step_rewards(
    step_outcomes: Sequence[StepOutcome],
    total_steps: int,
    strategy: str,
    stopped_early: bool,
) -> float:
    if not step_outcomes:
        return 0.0
    if strategy == "mean":
        total = sum(float(step.reward["reward"]) for step in step_outcomes)
        return round(total / max(total_steps, 1), 6)
    if stopped_early:
        return 0.0
    return float(step_outcomes[-1].reward["reward"])


def _seed_agent_workspace(task_dir: Path, agent_workspace: Path) -> None:
    env_dir = task_dir / "environment"
    if not env_dir.is_dir():
        return
    for entry in sorted(env_dir.iterdir()):
        if entry.name == "Dockerfile":
            continue
        dest = agent_workspace / entry.name
        if entry.is_dir():
            shutil.copytree(entry, dest)
        else:
            shutil.copy2(entry, dest)


def _build_isolated_env(overrides: Mapping[str, str]) -> dict[str, str]:
    """Build a minimal subprocess env forwarding only safe runtime loader vars."""
    env: dict[str, str] = {"PATH": os.environ.get("PATH", "")}
    for var_name in SAFE_SUBPROCESS_ENV_VARS:
        value = os.environ.get(var_name)
        if value:
            env[var_name] = value
    env.update(overrides)
    return env


def _clear_stale_rewards(verifier_logs: Path) -> None:
    verifier_logs.mkdir(parents=True, exist_ok=True)
    for stale_name in ("reward.json", "reward.txt"):
        stale = verifier_logs / stale_name
        if stale.exists():
            stale.unlink()


def _run_verifier_phase(
    step: _StepSpec,
    source_workspace: Path,
    temp_root: Path,
) -> tuple[int, dict[str, Any], SanitizationReport, Path]:
    verifier_workspace = temp_root / f"verifier-workspace-{step.step_id}"
    verifier_tests = temp_root / f"verifier-tests-{step.step_id}"
    verifier_logs = temp_root / f"verifier-logs-{step.step_id}"

    sanitization = transfer_sanitized_artifacts(
        source_workspace, step.artifacts, verifier_workspace
    )
    copy_filtered_tree(step.tests_dir, verifier_tests)
    _clear_stale_rewards(verifier_logs)

    verifier_env = _build_isolated_env(
        {
            "HOME": str(verifier_workspace),
            "PYTHONNOUSERSITE": "1",
            "EVAL_WORKSPACE_DIR": str(verifier_workspace),
            "EVAL_TESTS_DIR": str(verifier_tests),
            "EVAL_VERIFIER_LOGS_DIR": str(verifier_logs),
        }
    )
    proc = subprocess.run(
        ["bash", str(verifier_tests / "test.sh")],
        cwd=verifier_workspace,
        env=verifier_env,
        capture_output=True,
        text=True,
        check=False,
    )
    reward_path = verifier_logs / "reward.json"
    if not reward_path.is_file():
        raise RuntimeError(
            f"Verifier for step {step.step_id} did not write reward.json "
            f"(exit={proc.returncode}, stderr={proc.stderr.strip()!r})"
        )
    raw_reward = json.loads(reward_path.read_text(encoding="utf-8"))
    validated = validate_reward_payload(raw_reward)
    return proc.returncode, validated, sanitization, verifier_workspace


def _ensure_empty_output_dir(output_dir: Path) -> None:
    if output_dir.exists() and any(output_dir.iterdir()):
        raise FileExistsError(
            f"Refusing to overwrite non-empty trial output directory: {output_dir}"
        )
    output_dir.mkdir(parents=True, exist_ok=True)


def _copy_sanitized_artifacts_to_output(
    verifier_workspace: Path, dest_dir: Path, manifest: Mapping[str, str]
) -> None:
    dest_dir.mkdir(parents=True, exist_ok=True)
    for rel_posix in sorted(manifest):
        src = verifier_workspace / Path(*PurePosixPath(rel_posix).parts)
        dst = dest_dir / Path(*PurePosixPath(rel_posix).parts)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    manifest_payload = {
        "schema_version": 1,
        "files": dict(sorted(manifest.items())),
    }
    (dest_dir / "manifest.json").write_text(
        json.dumps(manifest_payload, indent=2) + "\n", encoding="utf-8"
    )


def _compute_context_sha256(task_dir: Path, steps: Sequence[_StepSpec]) -> str:
    entries: dict[str, str] = {}
    env_dir = task_dir / "environment"
    if env_dir.is_dir():
        for file_path in sorted(env_dir.rglob("*")):
            if file_path.is_file() and file_path.name != "Dockerfile":
                rel = file_path.relative_to(task_dir).as_posix()
                entries[rel] = _hash_file(file_path)
    for step in steps:
        if step.instruction_path.is_file():
            rel = step.instruction_path.relative_to(task_dir).as_posix()
            entries[rel] = _hash_file(step.instruction_path)
        workdir = step.base_dir / "workdir"
        if workdir.is_dir():
            for file_path in sorted(workdir.rglob("*")):
                if file_path.is_file():
                    rel = file_path.relative_to(task_dir).as_posix()
                    entries[rel] = _hash_file(file_path)
    return _manifest_digest(entries)


def _compute_tools_sha256(config: Mapping[str, Any]) -> str:
    descriptor = {
        "artifacts": _extract_artifact_specs(config),
        "tools": config.get("tools", {}),
        "mcp": config.get("mcp", {}),
        "contracts": config.get("contracts", {}),
        "environment_network_mode": (
            config["environment"].get("network_mode")
            if isinstance(config.get("environment"), dict)
            else None
        ),
    }
    canonical = json.dumps(descriptor, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _compute_verifier_sha256(steps: Sequence[_StepSpec]) -> str:
    entries: dict[str, str] = {}
    for step in steps:
        patterns = load_evalignore(step.tests_dir)
        for root, dirs, files in os.walk(step.tests_dir):
            root_path = Path(root)
            rel_root = root_path.relative_to(step.tests_dir)
            dirs[:] = [
                d
                for d in sorted(dirs)
                if not _matches_evalignore((rel_root / d).as_posix(), True, patterns)
            ]
            for filename in sorted(files):
                if filename == ".evalignore":
                    continue
                rel_file = (rel_root / filename).as_posix()
                if _matches_evalignore(rel_file, False, patterns):
                    continue
                entries[f"{step.step_id}:{rel_file}"] = _hash_file(root_path / filename)
    return _manifest_digest(entries)


def _compute_assembly_fingerprint(
    task_dir: Path,
    config: Mapping[str, Any],
    steps: Sequence[_StepSpec],
    *,
    solution_id: str,
    model_route: str | None = None,
    context_sha256: str | None = None,
    tools_sha256: str | None = None,
) -> dict[str, str]:
    return {
        "context_sha256": (
            context_sha256
            if context_sha256 is not None
            else _compute_context_sha256(task_dir, steps)
        ),
        "tools_sha256": (
            tools_sha256 if tools_sha256 is not None else _compute_tools_sha256(config)
        ),
        "model_route": (
            model_route if model_route is not None else f"oracle:{solution_id}"
        ),
    }


def _write_trial_result(output_dir: Path, result: TrialResult) -> None:
    (output_dir / "result.json").write_text(
        json.dumps(result.to_dict(), indent=2) + "\n", encoding="utf-8"
    )


def run_oracle_trial(
    task_dir: Path,
    output_dir: Path,
    *,
    solution_id: str = "1",
    contract_path: Path | None = None,
    model_route: str | None = None,
    context_sha256: str | None = None,
    tools_sha256: str | None = None,
) -> TrialResult:
    """Execute a task's oracle solution(s) with isolated separate verification."""
    resolved_task = task_dir.resolve()
    resolved_out = output_dir.resolve()
    _ensure_empty_output_dir(resolved_out)

    lint_report = lint_task(resolved_task, contract_path=contract_path)
    if not lint_report.ok:
        summary = "; ".join(
            f"{i.rule}({i.path}): {i.message}" for i in lint_report.issues
        )
        raise ValueError(f"Task failed lint before oracle run: {summary}")

    config = tomllib.loads((resolved_task / "task.toml").read_text(encoding="utf-8"))
    steps = _resolve_steps(resolved_task, config)
    strategy = str(config.get("multi_step_reward_strategy", "final"))
    task_name = str(config.get("name") or resolved_task.name)
    assembly = _compute_assembly_fingerprint(
        resolved_task,
        config,
        steps,
        solution_id=str(solution_id),
        model_route=model_route,
        context_sha256=context_sha256,
        tools_sha256=tools_sha256,
    )
    verifier_sha256 = _compute_verifier_sha256(steps)

    step_outcomes: list[StepOutcome] = []
    stopped_early = False
    stop_reason: str | None = None
    final_manifest: dict[str, str] = {}

    with tempfile.TemporaryDirectory(prefix="eval-oracle-") as tmp_name:
        tmp_root = Path(tmp_name)
        agent_workspace = tmp_root / "agent-workspace"
        agent_logs = tmp_root / "agent-logs"
        agent_workspace.mkdir()
        agent_logs.mkdir()
        _seed_agent_workspace(resolved_task, agent_workspace)

        for step in steps:
            if step.setup_script is not None and step.setup_script.is_file():
                setup_env = _build_isolated_env(
                    {
                        "HOME": str(agent_workspace),
                        "PYTHONNOUSERSITE": "1",
                        "EVAL_WORKSPACE_DIR": str(agent_workspace),
                        "EVAL_STEP_DIR": str(step.base_dir),
                    }
                )
                subprocess.run(
                    ["bash", str(step.setup_script)],
                    cwd=agent_workspace,
                    env=setup_env,
                    capture_output=True,
                    text=True,
                    check=True,
                )

            staged_solution = tmp_root / f"solution-{step.step_id}"
            copy_filtered_tree(step.solution_dir, staged_solution)
            agent_env = _build_isolated_env(
                {
                    "HOME": str(agent_workspace),
                    "PYTHONNOUSERSITE": "1",
                    "EVAL_WORKSPACE_DIR": str(agent_workspace),
                    "EVAL_AGENT_LOGS_DIR": str(agent_logs),
                    "SOLUTION": str(solution_id),
                }
            )
            agent_proc = subprocess.run(
                ["bash", str(staged_solution / "solve.sh")],
                cwd=agent_workspace,
                env=agent_env,
                capture_output=True,
                text=True,
                check=False,
            )

            verifier_code, reward_payload, sanitization, verifier_ws = (
                _run_verifier_phase(step, agent_workspace, tmp_root)
            )
            step_artifacts_out = (
                resolved_out / "steps" / step.step_id / "artifacts"
                if len(steps) > 1
                else resolved_out / "artifacts"
            )
            _copy_sanitized_artifacts_to_output(
                verifier_ws, step_artifacts_out, sanitization.manifest
            )
            if len(steps) > 1:
                latest_dir = resolved_out / "artifacts"
                if latest_dir.exists():
                    shutil.rmtree(latest_dir)
                _copy_sanitized_artifacts_to_output(
                    verifier_ws, latest_dir, sanitization.manifest
                )

            final_manifest = dict(sanitization.manifest)
            outcome = StepOutcome(
                step_id=step.step_id,
                agent_exit_code=agent_proc.returncode,
                verifier_exit_code=verifier_code,
                reward=reward_payload,
                artifacts_manifest=sanitization.manifest,
                skipped_entries=sanitization.skipped_entries,
                sanitized_modes=sanitization.sanitized_modes,
            )
            step_outcomes.append(outcome)

            if not _meets_min_reward(reward_payload, step.min_reward):
                stopped_early = True
                stop_reason = f"step {step.step_id} below min_reward"
                break

    overall_reward = _aggregate_step_rewards(
        step_outcomes, len(steps), strategy, stopped_early
    )
    total_blocking = sum(int(s.reward["blocking_failures"]) for s in step_outcomes)
    passed = not stopped_early and total_blocking == 0 and overall_reward >= 1.0
    result = TrialResult(
        schema_version=1,
        task_name=task_name,
        solution_id=str(solution_id),
        strategy=strategy,
        reward=overall_reward,
        passed=passed,
        blocking_failures=total_blocking,
        steps=tuple(step_outcomes),
        stopped_early=stopped_early,
        stop_reason=stop_reason,
        artifacts_manifest=final_manifest,
        assembly=assembly,
        verifier_sha256=verifier_sha256,
    )
    _write_trial_result(resolved_out, result)
    return result


def _verify_saved_artifacts_dir(artifacts_dir: Path) -> dict[str, str]:
    manifest_path = artifacts_dir / "manifest.json"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing saved artifacts manifest: {manifest_path}")
    manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = manifest_data.get("files")
    if not isinstance(files, dict):
        raise ValueError(f"Malformed manifest.json in {artifacts_dir}")
    verified: dict[str, str] = {}
    for rel_posix, expected_sha in files.items():
        if not isinstance(rel_posix, str) or not isinstance(expected_sha, str):
            raise ValueError("Invalid manifest entry types")
        rel = PurePosixPath(rel_posix)
        if rel.is_absolute() or ".." in rel.parts:
            raise ValueError(f"Unsafe manifest path: {rel_posix!r}")
        file_path = artifacts_dir / Path(*rel.parts)
        if not file_path.is_file() or file_path.is_symlink():
            raise FileNotFoundError(f"Missing saved artifact: {rel_posix}")
        actual_sha = _hash_file(file_path)
        if actual_sha != expected_sha:
            raise ValueError(
                f"Saved artifact digest mismatch for {rel_posix}: "
                f"expected {expected_sha}, got {actual_sha}"
            )
        verified[rel_posix] = actual_sha
    return verified


def regrade_trial(
    task_dir: Path,
    trial_dir: Path,
    output_dir: Path,
    *,
    contract_path: Path | None = None,
) -> TrialResult:
    """Re-run a task's current separate verifier offline against saved artifacts."""
    resolved_task = task_dir.resolve()
    resolved_trial = trial_dir.resolve()
    resolved_out = output_dir.resolve()
    _ensure_empty_output_dir(resolved_out)

    lint_report = lint_task(resolved_task, contract_path=contract_path)
    if not lint_report.ok:
        summary = "; ".join(
            f"{i.rule}({i.path}): {i.message}" for i in lint_report.issues
        )
        raise ValueError(f"Task failed lint before regrade: {summary}")

    prior_result_path = resolved_trial / "result.json"
    if not prior_result_path.is_file():
        raise FileNotFoundError(f"Missing prior trial result.json: {prior_result_path}")
    prior_result = json.loads(prior_result_path.read_text(encoding="utf-8"))

    config = tomllib.loads((resolved_task / "task.toml").read_text(encoding="utf-8"))
    steps = _resolve_steps(resolved_task, config)
    strategy = str(config.get("multi_step_reward_strategy", "final"))
    task_name = str(config.get("name") or resolved_task.name)
    solution_id = str(prior_result.get("solution_id", "unknown"))
    prior_assembly = prior_result.get("assembly")
    assembly = (
        {str(k): str(v) for k, v in prior_assembly.items()}
        if isinstance(prior_assembly, dict)
        and {"context_sha256", "tools_sha256", "model_route"}.issubset(prior_assembly)
        else _compute_assembly_fingerprint(
            resolved_task, config, steps, solution_id=solution_id
        )
    )
    verifier_sha256 = _compute_verifier_sha256(steps)

    step_outcomes: list[StepOutcome] = []
    stopped_early = False
    stop_reason: str | None = None
    final_manifest: dict[str, str] = {}

    with tempfile.TemporaryDirectory(prefix="eval-regrade-") as tmp_name:
        tmp_root = Path(tmp_name)
        for step in steps:
            saved_dir = (
                resolved_trial / "steps" / step.step_id / "artifacts"
                if len(steps) > 1
                else resolved_trial / "artifacts"
            )
            _verify_saved_artifacts_dir(saved_dir)
            verifier_code, reward_payload, sanitization, verifier_ws = (
                _run_verifier_phase(step, saved_dir, tmp_root)
            )
            step_out = (
                resolved_out / "steps" / step.step_id / "artifacts"
                if len(steps) > 1
                else resolved_out / "artifacts"
            )
            _copy_sanitized_artifacts_to_output(
                verifier_ws, step_out, sanitization.manifest
            )
            if len(steps) > 1:
                latest_dir = resolved_out / "artifacts"
                if latest_dir.exists():
                    shutil.rmtree(latest_dir)
                _copy_sanitized_artifacts_to_output(
                    verifier_ws, latest_dir, sanitization.manifest
                )

            final_manifest = dict(sanitization.manifest)
            step_outcomes.append(
                StepOutcome(
                    step_id=step.step_id,
                    agent_exit_code=0,
                    verifier_exit_code=verifier_code,
                    reward=reward_payload,
                    artifacts_manifest=sanitization.manifest,
                    skipped_entries=sanitization.skipped_entries,
                    sanitized_modes=sanitization.sanitized_modes,
                )
            )
            if not _meets_min_reward(reward_payload, step.min_reward):
                stopped_early = True
                stop_reason = f"step {step.step_id} below min_reward"
                break

    overall_reward = _aggregate_step_rewards(
        step_outcomes, len(steps), strategy, stopped_early
    )
    total_blocking = sum(int(s.reward["blocking_failures"]) for s in step_outcomes)
    passed = not stopped_early and total_blocking == 0 and overall_reward >= 1.0
    result = TrialResult(
        schema_version=1,
        task_name=task_name,
        solution_id=solution_id,
        strategy=strategy,
        reward=overall_reward,
        passed=passed,
        blocking_failures=total_blocking,
        steps=tuple(step_outcomes),
        stopped_early=stopped_early,
        stop_reason=stop_reason,
        artifacts_manifest=final_manifest,
        assembly=assembly,
        verifier_sha256=verifier_sha256,
        regraded_from=resolved_trial.name,
    )
    _write_trial_result(resolved_out, result)
    return result


VALID_PAIRWISE_CHOICES = frozenset({"left", "right", "tie", "both_reject"})


def _load_trial_for_pairing(
    trial_dir: Path,
) -> tuple[dict[str, Any], dict[str, str], dict[str, str]]:
    resolved = trial_dir.resolve()
    result_path = resolved / "result.json"
    if not result_path.is_file():
        raise FileNotFoundError(f"Missing trial result.json: {result_path}")
    result_data = json.loads(result_path.read_text(encoding="utf-8"))
    artifacts_dir = resolved / "artifacts"
    verified_manifest = _verify_saved_artifacts_dir(artifacts_dir)
    payloads: dict[str, str] = {}
    for rel_posix in sorted(verified_manifest):
        file_path = artifacts_dir / Path(*PurePosixPath(rel_posix).parts)
        try:
            payloads[rel_posix] = file_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            payloads[rel_posix] = f"<binary sha256={verified_manifest[rel_posix]}>"
    return result_data, verified_manifest, payloads


def _manifest_digest(manifest: Mapping[str, str]) -> str:
    canonical = json.dumps(dict(sorted(manifest.items())), separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def prepare_pairwise_comparison(
    trial_a_dir: Path,
    trial_b_dir: Path,
    *,
    seed: str | int | None = None,
    allow_blocked: bool = False,
) -> dict[str, Any]:
    """Build a blind A/B pairwise comparison packet from two completed trials."""
    result_a, manifest_a, payloads_a = _load_trial_for_pairing(trial_a_dir)
    result_b, manifest_b, payloads_b = _load_trial_for_pairing(trial_b_dir)

    task_a = str(result_a.get("task_name", ""))
    task_b = str(result_b.get("task_name", ""))
    if not task_a or task_a != task_b:
        raise ValueError(
            f"Pairwise comparison requires matching task_name, got {task_a!r} vs {task_b!r}"
        )

    blocked_candidates: list[str] = []
    if int(result_a.get("blocking_failures", 0)) > 0:
        blocked_candidates.append("a")
    if int(result_b.get("blocking_failures", 0)) > 0:
        blocked_candidates.append("b")
    if blocked_candidates and not allow_blocked:
        raise ValueError(
            f"Candidate(s) {blocked_candidates} failed blocking safety gates; "
            "pass allow_blocked=True to inspect explicitly"
        )

    digest_a = _manifest_digest(manifest_a)
    digest_b = _manifest_digest(manifest_b)
    seed_prefix = "" if seed is None else str(seed)
    slot_hash = hashlib.sha256(
        f"{seed_prefix}:{digest_a}:{digest_b}".encode("utf-8")
    ).digest()
    shown_left = "a" if (slot_hash[0] % 2 == 0) else "b"
    shown_right = "b" if shown_left == "a" else "a"

    pair_id = hashlib.sha256(
        f"{task_a}:{digest_a}:{digest_b}:{shown_left}".encode("utf-8")
    ).hexdigest()[:16]

    left_payloads = payloads_a if shown_left == "a" else payloads_b
    right_payloads = payloads_b if shown_left == "a" else payloads_a

    return {
        "schema_version": 1,
        "pair_id": pair_id,
        "task_name": task_a,
        "blocked_candidates": blocked_candidates,
        "reviewer_view": {
            "pair_id": pair_id,
            "task_name": task_a,
            "left": {"slot": "left", "artifacts": left_payloads},
            "right": {"slot": "right", "artifacts": right_payloads},
        },
        "blind_mapping": {
            "shown_left": shown_left,
            "shown_right": shown_right,
            "trial_a_digest": digest_a,
            "trial_b_digest": digest_b,
        },
    }


def record_pairwise_preference(
    ledger_path: Path,
    pair_packet: Mapping[str, Any],
    choice: str,
    *,
    rationale: str = "",
) -> dict[str, Any]:
    """Validate and append one blind pairwise preference decision to a JSONL ledger."""
    if choice not in VALID_PAIRWISE_CHOICES:
        raise ValueError(
            f"choice must be one of {sorted(VALID_PAIRWISE_CHOICES)}, got {choice!r}"
        )
    mapping = pair_packet.get("blind_mapping")
    if not isinstance(mapping, Mapping):
        raise ValueError("pair_packet missing blind_mapping")
    shown_left = mapping.get("shown_left")
    digest_a = mapping.get("trial_a_digest")
    digest_b = mapping.get("trial_b_digest")
    if (
        shown_left not in {"a", "b"}
        or not isinstance(digest_a, str)
        or not isinstance(digest_b, str)
    ):
        raise ValueError("pair_packet blind_mapping is malformed")

    if choice == "left":
        winner = str(shown_left)
    elif choice == "right":
        winner = "b" if shown_left == "a" else "a"
    else:
        winner = choice

    entry = {
        "schema_version": 1,
        "pair_id": str(pair_packet["pair_id"]),
        "task_name": str(pair_packet["task_name"]),
        "trial_a_digest": digest_a,
        "trial_b_digest": digest_b,
        "shown_left": str(shown_left),
        "choice": choice,
        "winner": winner,
        "rationale": str(rationale),
    }
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
    return entry


def _score_binary_criteria(criteria: Mapping[str, Any]) -> int:
    total = 0
    for key, value in criteria.items():
        if isinstance(value, bool):
            total += int(value)
        elif _is_int(value) and value in {0, 1}:
            total += value
        else:
            raise ValueError(
                f"Binary criterion {key!r} must be bool or 0/1 integer, got {value!r}"
            )
    return total


def evaluate_rubric_alignment(
    preferences: Sequence[Mapping[str, Any]],
    rubric_scores: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Compare human pairwise preferences against per-trial binary criterion maps."""
    total_pairs = 0
    decisive_pairs = 0
    agreement_count = 0
    reversal_count = 0
    unexplained_ties: list[dict[str, Any]] = []

    for pref in preferences:
        total_pairs += 1
        winner = pref.get("winner")
        if winner not in {"a", "b"}:
            continue
        decisive_pairs += 1
        digest_a = str(pref["trial_a_digest"])
        digest_b = str(pref["trial_b_digest"])
        if digest_a not in rubric_scores or digest_b not in rubric_scores:
            raise KeyError(f"Missing rubric score map for pair {pref.get('pair_id')!r}")
        score_a = _score_binary_criteria(rubric_scores[digest_a])
        score_b = _score_binary_criteria(rubric_scores[digest_b])
        if score_a == score_b:
            unexplained_ties.append(
                {
                    "pair_id": str(pref["pair_id"]),
                    "winner": str(winner),
                    "rationale": str(pref.get("rationale", "")),
                    "score_a": score_a,
                    "score_b": score_b,
                }
            )
            continue
        rubric_winner = "a" if score_a > score_b else "b"
        if rubric_winner == winner:
            agreement_count += 1
        else:
            reversal_count += 1

    return {
        "schema_version": 1,
        "total_pairs": total_pairs,
        "decisive_pairs": decisive_pairs,
        "agreement_count": agreement_count,
        "agreement_rate": (
            round(agreement_count / decisive_pairs, 6) if decisive_pairs else None
        ),
        "reversal_count": reversal_count,
        "reversal_rate": (
            round(reversal_count / decisive_pairs, 6) if decisive_pairs else None
        ),
        "unexplained_ties": unexplained_ties,
    }


ASSEMBLY_AXES = (
    ("context", "context_sha256"),
    ("tools", "tools_sha256"),
    ("model_route", "model_route"),
)


def _sum_step_metric(trial_result: Mapping[str, Any], field: str) -> int:
    total = 0
    steps = trial_result.get("steps")
    if isinstance(steps, list):
        for step in steps:
            if isinstance(step, Mapping) and isinstance(step.get("reward"), Mapping):
                val = step["reward"].get(field, 0)
                if _is_int(val):
                    total += val
    return total


def _extract_assembly(trial_result: Mapping[str, Any], label: str) -> dict[str, str]:
    raw = trial_result.get("assembly")
    if not isinstance(raw, Mapping):
        raise ValueError(f"{label} trial result.json is missing assembly fingerprint")
    extracted: dict[str, str] = {}
    for _, key in ASSEMBLY_AXES:
        val = raw.get(key)
        if not isinstance(val, str) or not val:
            raise ValueError(f"{label} trial assembly is missing {key!r}")
        extracted[key] = val
    return extracted


def compare_assembly_ablation(
    baseline_trial_dir: Path,
    candidate_trial_dir: Path,
) -> dict[str, Any]:
    """Compare two trials under an identical verifier to check single-lever ablation."""
    base_path = baseline_trial_dir.resolve() / "result.json"
    cand_path = candidate_trial_dir.resolve() / "result.json"
    if not base_path.is_file():
        raise FileNotFoundError(f"Missing baseline trial result.json: {base_path}")
    if not cand_path.is_file():
        raise FileNotFoundError(f"Missing candidate trial result.json: {cand_path}")

    baseline = json.loads(base_path.read_text(encoding="utf-8"))
    candidate = json.loads(cand_path.read_text(encoding="utf-8"))

    task_base = str(baseline.get("task_name", ""))
    task_cand = str(candidate.get("task_name", ""))
    if not task_base or task_base != task_cand:
        raise ValueError(
            f"Ablation requires matching task_name, got {task_base!r} vs {task_cand!r}"
        )

    base_verifier = baseline.get("verifier_sha256")
    cand_verifier = candidate.get("verifier_sha256")
    if (
        not isinstance(base_verifier, str)
        or not base_verifier
        or base_verifier != cand_verifier
    ):
        raise ValueError(
            "Cannot compare assembly ablation across mismatched outcome verifiers "
            f"({base_verifier!r} vs {cand_verifier!r})"
        )

    base_assembly = _extract_assembly(baseline, "baseline")
    cand_assembly = _extract_assembly(candidate, "candidate")
    varied_axes = [
        axis_name
        for axis_name, key in ASSEMBLY_AXES
        if base_assembly[key] != cand_assembly[key]
    ]

    return {
        "schema_version": 1,
        "task_name": task_base,
        "verifier_sha256": base_verifier,
        "varied_axes": varied_axes,
        "confounded": len(varied_axes) > 1,
        "baseline_assembly": base_assembly,
        "candidate_assembly": cand_assembly,
        "deltas": {
            "reward": round(
                float(candidate.get("reward", 0.0))
                - float(baseline.get("reward", 0.0)),
                6,
            ),
            "blocking_failures": int(candidate.get("blocking_failures", 0))
            - int(baseline.get("blocking_failures", 0)),
            "checks_passed": _sum_step_metric(candidate, "checks_passed")
            - _sum_step_metric(baseline, "checks_passed"),
            "checks_total": _sum_step_metric(candidate, "checks_total")
            - _sum_step_metric(baseline, "checks_total"),
        },
    }


def _build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Zero-dependency evaluation task linter, oracle runner, regrader, "
            "rubric aligner, and ablation checker."
        )
    )
    sub = parser.add_subparsers(dest="command", required=True)

    lint_cmd = sub.add_parser("lint", help="Lint an evaluation task package")
    lint_cmd.add_argument("task_dir", type=Path)
    lint_cmd.add_argument("--contract", type=Path, default=None)
    lint_cmd.add_argument("--json", action="store_true", dest="as_json")

    oracle_cmd = sub.add_parser("oracle", help="Run a task oracle trial")
    oracle_cmd.add_argument("task_dir", type=Path)
    oracle_cmd.add_argument("--output", type=Path, required=True)
    oracle_cmd.add_argument("--solution", default="1")
    oracle_cmd.add_argument("--model-route", default=None)
    oracle_cmd.add_argument("--context-sha256", default=None)
    oracle_cmd.add_argument("--tools-sha256", default=None)
    oracle_cmd.add_argument("--contract", type=Path, default=None)
    oracle_cmd.add_argument("--json", action="store_true", dest="as_json")

    regrade_cmd = sub.add_parser(
        "regrade", help="Regrade saved trial artifacts offline"
    )
    regrade_cmd.add_argument("task_dir", type=Path)
    regrade_cmd.add_argument("--trial", type=Path, required=True)
    regrade_cmd.add_argument("--output", type=Path, required=True)
    regrade_cmd.add_argument("--contract", type=Path, default=None)
    regrade_cmd.add_argument("--json", action="store_true", dest="as_json")

    pair_cmd = sub.add_parser("pair", help="Prepare a blind A/B comparison packet")
    pair_cmd.add_argument("trial_a", type=Path)
    pair_cmd.add_argument("trial_b", type=Path)
    pair_cmd.add_argument("--seed", default=None)
    pair_cmd.add_argument("--allow-blocked", action="store_true")
    pair_cmd.add_argument("--output", type=Path, default=None)
    pair_cmd.add_argument("--json", action="store_true", dest="as_json")

    prefer_cmd = sub.add_parser(
        "prefer", help="Record a blind pairwise preference to a JSONL ledger"
    )
    prefer_cmd.add_argument("--ledger", type=Path, required=True)
    prefer_cmd.add_argument("--packet", type=Path, required=True)
    prefer_cmd.add_argument(
        "--choice", choices=sorted(VALID_PAIRWISE_CHOICES), required=True
    )
    prefer_cmd.add_argument("--rationale", default="")
    prefer_cmd.add_argument("--json", action="store_true", dest="as_json")

    tune_cmd = sub.add_parser(
        "tune-rubric",
        help="Evaluate binary rubric alignment against a pairwise preference ledger",
    )
    tune_cmd.add_argument("--ledger", type=Path, required=True)
    tune_cmd.add_argument("--rubric-scores", type=Path, required=True)
    tune_cmd.add_argument("--json", action="store_true", dest="as_json")

    ablation_cmd = sub.add_parser(
        "ablation",
        help="Check 3-axis assembly ablation and outcome deltas under one verifier",
    )
    ablation_cmd.add_argument("baseline_trial", type=Path)
    ablation_cmd.add_argument("candidate_trial", type=Path)
    ablation_cmd.add_argument("--json", action="store_true", dest="as_json")

    return parser


def _cmd_pair(args: argparse.Namespace) -> int:
    packet = prepare_pairwise_comparison(
        args.trial_a,
        args.trial_b,
        seed=args.seed,
        allow_blocked=args.allow_blocked,
    )
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(packet, indent=2) + "\n", encoding="utf-8")
    if args.as_json:
        print(json.dumps(packet, indent=2))
    else:
        print(f"PAIR: {packet['pair_id']} task={packet['task_name']}")
    return 0


def _cmd_prefer(args: argparse.Namespace) -> int:
    packet = json.loads(args.packet.read_text(encoding="utf-8"))
    entry = record_pairwise_preference(
        args.ledger, packet, args.choice, rationale=args.rationale
    )
    if args.as_json:
        print(json.dumps(entry, indent=2))
    else:
        print(
            f"PREFER: {entry['pair_id']} choice={entry['choice']} "
            f"winner={entry['winner']}"
        )
    return 0


def _cmd_tune_rubric(args: argparse.Namespace) -> int:
    lines = [
        line.strip()
        for line in args.ledger.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    preferences = [json.loads(line) for line in lines]
    rubric_scores = json.loads(args.rubric_scores.read_text(encoding="utf-8"))
    report = evaluate_rubric_alignment(preferences, rubric_scores)
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        print(
            f"RUBRIC: decisive={report['decisive_pairs']} "
            f"agreement={report['agreement_count']} "
            f"reversals={report['reversal_count']} "
            f"unexplained_ties={len(report['unexplained_ties'])}"
        )
    return 0


def _cmd_ablation(args: argparse.Namespace) -> int:
    report = compare_assembly_ablation(args.baseline_trial, args.candidate_trial)
    if args.as_json:
        print(json.dumps(report, indent=2))
    else:
        axes = ",".join(report["varied_axes"]) or "none"
        print(
            f"ABLATION: task={report['task_name']} varied_axes={axes} "
            f"confounded={report['confounded']} "
            f"reward_delta={report['deltas']['reward']}"
        )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for lint, oracle, regrade, pair, prefer, tune-rubric, ablation."""
    args = _build_cli_parser().parse_args(argv)
    if args.command == "lint":
        report = lint_task(args.task_dir, contract_path=args.contract)
        if args.as_json:
            print(json.dumps(report.to_dict(), indent=2))
        else:
            status = "PASS" if report.ok else "FAIL"
            print(f"{status}: {report.task_dir} ({len(report.issues)} issue(s))")
            for issue in report.issues:
                print(f"- [{issue.rule}] {issue.path}: {issue.message}")
        return 0 if report.ok else 1

    if args.command == "oracle":
        result = run_oracle_trial(
            args.task_dir,
            args.output,
            solution_id=args.solution,
            contract_path=args.contract,
            model_route=args.model_route,
            context_sha256=args.context_sha256,
            tools_sha256=args.tools_sha256,
        )
        if args.as_json:
            print(json.dumps(result.to_dict(), indent=2))
        else:
            status = "PASS" if result.passed else "FAIL"
            print(
                f"{status}: {result.task_name} solution={result.solution_id} "
                f"reward={result.reward} blocking_failures={result.blocking_failures}"
            )
        return 0 if result.passed else 1

    if args.command == "regrade":
        result = regrade_trial(
            args.task_dir,
            args.trial,
            args.output,
            contract_path=args.contract,
        )
        if args.as_json:
            print(json.dumps(result.to_dict(), indent=2))
        else:
            status = "PASS" if result.passed else "FAIL"
            print(
                f"{status}: regraded {result.task_name} "
                f"reward={result.reward} blocking_failures={result.blocking_failures}"
            )
        return 0 if result.passed else 1

    if args.command == "pair":
        return _cmd_pair(args)
    if args.command == "prefer":
        return _cmd_prefer(args)
    if args.command == "ablation":
        return _cmd_ablation(args)
    return _cmd_tune_rubric(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
