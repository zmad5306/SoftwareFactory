"""Worktree-scoped shell safety guardrails, path containment, and budget enforcement."""

from __future__ import annotations

import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel

from vibefab.config import GuardrailsConfig, TargetRepoCommands
from vibefab.models import CommandEvidence, ThroughputStats, TokenUsage

SandboxToolingGapKind = Literal[
    "missing_rust_target",
    "missing_pkg_config",
    "missing_c_header",
    "missing_c_library",
    "missing_cli_tool",
]


class SandboxToolingGap(BaseModel):
    """Structured diagnosis of a missing toolchain component inside a sandbox container."""

    kind: SandboxToolingGapKind
    missing_item: str
    summary: str
    suggested_install: str
    evidence_snippet: str = ""
    dockerfile_path: str = ""


class SafetyViolationError(RuntimeError):
    """Raised when an agent attempts a disallowed file path or shell command."""


class BudgetExceededError(RuntimeError):
    """Raised when an issue run exceeds its configured token or USD cost ceiling."""


class EnvironmentToolchainError(RuntimeError):
    """Raised when a required verification toolchain binary is missing from the environment."""

    def __init__(
        self,
        message: str,
        *,
        sandbox_tooling_gap: SandboxToolingGap | None = None,
    ) -> None:
        super().__init__(message)
        self.sandbox_tooling_gap = sandbox_tooling_gap


class SandboxToolingGapError(EnvironmentToolchainError):
    """Raised when a target repository's custom sandbox Dockerfile lacks required build/test tooling."""

    def __init__(
        self,
        message: str,
        *,
        gap: SandboxToolingGap,
        dockerfile_path: str = "",
    ) -> None:
        eff_dockerfile = (dockerfile_path or gap.dockerfile_path or "").strip()
        resolved_gap = (
            gap.model_copy(update={"dockerfile_path": eff_dockerfile})
            if eff_dockerfile and gap.dockerfile_path != eff_dockerfile
            else gap
        )
        super().__init__(message, sandbox_tooling_gap=resolved_gap)
        self.gap = resolved_gap
        self.dockerfile_path = eff_dockerfile


_SHELL_OPERATORS = {"&&", "||", ";", "|", "&"}
_SHELL_PREFIX_WRAPPERS = {"!", "env", "time", "nice", "command", "nohup", "exec"}
_SHELL_BUILTINS = {
    "cd",
    "export",
    "set",
    "unset",
    "true",
    "false",
    "test",
    "[",
    "[[",
    "if",
    "then",
    "elif",
    "else",
    "fi",
    "for",
    "while",
    "until",
    "do",
    "done",
    "case",
    "esac",
    "echo",
    "printf",
    "exit",
    "return",
    "source",
    ".",
    ":",
    "pwd",
    "shift",
    "eval",
    "local",
    "readonly",
    "trap",
    "umask",
    "wait",
    "kill",
    "read",
    "type",
    "hash",
    "ulimit",
    "alias",
    "unalias",
    "builtin",
    "declare",
    "typeset",
}

_RUST_C_LINKER_DRIVERS = ("cc", "gcc", "clang")
_CARGO_LINKER_FALLBACK_RE = re.compile(
    r'^\s*linker\s*=\s*["\']([^"\']+)["\']',
    re.MULTILINE,
)

# High-precision deterministic host/toolchain runtime error patterns (beyond exit 127).
_TOOLCHAIN_RUNTIME_ERROR_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"error:\s*linker\s+[`'\"][^`'\"]+[`'\"]\s+not\s+found", re.IGNORECASE),
        "C linker driver required by Rust/Cargo was not found on the host "
        "(install `build-essential`, `gcc`, or `clang`, and check `~/.cargo/config.toml`)",
    ),
    (
        re.compile(r"cannot execute:\s*required file not found", re.IGNORECASE),
        "compiled binary or toolchain wrapper could not be executed due to a missing dynamic "
        "loader/interpreter (verify a C compiler driver like `cc`/`gcc` is installed and "
        "`~/.cargo/config.toml` does not set `linker = \"ld\"` or a broken wrapper)",
    ),
    (
        re.compile(
            r"could not execute process\s+[`'\"]?[^\n`'\"]*build-script-build.{0,300}?"
            r"(?:No such file or directory|os error 2)",
            re.IGNORECASE | re.DOTALL,
        ),
        "Cargo could not execute a compiled `build-script-build` binary (`No such file or "
        "directory` / `os error 2`), typically caused by a missing C linker or broken "
        "`~/.cargo/config.toml` linker override (such as `linker = \"ld\"`)",
    ),
    (
        re.compile(
            r"^\s*(?:bash|sh|zsh|/bin/(?:ba)?sh):(?:\s*line\s*\d+:)?\s*"
            r"[A-Za-z0-9._-]+:\s*(?:command\s+)?not\s+found\b",
            re.IGNORECASE | re.MULTILINE,
        ),
        "a required verification binary was not found on PATH during script execution",
    ),
    (
        re.compile(
            r"error while loading shared libraries:\s*[^\n:]+:\s*cannot open shared object file",
            re.IGNORECASE,
        ),
        "a required host shared library is missing on the VibeFab host",
    ),
]


