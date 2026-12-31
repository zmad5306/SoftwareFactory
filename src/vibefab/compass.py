"""Deterministic 0-token Symbol Compass extractor for Build context priming.

Extracts public interfaces and signatures (without function bodies) from planned
files and key sibling module files so local Build models immediately see exact
trait/struct/enum/class/function signatures without wasting steps grepping.
"""

from __future__ import annotations

import re
from pathlib import Path

from vibefab.routing import _normalize_rel_path

__all__ = ["build_symbol_compass", "extract_file_signatures"]

_RUST_EXTS = {".rs"}
_PYTHON_EXTS = {".py"}
_TS_JS_EXTS = {".ts", ".tsx", ".js", ".jsx", ".mts", ".cts"}
_GO_EXTS = {".go"}
_SUPPORTED_EXTS = _RUST_EXTS | _PYTHON_EXTS | _TS_JS_EXTS | _GO_EXTS

_SIBLING_PRIORITY_FILES: dict[str, tuple[str, ...]] = {
    "rust": ("mod.rs", "lib.rs", "error.rs", "errors.rs", "types.rs"),
    "python": ("models.py", "types.py", "errors.py", "exceptions.py", "__init__.py"),
    "ts": ("types.ts", "models.ts", "index.ts"),
    "go": ("types.go", "errors.go", "interfaces.go"),
}

_RUST_DECL_RE = re.compile(
    r"^(?:pub(?:\s*\([^)]*\))?\s+)?"
    r"(?:(?:default|unsafe|async|const|extern(?:\s+\"[^\"]+\")?)\s+)*"
    r"(trait|struct|enum|type|fn|const)\b"
)
_RUST_PUB_PREFIX_RE = re.compile(r"^pub(?:\s*\([^)]*\))?\s+")
_RUST_IMPL_RE = re.compile(r"^(?:unsafe\s+)?impl\b")
_RUST_CFG_TEST_RE = re.compile(r"^#\s*\[\s*cfg\s*\(\s*test\s*\)\s*\]")

_PY_CLASS_RE = re.compile(r"^(\s*)class\s+[A-Za-z_][A-Za-z0-9_]*")
_PY_DEF_RE = re.compile(r"^(\s*)(?:async\s+)?def\s+[A-Za-z_][A-Za-z0-9_]*")

_TS_EXPORT_DECL_RE = re.compile(
    r"^export\s+(?:default\s+)?(?:declare\s+)?(?:abstract\s+)?(?:async\s+)?"
    r"(?:interface|type|class|enum|function)\b"
)
_TS_EXPORT_CONST_FN_RE = re.compile(
    r"^export\s+(?:declare\s+)?const\s+[A-Za-z_$][A-Za-z0-9_$]*\s*(?::[^=]+)?=\s*(?:async\s+)?\("
)

_GO_TYPE_RE = re.compile(r"^type\s+[A-Z][A-Za-z0-9_]*\b")
_GO_FUNC_RE = re.compile(r"^func\s+(?:\([^)]*\)\s*)?[A-Z][A-Za-z0-9_]*\s*(?:\[[^\]]*\])?\s*\(")


def _collapse_ws(text: str) -> str:
    return " ".join(text.split()).strip()


def _strip_line_comment(line: str, prefix: str) -> str:
    """Strip a simple trailing single-line comment outside quotes."""
    in_single = False
    in_double = False
    escaped = False
    plen = len(prefix)
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and (in_single or in_double):
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif not in_single and not in_double and line[idx : idx + plen] == prefix:
            return line[:idx]
    return line


def _brace_delta(line: str) -> int:
    """Count net `{` minus `}` outside string/char literals and `//` comments."""
    cleaned = _strip_line_comment(line, "//")
    delta = 0
    in_double = False
    escaped = False
    for ch in cleaned:
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == '"':
            in_double = not in_double
            continue
        if not in_double:
            if ch == "{":
                delta += 1
            elif ch == "}":
                delta -= 1
    return delta


