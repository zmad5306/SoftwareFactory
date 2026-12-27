"""Local SQLite + JSON audit store for runs, role transcripts, diffs, tokens, and costs."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from software_factory.models import RoleName, RunSummary, StatusLabel, TokenUsage


class AuditStore:
    """Persists factory run summaries in SQLite and full role transcripts/diffs on disk."""

    def __init__(self, db_path: Path, artifacts_dir: Path) -> None:
        self.db_path = db_path
        self.artifacts_dir = artifacts_dir
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    issue_number INTEGER NOT NULL,
                    issue_title TEXT NOT NULL,
                    is_rework INTEGER NOT NULL,
                    branch_name TEXT NOT NULL DEFAULT '',
                    pr_number INTEGER,
                    pr_url TEXT NOT NULL DEFAULT '',
                    final_status TEXT NOT NULL,
                    rework_cycles INTEGER NOT NULL DEFAULT 0,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
                    reason TEXT NOT NULL DEFAULT '',
                    started_at TEXT NOT NULL,
                    finished_at TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS role_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    run_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    model TEXT NOT NULL,
                    iteration INTEGER NOT NULL,
                    decision TEXT NOT NULL DEFAULT '',
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    cached_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    estimated_cost_usd REAL NOT NULL DEFAULT 0.0,
                    transcript_path TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (run_id) REFERENCES runs(run_id)
                );
                """
            )

    def start_run(
        self,
        run_id: str,
        issue_number: int,
        issue_title: str,
        is_rework: bool,
        branch_name: str,
    ) -> None:
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO runs (
                    run_id, issue_number, issue_title, is_rework, branch_name,
                    final_status, started_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, '')
                """,
                (
                    run_id,
                    issue_number,
                    issue_title,
                    1 if is_rework else 0,
                    branch_name,
                    StatusLabel.IN_PROGRESS.value,
                    now,
                ),
            )

    def record_role_event(
        self,
        run_id: str,
        role: RoleName,
        model: str,
        iteration: int,
        decision: str,
        usage: TokenUsage,
        transcript: list[dict[str, Any]],
        structured_output: dict[str, Any],
    ) -> Path:
        run_dir = self.artifacts_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now(UTC).isoformat()
        filename = f"{iteration:02d}_{role.value}.json"
        transcript_path = run_dir / filename
        payload = {
            "run_id": run_id,
            "role": role.value,
            "model": model,
            "iteration": iteration,
            "decision": decision,
            "usage": usage.model_dump(),
            "structured_output": structured_output,
            "transcript": transcript,
            "created_at": timestamp,
        }
        transcript_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO role_events (
                    run_id, role, model, iteration, decision,
                    prompt_tokens, cached_tokens, completion_tokens,
                    estimated_cost_usd, transcript_path, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    role.value,
                    model,
                    iteration,
                    decision,
                    usage.prompt_tokens,
                    usage.cached_tokens,
                    usage.completion_tokens,
                    usage.estimated_cost_usd,
                    str(transcript_path),
                    timestamp,
                ),
            )
        return transcript_path

    def save_diff_artifact(self, run_id: str, diff_text: str) -> Path:
        run_dir = self.artifacts_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        diff_path = run_dir / "final.diff"
        diff_path.write_text(diff_text, encoding="utf-8")
        return diff_path

    def finish_run(self, summary: RunSummary) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE runs
                SET branch_name = ?,
                    pr_number = ?,
                    pr_url = ?,
                    final_status = ?,
                    rework_cycles = ?,
                    prompt_tokens = ?,
                    cached_tokens = ?,
                    completion_tokens = ?,
                    estimated_cost_usd = ?,
                    reason = ?,
                    finished_at = ?
                WHERE run_id = ?
                """,
                (
                    summary.branch_name,
                    summary.pr_number,
                    summary.pr_url,
                    summary.final_status.value,
                    summary.rework_cycles,
                    summary.usage.prompt_tokens,
                    summary.usage.cached_tokens,
                    summary.usage.completion_tokens,
                    summary.usage.estimated_cost_usd,
                    summary.reason,
                    summary.finished_at,
                    summary.run_id,
                ),
            )

    def list_runs(self, limit: int = 20) -> list[RunSummary]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?",
                (limit,),
            ).fetchall()

        results: list[RunSummary] = []
        for row in rows:
            results.append(
                RunSummary(
                    run_id=row["run_id"],
                    issue_number=row["issue_number"],
                    issue_title=row["issue_title"],
                    is_rework=bool(row["is_rework"]),
                    final_status=StatusLabel(row["final_status"]),
                    branch_name=row["branch_name"],
                    pr_number=row["pr_number"],
                    pr_url=row["pr_url"],
                    rework_cycles=row["rework_cycles"],
                    usage=TokenUsage(
                        prompt_tokens=row["prompt_tokens"],
                        cached_tokens=row["cached_tokens"],
                        completion_tokens=row["completion_tokens"],
                        estimated_cost_usd=row["estimated_cost_usd"],
                    ),
                    reason=row["reason"],
                    started_at=row["started_at"],
                    finished_at=row["finished_at"],
                )
            )
        return results

    def get_role_events(self, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM role_events WHERE run_id = ? ORDER BY id ASC",
                (run_id,),
            ).fetchall()
        return [dict(row) for row in rows]