def extract_leading_executables(command: str) -> list[str]:
    """Extract bare executable names from a shell verification command."""
    stripped = command.strip()
    if not stripped:
        return []
    try:
        lexer = shlex.shlex(stripped, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return []

    executables: list[str] = []
    seen: set[str] = set()
    expect_cmd = True

    for tok in tokens:
        if tok in _SHELL_OPERATORS:
            expect_cmd = True
            continue
        if not expect_cmd:
            continue

        # Skip leading environment variable assignments like RUST_BACKTRACE=1
        if "=" in tok and not tok.startswith("="):
            var_name = tok.split("=", 1)[0]
            if var_name.isidentifier():
                continue

        if tok in _SHELL_PREFIX_WRAPPERS:
            continue

        expect_cmd = False
        if (
            tok in _SHELL_BUILTINS
            or "/" in tok
            or tok.startswith(("$", "(", ")", "{", "}", "-"))
        ):
            continue
        if tok not in seen:
            seen.add(tok)
            executables.append(tok)

    return executables


_RUST_MISSING_TARGET_E0463_RE = re.compile(
    r"error\[E0463\]:\s*can't find crate for [`'\"]std[`'\"]",
    re.IGNORECASE,
)
_RUSTUP_TARGET_ADD_RE = re.compile(
    r"rustup\s+target\s+add\s+([A-Za-z0-9_.-]+)",
    re.IGNORECASE,
)
_RUST_TARGET_NOT_INSTALLED_RE = re.compile(
    r"the\s+[`'\"]?([A-Za-z0-9_]+-[A-Za-z0-9_]+-[A-Za-z0-9_.-]+)[`'\"]?\s+target\s+may\s+not\s+be\s+installed",
    re.IGNORECASE,
)
_CARGO_TARGET_FLAG_RE = re.compile(
    r"--target(?:=|\s+)([A-Za-z0-9_]+-[A-Za-z0-9_]+-[A-Za-z0-9_.-]+)",
)

_PKG_CONFIG_MISSING_BIN_RE = re.compile(
    r"(?:could not run\s+[`'\"]pkg-config[`'\"].{0,200}?(?:no such file or directory|not found|os error 2)"
    r"|failed to run\s+[`'\"]?pkg-config[`'\"]?.{0,200}?(?:no such file or directory|not found)"
    r"|pkg-config:\s*(?:command\s+)?not\s+found)",
    re.IGNORECASE | re.DOTALL,
)
_PKG_CONFIG_SYSTEM_LIB_RE = re.compile(
    r"the system library\s+[`'\"]?([A-Za-z0-9_.+-]+)[`'\"]?\s+required by crate",
    re.IGNORECASE,
)
_PKG_CONFIG_PACKAGE_NOT_FOUND_RE = re.compile(
    r"(?:Package\s+([A-Za-z0-9_.+-]+)\s+was not found in the pkg-config search path"
    r"|No package\s+['`\"]([A-Za-z0-9_.+-]+)['`\"]\s+found)",
    re.IGNORECASE,
)
_PKG_CONFIG_FAILED_RE = re.compile(
    r"(?:pkg-config\s+exited with status code|failed to run\s+[`'\"]?pkg-config|"
    r"pkg-config\s+has not been configured)",
    re.IGNORECASE,
)
_MISSING_C_HEADER_RE = re.compile(
    r"fatal error:\s*([A-Za-z0-9_./+-]+\.h):\s*No such file or directory",
    re.IGNORECASE,
)
_MISSING_LINKER_LIB_RE = re.compile(
    r"(?:cannot find|unable to find library)\s+-l([A-Za-z0-9_+.-]+)",
    re.IGNORECASE,
)
_SHELL_CMD_NOT_FOUND_RE = re.compile(
    r"(?:^\s*(?:(?:bash|sh|zsh|dash|/bin/(?:ba|da)?sh):(?:\s*line\s*\d+:)?\s*|\S+:\s*\d+:\s*)"
    r"([A-Za-z0-9_./-]+):\s*(?:command\s+)?not\s+found\b"
    r"|^\s*([A-Za-z0-9_./-]+):\s*command\s+not\s+found\b)",
    re.IGNORECASE | re.MULTILINE,
)
_TOOL_COULD_NOT_FIND_RE = re.compile(
    r"(?:could not find|failed to (?:find|execute|invoke|spawn)|unable to find)\s+"
    r"[`'\"]([A-Za-z0-9_.-]+)[`'\"]",
    re.IGNORECASE,
)
_ENV_NO_SUCH_TOOL_RE = re.compile(
    r"env:\s*['`\"]?([A-Za-z0-9_.-]+)['`\"]?:\s*No such file or directory",
    re.IGNORECASE,
)
_RUST_LINKER_NOT_FOUND_RE = re.compile(
    r"error:\s*linker\s+[`'\"]([A-Za-z0-9_.+-]+)[`'\"]\s+not\s+found",
    re.IGNORECASE,
)

_KNOWN_BUILD_CLI_TOOLS: frozenset[str] = frozenset(
    {
        "autoconf",
        "automake",
        "bindgen",
        "bison",
        "buf",
        "bun",
        "cargo",
        "cargo-audit",
        "cargo-deny",
        "cargo-nextest",
        "cargo-tauri",
        "cbindgen",
        "cc",
        "clang",
        "clang++",
        "clippy",
        "cmake",
        "cross",
        "curl",
        "deno",
        "diesel",
        "flatc",
        "flex",
        "g++",
        "gcc",
        "git",
        "go",
        "gradle",
        "java",
        "javac",
        "jq",
        "libtool",
        "lld",
        "llvm-config",
        "m4",
        "make",
        "maturin",
        "mold",
        "mvn",
        "nasm",
        "ninja",
        "node",
        "npm",
        "npx",
        "openssl",
        "perl",
        "pip",
        "pip3",
        "pkg-config",
        "playwright",
        "pnpm",
        "protoc",
        "psql",
        "python",
        "python3",
        "rustc",
        "rustfmt",
        "rustup",
        "sqlite3",
        "sqlx",
        "swig",
        "tauri",
        "trunk",
        "uv",
        "wasm-bindgen",
        "wasm-pack",
        "wget",
        "xvfb-run",
        "yarn",
        "yasm",
    }
)

_CLI_INSTALL_HINTS: dict[str, str] = {
    "protoc": "apt-get install -y --no-install-recommends protobuf-compiler",
    "pkg-config": "apt-get install -y --no-install-recommends pkg-config",
    "cmake": "apt-get install -y --no-install-recommends cmake",
    "clang": "apt-get install -y --no-install-recommends clang",
    "clang++": "apt-get install -y --no-install-recommends clang",
    "gcc": "apt-get install -y --no-install-recommends build-essential",
    "g++": "apt-get install -y --no-install-recommends build-essential",
    "cc": "apt-get install -y --no-install-recommends build-essential",
    "make": "apt-get install -y --no-install-recommends build-essential",
    "ninja": "apt-get install -y --no-install-recommends ninja-build",
    "wasm-pack": "cargo install --locked wasm-pack",
    "wasm-bindgen": "cargo install --locked wasm-bindgen-cli",
    "sqlx": "cargo install --locked sqlx-cli",
    "diesel": "cargo install --locked diesel_cli",
    "cargo-nextest": "cargo install --locked cargo-nextest",
    "cargo-tauri": "cargo install --locked tauri-cli",
    "tauri": "cargo install --locked tauri-cli",
    "trunk": "cargo install --locked trunk",
    "xvfb-run": "apt-get install -y --no-install-recommends xvfb",
    "python3": "apt-get install -y --no-install-recommends python3 python3-pip",
    "python": "apt-get install -y --no-install-recommends python3 python3-pip",
    "pip3": "apt-get install -y --no-install-recommends python3-pip",
    "pip": "apt-get install -y --no-install-recommends python3-pip",
    "node": "Install Node.js/npm (e.g. nodejs npm via apt-get or NodeSource) in the sandbox Dockerfile",
    "npm": "Install Node.js/npm (e.g. nodejs npm via apt-get or NodeSource) in the sandbox Dockerfile",
    "npx": "Install Node.js/npm (e.g. nodejs npm via apt-get or NodeSource) in the sandbox Dockerfile",
    "pnpm": "npm install -g pnpm (or corepack enable)",
    "yarn": "npm install -g yarn (or corepack enable)",
    "sqlite3": "apt-get install -y --no-install-recommends sqlite3 libsqlite3-dev",
    "jq": "apt-get install -y --no-install-recommends jq",
}

_PKG_CONFIG_APT_HINTS: dict[str, str] = {
    "openssl": "libssl-dev",
    "libssl": "libssl-dev",
    "libcrypto": "libssl-dev",
    "sqlite3": "libsqlite3-dev",
    "zlib": "zlib1g-dev",
    "libudev": "libudev-dev",
    "dbus-1": "libdbus-1-dev",
    "alsa": "libasound2-dev",
    "gtk+-3.0": "libgtk-3-dev",
    "webkit2gtk-4.1": "libwebkit2gtk-4.1-dev",
    "webkit2gtk-4.0": "libwebkit2gtk-4.0-dev",
    "libsoup-3.0": "libsoup-3.0-dev",
    "javascriptcoregtk-4.1": "libjavascriptcoregtk-4.1-dev",
    "ayatana-appindicator3-0.1": "libayatana-appindicator3-dev",
    "x11": "libx11-dev",
    "libpq": "libpq-dev",
    "libcurl": "libcurl4-openssl-dev",
    "libffi": "libffi-dev",
}

_HEADER_APT_HINTS: dict[str, str] = {
    "openssl/ssl.h": "libssl-dev",
    "openssl/evp.h": "libssl-dev",
    "sqlite3.h": "libsqlite3-dev",
    "zlib.h": "zlib1g-dev",
    "python.h": "python3-dev",
    "ffi.h": "libffi-dev",
    "libpq-fe.h": "libpq-dev",
    "curl/curl.h": "libcurl4-openssl-dev",
    "alsa/asoundlib.h": "libasound2-dev",
    "dbus/dbus.h": "libdbus-1-dev",
    "libudev.h": "libudev-dev",
    "gtk/gtk.h": "libgtk-3-dev",
    "x11/xlib.h": "libx11-dev",
}

_LINKER_LIB_APT_HINTS: dict[str, str] = {
    "ssl": "libssl-dev",
    "crypto": "libssl-dev",
    "sqlite3": "libsqlite3-dev",
    "z": "zlib1g-dev",
    "pq": "libpq-dev",
    "curl": "libcurl4-openssl-dev",
    "ffi": "libffi-dev",
    "asound": "libasound2-dev",
    "dbus-1": "libdbus-1-dev",
    "udev": "libudev-dev",
}


def _extract_evidence_snippet(text: str, match: re.Match[str] | None = None, *, max_len: int = 360) -> str:
    cleaned = (text or "").strip()
    if not cleaned:
        return ""
    if match is not None:
        start = max(0, match.start() - 80)
        end = min(len(cleaned), match.end() + 200)
        snippet = cleaned[start:end].strip()
    else:
        snippet = cleaned[:max_len]
    if len(snippet) > max_len:
        snippet = snippet[: max_len - 1].rstrip() + "…"
    return snippet


def detect_sandbox_tooling_gap(
    evidence: CommandEvidence,
    *,
    dockerfile_path: str = "",
) -> SandboxToolingGap | None:
    """Classify deterministic container toolchain gaps (missing Rust target, pkg-config/C libs, build CLIs)."""
    if evidence.passed:
        return None
    combined = f"{evidence.stderr or ''}\n{evidence.stdout or ''}"
    eff_dockerfile = dockerfile_path.strip()

    # 1. Missing Rust rustup target (`error[E0463]: can't find crate for 'std'`)
    e0463_match = _RUST_MISSING_TARGET_E0463_RE.search(combined)
    if e0463_match is not None and (
        "target may not be installed" in combined.lower()
        or "rustup target add" in combined.lower()
    ):
        triple = ""
        m_add = _RUSTUP_TARGET_ADD_RE.search(combined)
        if m_add:
            triple = m_add.group(1).strip()
        if not triple:
            m_not = _RUST_TARGET_NOT_INSTALLED_RE.search(combined)
            if m_not:
                triple = m_not.group(1).strip()
        if not triple:
            m_flag = _CARGO_TARGET_FLAG_RE.search(evidence.command or "")
            if m_flag:
                triple = m_flag.group(1).strip()
        item = triple or "unknown-rust-target"
        install_cmd = (
            f"rustup target add {triple}" if triple else "rustup target add <target-triple>"
        )
        return SandboxToolingGap(
            kind="missing_rust_target",
            missing_item=item,
            summary=f"Missing Rust target `{item}` in sandbox container (E0463: can't find crate for `std`).",
            suggested_install=install_cmd,
            evidence_snippet=_extract_evidence_snippet(combined, e0463_match),
            dockerfile_path=eff_dockerfile,
        )

    # 2. Missing `pkg-config` executable itself
    pkg_bin_match = _PKG_CONFIG_MISSING_BIN_RE.search(combined)
    if pkg_bin_match is not None:
        return SandboxToolingGap(
            kind="missing_cli_tool",
            missing_item="pkg-config",
            summary="Missing CLI tool `pkg-config` in sandbox container.",
            suggested_install=_CLI_INSTALL_HINTS["pkg-config"],
            evidence_snippet=_extract_evidence_snippet(combined, pkg_bin_match),
            dockerfile_path=eff_dockerfile,
        )

    # 3. Missing `pkg-config` system library
    pkg_lib_match = _PKG_CONFIG_SYSTEM_LIB_RE.search(combined) or _PKG_CONFIG_PACKAGE_NOT_FOUND_RE.search(combined)
    if pkg_lib_match is not None:
        lib_name = next((g.strip() for g in pkg_lib_match.groups() if g and g.strip()), "")
        if lib_name:
            apt_pkg = _PKG_CONFIG_APT_HINTS.get(lib_name.lower(), f"lib{lib_name}-dev")
            return SandboxToolingGap(
                kind="missing_pkg_config",
                missing_item=lib_name,
                summary=f"Missing pkg-config system library `{lib_name}` in sandbox container.",
                suggested_install=f"apt-get install -y --no-install-recommends pkg-config {apt_pkg}",
                evidence_snippet=_extract_evidence_snippet(combined, pkg_lib_match),
                dockerfile_path=eff_dockerfile,
            )
    pkg_fail_match = _PKG_CONFIG_FAILED_RE.search(combined)
    if pkg_fail_match is not None:
        return SandboxToolingGap(
            kind="missing_pkg_config",
            missing_item="pkg-config",
            summary="pkg-config dependency lookup failed inside sandbox container.",
            suggested_install="apt-get install -y --no-install-recommends pkg-config <required-dev-library>",
            evidence_snippet=_extract_evidence_snippet(combined, pkg_fail_match),
            dockerfile_path=eff_dockerfile,
        )

    # 4. Missing C header (`fatal error: <header>.h: No such file or directory`)
    hdr_match = _MISSING_C_HEADER_RE.search(combined)
    if hdr_match is not None:
        header = hdr_match.group(1).strip()
        hdr_apt_pkg = _HEADER_APT_HINTS.get(header.lower())
        suggested = (
            f"apt-get install -y --no-install-recommends {hdr_apt_pkg}"
            if hdr_apt_pkg
            else f"Install the C development package providing `{header}` in the sandbox Dockerfile"
        )
        return SandboxToolingGap(
            kind="missing_c_header",
            missing_item=header,
            summary=f"Missing C header `{header}` in sandbox container.",
            suggested_install=suggested,
            evidence_snippet=_extract_evidence_snippet(combined, hdr_match),
            dockerfile_path=eff_dockerfile,
        )

    # 5. Missing C/linker library (`cannot find -l<lib>`)
    lib_match = _MISSING_LINKER_LIB_RE.search(combined)
    if lib_match is not None:
        lib = lib_match.group(1).strip()
        apt_pkg = _LINKER_LIB_APT_HINTS.get(lib.lower(), f"lib{lib}-dev")
        return SandboxToolingGap(
            kind="missing_c_library",
            missing_item=f"-l{lib}",
            summary=f"Missing native linker library `-l{lib}` in sandbox container.",
            suggested_install=f"apt-get install -y --no-install-recommends {apt_pkg}",
            evidence_snippet=_extract_evidence_snippet(combined, lib_match),
            dockerfile_path=eff_dockerfile,
        )

    # 6. Missing known build/codegen CLI tool (exit 127, command not found, linker not found, tool finder)
    tool_name = ""
    tool_match: re.Match[str] | None = None

    m_linker = _RUST_LINKER_NOT_FOUND_RE.search(combined)
    if m_linker is not None:
        cand = Path(m_linker.group(1).strip()).name.lower()
        if cand in _KNOWN_BUILD_CLI_TOOLS:
            tool_name = cand
            tool_match = m_linker

    if not tool_name:
        m_shell = _SHELL_CMD_NOT_FOUND_RE.search(combined)
        if m_shell is not None:
            raw_tok = next((g.strip() for g in m_shell.groups() if g and g.strip()), "")
            cand = Path(raw_tok).name.lower() if raw_tok else ""
            if cand in _KNOWN_BUILD_CLI_TOOLS:
                tool_name = cand
                tool_match = m_shell

    if not tool_name:
        m_find = _TOOL_COULD_NOT_FIND_RE.search(combined)
        if m_find is not None:
            cand = Path(m_find.group(1).strip()).name.lower()
            if cand in _KNOWN_BUILD_CLI_TOOLS:
                tool_name = cand
                tool_match = m_find

    if not tool_name:
        m_env = _ENV_NO_SUCH_TOOL_RE.search(combined)
        if m_env is not None:
            cand = Path(m_env.group(1).strip()).name.lower()
            if cand in _KNOWN_BUILD_CLI_TOOLS:
                tool_name = cand
                tool_match = m_env

    if not tool_name and evidence.exit_code == 127:
        for exe in extract_leading_executables(evidence.command or ""):
            cand = exe.lower()
            if cand in _KNOWN_BUILD_CLI_TOOLS:
                tool_name = cand
                break

    if tool_name:
        suggested = _CLI_INSTALL_HINTS.get(
            tool_name,
            f"Install `{tool_name}` in the sandbox Dockerfile",
        )
        return SandboxToolingGap(
            kind="missing_cli_tool",
            missing_item=tool_name,
            summary=f"Missing build/codegen CLI tool `{tool_name}` in sandbox container.",
            suggested_install=suggested,
            evidence_snippet=_extract_evidence_snippet(combined, tool_match),
            dockerfile_path=eff_dockerfile,
        )

    return None


def detect_environment_toolchain_error(evidence: CommandEvidence) -> str | None:
    """Return an actionable host-fix diagnosis if `evidence` failed due to a missing/broken toolchain."""
    if evidence.passed:
        return None
    if evidence.exit_code == 127:
        return (
            "command not found (exit 127); install the required toolchain or add its directory "
            "to PATH on the VibeFab host"
        )
    combined = f"{evidence.stderr}\n{evidence.stdout}"
    for pattern, diagnosis in _TOOLCHAIN_RUNTIME_ERROR_PATTERNS:
        if pattern.search(combined):
            return diagnosis
    return None


def is_missing_command_evidence(evidence: CommandEvidence) -> bool:
    """Return True when a verification command failed due to a missing command or host toolchain error."""
    return detect_environment_toolchain_error(evidence) is not None



def _extract_cargo_config_linkers(cargo_home: Path) -> list[tuple[Path, str, str]]:
    """Inspect Cargo config files for explicit `linker = "..."` overrides."""
    entries: list[tuple[Path, str, str]] = []
    for filename in ("config.toml", "config"):
        cfg_path = cargo_home / filename
        if not cfg_path.is_file():
            continue
        try:
            raw_text = cfg_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        try:
            parsed = tomllib.loads(raw_text)
        except tomllib.TOMLDecodeError:
            for match in _CARGO_LINKER_FALLBACK_RE.findall(raw_text):
                linker_val = match.strip()
                if linker_val:
                    entries.append((cfg_path, "config", linker_val))
            continue

        target_tbl = parsed.get("target")
        if isinstance(target_tbl, dict):
            for target_spec, target_cfg in target_tbl.items():
                if isinstance(target_cfg, dict):
                    linker_val = target_cfg.get("linker")
                    if isinstance(linker_val, str) and linker_val.strip():
                        entries.append((cfg_path, f"target.{target_spec}", linker_val.strip()))

        host_tbl = parsed.get("host")
        if isinstance(host_tbl, dict):
            linker_val = host_tbl.get("linker")
            if isinstance(linker_val, str) and linker_val.strip():
                entries.append((cfg_path, "host", linker_val.strip()))
    return entries


_MACHO_MAGICS = (
    b"\xfe\xed\xfa\xce",
    b"\xfe\xed\xfa\xcf",
    b"\xce\xfa\xed\xfe",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
    b"\xbe\xba\xfe\xca",
)


def _is_native_binary_file(path: Path, plat: str) -> bool:
    """Return True if `path` starts with the expected native executable magic (ELF / Mach-O)."""
    try:
        with path.open("rb") as fh:
            header = fh.read(4)
    except OSError:
        return False
    if plat.startswith("linux"):
        return header == b"\x7fELF"
    if plat == "darwin":
        return header in _MACHO_MAGICS
    return True


def _check_rust_sysroot_linkers(
    rustc_bin: str,
    env: dict[str, str],
    plat: str,
) -> list[str]:
    """Verify bundled `rust-lld` / `ld.lld` inside the active rustc sysroot are native binaries, not scripts."""
    if not (plat.startswith("linux") or plat == "darwin"):
        return []
    try:
        proc = subprocess.run(
            [rustc_bin, "--print", "sysroot"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return []
    if proc.returncode != 0:
        return []
    sysroot_str = proc.stdout.strip()
    if not sysroot_str:
        return []
    rustlib_dir = Path(sysroot_str) / "lib" / "rustlib"
    if not rustlib_dir.is_dir():
        return []

    expected_format = "ELF" if plat.startswith("linux") else "Mach-O"
    linker_names = ("rust-lld", "ld.lld", "ld64.lld") if plat == "darwin" else ("rust-lld", "ld.lld")
    corrupted: list[str] = []
    for target_dir in sorted(rustlib_dir.iterdir()):
        bin_dir = target_dir / "bin"
        if not bin_dir.is_dir():
            continue
        candidates = [
            bin_dir / "rust-lld",
            *(bin_dir / "gcc-ld" / name for name in linker_names if name != "rust-lld"),
        ]
        for candidate in candidates:
            if candidate.is_file() and not _is_native_binary_file(candidate, plat):
                corrupted.append(
                    f"corrupted Rust linker `{candidate}` (expected native {expected_format} binary, "
                    "found script or non-native file — reinstall toolchain with `rustup toolchain install`)"
                )
    return corrupted


def _detect_rustc_host_triple(rustc_bin: str, env: dict[str, str]) -> str:
    try:
        proc = subprocess.run(
            [rustc_bin, "-vV"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return ""
    for line in proc.stdout.splitlines():
        if line.startswith("host:"):
            return line.split(":", 1)[1].strip()
    return ""


def _run_rustc_smoke_link(
    rustc_bin: str,
    env: dict[str, str],
    *,
    extra_args: Sequence[str] = (),
    label: str = "default linker",
    compile_timeout_seconds: int = 15,
    run_timeout_seconds: int = 5,
) -> str | None:
    """Compile, link, and execute a minimal `fn main() {}` binary to catch broken host linkers."""
    with tempfile.TemporaryDirectory(prefix="sf-rustc-preflight-") as tmp_dir:
        tmp_path = Path(tmp_dir)
        src = tmp_path / "smoke.rs"
        out = tmp_path / ("smoke.exe" if sys.platform == "win32" else "smoke")
        src.write_text("fn main() {}\n", encoding="utf-8")

        try:
            comp = subprocess.run(
                [rustc_bin, *extra_args, str(src), "-o", str(out)],
                cwd=tmp_dir,
                capture_output=True,
                text=True,
                timeout=compile_timeout_seconds,
                check=False,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return (
                f"Rust smoke-link check ({label}) timed out after {compile_timeout_seconds}s "
                "(possible hanging linker wrapper script)"
            )
        except OSError as exc:
            return f"Rust smoke-link check ({label}) failed to invoke `{rustc_bin}`: {exc}"

        if comp.returncode != 0:
            snippet = (comp.stderr or comp.stdout).strip().replace("\n", " ")[:240]
            return (
                f"Rust smoke-link check ({label}) failed (exit {comp.returncode}"
                f"{f': {snippet}' if snippet else ''})"
            )
        if not out.is_file():
            return f"Rust smoke-link check ({label}) did not produce an executable binary"

        try:
            run_proc = subprocess.run(
                [str(out)],
                cwd=tmp_dir,
                capture_output=True,
                text=True,
                timeout=run_timeout_seconds,
                check=False,
                env=env,
            )
        except subprocess.TimeoutExpired:
            return f"Rust smoke-link binary ({label}) timed out during execution"
        except OSError as exc:
            return (
                f"Rust smoke-link binary ({label}) failed to execute ({exc}); "
                "verify a proper C compiler driver (`cc`/`gcc`/`clang`) is installed and "
                "`~/.cargo/config.toml` does not configure raw `ld` or a broken linker"
            )

        if run_proc.returncode != 0:
            snippet = (run_proc.stderr or run_proc.stdout).strip().replace("\n", " ")[:200]
            return (
                f"Rust smoke-link binary ({label}) exited with code {run_proc.returncode}"
                f"{f': {snippet}' if snippet else ''}"
            )
    return None


def check_toolchain_preflight(
    commands: TargetRepoCommands,
    env_path: str | None = None,
    *,
    platform: str | None = None,
    home: Path | None = None,
    cargo_home: Path | None = None,
    run_smoke_tests: bool = True,
) -> list[str]:
    """Verify required toolchain binaries exist on PATH before spending Developer tokens."""
    steps: list[tuple[str, str]]
    if commands.install.strip():
        # When an install command is configured, only preflight the installer itself
        # because downstream tools (pytest, ruff, etc.) may be installed by it.
        steps = [("install", commands.install.strip())]
    else:
        steps = commands.ordered_verification_steps()

    missing: list[str] = []
    seen_missing: set[str] = set()
    required_exes: set[str] = set()
    for step_name, cmd in steps:
        for exe in extract_leading_executables(cmd):
            required_exes.add(exe)
            if exe in seen_missing:
                continue
            if shutil.which(exe, path=env_path) is None:
                seen_missing.add(exe)
                missing.append(f"`{exe}` (required by `{step_name}`: `{cmd}`)")

    if required_exes & {"cargo", "rustc"}:
        plat = platform if platform is not None else sys.platform
        has_c_linker = True
        if plat.startswith("linux") or plat == "darwin":
            has_c_linker = any(
                shutil.which(driver, path=env_path) is not None
                for driver in _RUST_C_LINKER_DRIVERS
            )
            if not has_c_linker:
                missing.append(
                    "C linker driver (`cc`, `gcc`, or `clang`) required by Rust/Cargo "
                    "to link build scripts and binaries (e.g. install `build-essential` on Ubuntu/Debian)"
                )

        if cargo_home is not None:
            resolved_cargo_home = cargo_home
        elif home is not None:
            resolved_cargo_home = home / ".cargo"
        elif os.environ.get("CARGO_HOME"):
            resolved_cargo_home = Path(os.environ["CARGO_HOME"]).expanduser()
        else:
            resolved_cargo_home = Path.home() / ".cargo"

        valid_cargo_linkers: list[tuple[str, str]] = []
        for cfg_path, section_label, linker_val in _extract_cargo_config_linkers(
            resolved_cargo_home
        ):
            is_path_like = (
                "/" in linker_val
                or linker_val.startswith("~")
                or (os.sep != "/" and os.sep in linker_val)
            )
            if is_path_like:
                linker_path = Path(linker_val).expanduser()
                if not (linker_path.is_file() and os.access(linker_path, os.X_OK)):
                    missing.append(
                        f"custom Cargo linker `{linker_val}` configured in `{cfg_path}` "
                        f"([{section_label}]) does not exist or is not executable"
                    )
                else:
                    valid_cargo_linkers.append((section_label, linker_val))
            elif shutil.which(linker_val, path=env_path) is None:
                missing.append(
                    f"custom Cargo linker `{linker_val}` configured in `{cfg_path}` "
                    f"([{section_label}]) was not found on PATH"
                )
            else:
                valid_cargo_linkers.append((section_label, linker_val))

        rustc_bin = shutil.which("rustc", path=env_path)
        if run_smoke_tests and rustc_bin is not None and has_c_linker:
            smoke_env = os.environ.copy()
            if env_path is not None:
                smoke_env["PATH"] = env_path
            if home is not None:
                smoke_env["HOME"] = str(home)
            smoke_env["CARGO_HOME"] = str(resolved_cargo_home)

            missing.extend(_check_rust_sysroot_linkers(rustc_bin, smoke_env, plat))

            smoke_err = _run_rustc_smoke_link(rustc_bin, smoke_env, label="default linker")
            if smoke_err is not None:
                missing.append(smoke_err)
            elif valid_cargo_linkers:
                host_triple = _detect_rustc_host_triple(rustc_bin, smoke_env)
                tested_linkers: set[str] = set()
                for section_label, linker_val in valid_cargo_linkers:
                    applies_to_host = section_label == "host" or (
                        bool(host_triple) and section_label == f"target.{host_triple}"
                    )
                    if not applies_to_host or linker_val in tested_linkers:
                        continue
                    tested_linkers.add(linker_val)
                    custom_err = _run_rustc_smoke_link(
                        rustc_bin,
                        smoke_env,
                        extra_args=("-C", f"linker={linker_val}"),
                        label=f"Cargo config [{section_label}] linker `{linker_val}`",
                    )
                    if custom_err is not None:
                        missing.append(custom_err)

    return missing


_BLOCKED_COMMAND_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bsudo\b"), "privilege escalation (`sudo`) is not allowed"),
    (
        re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+(/|~|\$HOME|\.\.)"),
        "destructive recursive delete outside worktree",
    ),
    (
        re.compile(r"\brm\s+-[a-zA-Z]*f[a-zA-Z]*r[a-zA-Z]*\s+(/|~|\$HOME|\.\.)"),
        "destructive recursive delete outside worktree",
    ),
    (
        re.compile(r"\b(mkfs|dd\s+if=|shutdown|reboot|halt|poweroff)\b"),
        "destructive system command",
    ),
    (
        re.compile(r"\bgit\s+push\b.*(--force|\s-f\b|\+HEAD|\bmain\b|\bmaster\b)"),
        "force-pushing or pushing directly to main/master is forbidden",
    ),
    (
        re.compile(r"\bgit\s+reset\s+--hard\b"),
        "hard-resetting the worktree is forbidden (would discard uncommitted edits)",
    ),
    (
        re.compile(r"\bgit\s+(?:checkout\s+(?:--\s+)?\.|restore\s+(?:--\s+)?\.)(?:\s|$|[;&|])"),
        "wholesale worktree revert (`git checkout -- .` / `git restore .`) is forbidden",
    ),
    (
        re.compile(r"\b(printenv|env\b|set\b)\s*$"),
        "dumping process environment variables is not allowed",
    ),
    (
        re.compile(r"(LOCAL_AI_API_KEY|LLM_API_KEY|GITHUB_TOKEN|GH_TOKEN|OPENAI_API_KEY)"),
        "referencing secret environment variables in shell commands is forbidden",
    ),
    (re.compile(r"curl\s+.*\|\s*(ba)?sh"), "piping remote scripts to shell is forbidden"),
    (re.compile(r"wget\s+.*\|\s*(ba)?sh"), "piping remote scripts to shell is forbidden"),
    (re.compile(r":\(\)\s*\{"), "fork bomb pattern detected"),
]

_WRITE_REDIRECT_OPS = frozenset({">", ">>", ">|", "&>", "&>>", ">&", "<>"})
_FD_TARGET_RE = re.compile(r"^(?:\d+|-)$")
_HEREDOC_START_RE = re.compile(r"<<-?\s*(?:'([^']+)'|\"([^\"]+)\"|([A-Za-z_][A-Za-z0-9_-]*))")
_HOME_ENV_REF_RE = re.compile(
    r"(?:\$(?:HOME|CARGO_HOME|RUSTUP_HOME|XDG_CONFIG_HOME|XDG_DATA_HOME)\b"
    r"|\$\{(?:HOME|CARGO_HOME|RUSTUP_HOME|XDG_CONFIG_HOME|XDG_DATA_HOME)(?:[^}]*)\})"
)
_PWD_PREFIX_RE = re.compile(r"^(?:\$PWD|\$\{PWD\})(?:/(.*))?$")
_HOST_PACKAGE_MANAGERS = frozenset({"apt", "apt-get", "dpkg", "dpkg-deb"})
_RUSTUP_READONLY_SUBCOMMANDS = frozenset(
    {"show", "which", "doc", "man", "completions", "check", "help"}
)
_RUSTUP_LIST_GROUPS = frozenset({"toolchain", "target", "component"})
_PIP_NAME_RE = re.compile(r"^pip3?(?:\.\d+)?$")
_PYTHON_NAME_RE = re.compile(r"^python3?(?:\.\d+)?$")
_INLINE_SCRIPT_EXTERNAL_PATH_RE = re.compile(
    r"(?:~/|\.rustup|\.cargo|\.local/bin|/home/|/Users/|/root/|/usr/|/etc/|/tmp/"
    r"|Path\.home\s*\(|expanduser|RUSTUP_HOME|CARGO_HOME|os\.environ\s*\[\s*['\"]HOME['\"]\s*\])"
)
_INLINE_SCRIPT_MUTATION_RE = re.compile(
    r"(?:\bopen\s*\([^)]*['\"][wax+]|write_text|write_bytes|\.write\s*\(|\bchmod\b|\bchown\b"
    r"|\bunlink\b|\bremove\b|\brmdir\b|\bsymlink\b|\brename\b|\breplace\b|\bmkdir\b|\bmakedirs\b"
    r"|\bshutil\.|\bcopyfile\b"
    r"|\.(?:writeFile|writeFileSync|appendFile|appendFileSync|chmodSync|chownSync|copyFile|"
    r"copyFileSync|renameSync|rmSync|unlinkSync|mkdirSync|symlinkSync)\s*\()"
)
_FALLBACK_OUTSIDE_REDIRECT_RE = re.compile(
    r"(?:^|[\s0-9&])(?:>>?|>\||&>>?|>&)\s*['\"]?"
    r"(~|\$\(|`|\$HOME|\$\{HOME\}|\$CARGO_HOME|\$\{CARGO_HOME\}|\$RUSTUP_HOME|\$\{RUSTUP_HOME\}"
    r"|/home/|/Users/|/root/|/usr/|/etc/|/tmp/|\.\./)"
)
_FALLBACK_HOST_PKG_RE = re.compile(
    r"(?:^|[;&|\n]\s*)(?:env\s+)?(?:/\S*/)?(apt-get|apt|dpkg|dpkg-deb)\b"
)


def resolve_safe_path(worktree_root: Path, raw_path: str) -> Path:
    """Resolve a path and ensure it remains strictly inside `worktree_root`."""
    if not raw_path or not raw_path.strip():
        raise SafetyViolationError("Path must not be empty")

    root_resolved = worktree_root.resolve()
    candidate = Path(raw_path)
    target = (
        candidate.resolve() if candidate.is_absolute() else (root_resolved / candidate).resolve()
    )

    try:
        target.relative_to(root_resolved)
    except ValueError as exc:
        raise SafetyViolationError(
            f"Path '{raw_path}' escapes worktree root '{root_resolved}'"
        ) from exc

    return target


def get_readonly_dependency_cache_roots() -> list[Path]:
    """Return existing local package/crate source cache directories safe for read-only inspection.

    Only unpacked public dependency source directories (never credential files, config files,
    or arbitrary home directories) are included so agents can inspect third-party library APIs
    without relaxing write confinement.
    """
    cargo_home = Path(os.environ.get("CARGO_HOME") or (Path.home() / ".cargo"))
    gomodcache_env = os.environ.get("GOMODCACHE")
    if gomodcache_env:
        go_mod_cache = Path(gomodcache_env)
    else:
        gopath = Path(os.environ.get("GOPATH") or (Path.home() / "go"))
        go_mod_cache = gopath / "pkg" / "mod"

    candidates = [
        cargo_home / "registry" / "src",
        cargo_home / "git" / "checkouts",
        go_mod_cache,
    ]
    roots: list[Path] = []
    seen: set[Path] = set()
    for candidate in candidates:
        try:
            resolved = candidate.expanduser().resolve()
        except OSError:
            continue
        if resolved.is_dir() and resolved not in seen:
            seen.add(resolved)
            roots.append(resolved)
    return roots


def _expand_readonly_cache_vars(raw_path: str) -> str:
    """Expand `~` and safe package-cache env vars (`$CARGO_HOME`, `$GOMODCACHE`, `$GOPATH`)."""
    expanded = raw_path.strip()
    cargo_home = str(Path(os.environ.get("CARGO_HOME") or (Path.home() / ".cargo")).expanduser())
    gopath = str(Path(os.environ.get("GOPATH") or (Path.home() / "go")).expanduser())
    gomodcache = str(
        Path(os.environ.get("GOMODCACHE") or (Path(gopath) / "pkg" / "mod")).expanduser()
    )
    for token, value in (
        ("${CARGO_HOME}", cargo_home),
        ("$CARGO_HOME", cargo_home),
        ("${GOMODCACHE}", gomodcache),
        ("$GOMODCACHE", gomodcache),
        ("${GOPATH}", gopath),
        ("$GOPATH", gopath),
    ):
        if token in expanded:
            expanded = expanded.replace(token, value)
    if expanded.startswith("~"):
        expanded = os.path.expanduser(expanded)
    return expanded


def resolve_safe_read_path(worktree_root: Path, raw_path: str) -> Path:
    """Resolve a read-only path inside `worktree_root` or an allowed local dependency source cache."""
    if not raw_path or not raw_path.strip():
        raise SafetyViolationError("Path must not be empty")

    root_resolved = worktree_root.resolve()
    expanded = _expand_readonly_cache_vars(raw_path)
    candidate = Path(expanded)
    target = (
        candidate.resolve() if candidate.is_absolute() else (root_resolved / candidate).resolve()
    )

    if _is_path_within(target, root_resolved):
        return target

    for cache_root in get_readonly_dependency_cache_roots():
        if _is_path_within(target, cache_root):
            return target

    raise SafetyViolationError(
        f"Path '{raw_path}' escapes worktree root '{root_resolved}' and is not inside an "
        "allowed read-only dependency source cache (e.g., `~/.cargo/registry/src`, "
        "`~/.cargo/git/checkouts`, or `$GOMODCACHE`)"
    )


def _is_path_within(path: Path, base: Path) -> bool:
    try:
        path.relative_to(base)
        return True
    except ValueError:
        return False


def _ensure_allowed_write_target(
    raw_target: str,
    root_resolved: Path,
    current_dir: Path,
    *,
    context: str,
    original_command: str,
) -> None:
    """Ensure a shell write/mutation target stays strictly inside `root_resolved` (or `/dev/null`)."""
    cleaned = raw_target.strip().strip("'\"")
    if not cleaned or cleaned == "/dev/null":
        return

    # Permit `$PWD` / `${PWD}/...` only when expanded safely relative to `current_dir`.
    pwd_match = _PWD_PREFIX_RE.match(cleaned)
    if pwd_match is not None:
        cleaned = pwd_match.group(1) or "."

    if (
        cleaned.startswith(("~", "$", "`"))
        or "$(" in cleaned
        or "`" in cleaned
        or _HOME_ENV_REF_RE.search(cleaned)
    ):
        raise SafetyViolationError(
            f"Blocked shell command ({context} targeting path outside worktree `{cleaned}`): "
            f"{original_command}"
        )

    candidate = Path(cleaned)
    resolved = (
        candidate.resolve()
        if candidate.is_absolute()
        else (current_dir / candidate).resolve()
    )
    if _is_path_within(resolved, root_resolved):
        return

    raise SafetyViolationError(
        f"Blocked shell command ({context} targeting path outside worktree `{cleaned}`): "
        f"{original_command}"
    )


def _strip_heredoc_bodies(command: str) -> list[str]:
    """Return executable shell lines with heredoc body payloads omitted."""
    lines = command.splitlines()
    kept: list[str] = []
    pending_delimiters: list[tuple[str, bool]] = []

    for line in lines:
        if pending_delimiters:
            delim, strip_tabs = pending_delimiters[0]
            check_line = line.lstrip("\t") if strip_tabs else line
            if check_line.strip() == delim:
                pending_delimiters.pop(0)
            continue

        kept.append(line)
        for match in _HEREDOC_START_RE.finditer(line):
            delim = match.group(1) or match.group(2) or match.group(3)
            if delim:
                strip_tabs = match.group(0).startswith("<<-")
                pending_delimiters.append((delim, strip_tabs))

    return kept


def _tokenize_logical_lines(lines: list[str]) -> list[list[str]]:
    """Tokenize logical shell lines (preserving quoted multi-line arguments) into segments."""
    segments: list[list[str]] = []
    buffer = ""

    for line in lines:
        stripped_line = line.strip()
        if not buffer and (not stripped_line or stripped_line.startswith("#")):
            continue
        buffer = f"{buffer}\n{line}" if buffer else line
        try:
            lexer = shlex.shlex(buffer, posix=True, punctuation_chars=";&|<>")
            lexer.whitespace_split = True
            tokens = list(lexer)
        except ValueError:
            # Might be a multi-line quoted string; accumulate next line.
            continue

        buffer = ""
        current: list[str] = []
        for tok in tokens:
            if tok in _SHELL_OPERATORS:
                if current:
                    segments.append(current)
                    current = []
            else:
                current.append(tok)
        if current:
            segments.append(current)

    if buffer.strip():
        raise ValueError("Unclosed shell quote")

    return segments


def _extract_target_dir_and_positionals(
    args: list[str],
    *,
    options_with_value: frozenset[str] = frozenset(),
) -> tuple[list[str], list[str]]:
    """Split command arguments into (`target_dir_values`, `positional_args`)."""
    target_dirs: list[str] = []
    positionals: list[str] = []
    idx = 0
    end_of_opts = False

    while idx < len(args):
        tok = args[idx]
        if end_of_opts:
            positionals.append(tok)
            idx += 1
            continue
        if tok == "--":
            end_of_opts = True
            idx += 1
            continue
        if tok in {"-t", "--target-directory"}:
            if idx + 1 < len(args):
                target_dirs.append(args[idx + 1])
                idx += 2
            else:
                idx += 1
            continue
        if tok.startswith("--target-directory="):
            target_dirs.append(tok.split("=", 1)[1])
            idx += 1
            continue
        if tok in options_with_value:
            idx += 2
            continue
        if tok.startswith("-") and tok != "-":
            idx += 1
            continue
        positionals.append(tok)
        idx += 1

    return target_dirs, positionals


def _validate_chmod_or_chown(
    exe_base: str,
    args: list[str],
    root_resolved: Path,
    current_dir: Path,
    original_command: str,
) -> None:
    has_reference = False
    paths: list[str] = []
    seen_mode_or_owner = False
    end_of_opts = False
    skip_next = False
    known_flags = {
        "-R",
        "--recursive",
        "-f",
        "--silent",
        "--quiet",
        "-v",
        "--verbose",
        "-c",
        "--changes",
        "-h",
        "--no-dereference",
        "-H",
        "-L",
        "-P",
        "--no-preserve-root",
        "--preserve-root",
        "--dereference",
        "--help",
        "--version",
    }

    for tok in args:
        if skip_next:
            skip_next = False
            continue
        if end_of_opts:
            if not has_reference and not seen_mode_or_owner:
                seen_mode_or_owner = True
            else:
                paths.append(tok)
            continue
        if tok == "--":
            end_of_opts = True
            continue
        if tok.startswith("--reference="):
            has_reference = True
            continue
        if tok == "--reference":
            has_reference = True
            skip_next = True
            continue
        if tok.startswith("--from="):
            continue
        if tok == "--from":
            skip_next = True
            continue
        if tok in known_flags:
            continue
        if not has_reference and not seen_mode_or_owner:
            # First non-flag token is the mode (e.g. +x, 755, -w) or owner (e.g. user:group).
            seen_mode_or_owner = True
            continue
        paths.append(tok)

    for target in paths:
        _ensure_allowed_write_target(
            target,
            root_resolved,
            current_dir,
            context=f"`{exe_base}`",
            original_command=original_command,
        )


def _validate_rustup_command(args: list[str], original_command: str) -> None:
    """Allow read-only `rustup` queries while blocking toolchain/target/component mutations."""
    non_flags: list[str] = []
    for tok in args:
        if tok in {"--version", "-V", "--help", "-h"} and not non_flags:
            return
        if tok.startswith(("+", "-")):
            continue
        non_flags.append(tok)

    if not non_flags:
        return
    sub = non_flags[0]
    if sub in _RUSTUP_READONLY_SUBCOMMANDS:
        return
    if sub in _RUSTUP_LIST_GROUPS and len(non_flags) >= 2 and non_flags[1] == "list":
        return

    raise SafetyViolationError(
        f"Blocked shell command (mutating host Rust toolchain via `rustup {sub}` is not allowed): "
        f"{original_command}"
    )


def _validate_pip_install(
    exe_raw: str,
    exe_base: str,
    args: list[str],
    root_resolved: Path,
    current_dir: Path,
    venv_activated: bool,
    original_command: str,
) -> None:
    """Reject `pip install` outside a worktree-local virtual environment."""
    pip_args: list[str] | None = None
    if _PIP_NAME_RE.match(exe_base):
        pip_args = args
    elif _PYTHON_NAME_RE.match(exe_base):
        for idx, tok in enumerate(args):
            if tok == "-m" and idx + 1 < len(args) and args[idx + 1] == "pip":
                pip_args = args[idx + 2 :]
                break
            if tok == "-mpip":
                pip_args = args[idx + 1 :]
                break

    if pip_args is None:
        return

    # Find pip subcommand (first non-option argument).
    subcommand = ""
    for tok in pip_args:
        if tok.startswith("-"):
            continue
        subcommand = tok
        break
    if subcommand != "install":
        return

    if "--user" in pip_args:
        raise SafetyViolationError(
            f"Blocked shell command (`pip install --user` mutates `$HOME` and is not allowed): "
            f"{original_command}"
        )

    # Check any explicit `--target` / `-t` destination.
    for idx, tok in enumerate(pip_args):
        if tok in {"-t", "--target"} and idx + 1 < len(pip_args):
            _ensure_allowed_write_target(
                pip_args[idx + 1],
                root_resolved,
                current_dir,
                context="`pip install --target`",
                original_command=original_command,
            )
        elif tok.startswith("--target="):
            _ensure_allowed_write_target(
                tok.split("=", 1)[1],
                root_resolved,
                current_dir,
                context="`pip install --target`",
                original_command=original_command,
            )

    # Permit pip install only when invoked via a worktree-local virtualenv binary or activated venv.
    in_worktree_venv = venv_activated
    if not in_worktree_venv and "/" in exe_raw:
        exe_candidate = Path(exe_raw)
        exe_resolved = (
            exe_candidate.resolve()
            if exe_candidate.is_absolute()
            else (current_dir / exe_candidate).resolve()
        )
        if _is_path_within(exe_resolved, root_resolved):
            in_worktree_venv = True

    if not in_worktree_venv:
        raise SafetyViolationError(
            f"Blocked shell command (`pip install` outside a worktree virtualenv is not allowed): "
            f"{original_command}"
        )


def _resolve_cd_target(
    cleaned_target: str,
    current_dir: Path,
    root_resolved: Path,
    container_worktree_root: str | None = None,
) -> Path:
    """Resolve a `cd` target path, mapping container worktree paths (e.g. `/workspace/...`) to `root_resolved`."""
    if container_worktree_root:
        croot = container_worktree_root.rstrip("/")
        if cleaned_target == croot:
            return root_resolved
        if cleaned_target.startswith(croot + "/"):
            rel_sub = cleaned_target[len(croot) + 1 :]
            return (root_resolved / rel_sub).resolve()
    return (
        Path(cleaned_target).resolve()
        if Path(cleaned_target).is_absolute()
        else (current_dir / cleaned_target).resolve()
    )


def _validate_shell_command_impl(
    command: str,
    worktree_root: Path,
    *,
    depth: int,
    container_worktree_root: str | None = None,
) -> None:
    stripped = command.strip()
    if not stripped:
        raise SafetyViolationError("Command must not be empty")

    for pattern, reason in _BLOCKED_COMMAND_PATTERNS:
        if pattern.search(stripped):
            raise SafetyViolationError(f"Blocked shell command ({reason}): {stripped}")

    root_resolved = worktree_root.resolve()
    exec_lines = _strip_heredoc_bodies(stripped)

    try:
        segments = _tokenize_logical_lines(exec_lines)
    except ValueError:
        # Unclosed quote fallback: still enforce regex checks against out-of-worktree writes and host pkgs.
        joined_exec = "\n".join(exec_lines)
        if _FALLBACK_OUTSIDE_REDIRECT_RE.search(joined_exec):
            raise SafetyViolationError(
                f"Blocked shell command (redirection targeting path outside worktree): {stripped}"
            ) from None
        if _FALLBACK_HOST_PKG_RE.search(joined_exec):
            raise SafetyViolationError(
                f"Blocked shell command (host package management is not allowed): {stripped}"
            ) from None
        cd_matches = re.findall(r"(?:^|[;&|]\s*)cd\s+([^\s;&|]+)", joined_exec)
        for target_dir in cd_matches:
            cleaned = target_dir.strip("'\"")
            if cleaned.startswith("~") or cleaned == "-" or _HOME_ENV_REF_RE.search(cleaned):
                raise SafetyViolationError(f"Blocked `cd` target outside worktree: {cleaned}") from None
            resolved = _resolve_cd_target(
                cleaned,
                root_resolved,
                root_resolved,
                container_worktree_root=container_worktree_root,
            )
            if not _is_path_within(resolved, root_resolved):
                raise SafetyViolationError(
                    f"Blocked `cd` escaping worktree root: {cleaned}"
                ) from None
        return

    current_dir = root_resolved
    venv_activated = False

    for seg in segments:
        # 1. Inspect and strip shell redirections in this segment.
        cleaned_tokens: list[str] = []
        idx = 0
        while idx < len(seg):
            tok = seg[idx]
            if tok in _WRITE_REDIRECT_OPS:
                # Remove optional leading numeric fd token (e.g. `2` before `>` in `2>/dev/null`).
                if cleaned_tokens and cleaned_tokens[-1].isdigit():
                    cleaned_tokens.pop()
                if idx + 1 < len(seg):
                    target = seg[idx + 1]
                    if tok == ">&" and _FD_TARGET_RE.match(target):
                        idx += 2
                        continue
                    if tok == ">" and target == "&" and idx + 2 < len(seg) and _FD_TARGET_RE.match(
                        seg[idx + 2]
                    ):
                        idx += 3
                        continue
                    _ensure_allowed_write_target(
                        target,
                        root_resolved,
                        current_dir,
                        context="shell redirection",
                        original_command=stripped,
                    )
                    idx += 2
                    continue
                idx += 1
                continue
            if tok in {"<", "<<", "<<-", "<<<", "<&"}:
                if cleaned_tokens and cleaned_tokens[-1].isdigit():
                    cleaned_tokens.pop()
                idx += 2 if idx + 1 < len(seg) else 1
                continue
            cleaned_tokens.append(tok)
            idx += 1

        if not cleaned_tokens:
            continue

        # 2. Skip leading VAR=val assignments and prefix wrappers (`env`, `time`, etc.).
        cmd_idx = 0
        while cmd_idx < len(cleaned_tokens):
            tok = cleaned_tokens[cmd_idx]
            if "=" in tok and not tok.startswith("="):
                var_name, var_val = tok.split("=", 1)
                if var_name.isidentifier():
                    if var_name == "VIRTUAL_ENV" and var_val:
                        venv_candidate = Path(var_val)
                        venv_resolved = (
                            venv_candidate.resolve()
                            if venv_candidate.is_absolute()
                            else (current_dir / venv_candidate).resolve()
                        )
                        if _is_path_within(venv_resolved, root_resolved):
                            venv_activated = True
                    cmd_idx += 1
                    continue
            if tok in _SHELL_PREFIX_WRAPPERS:
                wrapper = tok
                cmd_idx += 1
                # Skip options (and their arguments) passed to wrappers like `env -u FOO` or `nice -n 10`.
                while cmd_idx < len(cleaned_tokens) and cleaned_tokens[cmd_idx].startswith("-"):
                    opt = cleaned_tokens[cmd_idx]
                    cmd_idx += 1
                    if (
                        (wrapper == "env" and opt in {"-u", "--unset", "-C", "--chdir"})
                        or (wrapper == "nice" and opt in {"-n", "--adjustment"})
                    ) and cmd_idx < len(cleaned_tokens):
                        cmd_idx += 1
                continue
            break

        if cmd_idx >= len(cleaned_tokens):
            continue

        exe_raw = cleaned_tokens[cmd_idx].lstrip("(")
        exe_base = Path(exe_raw).name
        args = [a.rstrip(")") if a.endswith(")") and "(" not in a else a for a in cleaned_tokens[cmd_idx + 1 :]]

        # Track venv activation (`source .venv/bin/activate` or `. .venv/bin/activate`).
        if exe_base in {"source", "."} and args:
            act_candidate = Path(args[0])
            act_resolved = (
                act_candidate.resolve()
                if act_candidate.is_absolute()
                else (current_dir / act_candidate).resolve()
            )
            if _is_path_within(act_resolved, root_resolved) and act_resolved.name == "activate":
                venv_activated = True
            continue

        # 3. Validate `cd` containment and track working directory across segments.
        if exe_base == "cd":
            cd_targets = [a for a in args if not a.startswith("-") or a == "-"]
            if not cd_targets:
                raise SafetyViolationError(
                    f"Blocked bare `cd` (targets `$HOME` outside worktree): {stripped}"
                )
            cleaned_cd = cd_targets[0].strip("'\"")
            if (
                cleaned_cd.startswith("~")
                or cleaned_cd == "-"
                or _HOME_ENV_REF_RE.search(cleaned_cd)
            ):
                raise SafetyViolationError(f"Blocked `cd` target outside worktree: {cleaned_cd}")
            resolved_cd = _resolve_cd_target(
                cleaned_cd,
                current_dir,
                root_resolved,
                container_worktree_root=container_worktree_root,
            )
            if not _is_path_within(resolved_cd, root_resolved):
                raise SafetyViolationError(f"Blocked `cd` escaping worktree root: {cleaned_cd}")
            current_dir = resolved_cd
            continue

        # 4. Block host package managers and toolchain mutations.
        if exe_base in _HOST_PACKAGE_MANAGERS:
            raise SafetyViolationError(
                f"Blocked shell command (host package management `{exe_base}` is not allowed): "
                f"{stripped}"
            )

        if exe_base == "rustup":
            _validate_rustup_command(args, stripped)
            continue

        if _PIP_NAME_RE.match(exe_base) or _PYTHON_NAME_RE.match(exe_base):
            _validate_pip_install(
                exe_raw,
                exe_base,
                args,
                root_resolved,
                current_dir,
                venv_activated,
                stripped,
            )

        # 5. Validate file-writing and permission-mutating commands stay inside worktree (or /tmp).
        if exe_base == "tee":
            _, positionals = _extract_target_dir_and_positionals(args)
            for target in positionals:
                _ensure_allowed_write_target(
                    target,
                    root_resolved,
                    current_dir,
                    context="`tee`",
                    original_command=stripped,
                )
        elif exe_base in {"cp", "ln"}:
            target_dirs, positionals = _extract_target_dir_and_positionals(
                args, options_with_value=frozenset({"-S", "--suffix"})
            )
            for target_dir in target_dirs:
                _ensure_allowed_write_target(
                    target_dir,
                    root_resolved,
                    current_dir,
                    context=f"`{exe_base}`",
                    original_command=stripped,
                )
            if not target_dirs and len(positionals) >= 2:
                # If an unquoted `$(...)` or backtick spans tokens in the destination, check all
                # tokens starting from the first dynamic substitution as well as the final token.
                for tok in positionals[1:]:
                    if "$(" in tok or "`" in tok:
                        _ensure_allowed_write_target(
                            tok,
                            root_resolved,
                            current_dir,
                            context=f"`{exe_base}`",
                            original_command=stripped,
                        )
                _ensure_allowed_write_target(
                    positionals[-1],
                    root_resolved,
                    current_dir,
                    context=f"`{exe_base}`",
                    original_command=stripped,
                )
        elif exe_base == "mv":
            target_dirs, positionals = _extract_target_dir_and_positionals(
                args, options_with_value=frozenset({"-S", "--suffix"})
            )
            for target in [*target_dirs, *positionals]:
                _ensure_allowed_write_target(
                    target,
                    root_resolved,
                    current_dir,
                    context="`mv`",
                    original_command=stripped,
                )
        elif exe_base == "install":
            target_dirs, positionals = _extract_target_dir_and_positionals(
                args, options_with_value=frozenset({"-m", "-o", "-g", "-S", "--mode", "--owner", "--group"})
            )
            is_dir_mode = "-d" in args or "--directory" in args
            targets = (
                positionals
                if is_dir_mode
                else (target_dirs if target_dirs else (positionals[-1:] if len(positionals) >= 2 else []))
            )
            for target in targets:
                _ensure_allowed_write_target(
                    target,
                    root_resolved,
                    current_dir,
                    context="`install`",
                    original_command=stripped,
                )
        elif exe_base in {"chmod", "chown"}:
            _validate_chmod_or_chown(exe_base, args, root_resolved, current_dir, stripped)
        elif exe_base in {"mkdir", "touch", "rm", "truncate"}:
            opt_vals = {
                "mkdir": frozenset({"-m", "--mode", "-Z", "--context"}),
                "touch": frozenset({"-d", "--date", "-r", "--reference", "-t"}),
                "rm": frozenset(),
                "truncate": frozenset({"-s", "--size", "-r", "--reference"}),
            }[exe_base]
            _, positionals = _extract_target_dir_and_positionals(args, options_with_value=opt_vals)
            for target in positionals:
                _ensure_allowed_write_target(
                    target,
                    root_resolved,
                    current_dir,
                    context=f"`{exe_base}`",
                    original_command=stripped,
                )
        elif exe_base == "dd":
            for arg in args:
                if arg.startswith("of="):
                    _ensure_allowed_write_target(
                        arg[3:],
                        root_resolved,
                        current_dir,
                        context="`dd`",
                        original_command=stripped,
                    )
        elif exe_base == "sed":
            in_place = any(
                a == "--in-place"
                or a.startswith("--in-place=")
                or (a.startswith("-") and not a.startswith("--") and "i" in a[1:])
                for a in args
            )
            if in_place:
                has_expr_flag = any(
                    a in {"-e", "-f", "--expression", "--file"}
                    or a.startswith(("--expression=", "--file="))
                    for a in args
                )
                _, positionals = _extract_target_dir_and_positionals(
                    args, options_with_value=frozenset({"-e", "-f", "--expression", "--file"})
                )
                targets = positionals if has_expr_flag else positionals[1:]
                for target in targets:
                    _ensure_allowed_write_target(
                        target,
                        root_resolved,
                        current_dir,
                        context="`sed -i`",
                        original_command=stripped,
                    )
        elif exe_base == "perl":
            in_place = any(
                a.startswith("-") and not a.startswith("--") and "i" in a[1:] for a in args
            )
            if in_place:
                _, positionals = _extract_target_dir_and_positionals(
                    args, options_with_value=frozenset({"-e", "-E", "-I", "-M"})
                )
                for target in positionals:
                    _ensure_allowed_write_target(
                        target,
                        root_resolved,
                        current_dir,
                        context="`perl -i`",
                        original_command=stripped,
                    )
        elif exe_base == "rsync":
            _, positionals = _extract_target_dir_and_positionals(
                args, options_with_value=frozenset({"-e", "--rsh", "--exclude", "--include"})
            )
            if len(positionals) >= 2:
                _ensure_allowed_write_target(
                    positionals[-1],
                    root_resolved,
                    current_dir,
                    context="`rsync`",
                    original_command=stripped,
                )
        elif exe_base == "curl":
            for a_idx, arg in enumerate(args):
                if arg in {"-o", "--output"} and a_idx + 1 < len(args):
                    _ensure_allowed_write_target(
                        args[a_idx + 1],
                        root_resolved,
                        current_dir,
                        context="`curl -o`",
                        original_command=stripped,
                    )
                elif arg.startswith("--output="):
                    _ensure_allowed_write_target(
                        arg.split("=", 1)[1],
                        root_resolved,
                        current_dir,
                        context="`curl --output`",
                        original_command=stripped,
                    )
        elif exe_base == "wget":
            for a_idx, arg in enumerate(args):
                if arg in {"-O", "--output-document", "-P", "--directory-prefix"} and a_idx + 1 < len(
                    args
                ):
                    dest = args[a_idx + 1]
                    if dest != "-":
                        _ensure_allowed_write_target(
                            dest,
                            root_resolved,
                            current_dir,
                            context=f"`wget {arg}`",
                            original_command=stripped,
                        )
                elif arg.startswith(("--output-document=", "--directory-prefix=")):
                    dest = arg.split("=", 1)[1]
                    if dest != "-":
                        _ensure_allowed_write_target(
                            dest,
                            root_resolved,
                            current_dir,
                            context="`wget`",
                            original_command=stripped,
                        )
        elif exe_base == "tar":
            for a_idx, arg in enumerate(args):
                if arg in {"-C", "--directory"} and a_idx + 1 < len(args):
                    _ensure_allowed_write_target(
                        args[a_idx + 1],
                        root_resolved,
                        current_dir,
                        context="`tar -C`",
                        original_command=stripped,
                    )
                elif arg.startswith("--directory="):
                    _ensure_allowed_write_target(
                        arg.split("=", 1)[1],
                        root_resolved,
                        current_dir,
                        context="`tar --directory`",
                        original_command=stripped,
                    )
        elif exe_base == "unzip":
            for a_idx, arg in enumerate(args):
                if arg == "-d" and a_idx + 1 < len(args):
                    _ensure_allowed_write_target(
                        args[a_idx + 1],
                        root_resolved,
                        current_dir,
                        context="`unzip -d`",
                        original_command=stripped,
                    )
        elif exe_base == "git":
            for a_idx, arg in enumerate(args):
                if arg == "-C" and a_idx + 1 < len(args):
                    _ensure_allowed_write_target(
                        args[a_idx + 1],
                        root_resolved,
                        current_dir,
                        context="`git -C`",
                        original_command=stripped,
                    )
            if "config" in args and ("--global" in args or "--system" in args):
                raise SafetyViolationError(
                    f"Blocked shell command (mutating global/system git config outside worktree is not allowed): {stripped}"
                )

        # 6. Inspect inline interpreter scripts (`python -c`, `perl -e`, `ruby -e`, `node -e`)
        #    for file mutations targeting paths outside the worktree.
        inline_flag: str | None = None
        if _PYTHON_NAME_RE.match(exe_base):
            inline_flag = "-c"
        elif exe_base in {"perl", "ruby", "node"}:
            inline_flag = "-e"
        if inline_flag is not None:
            for a_idx, arg in enumerate(args):
                if (
                    arg == inline_flag
                    or (inline_flag == "-e" and arg in {"-E", "--eval"})
                ) and a_idx + 1 < len(args):
                    code_str = args[a_idx + 1]
                    if _INLINE_SCRIPT_EXTERNAL_PATH_RE.search(
                        code_str
                    ) and _INLINE_SCRIPT_MUTATION_RE.search(code_str):
                        raise SafetyViolationError(
                            f"Blocked shell command (inline `{exe_base}` script mutating path outside worktree): {stripped}"
                        )
                    break

        # 7. Recursively inspect subshell scripts passed to `bash -c` / `sh -c`.
        if depth < 4 and exe_base in {"bash", "sh", "zsh", "dash"}:
            for a_idx, arg in enumerate(args):
                if (
                    arg == "-c"
                    or (arg.startswith("-") and not arg.startswith("--") and "c" in arg[1:])
                ) and a_idx + 1 < len(args):
                    _validate_shell_command_impl(
                        args[a_idx + 1],
                        worktree_root,
                        depth=depth + 1,
                        container_worktree_root=container_worktree_root,
                    )
                    break


def validate_shell_command(
    command: str,
    worktree_root: Path,
    *,
    container_worktree_root: str | None = None,
) -> None:
    """Validate a shell command against worktree-scoped safety policies."""
    _validate_shell_command_impl(
        command,
        worktree_root,
        depth=0,
        container_worktree_root=container_worktree_root,
    )


_VOLATILE_HEX_RE = re.compile(r"0x[0-9a-fA-F]+")
_VOLATILE_CARGO_HASH_RE = re.compile(r"(?<=[A-Za-z0-9_])-[0-9a-fA-F]{12,}\b")
_VOLATILE_CARGO_PROGRESS_LINE_RE = re.compile(
    r"^\s*(?:Compiling|Checking|Fresh|Downloading|Downloaded|Updating|Locking|"
    r"Blocking waiting for file lock)\s+[^\n]*$",
    re.MULTILINE,
)
_VOLATILE_WORKTREE_PATH_RE = re.compile(
    r"(?:/[A-Za-z0-9._-]+)+/(?:\.(?:vibefab|factory)-state/workspaces|workspaces)/[A-Za-z0-9._-]+/[A-Za-z0-9._-]+"
)
_VOLATILE_DURATION_RE = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|secs|seconds)\b", re.IGNORECASE)
_VOLATILE_TIMESTAMP_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_VOLATILE_DIFF_HUNK_RE = re.compile(r"@@\s*-\d+(?:,\d+)?\s+\+\d+(?:,\d+)?\s*@@")
_VOLATILE_FILE_LINE_COL_RE = re.compile(
    r"(?<=[\w./\\-])(?:\.[A-Za-z0-9]{1,8}):\d+(?::\d+)?\b"
)
_VOLATILE_LINE_NUM_RE = re.compile(r"\bline\s+\d+\b", re.IGNORECASE)
_VOLATILE_WS_RE = re.compile(r"\s+")


def _normalize_diagnostic_text(
    text: str,
    *,
    worktree_root: Path | str | None = None,
) -> str:
    """Strip volatile addresses, Cargo artifact hashes, parallel progress chatter, worktree paths, timestamps, durations, and shifting line numbers."""
    cleaned = text
    if worktree_root is not None:
        raw_root = str(worktree_root).rstrip("/\\")
        resolved_root = str(Path(worktree_root).resolve()).rstrip("/\\")
        for prefix in sorted({raw_root, resolved_root}, key=len, reverse=True):
            if prefix:
                cleaned = cleaned.replace(prefix, "<worktree>")
    cleaned = _VOLATILE_WORKTREE_PATH_RE.sub("<worktree>", cleaned)
    cleaned = _VOLATILE_CARGO_PROGRESS_LINE_RE.sub("", cleaned)
    cleaned = _VOLATILE_TIMESTAMP_RE.sub("<ts>", cleaned)
    cleaned = _VOLATILE_HEX_RE.sub("<hex>", cleaned)
    cleaned = _VOLATILE_CARGO_HASH_RE.sub("-<hash>", cleaned)
    cleaned = _VOLATILE_DURATION_RE.sub("<dur>", cleaned)
    cleaned = _VOLATILE_DIFF_HUNK_RE.sub("@@ <hunk> @@", cleaned)
    cleaned = _VOLATILE_FILE_LINE_COL_RE.sub(lambda m: f"{m.group(0).split(':', 1)[0]}:<line>", cleaned)
    cleaned = _VOLATILE_LINE_NUM_RE.sub("line <n>", cleaned)
    cleaned = _VOLATILE_WS_RE.sub(" ", cleaned).strip().lower()
    return cleaned[:2000]


def compute_failure_fingerprint(
    gate: str,
    failures: Sequence[str],
    detail: str = "",
    *,
    worktree_root: Path | str | None = None,
) -> str:
    """Compute a stable short digest for a gate failure to detect stagnation vs forward progress."""
    parts = [gate.strip().lower()]
    parts.extend(
        _normalize_diagnostic_text(f, worktree_root=worktree_root) for f in failures if f.strip()
    )
    if detail.strip():
        parts.append(_normalize_diagnostic_text(detail, worktree_root=worktree_root))
    payload = "\n".join(parts).encode("utf-8", errors="replace")
    return hashlib.sha256(payload).hexdigest()[:16]


def compute_diff_fingerprint(diff_text: str) -> str:
    """Compute a stable short digest of the current worktree diff."""
    normalized = diff_text.strip().encode("utf-8", errors="replace")
    return hashlib.sha256(normalized).hexdigest()[:16]


class CostBudgetTracker:
    """Tracks cumulative token, USD spend, throughput, and wall-clock elapsed time for an issue run."""

    def __init__(
        self,
        guardrails: GuardrailsConfig,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.guardrails = guardrails
        self.usage = TokenUsage()
        self._clock = clock
        self._started_at = self._clock()
        self._pause_lock = threading.Lock()
        self._pause_depth = 0
        self._pause_started_at: float | None = None
        self._total_paused_seconds = 0.0
        self._generation_seconds = 0.0
        self._timed_completion_tokens = 0
        self._max_tokens_per_second = 0.0
        self._tps_samples = 0
        self._build_step_count = 1

    def enter_pause(self) -> None:
        """Freeze wall-clock elapsed time accounting while the run is paused."""
        with self._pause_lock:
            if self._pause_depth == 0:
                self._pause_started_at = self._clock()
            self._pause_depth += 1

    def exit_pause(self) -> float:
        """Resume wall-clock elapsed time accounting and return seconds spent in this pause."""
        with self._pause_lock:
            if self._pause_depth <= 0:
                return 0.0
            self._pause_depth -= 1
            if self._pause_depth == 0 and self._pause_started_at is not None:
                paused_dur = max(0.0, self._clock() - self._pause_started_at)
                self._total_paused_seconds += paused_dur
                self._pause_started_at = None
                return paused_dur
            return 0.0

    @property
    def total_paused_seconds(self) -> float:
        with self._pause_lock:
            active_pause = (
                max(0.0, self._clock() - self._pause_started_at)
                if self._pause_started_at is not None
                else 0.0
            )
            return self._total_paused_seconds + active_pause

    def snapshot_state(self) -> dict[str, Any]:
        """Serialize cumulative token, cost, throughput, and active elapsed-time accounting."""
        return {
            "usage": self.usage.model_dump(),
            "elapsed_seconds": round(self.elapsed_seconds, 3),
            "total_paused_seconds": round(self.total_paused_seconds, 3),
            "generation_seconds": round(self._generation_seconds, 3),
            "timed_completion_tokens": int(self._timed_completion_tokens),
            "max_tokens_per_second": round(self._max_tokens_per_second, 2),
            "tps_samples": int(self._tps_samples),
            "build_step_count": int(self._build_step_count),
        }

    def restore_state(self, data: dict[str, Any] | None) -> None:
        """Restore persisted budget accounting after a server restart without charging offline pause time."""
        if not isinstance(data, dict):
            return
        raw_usage = data.get("usage")
        if isinstance(raw_usage, dict):
            import contextlib

            with contextlib.suppress(Exception):
                self.usage = TokenUsage.model_validate(raw_usage)
        saved_elapsed = max(0.0, float(data.get("elapsed_seconds") or 0.0))
        saved_paused = max(0.0, float(data.get("total_paused_seconds") or 0.0))
        with self._pause_lock:
            self._pause_depth = 0
            self._pause_started_at = None
            self._total_paused_seconds = saved_paused
            self._started_at = self._clock() - (saved_elapsed + saved_paused)
        self._generation_seconds = max(0.0, float(data.get("generation_seconds") or 0.0))
        self._timed_completion_tokens = max(0, int(data.get("timed_completion_tokens") or 0))
        self._max_tokens_per_second = max(0.0, float(data.get("max_tokens_per_second") or 0.0))
        self._tps_samples = max(0, int(data.get("tps_samples") or 0))
        self._build_step_count = max(1, int(data.get("build_step_count") or 1))

    @property
    def build_step_count(self) -> int:
        return self._build_step_count

    @property
    def effective_max_tokens(self) -> int:
        return self.guardrails.effective_max_tokens_for_steps(self._build_step_count)

    def configure_multi_step_budget(self, step_count: int) -> int:
        """Scale the effective uncached token cap for a multi-step Build plan."""
        self._build_step_count = max(1, int(step_count))
        return self.effective_max_tokens

    @property
    def elapsed_seconds(self) -> float:
        return max(0.0, (self._clock() - self._started_at) - self.total_paused_seconds)

    @property
    def throughput(self) -> ThroughputStats:
        avg_tps = (
            round(self._timed_completion_tokens / self._generation_seconds, 2)
            if self._generation_seconds > 0 and self._timed_completion_tokens > 0
            else 0.0
        )
        return ThroughputStats(
            avg_tokens_per_second=avg_tps,
            max_tokens_per_second=round(self._max_tokens_per_second, 2),
            generation_seconds=round(self._generation_seconds, 3),
            timed_completion_tokens=self._timed_completion_tokens,
            samples=self._tps_samples,
        )

    _MIN_PEAK_GENERATION_SECONDS: float = 0.25
    _MAX_PLAUSIBLE_TPS: float = 2500.0

    def record_live_peak(self, tokens_per_second: float) -> None:
        tps = float(tokens_per_second)
        if 0 < tps <= self._MAX_PLAUSIBLE_TPS and tps > self._max_tokens_per_second:
            self._max_tokens_per_second = round(tps, 2)

    def record_throughput(
        self,
        completion_tokens: int,
        generation_seconds: float,
        *,
        peak_tokens_per_second: float = 0.0,
    ) -> float:
        """Record a completed LLM generation step and return its tokens/sec."""
        if (
            0 < peak_tokens_per_second <= self._MAX_PLAUSIBLE_TPS
            and peak_tokens_per_second > self._max_tokens_per_second
        ):
            self._max_tokens_per_second = round(float(peak_tokens_per_second), 2)
        if completion_tokens <= 0 or generation_seconds <= 0:
            return 0.0
        step_tps = round(completion_tokens / generation_seconds, 2)
        self._timed_completion_tokens += int(completion_tokens)
        self._generation_seconds += float(generation_seconds)
        self._tps_samples += 1
        if (
            generation_seconds >= self._MIN_PEAK_GENERATION_SECONDS
            and completion_tokens >= 8
            and step_tps <= self._MAX_PLAUSIBLE_TPS
            and step_tps > self._max_tokens_per_second
        ):
            self._max_tokens_per_second = step_tps
        return step_tps

    def record(self, delta: TokenUsage, *, enforce: bool = True) -> None:
        self.usage = self.usage.add(delta)
        if enforce:
            self.check()

    def check(self) -> None:
        max_wall = self.guardrails.max_wall_time_seconds
        if max_wall > 0 and self.elapsed_seconds > max_wall:
            raise BudgetExceededError(
                f"Wall-clock time cap exceeded: {int(self.elapsed_seconds)}s > {max_wall}s"
            )
        eff_max_tokens = self.effective_max_tokens
        if eff_max_tokens > 0 and self.usage.uncached_tokens > eff_max_tokens:
            step_note = (
                f" (scaled for {self._build_step_count} build steps; "
                f"base={self.guardrails.max_tokens_per_issue})"
                if self._build_step_count >= 2
                and eff_max_tokens != self.guardrails.max_tokens_per_issue
                else ""
            )
            raise BudgetExceededError(
                f"Token cap exceeded: {self.usage.uncached_tokens} uncached tokens "
                f"({self.usage.total_tokens} total) > {eff_max_tokens}{step_note}"
            )
        if (
            self.guardrails.max_cost_usd_per_issue > 0
            and self.usage.estimated_cost_usd > self.guardrails.max_cost_usd_per_issue
        ):
            raise BudgetExceededError(
                f"Cost cap exceeded: ${self.usage.estimated_cost_usd:.4f} > "
                f"${self.guardrails.max_cost_usd_per_issue:.2f}"
            )