def _collect_c_style_header(
    lines: list[str],
    start_idx: int,
    *,
    max_lines: int = 8,
) -> tuple[str, int]:
    """Collect a Rust/TS/Go declaration header up to `{` or `;`, stripping any body."""
    parts: list[str] = []
    idx = start_idx
    end_limit = min(len(lines), start_idx + max_lines)
    while idx < end_limit:
        raw = _strip_line_comment(lines[idx], "//").strip()
        if not raw:
            idx += 1
            continue
        # Stop at the first `{` or `;` at the header boundary.
        brace_pos = raw.find("{")
        semi_pos = raw.find(";")
        cut_pos = -1
        keep_semi = False
        if brace_pos != -1 and (semi_pos == -1 or brace_pos < semi_pos):
            cut_pos = brace_pos
        elif semi_pos != -1:
            cut_pos = semi_pos
            keep_semi = True

        if cut_pos != -1:
            prefix = raw[: cut_pos + (1 if keep_semi else 0)].strip()
            if prefix:
                parts.append(prefix)
            return _collapse_ws(" ".join(parts)), idx
        parts.append(raw)
        idx += 1
    return _collapse_ws(" ".join(parts)), max(start_idx, idx - 1)


def _extract_rust_signatures(text: str) -> list[str]:
    """Extract public Rust types, traits, impl headers, and fn signatures without bodies."""
    lines = text.splitlines()
    results: list[str] = []
    brace_depth = 0
    in_cfg_test = False
    cfg_test_pending = False
    cfg_test_depth = 0
    in_trait_depth: int | None = None
    in_impl_depth: int | None = None

    idx = 0
    while idx < len(lines):
        raw_line = lines[idx]
        stripped = raw_line.strip()

        if _RUST_CFG_TEST_RE.match(stripped):
            cfg_test_pending = True
            idx += 1
            continue

        if cfg_test_pending:
            if stripped.startswith("#[") or not stripped or stripped.startswith("//"):
                idx += 1
                continue
            cfg_test_pending = False
            delta = _brace_delta(raw_line)
            if delta > 0:
                in_cfg_test = True
                cfg_test_depth = brace_depth
                brace_depth += delta
                idx += 1
                continue

        if in_cfg_test:
            brace_depth += _brace_delta(raw_line)
            if brace_depth <= cfg_test_depth:
                in_cfg_test = False
            idx += 1
            continue

        if not stripped or stripped.startswith("//") or stripped.startswith("/*") or stripped.startswith("*"):
            idx += 1
            continue

        if stripped.startswith("#["):
            idx += 1
            continue

        line_no = idx + 1
        delta = _brace_delta(raw_line)

        # Top-level (or shallow module) declarations
        if brace_depth == 0:
            if _RUST_IMPL_RE.match(stripped):
                header, end_idx = _collect_c_style_header(lines, idx)
                if header:
                    results.append(f"- L{line_no}: `{header}`")
                block_delta = sum(_brace_delta(lines[k]) for k in range(idx, end_idx + 1))
                brace_depth += block_delta
                if brace_depth > 0:
                    in_impl_depth = brace_depth
                idx = end_idx + 1
                continue

            m = _RUST_DECL_RE.match(stripped)
            if m and _RUST_PUB_PREFIX_RE.match(stripped):
                kind = m.group(1)
                header, end_idx = _collect_c_style_header(lines, idx)
                if header:
                    results.append(f"- L{line_no}: `{header}`")
                block_delta = sum(_brace_delta(lines[k]) for k in range(idx, end_idx + 1))
                brace_depth += block_delta
                if kind == "trait" and brace_depth > 0:
                    in_trait_depth = brace_depth
                idx = end_idx + 1
                continue

        # Trait methods / associated types inside a `pub trait`
        elif in_trait_depth is not None and brace_depth == in_trait_depth:
            m = _RUST_DECL_RE.match(stripped)
            if m and m.group(1) in {"fn", "type", "const"}:
                header, end_idx = _collect_c_style_header(lines, idx)
                if header:
                    results.append(f"  - L{line_no}: `{header}`")
                block_delta = sum(_brace_delta(lines[k]) for k in range(idx, end_idx + 1))
                brace_depth += block_delta
                if brace_depth < in_trait_depth:
                    in_trait_depth = None
                idx = end_idx + 1
                continue

        # Public methods (or trait impl methods) directly inside an `impl` block
        elif in_impl_depth is not None and brace_depth == in_impl_depth:
            m = _RUST_DECL_RE.match(stripped)
            if m and m.group(1) in {"fn", "type", "const"}:
                is_pub = bool(_RUST_PUB_PREFIX_RE.match(stripped))
                # Include `pub` methods and trait-impl methods (`impl Trait for Foo`)
                last_top = results[-1] if results else ""
                is_trait_impl = " for " in last_top or any(
                    r.startswith("- L") and " for " in r
                    for r in reversed(results)
                    if r.startswith("- L")
                )
                # Find the nearest top-level `- L` header
                nearest_top = ""
                for r in reversed(results):
                    if r.startswith("- L"):
                        nearest_top = r
                        break
                is_trait_impl = " for " in nearest_top
                if is_pub or is_trait_impl:
                    header, end_idx = _collect_c_style_header(lines, idx)
                    if header:
                        results.append(f"  - L{line_no}: `{header}`")
                    block_delta = sum(_brace_delta(lines[k]) for k in range(idx, end_idx + 1))
                    brace_depth += block_delta
                    if brace_depth < in_impl_depth:
                        in_impl_depth = None
                    idx = end_idx + 1
                    continue

        brace_depth = max(0, brace_depth + delta)
        if in_trait_depth is not None and brace_depth < in_trait_depth:
            in_trait_depth = None
        if in_impl_depth is not None and brace_depth < in_impl_depth:
            in_impl_depth = None
        idx += 1

    return results


