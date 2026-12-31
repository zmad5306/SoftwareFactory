"""Fail-closed verification hygiene & per-test slow-latency parser."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from vibefab.config import ResolvedVerificationHygieneConfig
from vibefab.models import CommandEvidence

# ---------------------------------------------------------------------------
# Per-test timing regexes across Rust (libtest / cargo-nextest), pytest, Go,
# and Vitest / Jest.
# ---------------------------------------------------------------------------

# Rust libtest native stall warning:
#   test crypto::argon2::test_high_memory has been running for over 60 seconds
_RUST_STALL_RE = re.compile(
    r"^\s*test\s+(?P<name>\S+)\s+has been running for over\s+(?P<secs>\d+(?:\.\d+)?)\s+seconds\b",
    re.IGNORECASE,
)

# Rust libtest `--report-time` output:
#   test crypto::argon2::test_kdf ... ok <61.23s>
#   test crypto::argon2::test_kdf ... FAILED <18.50s>
_RUST_TIMED_RE = re.compile(
    r"^\s*test\s+(?P<name>\S+)\s+\.\.\.\s+(?:ok|FAILED)\s+<(?P<secs>\d+(?:\.\d+)?)s>\s*$"
)

# cargo-nextest output:
#   PASS [  61.230s] veil-crypto::argon2 test_kdf_bounds
#   SLOW [> 60.000s] veil-crypto::argon2 test_kdf_bounds
_RUST_NEXTEST_RE = re.compile(
    r"^\s*(?P<status>PASS|FAIL|SLOW|LEAK)\s+\[\s*(?:>\s*)?(?P<secs>\d+(?:\.\d+)?)s\]\s+(?P<name>.+?)\s*$"
)

# pytest `--durations` output:
#   24.31s call     tests/test_kdf.py::test_argon2_ceiling
_PYTEST_DURATION_RE = re.compile(
    r"^\s*(?P<secs>\d+(?:\.\d+)?)s\s+(?:call|setup|teardown)\s+(?P<name>\S.*?)\s*$"
)

# pytest verbose / plugin inline bracket timing:
#   tests/test_kdf.py::test_argon2_ceiling PASSED [18.42s]
_PYTEST_INLINE_RE = re.compile(
    r"^\s*(?P<name>\S+::\S+)\s+(?:PASSED|FAILED|ERROR)\b.*?\[(?P<secs>\d+(?:\.\d+)?)s\]\s*$"
)

# Go `go test -v` output:
#   --- PASS: TestArgon2Params (21.34s)
_GO_TEST_RE = re.compile(
    r"^\s*---\s+(?:PASS|FAIL):\s+(?P<name>\S+)\s+\((?P<secs>\d+(?:\.\d+)?)s\)\s*$"
)

# Vitest / Jest per-test / per-suite timing:
#   ✓ derives key safely (16250 ms)
#   ✓ derives key safely (18.4 s)
#   ✓ derives key safely 16250ms
#   PASS src/kdf.test.ts (19.2 s)
_JS_PAREN_RE = re.compile(
    r"^\s*(?:[✓✗×√]|PASS|FAIL)\s+(?P<name>.+?)\s+\((?P<val>\d+(?:\.\d+)?)\s*(?P<unit>ms|s)\)\s*$"
)
_JS_TRAILING_RE = re.compile(
    r"^\s*[✓✗×√]\s+(?P<name>.+?)\s+(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>ms|s)\s*$"
)


def _iter_output_lines(evidence: CommandEvidence) -> list[str]:
    lines: list[str] = []
    if evidence.stdout:
        lines.extend(evidence.stdout.splitlines())
    if evidence.stderr:
        lines.extend(evidence.stderr.splitlines())
    return lines


def detect_silent_skips(
    evidence: CommandEvidence,
    patterns: Sequence[str],
) -> list[str]:
    """Detect silent-skip lines in a command that exited 0 despite a missing tool/check."""
    if evidence.exit_code != 0 or not patterns:
        return []

    compiled: list[tuple[str, re.Pattern[str]]] = []
    for raw in patterns:
        cleaned = raw.strip()
        if not cleaned:
            continue
        try:
            compiled.append((cleaned, re.compile(cleaned, re.IGNORECASE)))
        except re.error:
            continue

    if not compiled:
        return []

    warnings: list[str] = []
    seen_lines: set[str] = set()
    for line in _iter_output_lines(evidence):
        stripped = line.strip()
        if not stripped or stripped in seen_lines:
            continue
        for raw_pat, regex in compiled:
            if regex.search(stripped):
                seen_lines.add(stripped)
                snippet = stripped[:200] + ("…" if len(stripped) > 200 else "")
                warnings.append(
                    f"Silent-skip detected in `{evidence.name}` (exit 0, matched `{raw_pat}`): {snippet}"
                )
                break
    return warnings


def parse_slow_tests(
    evidence: CommandEvidence,
    max_single_test_seconds: float,
) -> list[dict[str, Any]]:
    """Parse per-test timing lines from stdout/stderr and return tests exceeding the threshold."""
    if max_single_test_seconds <= 0:
        return []

    observed: dict[str, dict[str, Any]] = {}

    def _record(name: str, duration_seconds: float, runner: str, *, stalled: bool = False) -> None:
        clean_name = name.strip()
        if not clean_name:
            return
        exceeds = (
            duration_seconds >= max_single_test_seconds
            if stalled
            else duration_seconds > max_single_test_seconds
        )
        if not exceeds:
            return
        prev = observed.get(clean_name)
        rounded = round(duration_seconds, 3)
        if prev is None or rounded > float(prev["duration_seconds"]) or (stalled and not prev["stalled"]):
            observed[clean_name] = {
                "test": clean_name,
                "duration_seconds": max(rounded, float(prev["duration_seconds"])) if prev else rounded,
                "runner": runner,
                "threshold_seconds": max_single_test_seconds,
                "stalled": bool(stalled or (prev["stalled"] if prev else False)),
            }

    for line in _iter_output_lines(evidence):
        if not line.strip():
            continue

        m = _RUST_STALL_RE.match(line)
        if m:
            _record(m.group("name"), float(m.group("secs")), "rust", stalled=True)
            continue

        m = _RUST_TIMED_RE.match(line)
        if m:
            _record(m.group("name"), float(m.group("secs")), "rust")
            continue

        m = _RUST_NEXTEST_RE.match(line)
        if m:
            is_slow = m.group("status").upper() == "SLOW"
            _record(m.group("name"), float(m.group("secs")), "cargo-nextest", stalled=is_slow)
            continue

        m = _PYTEST_DURATION_RE.match(line)
        if m:
            _record(m.group("name"), float(m.group("secs")), "pytest")
            continue

        m = _PYTEST_INLINE_RE.match(line)
        if m:
            _record(m.group("name"), float(m.group("secs")), "pytest")
            continue

        m = _GO_TEST_RE.match(line)
        if m:
            _record(m.group("name"), float(m.group("secs")), "go")
            continue

        m = _JS_PAREN_RE.match(line) or _JS_TRAILING_RE.match(line)
        if m:
            val = float(m.group("val"))
            unit = m.group("unit").lower()
            secs = val / 1000.0 if unit == "ms" else val
            _record(m.group("name"), secs, "js")
            continue

    return sorted(
        observed.values(),
        key=lambda item: (-float(item["duration_seconds"]), str(item["test"])),
    )


def analyze_command_hygiene(
    evidence: CommandEvidence,
    hygiene_config: ResolvedVerificationHygieneConfig,
) -> tuple[list[str], list[dict[str, Any]]]:
    """Analyze a single `CommandEvidence` for silent skips and slow/stalled individual tests."""
    warnings = detect_silent_skips(evidence, hygiene_config.fail_on_silent_skip_patterns)
    slow_tests = parse_slow_tests(evidence, hygiene_config.max_single_test_seconds)

    for entry in slow_tests:
        test_name = str(entry["test"])
        secs = float(entry["duration_seconds"])
        threshold = float(entry["threshold_seconds"])
        runner = str(entry["runner"])
        if entry.get("stalled"):
            warnings.append(
                f"Slow/stalled test in `{evidence.name}`: `{test_name}` ran >{secs:g}s "
                f"(exceeds {threshold:g}s threshold, runner={runner})"
            )
        else:
            warnings.append(
                f"Slow test in `{evidence.name}`: `{test_name}` took {secs:.2f}s "
                f"(exceeds {threshold:g}s threshold, runner={runner})"
            )

    return warnings, slow_tests


def apply_verification_hygiene(
    evidence: CommandEvidence,
    hygiene_config: ResolvedVerificationHygieneConfig,
) -> CommandEvidence:
    """Populate `hygiene_warnings` and `slow_tests` on `evidence` in place and return it."""
    warnings, slow_tests = analyze_command_hygiene(evidence, hygiene_config)
    evidence.hygiene_warnings = warnings
    evidence.slow_tests = slow_tests
    return evidence


def collect_hygiene_findings(
    evidence_list: Sequence[CommandEvidence],
) -> tuple[list[str], list[dict[str, Any]]]:
    """Aggregate all hygiene warnings and slow tests across a list of command evidence."""
    all_warnings: list[str] = []
    all_slow: list[dict[str, Any]] = []
    for ev in evidence_list:
        for w in ev.hygiene_warnings:
            if w not in all_warnings:
                all_warnings.append(w)
        for st in ev.slow_tests:
            entry = dict(st)
            entry.setdefault("command", ev.name)
            all_slow.append(entry)
    return all_warnings, all_slow


def format_hygiene_warnings_block(evidence_list: Sequence[CommandEvidence]) -> str:
    """Render a high-visibility Markdown summary of verification hygiene warnings for prompts/PRs."""
    warnings, slow_tests = collect_hygiene_findings(evidence_list)
    if not warnings and not slow_tests:
        return ""

    lines: list[str] = [
        "**Verification Hygiene Alerts Detected** (do NOT ignore — inspect for silent tool skips or slow/DoS tests):"
    ]
    for w in warnings:
        lines.append(f"- {w}")
    if slow_tests and not warnings:
        for st in slow_tests:
            lines.append(
                f"- Slow test `{st.get('test')}` ({st.get('duration_seconds')}s > "
                f"{st.get('threshold_seconds')}s, runner={st.get('runner')})"
            )
    return "\n".join(lines)
