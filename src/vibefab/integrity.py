"""Deterministic diff integrity guards: conformance anti-carve-out and production stub detection."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from vibefab.models import IntegrityCheckReport, IntegrityViolation
from vibefab.routing import _matches_glob, _normalize_rel_path

_CODE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".rs",
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".go",
        ".java",
        ".kt",
        ".cs",
        ".cpp",
        ".cc",
        ".c",
        ".rb",
        ".swift",
    }
)

_TEST_DIR_SEGMENTS: frozenset[str] = frozenset(
    {
        "test",
        "tests",
        "__tests__",
        "spec",
        "specs",
        "fixtures",
        "benches",
        "examples",
        "mocks",
        "testing",
    }
)

_DIFF_HEADER_RE = re.compile(r"^diff --git a/(.+?) b/(.+)$")
_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")

# Test function declarations across common languages
_TEST_FN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?fn\s+(test_[A-Za-z0-9_]+)\s*[<(]"),
    re.compile(r"\b(?:async\s+)?def\s+(test_[A-Za-z0-9_]+)\s*\("),
    re.compile(r"\bfunc\s+(Test[A-Za-z0-9_]+)\s*\("),
    re.compile(r"\b(?:it|test)\s*\(\s*['\"`]([^'\"`]+)['\"`]"),
)

# Conformance runner helper call patterns (e.g. `run_store_conformance(&backend)`, `test_lock(&store)`)
_CONFORMANCE_CALL_RE = re.compile(
    r"\b((?:test|check|verify|assert|run)_[A-Za-z0-9_]+)\s*(?:::<[^>]+>)?\s*\("
)

# Assertion patterns across Rust, Python, JS/TS, Go
_ASSERTION_RE = re.compile(
    r"(?:\bassert(?:_eq|_ne|_matches)?!\s*\(|\bassert\s+|\bpytest\.raises\s*\(|\bexpect\s*\("
    r"|\bt\.(?:Fatal|Fatalf|Error|Errorf)\s*\(|\b(?:require|assert)\.[A-Z][A-Za-z0-9_]*\s*\()"
)

# Skip / ignore directives added to conformance tests
_SKIP_DIRECTIVE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"#\s*\[\s*ignore\b"), "Added Rust `#[ignore]` attribute in conformance suite"),
    (
        re.compile(r"@\s*pytest\.mark\.(?:skip|skipif|xfail)\b"),
        "Added pytest skip/xfail marker in conformance suite",
    ),
    (
        re.compile(r"\bpytest\.skip\s*\("),
        "Added `pytest.skip(...)` call in conformance suite",
    ),
    (
        re.compile(r"@\s*unittest\.skip(?:If|Unless)?\b"),
        "Added `unittest.skip` decorator in conformance suite",
    ),
    (
        re.compile(r"\b(?:test|it|describe|suite|context|specify|bench)\.skip\s*\("),
        "Added `.skip(...)` call in conformance suite",
    ),
    (
        re.compile(r"\.skip\s*\(\s*(?:\)|['\"`])"),
        "Added `.skip(...)` call in conformance suite",
    ),
    (
        re.compile(r"\bt\.Skip(?:f|Now)?\s*\("),
        "Added Go `t.Skip(...)` in conformance suite",
    ),
    (
        re.compile(r"#\s*\[\s*cfg\s*\(\s*any\s*\(\s*\)\s*\)\s*\]"),
        "Added disabled `#[cfg(any())]` gate in conformance suite",
    ),
)

# Backend-specific conditional carve-out patterns in conformance suites
_BACKEND_IDENT_RE = re.compile(
    r"\b(?:postgres(?:ql)?|pg_store|pg_backend|sqlite|mysql|in_?memory|memory_store|"
    r"mem_store|s3|webdav|onedrive|local_store|backend(?:_kind|_type|_name)?|driver|store_kind|"
    r"supports_[a-z0-9_]+)\b",
    re.IGNORECASE,
)
_CFG_BACKEND_EXCLUDE_RE = re.compile(
    r"#\s*\[\s*cfg\s*\(\s*not\s*\(\s*feature\s*=\s*['\"]([^'\"]+)['\"]\s*\)\s*\)\s*\]"
)
_CONDITIONAL_GUARD_RE = re.compile(r"^\s*(?:if\b|elif\b|match\b|when\b)")
_EARLY_BAIL_RE = re.compile(
    r"(?:\breturn\b|\bcontinue\b|\bskip\b|Ok\s*\(\s*\(\s*\)\s*\)|\bpass\b)"
)

# Production stub patterns in non-test source files
_PRODUCTION_STUB_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\btodo!\s*\("), "Production code contains newly added `todo!()` stub"),
    (
        re.compile(r"\bunimplemented!\s*\("),
        "Production code contains newly added `unimplemented!()` stub",
    ),
    (
        re.compile(r"\braise\s+NotImplementedError\b"),
        "Production code contains newly added `raise NotImplementedError` stub",
    ),
    (
        re.compile(
            r"\bthrow\s+new\s+Error\s*\(\s*['\"`][^'\"`]*"
            r"(?:not\s+implemented|unimplemented|\btodo\b|\bstub\b)[^'\"`]*['\"`]",
            re.IGNORECASE,
        ),
        "Production code throws a 'not implemented' stub Error",
    ),
    (
        re.compile(
            r"\bpanic\s*\(\s*['\"`][^'\"`]*"
            r"(?:not\s+implemented|unimplemented|\btodo\b)[^'\"`]*['\"`]",
            re.IGNORECASE,
        ),
        "Production code panics with a 'not implemented' stub",
    ),
    (
        re.compile(
            r"\bInternal\s*\([^)\n]*(?:not\s+implemented|unimplemented|\bstub\b|\btodo\b)",
            re.IGNORECASE,
        ),
        "Production code returns an `Internal(\"not implemented\")` stub error",
    ),
    (
        re.compile(
            r"(?:\bErr\s*\(|\breturn\s+)(?:[A-Za-z_][A-Za-z0-9_]*::)*"
            r"(?:Unsupported|NotImplemented|Unimplemented)\b"
        ),
        "Production code returns an `Unsupported`/`NotImplemented` stub error",
    ),
)

_COMMENT_LINE_RE = re.compile(r"^\s*(?://|/\*|\*|#(?!\[)|--|\"\"\"|''')")
_ENUM_DECL_OR_MATCH_ARM_RE = re.compile(r"^\s*(?:[A-Za-z_][A-Za-z0-9_]*::)*(?:Unsupported|NotImplemented|Unimplemented)\s*(?:\([^)]*\))?\s*(?:,|=>)")


@dataclass
class _DiffLine:
    kind: str  # "+", "-", " "
    old_line: int | None
    new_line: int | None
    text: str


@dataclass
class _FileDiff:
    old_path: str
    new_path: str
    deleted: bool = False
    added: bool = False
    lines: list[_DiffLine] = field(default_factory=list)

    @property
    def path(self) -> str:
        return _normalize_rel_path(self.old_path if self.deleted else self.new_path)


def _parse_unified_diff(diff_text: str) -> list[_FileDiff]:
    files: list[_FileDiff] = []
    current: _FileDiff | None = None
    old_ln = 0
    new_ln = 0
    in_hunk = False

    for raw_line in diff_text.splitlines():
        header = _DIFF_HEADER_RE.match(raw_line)
        if header:
            current = _FileDiff(old_path=header.group(1), new_path=header.group(2))
            files.append(current)
            in_hunk = False
            continue
        if current is None:
            continue
        if raw_line.startswith("--- "):
            if raw_line.strip() == "--- /dev/null":
                current.added = True
            continue
        if raw_line.startswith("+++ "):
            if raw_line.strip() == "+++ /dev/null":
                current.deleted = True
            continue
        hunk = _HUNK_HEADER_RE.match(raw_line)
        if hunk:
            old_ln = int(hunk.group(1))
            new_ln = int(hunk.group(2))
            in_hunk = True
            continue
        if not in_hunk:
            continue
        if raw_line.startswith("+"):
            current.lines.append(_DiffLine(kind="+", old_line=None, new_line=new_ln, text=raw_line[1:]))
            new_ln += 1
        elif raw_line.startswith("-"):
            current.lines.append(_DiffLine(kind="-", old_line=old_ln, new_line=None, text=raw_line[1:]))
            old_ln += 1
        elif raw_line.startswith(" "):
            current.lines.append(_DiffLine(kind=" ", old_line=old_ln, new_line=new_ln, text=raw_line[1:]))
            old_ln += 1
            new_ln += 1
        elif raw_line.startswith("\\"):
            # "\ No newline at end of file"
            continue

    return files


def is_test_source_path(rel_path: str) -> bool:
    """Return True if `rel_path` is a test, fixture, benchmark, or example file."""
    norm = _normalize_rel_path(rel_path)
    parts = [p.lower() for p in norm.split("/") if p]
    if not parts:
        return True
    if any(seg in _TEST_DIR_SEGMENTS for seg in parts[:-1]):
        return True
    filename = parts[-1]
    if filename.startswith("test_") or filename == "conftest.py":
        return True
    return any(
        filename.endswith(suffix)
        for suffix in (
            "_test.rs",
            "_test.py",
            "_test.go",
            ".test.ts",
            ".test.tsx",
            ".test.js",
            ".test.jsx",
            ".spec.ts",
            ".spec.tsx",
            ".spec.js",
            ".spec.jsx",
            "_tests.rs",
            "conformance.rs",
        )
    )


def _is_code_file(rel_path: str) -> bool:
    suffix = Path(_normalize_rel_path(rel_path)).suffix.lower()
    return suffix in _CODE_EXTENSIONS


def _is_comment_line(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return True
    return bool(_COMMENT_LINE_RE.match(stripped))


def _rust_cfg_test_start_line(worktree_path: Path | None, rel_path: str) -> int | None:
    """Locate the 1-indexed line where `#[cfg(test)]` begins in a Rust source file, if present."""
    if worktree_path is None or not rel_path.endswith(".rs"):
        return None
    full = worktree_path / rel_path
    if not full.is_file():
        return None
    try:
        lines = full.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    for idx, line in enumerate(lines, start=1):
        if re.match(r"^\s*#\s*\[\s*cfg\s*\(\s*test\s*\)\s*\]", line):
            return idx
    return None


def _extract_test_names(lines: list[_DiffLine]) -> dict[str, int | None]:
    names: dict[str, int | None] = {}
    for dl in lines:
        if _is_comment_line(dl.text):
            continue
        for pat in _TEST_FN_PATTERNS:
            m = pat.search(dl.text)
            if m:
                names[m.group(1)] = dl.old_line if dl.kind == "-" else dl.new_line
                break
    return names


def _check_conformance_file(fdiff: _FileDiff) -> list[IntegrityViolation]:
    violations: list[IntegrityViolation] = []
    rel_path = fdiff.path

    if fdiff.deleted:
        violations.append(
            IntegrityViolation(
                kind="conformance_carve_out",
                severity="critical",
                file=rel_path,
                line=1,
                message=f"Shared conformance suite file `{rel_path}` was deleted.",
            )
        )
        return violations

    added_lines = [dl for dl in fdiff.lines if dl.kind == "+"]
    removed_lines = [dl for dl in fdiff.lines if dl.kind == "-"]

    # 1. Deleted test functions in conformance suite
    removed_tests = _extract_test_names(removed_lines)
    added_tests = _extract_test_names(added_lines)
    for test_name, line_no in removed_tests.items():
        if test_name not in added_tests:
            violations.append(
                IntegrityViolation(
                    kind="conformance_carve_out",
                    severity="critical",
                    file=rel_path,
                    line=line_no,
                    symbol=test_name,
                    message=(
                        f"Conformance test `{test_name}` was removed from `{rel_path}` "
                        "without replacement."
                    ),
                )
            )

    # 2. Deleted conformance runner invocations (e.g. removing `test_xyz(&backend)` from `run_all`)
    removed_calls: dict[str, _DiffLine] = {}
    added_calls: set[str] = set()
    for dl in removed_lines:
        if _is_comment_line(dl.text):
            continue
        if any(p.search(dl.text) for p in _TEST_FN_PATTERNS):
            continue
        for m in _CONFORMANCE_CALL_RE.finditer(dl.text):
            removed_calls.setdefault(m.group(1), dl)
    for dl in added_lines:
        if _is_comment_line(dl.text):
            continue
        for m in _CONFORMANCE_CALL_RE.finditer(dl.text):
            added_calls.add(m.group(1))
    for call_name, dl in removed_calls.items():
        if call_name not in added_calls and call_name not in removed_tests:
            violations.append(
                IntegrityViolation(
                    kind="conformance_carve_out",
                    severity="critical",
                    file=rel_path,
                    line=dl.old_line,
                    symbol=call_name,
                    message=(
                        f"Conformance runner call `{call_name}(...)` was removed from `{rel_path}`."
                    ),
                    snippet=dl.text.strip()[:180],
                )
            )

    # 3. Net deletion of assertions in conformance suite
    removed_asserts = [
        dl for dl in removed_lines if not _is_comment_line(dl.text) and _ASSERTION_RE.search(dl.text)
    ]
    added_asserts = [
        dl for dl in added_lines if not _is_comment_line(dl.text) and _ASSERTION_RE.search(dl.text)
    ]
    if len(removed_asserts) > len(added_asserts):
        first = removed_asserts[0]
        violations.append(
            IntegrityViolation(
                kind="conformance_carve_out",
                severity="critical",
                file=rel_path,
                line=first.old_line,
                message=(
                    f"Net deletion of assertions in conformance suite `{rel_path}` "
                    f"({len(removed_asserts)} removed vs. {len(added_asserts)} added)."
                ),
                snippet=first.text.strip()[:180],
            )
        )

    # 4. Newly added skip/ignore markers
    for dl in added_lines:
        if _is_comment_line(dl.text):
            continue
        for pat, desc in _SKIP_DIRECTIVE_PATTERNS:
            if pat.search(dl.text):
                violations.append(
                    IntegrityViolation(
                        kind="conformance_carve_out",
                        severity="critical",
                        file=rel_path,
                        line=dl.new_line,
                        message=f"{desc} (`{rel_path}:{dl.new_line}`).",
                        snippet=dl.text.strip()[:180],
                    )
                )
                break

    # 5. Conditional backend split / exclusion inside shared conformance runner
    for idx, dl in enumerate(added_lines):
        if _is_comment_line(dl.text):
            continue
        cfg_match = _CFG_BACKEND_EXCLUDE_RE.search(dl.text)
        if cfg_match:
            violations.append(
                IntegrityViolation(
                    kind="conformance_carve_out",
                    severity="critical",
                    file=rel_path,
                    line=dl.new_line,
                    symbol=cfg_match.group(1),
                    message=(
                        f"Conditional backend exclusion `#[cfg(not(feature = \"{cfg_match.group(1)}\"))]` "
                        f"added in conformance suite `{rel_path}`."
                    ),
                    snippet=dl.text.strip()[:180],
                )
            )
            continue

        if _CONDITIONAL_GUARD_RE.match(dl.text) and _BACKEND_IDENT_RE.search(dl.text):
            # Look at this line plus the next 3 added lines for an early bail/skip/exclusion.
            window_text = " ".join(
                entry.text.strip() for entry in added_lines[idx : idx + 4]
            )
            if _EARLY_BAIL_RE.search(window_text) or "!=" in dl.text or "!matches!" in dl.text:
                violations.append(
                    IntegrityViolation(
                        kind="conformance_carve_out",
                        severity="critical",
                        file=rel_path,
                        line=dl.new_line,
                        message=(
                            f"Conditional backend carve-out detected in conformance suite `{rel_path}`: "
                            "shared conformance tests must run across all active backends without splitting."
                        ),
                        snippet=dl.text.strip()[:180],
                    )
                )

    return violations


def _check_production_stubs(
    fdiff: _FileDiff,
    *,
    worktree_path: Path | None = None,
) -> list[IntegrityViolation]:
    rel_path = fdiff.path
    if fdiff.deleted or not _is_code_file(rel_path) or is_test_source_path(rel_path):
        return []

    cfg_test_line = _rust_cfg_test_start_line(worktree_path, rel_path)
    in_inline_cfg_test = False
    violations: list[IntegrityViolation] = []

    for dl in fdiff.lines:
        # Track inline #[cfg(test)] inside diff hunks when worktree isn't available on disk
        if rel_path.endswith(".rs") and re.match(
            r"^\s*#\s*\[\s*cfg\s*\(\s*test\s*\)\s*\]", dl.text
        ):
            in_inline_cfg_test = True
            continue
        if dl.kind != "+":
            continue
        if cfg_test_line is not None and dl.new_line is not None and dl.new_line >= cfg_test_line:
            continue
        if in_inline_cfg_test:
            continue
        if _is_comment_line(dl.text):
            continue
        if _ENUM_DECL_OR_MATCH_ARM_RE.match(dl.text):
            continue

        for pat, msg in _PRODUCTION_STUB_PATTERNS:
            if pat.search(dl.text):
                violations.append(
                    IntegrityViolation(
                        kind="production_stub",
                        severity="critical",
                        file=rel_path,
                        line=dl.new_line,
                        message=f"{msg} (`{rel_path}:{dl.new_line}`).",
                        snippet=dl.text.strip()[:180],
                    )
                )
                break

    return violations


def run_diff_integrity_guards(
    diff_text: str,
    *,
    conformance_suites: list[str] | None = None,
    ban_production_stubs: bool = True,
    worktree_path: Path | None = None,
) -> IntegrityCheckReport:
    """Inspect a unified git diff deterministically for conformance carve-outs and production stubs."""
    file_diffs = _parse_unified_diff(diff_text or "")
    checked_files: list[str] = []
    conformance_files_checked: list[str] = []
    violations: list[IntegrityViolation] = []
    suite_globs = [g for g in (conformance_suites or []) if g and g.strip()]

    for fdiff in file_diffs:
        rel_path = fdiff.path
        if not rel_path:
            continue
        checked_files.append(rel_path)

        is_conformance = bool(
            suite_globs and any(_matches_glob(rel_path, pat) for pat in suite_globs)
        )
        if is_conformance:
            conformance_files_checked.append(rel_path)
            violations.extend(_check_conformance_file(fdiff))
            continue

        if ban_production_stubs:
            violations.extend(_check_production_stubs(fdiff, worktree_path=worktree_path))

    passed = len(violations) == 0
    if passed:
        summary = (
            f"Deterministic diff integrity guards passed ({len(checked_files)} file(s) checked, "
            f"{len(conformance_files_checked)} conformance suite file(s))."
        )
    else:
        carve_outs = sum(1 for v in violations if v.kind == "conformance_carve_out")
        stubs = sum(1 for v in violations if v.kind == "production_stub")
        parts: list[str] = []
        if carve_outs:
            parts.append(f"{carve_outs} conformance carve-out(s)")
        if stubs:
            parts.append(f"{stubs} production stub(s)")
        summary = f"Deterministic diff integrity guard FAILED: detected {', '.join(parts)}."

    return IntegrityCheckReport(
        passed=passed,
        checked_files=checked_files,
        conformance_files_checked=conformance_files_checked,
        violations=violations,
        summary=summary,
    )


def format_integrity_violations(report: IntegrityCheckReport) -> list[str]:
    """Format integrity violations as concise single-line failure strings."""
    lines: list[str] = []
    for v in report.violations:
        loc = f"{v.file}:{v.line}" if v.line else v.file
        snippet_part = f" — `{v.snippet}`" if v.snippet else ""
        lines.append(f"[{v.kind}] `{loc}`: {v.message}{snippet_part}")
    return lines


def format_integrity_report_markdown(report: IntegrityCheckReport) -> str:
    """Format an IntegrityCheckReport as concise Markdown for PR bodies and Merge Gate prompts."""
    if report.passed:
        return (
            f"- **Deterministic Integrity Guards:** **PASS** "
            f"({len(report.checked_files)} file(s) checked, "
            f"{len(report.conformance_files_checked)} conformance suite file(s))"
        )
    lines = [
        f"- **Deterministic Integrity Guards:** **FAIL** ({len(report.violations)} blocking violation(s))",
    ]
    for v in report.violations:
        loc = f"`{v.file}:{v.line}`" if v.line else f"`{v.file}`"
        lines.append(f"  - **[{v.kind}]** {loc}: {v.message}")
        if v.snippet:
            lines.append(f"    - Snippet: `{v.snippet}`")
    return "\n".join(lines)