def _collect_python_signature(
    lines: list[str],
    start_idx: int,
    *,
    max_lines: int = 12,
) -> tuple[str, int]:
    """Collect a Python `class` or `def` signature across continuation lines up to `:`."""
    parts: list[str] = []
    paren_depth = 0
    bracket_depth = 0
    idx = start_idx
    end_limit = min(len(lines), start_idx + max_lines)
    while idx < end_limit:
        raw = _strip_line_comment(lines[idx], "#").rstrip()
        stripped = raw.strip()
        if not stripped:
            idx += 1
            continue
        for ch in stripped:
            if ch == "(":
                paren_depth += 1
            elif ch == ")":
                paren_depth = max(0, paren_depth - 1)
            elif ch == "[":
                bracket_depth += 1
            elif ch == "]":
                bracket_depth = max(0, bracket_depth - 1)
        parts.append(stripped)
        if paren_depth == 0 and bracket_depth == 0 and stripped.endswith(":"):
            return _collapse_ws(" ".join(parts)), idx
        # Single-line body like `def foo(): return 1`
        if paren_depth == 0 and bracket_depth == 0 and "):" in stripped:
            colon_idx = stripped.index("):") + 2
            parts[-1] = stripped[:colon_idx]
            return _collapse_ws(" ".join(parts)), idx
        idx += 1
    return _collapse_ws(" ".join(parts)), max(start_idx, idx - 1)


