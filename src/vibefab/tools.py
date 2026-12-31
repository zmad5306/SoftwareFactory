"""Small, forgiving, worktree-scoped toolset exposed to LLM roles."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path, PurePosixPath
from typing import Any

from vibefab.routing import _matches_glob, _normalize_rel_path
from vibefab.safety import (
    SafetyViolationError,
    get_readonly_dependency_cache_roots,
    resolve_safe_path,
    resolve_safe_read_path,
)
from vibefab.workspace.base import WorkspaceHandle, WorkspaceRunner

READ_ONLY_TOOLS = {
    "list_files",
    "search_code",
    "read_file",
    "git_status",
    "git_diff",
    "git_log",
}

WRITE_EXEC_TOOLS = READ_ONLY_TOOLS | {
    "edit_file",
    "write_file",
    "run_command",
}


TOOL_SCHEMAS: dict[str, dict[str, Any]] = {
    "list_files": {
        "type": "function",
        "function": {
            "name": "list_files",
            "description": (
                "List files inside the repository worktree (optionally under a relative directory) "
                "or inside a read-only local dependency source cache (e.g. `~/.cargo/registry/src`)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "directory": {
                        "type": "string",
                        "description": (
                            "Relative directory path (defaults to repo root '.') or a path "
                            "inside a read-only dependency source cache (e.g. '~/.cargo/registry/src')."
                        ),
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Maximum number of paths to return (default 200).",
                    },
                },
            },
        },
    },
    "search_code": {
        "type": "function",
        "function": {
            "name": "search_code",
            "description": (
                "Search code in the worktree (or in a read-only local dependency source cache "
                "like `~/.cargo/registry/src`) using ripgrep/regex."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "pattern": {
                        "type": "string",
                        "description": "Regex or literal search pattern.",
                    },
                    "path": {
                        "type": "string",
                        "description": (
                            "Optional relative subdirectory/file or read-only dependency cache path."
                        ),
                    },
                },
                "required": ["pattern"],
            },
        },
    },
    "read_file": {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": (
                "Read a file inside the worktree (or inside a read-only local dependency source "
                "cache such as `~/.cargo/registry/src`) with 1-indexed line numbers."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative worktree file path or read-only dependency cache file path.",
                    },
                    "start_line": {
                        "type": "integer",
                        "description": "1-indexed start line (default 1).",
                    },
                    "end_line": {
                        "type": "integer",
                        "description": "1-indexed inclusive end line (default 400).",
                    },
                },
                "required": ["path"],
            },
        },
    },
    "edit_file": {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "Replace an exact unique substring inside an existing file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path."},
                    "old_text": {
                        "type": "string",
                        "description": "Exact text to replace (must occur once).",
                    },
                    "new_text": {"type": "string", "description": "Replacement text."},
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
    },
    "write_file": {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Create or overwrite a file inside the worktree.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Relative file path."},
                    "content": {"type": "string", "description": "Full file content."},
                },
                "required": ["path", "content"],
            },
        },
    },
    "run_command": {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a build, lint, test, or inspection command inside the worktree.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "Shell command to execute."},
                },
                "required": ["command"],
            },
        },
    },
    "git_status": {
        "type": "function",
        "function": {
            "name": "git_status",
            "description": "Return `git status --short` inside the worktree.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    "git_diff": {
        "type": "function",
        "function": {
            "name": "git_diff",
            "description": "Return git diff of branch + working tree changes against the base branch.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    "git_log": {
        "type": "function",
        "function": {
            "name": "git_log",
            "description": "Return recent commit subjects in the worktree.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "Number of commits (default 10)."},
                },
            },
        },
    },
}


_IGNORED_DIRS = {
    ".git",
    "__pycache__",
    "node_modules",
    "target",
    ".venv",
    "venv",
    "dist",
    "build",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
}
_IGNORED_FILES = {".DS_Store"}


def _is_ignored_path(rel_parts: tuple[str, ...]) -> bool:
    if not rel_parts:
        return False
    if rel_parts[-1] in _IGNORED_FILES:
        return True
    # Check all parts (including leaf) because `.git` is a pointer file inside git worktrees.
    return any(part in _IGNORED_DIRS for part in rel_parts)


_MONOREPO_PKG_CONTAINERS: frozenset[str] = frozenset(
    {"crates", "packages", "apps", "services", "libs", "modules", "plugins", "cmd", "internal"}
)
_TEST_PLAN_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_:/.-])"
    r"((?:\.?[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]+\.(?:rs|py|ts|tsx|js|jsx|go|sh))"
    r"(?![A-Za-z0-9_.-])"
)
_TEST_PLAN_BASENAME_RE = re.compile(
    r"(?<![A-Za-z0-9_:/.-])"
    r"((?:test_[A-Za-z0-9_.-]+|[A-Za-z0-9_.-]+_(?:test|spec)|[A-Za-z0-9_.-]+\.(?:test|spec))\.(?:rs|py|ts|tsx|js|jsx|go))"
    r"(?![A-Za-z0-9_.-])",
    re.IGNORECASE,
)


def build_plan_write_allowlist(
    files_to_modify: list[str],
    *,
    test_plan: list[str] | None = None,
    conformance_suites: list[str] | None = None,
    extra_allowed_paths: list[str] | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """Build `(allowed_write_paths, allowed_write_globs, denied_write_globs)` from Plan output.

    Returns empty lists when `files_to_modify` is empty so Build is never blocked on an empty plan.
    Files matching `conformance_suites` are denied unless explicitly listed in `files_to_modify`.
    """
    planned_paths = sorted(
        {_normalize_rel_path(str(p)) for p in files_to_modify if str(p or "").strip()}
    )
    if not planned_paths:
        return [], [], []

    conformance_globs = [str(g).strip() for g in (conformance_suites or []) if str(g or "").strip()]
    allowed_paths: set[str] = set(planned_paths)
    for extra in extra_allowed_paths or []:
        norm_extra = _normalize_rel_path(str(extra or ""))
        if norm_extra:
            allowed_paths.add(norm_extra)

    # Include explicit test file paths mentioned in `test_plan`, EXCEPT shared conformance suites.
    for entry in test_plan or []:
        text = str(entry or "")
        if not text:
            continue
        for pattern in (_TEST_PLAN_PATH_RE, _TEST_PLAN_BASENAME_RE):
            for match in pattern.finditer(text):
                cand = _normalize_rel_path(match.group(1))
                if not cand or ".." in PurePosixPath(cand).parts:
                    continue
                if any(_matches_glob(cand, cglob) for cglob in conformance_globs):
                    continue
                allowed_paths.add(cand)

    allowed_globs: set[str] = set()
    for rel in planned_paths:
        p = PurePosixPath(rel)
        parts = p.parts
        if len(parts) >= 2 and parts[0].lower() in _MONOREPO_PKG_CONTAINERS:
            pkg_root = f"{parts[0]}/{parts[1]}"
            allowed_globs.add(f"{pkg_root}/tests/**")
            allowed_globs.add(f"{pkg_root}/test/**")
            allowed_globs.add(f"{pkg_root}/__tests__/**")
        elif len(parts) >= 2 and parts[0].lower() in {"ui", "frontend", "web"}:
            pkg_root = parts[0]
            allowed_globs.add(f"{pkg_root}/tests/**")
            allowed_globs.add(f"{pkg_root}/src/**/__tests__/**")
            allowed_globs.add(f"{pkg_root}/src/**/*.test.*")
            allowed_globs.add(f"{pkg_root}/src/**/*.spec.*")
        else:
            allowed_globs.add("tests/**")
            allowed_globs.add("test/**")
            allowed_globs.add("__tests__/**")

        parent_str = p.parent.as_posix()
        suffix = p.suffix.lower()
        if suffix == ".go":
            allowed_globs.add("*_test.go" if parent_str in {"", "."} else f"{parent_str}/*_test.go")
        elif suffix in {".ts", ".tsx", ".js", ".jsx"}:
            prefix = "" if parent_str in {"", "."} else f"{parent_str}/"
            allowed_globs.add(f"{prefix}*.test.*")
            allowed_globs.add(f"{prefix}*.spec.*")
            allowed_globs.add(f"{prefix}__tests__/**")

    return sorted(allowed_paths), sorted(allowed_globs), conformance_globs


def _truncate_stream_head_tail(text: str, max_chars: int) -> str:
    """Keep the beginning and end of verbose command output so final errors/summaries stay visible."""
    if len(text) <= max_chars:
        return text
    head_len = max(200, int(max_chars * 0.35))
    tail_len = max(200, max_chars - head_len - 80)
    omitted = len(text) - head_len - tail_len
    return (
        text[:head_len].rstrip()
        + f"\n... [{omitted} chars omitted from middle of output] ...\n"
        + text[-tail_len:].lstrip()
    )


class WorkspaceToolbox:
    """Executes worktree-scoped tool calls for an agent role with forgiving error reporting."""

    def __init__(
        self,
        workspace: WorkspaceRunner,
        handle: WorkspaceHandle,
        allowed_tools: set[str],
        command_timeout_seconds: int = 120,
        allowed_write_paths: list[str] | None = None,
        allowed_write_globs: list[str] | None = None,
        denied_write_globs: list[str] | None = None,
        max_command_output_chars: int = 8000,
    ) -> None:
        self.workspace = workspace
        self.handle = handle
        self.allowed_tools = set(allowed_tools)
        self.command_timeout_seconds = command_timeout_seconds
        self.max_command_output_chars = max(1000, int(max_command_output_chars))
        self.allowed_write_paths: set[str] = {
            _normalize_rel_path(str(p))
            for p in (allowed_write_paths or [])
            if str(p or "").strip()
        }
        self.allowed_write_globs: list[str] = [
            _normalize_rel_path(str(g))
            for g in (allowed_write_globs or [])
            if str(g or "").strip()
        ]
        self.denied_write_globs: list[str] = [
            _normalize_rel_path(str(g))
            for g in (denied_write_globs or [])
            if str(g or "").strip()
        ]
        self.mutation_count = 0
        self.file_mutation_count = 0

    @property
    def write_allowlist_active(self) -> bool:
        return bool(self.allowed_write_paths or self.allowed_write_globs)

    def _enforce_write_allowlist(self, target: Path, raw_path: str) -> None:
        """Fail closed if a write/edit/delete targets a file outside the active Plan allowlist."""
        if not self.write_allowlist_active:
            return
        root = self.handle.worktree_path.resolve()
        try:
            rel_path = _normalize_rel_path(target.resolve().relative_to(root).as_posix())
        except ValueError as exc:
            raise SafetyViolationError(
                f"Path '{raw_path}' escapes worktree root '{root}'"
            ) from exc

        # 1. Explicit planned paths (files_to_modify / explicit test_plan paths) are always allowed.
        if rel_path in self.allowed_write_paths:
            return

        # 2. Shared conformance suites cannot be modified via wildcard globs (must be explicitly planned).
        matched_conformance = [
            pat for pat in self.denied_write_globs if _matches_glob(rel_path, pat)
        ]
        if matched_conformance:
            allowed_preview = ", ".join(sorted(self.allowed_write_paths)[:12]) or "(none)"
            raise SafetyViolationError(
                f"Write blocked for '{rel_path}': matches protected conformance suite "
                f"({', '.join(matched_conformance[:3])}) and is not in Plan's `files_to_modify`. "
                "Do NOT modify or carve out shared conformance tests — fix the implementation "
                f"inside the planned files instead. Allowed files: [{allowed_preview}]."
            )

        # 3. Same-crate/package test directory globs.
        if any(_matches_glob(rel_path, pat) for pat in self.allowed_write_globs):
            return

        allowed_preview = ", ".join(sorted(self.allowed_write_paths)[:12]) or "(none)"
        globs_preview = ", ".join(self.allowed_write_globs[:6])
        glob_note = f" or matching test globs [{globs_preview}]" if globs_preview else ""
        raise SafetyViolationError(
            f"Write blocked for '{rel_path}': path is outside Plan's allowed write scope. "
            f"Allowed paths: [{allowed_preview}]{glob_note}. "
            "Do NOT modify out-of-scope files or carve out shared conformance tests; stay strictly "
            "within the planned files and same-crate unit/integration tests."
        )

    def schemas(self) -> list[dict[str, Any]]:
        return [TOOL_SCHEMAS[name] for name in sorted(self.allowed_tools) if name in TOOL_SCHEMAS]

    def execute(self, tool_name: str, arguments: dict[str, Any] | str) -> str:
        if tool_name not in self.allowed_tools:
            return f"ERROR: Tool '{tool_name}' is not permitted for this role."

        if isinstance(arguments, str):
            try:
                args = json.loads(arguments) if arguments.strip() else {}
            except json.JSONDecodeError as exc:
                return f"ERROR: Invalid JSON arguments for '{tool_name}': {exc}"
        else:
            args = arguments

        if not isinstance(args, dict):
            return f"ERROR: Tool arguments for '{tool_name}' must be a JSON object."

        try:
            handler = getattr(self, f"_tool_{tool_name}")
            result = str(handler(**args))
            if tool_name in {
                "edit_file",
                "write_file",
                "delete_file",
                "run_command",
            } and not result.startswith(("ERROR:", "SAFETY_ERROR:")):
                self.mutation_count += 1
                if tool_name in {"edit_file", "write_file", "delete_file"}:
                    self.file_mutation_count += 1
            return result
        except SafetyViolationError as exc:
            return f"SAFETY_ERROR: {exc}"
        except TypeError as exc:
            return f"ERROR: Invalid arguments for '{tool_name}': {exc}"
        except Exception as exc:  # noqa: BLE001
            return f"ERROR: Tool '{tool_name}' failed: {exc}"

    def _tool_list_files(self, directory: str = ".", max_results: int = 200) -> str:
        target = resolve_safe_read_path(self.handle.worktree_path, directory)
        if not target.exists():
            return f"ERROR: Directory does not exist: {directory}"
        root = self.handle.worktree_path.resolve()
        in_worktree = target == root or root in target.parents
        if not in_worktree:
            # When listing a broad dependency cache root (e.g., `~/.cargo/registry/src` or an
            # `index.crates.io-*` index dir), return top-level package/crate directories instead
            # of recursively exhausting `max_results` on the first alphabetically-sorted crate.
            cache_roots = get_readonly_dependency_cache_roots()
            is_cache_root = target in cache_roots
            is_cargo_index_dir = target.parent in cache_roots and target.parent.name == "src"
            if is_cache_root or is_cargo_index_dir:
                pkg_dirs: list[str] = []
                if is_cache_root and target.name == "src":
                    for index_dir in sorted(p for p in target.iterdir() if p.is_dir()):
                        for crate_dir in sorted(p for p in index_dir.iterdir() if p.is_dir()):
                            pkg_dirs.append(f"{crate_dir}/")
                            if len(pkg_dirs) >= max_results:
                                break
                        if len(pkg_dirs) >= max_results:
                            break
                else:
                    for child in sorted(target.iterdir()):
                        if child.name.startswith("."):
                            continue
                        pkg_dirs.append(f"{child}/" if child.is_dir() else str(child))
                        if len(pkg_dirs) >= max_results:
                            break
                if not pkg_dirs:
                    return "(no packages found)"
                return (
                    "# Dependency cache packages (pass a specific package directory to list its files):\n"
                    + "\n".join(pkg_dirs)
                )

        results: list[str] = []
        for path in sorted(target.rglob("*")):
            if not path.is_file():
                continue
            rel_for_ignore = path.relative_to(root) if in_worktree else path.relative_to(target)
            if _is_ignored_path(rel_for_ignore.parts):
                continue
            results.append(str(path.relative_to(root)) if in_worktree else str(path))
            if len(results) >= max_results:
                break
        return "\n".join(results) if results else "(no files found)"

    def _tool_search_code(self, pattern: str, path: str = ".") -> str:
        target = resolve_safe_read_path(self.handle.worktree_path, path)
        root = self.handle.worktree_path.resolve()
        in_worktree = target == root or root in target.parents
        search_target = (
            (str(target.relative_to(root)) if target != root else ".")
            if in_worktree
            else str(target)
        )
        if shutil.which("rg"):
            glob_args: list[str] = []
            for ignored in sorted(_IGNORED_DIRS):
                glob_args.extend(["--glob", f"!{ignored}/**"])
            for ignored_file in sorted(_IGNORED_FILES):
                glob_args.extend(["--glob", f"!{ignored_file}"])
            proc = subprocess.run(
                ["rg", "-n", "--max-count", "50", *glob_args, pattern, search_target],
                cwd=str(self.handle.worktree_path),
                capture_output=True,
                text=True,
                check=False,
                timeout=30,
            )
            output = proc.stdout.strip()
            return output[:8000] if output else "(no matches)"

        # Fallback pure-Python substring search if ripgrep is unavailable.
        matches: list[str] = []
        candidates = [target] if target.is_file() else sorted(target.rglob("*"))
        for file_path in candidates:
            if not file_path.is_file():
                continue
            rel_for_ignore = (
                file_path.relative_to(root)
                if in_worktree
                else (file_path.relative_to(target) if target.is_dir() else Path(file_path.name))
            )
            if _is_ignored_path(rel_for_ignore.parts):
                continue
            try:
                lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            display_path = str(file_path.relative_to(root)) if in_worktree else str(file_path)
            for idx, line in enumerate(lines, start=1):
                if pattern in line:
                    matches.append(f"{display_path}:{idx}:{line}")
                    if len(matches) >= 50:
                        return "\n".join(matches)
        return "\n".join(matches) if matches else "(no matches)"

    def _tool_read_file(self, path: str, start_line: int = 1, end_line: int = 400) -> str:
        target = resolve_safe_read_path(self.handle.worktree_path, path)
        if not target.is_file():
            return f"ERROR: File not found: {path}"
        lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        start = max(1, start_line)
        end = min(len(lines), max(start, end_line))
        numbered = [f"{idx}: {lines[idx - 1]}" for idx in range(start, end + 1)]
        header = f"# {path} (lines {start}-{end} of {len(lines)})"
        return f"{header}\n" + "\n".join(numbered)

    def _tool_edit_file(self, path: str, old_text: str, new_text: str) -> str:
        target = resolve_safe_path(self.handle.worktree_path, path)
        self._enforce_write_allowlist(target, path)
        if not target.is_file():
            return f"ERROR: File not found: {path}"
        content = target.read_text(encoding="utf-8")
        count = content.count(old_text)
        if count == 0:
            return f"ERROR: `old_text` not found in {path}. Read the file to verify exact content."
        if count > 1:
            return (
                f"ERROR: `old_text` matched {count} times in {path}. "
                "Provide more surrounding context so it is unique."
            )
        updated = content.replace(old_text, new_text, 1)
        target.write_text(updated, encoding="utf-8")
        return f"OK: Updated {path}."

    def _tool_write_file(self, path: str, content: str) -> str:
        target = resolve_safe_path(self.handle.worktree_path, path)
        self._enforce_write_allowlist(target, path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
        return f"OK: Wrote {len(content)} bytes to {path}."

    def _tool_delete_file(self, path: str) -> str:
        target = resolve_safe_path(self.handle.worktree_path, path)
        self._enforce_write_allowlist(target, path)
        if not target.exists():
            return f"ERROR: File not found: {path}"
        if target.is_dir():
            return f"ERROR: Refusing to delete directory: {path}"
        target.unlink()
        return f"OK: Deleted {path}."

    def _tool_run_command(self, command: str) -> str:
        evidence = self.workspace.run_command(
            self.handle,
            command=command,
            name="agent_cmd",
            timeout_seconds=self.command_timeout_seconds,
        )
        per_stream_cap = max(500, (self.max_command_output_chars - 120) // 2)
        stdout = _truncate_stream_head_tail(evidence.stdout, per_stream_cap)
        stderr = _truncate_stream_head_tail(evidence.stderr, per_stream_cap)
        return (
            f"exit_code={evidence.exit_code} duration={evidence.duration_seconds}s\n"
            f"--- STDOUT ---\n{stdout}\n"
            f"--- STDERR ---\n{stderr}"
        )[: self.max_command_output_chars]

    def _tool_git_status(self) -> str:
        status = self.workspace.get_status(self.handle)
        return status or "(working tree clean)"

    def _tool_git_diff(self) -> str:
        diff = self.workspace.get_diff(self.handle, against_base=True)
        if not diff:
            return "(empty diff)"
        if len(diff) <= 16000:
            return diff
        return (
            diff[:16000]
            + f"\n\n[TRUNCATED: showing 16,000 of {len(diff):,} chars. "
            "Use `read_file` or `search_code` to inspect files beyond this preview.]"
        )

    def _tool_git_log(self, limit: int = 10) -> str:
        return self.workspace.get_recent_commits(self.handle, limit=limit) or "(no commits)"
