"""Durable disk persistence for factory-wide pause state and mid-step run checkpoints.

Stores:
- `<state_dir>/pause_state.json`: Global factory pause flag, timestamp, reason, daemon
  resume configuration, and metadata + UI snapshots for every durably paused run.
- `<state_dir>/paused_runs/<run_id>.json`: Per-run fine-grained execution checkpoint
  (exact LLM tool-loop conversation `messages`, turn index, pending tool calls, token
  usage, loop-detector state, or deterministic verification progress) so a paused run
  resumes cleanly after a full server restart with zero lost context or progress.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import tempfile
import threading
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

_SAFE_FILENAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")
_SCHEMA_VERSION = 1


def _safe_run_filename(run_id: str) -> str:
    cleaned = _SAFE_FILENAME_RE.sub("_", (run_id or "").strip())
    return cleaned or "unknown-run"


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _empty_state() -> dict[str, Any]:
    return {
        "version": _SCHEMA_VERSION,
        "paused": False,
        "paused_at": None,
        "reason": "",
        "auto_resume_on_start": False,
        "daemon_was_running": False,
        "daemon_interval_seconds": None,
        "daemon_profile": None,
        "paused_runs": {},
    }


class PauseStore:
    """Thread-safe atomic JSON store for restart-surviving factory pause state."""

    def __init__(self, state_dir: Path) -> None:
        self.state_dir = Path(state_dir)
        self.state_path = self.state_dir / "pause_state.json"
        self.checkpoints_dir = self.state_dir / "paused_runs"
        self._lock = threading.RLock()

    def _read_unlocked(self) -> dict[str, Any]:
        if not self.state_path.exists():
            return _empty_state()
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Ignoring corrupt pause state file %s: %s", self.state_path, exc)
            return _empty_state()
        if not isinstance(raw, dict):
            return _empty_state()
        base = _empty_state()
        base["paused"] = bool(raw.get("paused", False))
        base["paused_at"] = str(raw["paused_at"]) if raw.get("paused_at") else None
        base["reason"] = str(raw.get("reason") or "")
        base["auto_resume_on_start"] = bool(raw.get("auto_resume_on_start", False))
        base["daemon_was_running"] = bool(raw.get("daemon_was_running", False))
        raw_interval = raw.get("daemon_interval_seconds")
        base["daemon_interval_seconds"] = (
            int(raw_interval) if isinstance(raw_interval, (int, float)) else None
        )
        base["daemon_profile"] = (
            str(raw["daemon_profile"]) if raw.get("daemon_profile") else None
        )
        raw_runs = raw.get("paused_runs")
        if isinstance(raw_runs, dict):
            base["paused_runs"] = {
                str(rid): dict(meta)
                for rid, meta in raw_runs.items()
                if isinstance(rid, str) and rid.strip() and isinstance(meta, dict)
            }
        return base

    def _write_unlocked(self, state: dict[str, Any]) -> None:
        _atomic_write_json(self.state_path, state)

    def load(self) -> dict[str, Any]:
        """Load the current persisted pause state from disk."""
        with self._lock:
            return self._read_unlocked()

    def set_paused(
        self,
        paused: bool,
        *,
        paused_at: str | None = None,
        reason: str = "",
        auto_resume_on_start: bool | None = None,
        daemon_was_running: bool | None = None,
        daemon_interval_seconds: int | None = None,
        daemon_profile: str | None = None,
        clear_runs: bool = False,
    ) -> dict[str, Any]:
        """Persist global paused state, auto-resume flag, and optional daemon resume metadata."""
        with self._lock:
            state = self._read_unlocked()
            state["paused"] = bool(paused)
            if paused:
                state["paused_at"] = paused_at or state.get("paused_at")
                if reason or not state.get("reason"):
                    state["reason"] = (reason or "").strip()
                if auto_resume_on_start is not None:
                    state["auto_resume_on_start"] = bool(auto_resume_on_start)
                if daemon_was_running is not None:
                    state["daemon_was_running"] = bool(daemon_was_running)
                if daemon_interval_seconds is not None:
                    state["daemon_interval_seconds"] = int(daemon_interval_seconds)
                if daemon_profile is not None:
                    state["daemon_profile"] = str(daemon_profile)
            else:
                state["paused_at"] = None
                state["reason"] = ""
                state["auto_resume_on_start"] = False
                if daemon_was_running is not None:
                    state["daemon_was_running"] = bool(daemon_was_running)
                else:
                    state["daemon_was_running"] = False
                state["daemon_interval_seconds"] = None
                state["daemon_profile"] = None
                if clear_runs:
                    for rid in list(state["paused_runs"].keys()):
                        self._delete_checkpoint_file_unlocked(rid)
                    state["paused_runs"] = {}
            self._write_unlocked(state)
            return state

    def checkpoint_path(self, run_id: str) -> Path:
        return self.checkpoints_dir / f"{_safe_run_filename(run_id)}.json"

    def _delete_checkpoint_file_unlocked(self, run_id: str) -> None:
        cp_path = self.checkpoint_path(run_id)
        try:
            if cp_path.exists():
                cp_path.unlink()
        except OSError as exc:
            logger.debug("Could not remove checkpoint file %s: %s", cp_path, exc)

    def upsert_paused_run(
        self,
        run_id: str,
        metadata: dict[str, Any],
        *,
        turn_checkpoint: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist or merge metadata and optional mid-turn checkpoint for a parked run."""
        rid = (run_id or "").strip()
        if not rid:
            return {}
        with self._lock:
            state = self._read_unlocked()
            existing = dict(state["paused_runs"].get(rid) or {})
            merged = {**existing, **metadata, "run_id": rid}
            if turn_checkpoint is not None:
                cp_path = self.checkpoint_path(rid)
                _atomic_write_json(cp_path, dict(turn_checkpoint))
                merged["checkpoint_file"] = str(cp_path.relative_to(self.state_dir))
            state["paused_runs"][rid] = merged
            self._write_unlocked(state)
            return merged

    def update_active_run_snapshot(self, run_id: str, snapshot: dict[str, Any]) -> None:
        """Persist the latest ActiveRunState snapshot for a paused run so UI hydrates cleanly after restart."""
        rid = (run_id or "").strip()
        if not rid:
            return
        with self._lock:
            state = self._read_unlocked()
            existing = dict(state["paused_runs"].get(rid) or {})
            existing["run_id"] = rid
            if snapshot.get("issue_number") is not None and "issue_number" not in existing:
                existing["issue_number"] = snapshot.get("issue_number")
            if snapshot.get("issue_title") and not existing.get("issue_title"):
                existing["issue_title"] = str(snapshot["issue_title"])
            if snapshot.get("branch_name") and not existing.get("branch_name"):
                existing["branch_name"] = str(snapshot["branch_name"])
            existing["active_run_snapshot"] = dict(snapshot)
            state["paused_runs"][rid] = existing
            self._write_unlocked(state)

    def load_turn_checkpoint(self, run_id: str) -> dict[str, Any] | None:
        """Load the fine-grained mid-turn or deterministic-check checkpoint for `run_id`."""
        rid = (run_id or "").strip()
        if not rid:
            return None
        cp_path = self.checkpoint_path(rid)
        if not cp_path.exists():
            return None
        try:
            data = json.loads(cp_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Ignoring corrupt turn checkpoint %s: %s", cp_path, exc)
            return None
        return data if isinstance(data, dict) else None

    def delete_turn_checkpoint(self, run_id: str) -> None:
        with self._lock:
            self._delete_checkpoint_file_unlocked(run_id)

    def remove_paused_run(
        self,
        run_id: str,
        *,
        delete_checkpoint_file: bool = True,
    ) -> dict[str, Any] | None:
        """Remove a paused run entry from disk (e.g. once resumed and finished, or cancelled)."""
        rid = (run_id or "").strip()
        if not rid:
            return None
        with self._lock:
            state = self._read_unlocked()
            removed = state["paused_runs"].pop(rid, None)
            if delete_checkpoint_file:
                self._delete_checkpoint_file_unlocked(rid)
            if removed is not None:
                self._write_unlocked(state)
            return dict(removed) if isinstance(removed, dict) else None

    def list_paused_runs(self) -> list[dict[str, Any]]:
        with self._lock:
            state = self._read_unlocked()
            return [dict(v) for v in state["paused_runs"].values()]

    def protected_worktree_paths(self) -> list[Path]:
        """Return worktree directories belonging to durably paused runs so startup GC skips them."""
        paths: list[Path] = []
        for meta in self.list_paused_runs():
            raw = str(meta.get("worktree_path") or "").strip()
            if raw:
                paths.append(Path(raw))
        return paths

    def protected_branch_names(self) -> set[str]:
        """Return git branch names belonging to durably paused runs."""
        branches: set[str] = set()
        for meta in self.list_paused_runs():
            raw = str(meta.get("branch_name") or "").strip()
            if raw:
                branches.add(raw)
        return branches