def _extract_python_signatures(text: str) -> list[str]:
    """Extract Python top-level classes, functions, and direct class methods without bodies."""
    lines = text.splitlines()
    results: list[str] = []
    current_class_indent: int | None = None
    class_method_indent: int | None = None

    idx = 0
    while idx < len(lines):
        raw = lines[idx]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            idx += 1
            continue

        indent = len(raw) - len(raw.lstrip(" \t"))

        if current_class_indent is not None and indent <= current_class_indent and not stripped.startswith("@"):
            current_class_indent = None
            class_method_indent = None

        if _PY_CLASS_RE.match(raw) and indent == 0:
            sig, end_idx = _collect_python_signature(lines, idx)
            if sig:
                results.append(f"- L{idx + 1}: `{sig}`")
            current_class_indent = indent
            class_method_indent = None
            idx = end_idx + 1
            continue

        if _PY_DEF_RE.match(raw):
            if indent == 0:
                sig, end_idx = _collect_python_signature(lines, idx)
                if sig:
                    results.append(f"- L{idx + 1}: `{sig}`")
                idx = end_idx + 1
                continue
            if current_class_indent is not None and indent > current_class_indent:
                if class_method_indent is None:
                    class_method_indent = indent
                if indent == class_method_indent:
                    sig, end_idx = _collect_python_signature(lines, idx)
                    if sig:
                        results.append(f"  - L{idx + 1}: `{sig}`")
                    idx = end_idx + 1
                    continue

        idx += 1

    return results


def _extract_ts_js_signatures(text: str) -> list[str]:
    """Extract exported TypeScript/JavaScript interfaces, types, classes, and functions."""
    lines = text.splitlines()
    results: list[str] = []
    idx = 0
    while idx < len(lines):
        raw = lines[idx]
        stripped = raw.strip()
        if not stripped or stripped.startswith("//") or stripped.startswith("/*") or stripped.startswith("*"):
            idx += 1
            continue

        if _TS_EXPORT_DECL_RE.match(stripped) or _TS_EXPORT_CONST_FN_RE.match(stripped):
            header, end_idx = _collect_c_style_header(lines, idx)
            if header:
                results.append(f"- L{idx + 1}: `{header}`")
            idx = end_idx + 1
            continue

        idx += 1

    return results


def _extract_go_signatures(text: str) -> list[str]:
    """Extract exported Go types and function/method signatures without bodies."""
    lines = text.splitlines()
    results: list[str] = []
    idx = 0
    while idx < len(lines):
        raw = lines[idx]
        stripped = raw.strip()
        if not stripped or stripped.startswith("//") or stripped.startswith("/*"):
            idx += 1
            continue

        if _GO_TYPE_RE.match(stripped) or _GO_FUNC_RE.match(stripped):
            header, end_idx = _collect_c_style_header(lines, idx)
            if header:
                results.append(f"- L{idx + 1}: `{header}`")
            idx = end_idx + 1
            continue

        idx += 1

    return results


def extract_file_signatures(path: Path) -> list[str]:
    """Extract formatted signature lines for a single supported source file."""
    ext = path.suffix.lower()
    if ext not in _SUPPORTED_EXTS or not path.is_file():
        return []
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    if ext in _RUST_EXTS:
        return _extract_rust_signatures(text)
    if ext in _PYTHON_EXTS:
        return _extract_python_signatures(text)
    if ext in _TS_JS_EXTS:
        return _extract_ts_js_signatures(text)
    if ext in _GO_EXTS:
        return _extract_go_signatures(text)
    return []


def _lang_family(path: Path) -> str | None:
    ext = path.suffix.lower()
    if ext in _RUST_EXTS:
        return "rust"
    if ext in _PYTHON_EXTS:
        return "python"
    if ext in _TS_JS_EXTS:
        return "ts"
    if ext in _GO_EXTS:
        return "go"
    return None


def _discover_candidate_files(repo_root: Path, files_to_modify: list[str]) -> list[tuple[str, Path]]:
    """Return ordered `(rel_path, abs_path)` list: planned files first, then key sibling interfaces."""
    root_resolved = repo_root.resolve()
    primary: list[tuple[str, Path]] = []
    siblings: list[tuple[str, Path]] = []
    seen: set[str] = set()

    def _safe_add(rel_str: str, bucket: list[tuple[str, Path]]) -> Path | None:
        norm = _normalize_rel_path(rel_str)
        if not norm or norm in seen:
            return None
        try:
            resolved = (root_resolved / norm).resolve()
            resolved.relative_to(root_resolved)
        except (ValueError, OSError):
            return None
        if not resolved.is_file() or resolved.suffix.lower() not in _SUPPORTED_EXTS:
            return None
        seen.add(norm)
        bucket.append((norm, resolved))
        return resolved

    planned_dirs: list[tuple[Path, str]] = []
    for raw in files_to_modify:
        norm = _normalize_rel_path(str(raw or ""))
        if not norm:
            continue
        resolved = _safe_add(norm, primary)
        if resolved is not None:
            family = _lang_family(resolved)
            if family is not None:
                planned_dirs.append((resolved.parent, family))
        else:
            # Even if the planned file doesn't exist yet (new file), inspect its module siblings!
            try:
                parent_dir = (root_resolved / norm).resolve().parent
                parent_dir.relative_to(root_resolved)
            except (ValueError, OSError):
                continue
            family = _lang_family(Path(norm))
            if family is not None and parent_dir.is_dir():
                planned_dirs.append((parent_dir, family))

    for parent_dir, family in planned_dirs:
        for sibling_name in _SIBLING_PRIORITY_FILES.get(family, ()):
            sib_path = parent_dir / sibling_name
            if sib_path.is_file():
                try:
                    rel_sib = sib_path.relative_to(root_resolved).as_posix()
                except ValueError:
                    continue
                _safe_add(rel_sib, siblings)
        # For Rust nested modules (`crates/<crate>/src/sub/foo.rs`), also include crate `src/lib.rs` / `src/error.rs`.
        if family == "rust" and parent_dir.name != "src":
            for ancestor in parent_dir.parents:
                if ancestor == root_resolved:
                    break
                if ancestor.name == "src":
                    for crate_entry in ("lib.rs", "error.rs"):
                        cand = ancestor / crate_entry
                        if cand.is_file():
                            try:
                                rel_cand = cand.relative_to(root_resolved).as_posix()
                            except ValueError:
                                continue
                            _safe_add(rel_cand, siblings)
                    break

    return primary + siblings


def build_symbol_compass(
    repo_root: Path,
    files_to_modify: list[str],
    max_chars: int = 6000,
) -> str:
    """Build a bounded Markdown Symbol Compass of public interfaces for Build prompt injection."""
    if not files_to_modify or max_chars <= 0:
        return ""

    candidates = _discover_candidate_files(repo_root, files_to_modify)
    if not candidates:
        return ""

    header = "## Symbol Compass (Auto-Extracted Public Interfaces)\n"
    if len(header) >= max_chars:
        return ""

    sections: list[str] = []
    used_chars = len(header)
    truncated = False
    trunc_note = "\n... [symbol compass truncated at budget limit]"

    for rel_path, abs_path in candidates:
        sigs = extract_file_signatures(abs_path)
        if not sigs:
            continue
        file_header = f"### `{rel_path}`\n"
        sep_cost = 1 if sections else 0
        min_needed = sep_cost + len(file_header) + len(sigs[0]) + 1
        if used_chars + min_needed + len(trunc_note) > max_chars:
            truncated = True
            break

        kept_lines: list[str] = []
        section_len = sep_cost + len(file_header)
        for sig in sigs:
            line_cost = len(sig) + 1
            if used_chars + section_len + line_cost + len(trunc_note) > max_chars:
                truncated = True
                break
            kept_lines.append(sig)
            section_len += line_cost

        if kept_lines:
            sections.append(file_header + "\n".join(kept_lines))
            used_chars += section_len

        if truncated:
            break

    if not sections:
        return ""

    body = header + "\n".join(sections)
    if truncated and len(body) + len(trunc_note) <= max_chars:
        body += trunc_note
    return body[:max_chars]
