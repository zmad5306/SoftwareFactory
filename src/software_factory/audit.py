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
                    target_repo TEXT NOT NULL DEFAULT '',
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

                CREATE TABLE IF NOT EXISTS notifications (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    severity TEXT NOT NULL DEFAULT 'urgent',
                    target_repo TEXT NOT NULL DEFAULT '',
                    issue_number INTEGER,
                    issue_title TEXT NOT NULL DEFAULT '',
                    run_id TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    message TEXT NOT NULL,
                    issue_url TEXT NOT NULL DEFAULT '',
                    pr_url TEXT NOT NULL DEFAULT '',
                    acknowledged INTEGER NOT NULL DEFAULT 0,
                    acknowledged_at TEXT NOT NULL DEFAULT '',
                    delivery_results_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_notifications_created
                    ON notifications(id DESC);
                CREATE INDEX IF NOT EXISTS idx_notifications_ack
                    ON notifications(acknowledged, id DESC);
                """
            )
            cols = {row["name"] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
            if "target_repo" not in cols:
                conn.execute("ALTER TABLE runs ADD COLUMN target_repo TEXT NOT NULL DEFAULT ''")

    def start_run(
        self,
        run_id: str,
        issue_number: int,
        issue_title: str,
        is_rework: bool,
        branch_name: str,
        target_repo: str = "",
    ) -> None:
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO runs (
                    run_id, target_repo, issue_number, issue_title, is_rework, branch_name,
                    final_status, started_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '')
                """,
                (
                    run_id,
                    target_repo,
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
                SET target_repo = CASE WHEN ? != '' THEN ? ELSE target_repo END,
                    branch_name = ?,
                    pr_number = ?,
                    pr_url = ?,
                    final_status = ?,
                    rework_cycles = ?,
                    prompt_tokens = ?,
                    cached_tokens = ?,
                    completion_tokens = ?,
                    estimated_cost_usd = ?,
                    reason = ?,
                    started_at = ?,
                    finished_at = ?
                WHERE run_id = ?
                """,
                (
                    summary.target_repo,
                    summary.target_repo,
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
                    summary.started_at,
                    summary.finished_at,
                    summary.run_id,
                ),
            )

    @staticmethod
    def _row_to_run_summary(row: sqlite3.Row) -> RunSummary:
        keys = row.keys()
        return RunSummary(
            run_id=row["run_id"],
            target_repo=row["target_repo"] if "target_repo" in keys else "",
            issue_number=row["issue_number"],
            issue_title=row["issue_title"],
            is_rework=bool(row["is_rework"]),
            final_status=StatusLabel.from_value(row["final_status"]),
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

    def list_runs(
        self,
        limit: int = 20,
        target_repo: str | None = None,
    ) -> list[RunSummary]:
        with self._connect() as conn:
            if target_repo:
                rows = conn.execute(
                    "SELECT * FROM runs WHERE lower(target_repo) = lower(?) "
                    "ORDER BY started_at DESC LIMIT ?",
                    (target_repo, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM runs ORDER BY started_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [self._row_to_run_summary(row) for row in rows]

    def get_run(self, run_id: str) -> RunSummary | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM runs WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        return self._row_to_run_summary(row) if row is not None else None

    def list_runs_for_issue(
        self,
        issue_number: int,
        limit: int = 20,
        target_repo: str | None = None,
    ) -> list[RunSummary]:
        with self._connect() as conn:
            if target_repo:
                rows = conn.execute(
                    "SELECT * FROM runs WHERE issue_number = ? AND lower(target_repo) = lower(?) "
                    "ORDER BY started_at DESC LIMIT ?",
                    (issue_number, target_repo, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM runs WHERE issue_number = ? ORDER BY started_at DESC LIMIT ?",
                    (issue_number, limit),
                ).fetchall()
        return [self._row_to_run_summary(row) for row in rows]

    def get_role_events(self, run_id: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM role_events WHERE run_id = ? ORDER BY id ASC",
                (run_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def get_role_event_artifact(self, run_id: str, event_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM role_events WHERE run_id = ? AND id = ?",
                (run_id, event_id),
            ).fetchone()
        if row is None:
            return None
        record = dict(row)
        transcript_path = Path(record.get("transcript_path") or "")
        artifact: dict[str, Any] = {}
        if transcript_path.is_file():
            try:
                loaded = json.loads(transcript_path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    artifact = loaded
            except (OSError, json.JSONDecodeError):
                artifact = {}
        return {
            **record,
            "structured_output": artifact.get("structured_output", {}),
            "transcript": artifact.get("transcript", []),
        }

    def has_diff_artifact(self, run_id: str) -> bool:
        return (self.artifacts_dir / run_id / "final.diff").is_file()

    def get_diff_artifact(self, run_id: str) -> str | None:
        diff_path = self.artifacts_dir / run_id / "final.diff"
        if not diff_path.is_file():
            return None
        return diff_path.read_text(encoding="utf-8", errors="replace")

    # ------------------------------------------------------------------
    # Human-Needed Notifications
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_notification(row: sqlite3.Row) -> dict[str, Any]:
        raw_delivery = row["delivery_results_json"] or "[]"
        try:
            delivery = json.loads(raw_delivery)
            if not isinstance(delivery, list):
                delivery = []
        except json.JSONDecodeError:
            delivery = []
        return {
            "id": int(row["id"]),
            "kind": str(row["kind"]),
            "severity": str(row["severity"]),
            "target_repo": str(row["target_repo"]),
            "issue_number": int(row["issue_number"]) if row["issue_number"] is not None else None,
            "issue_title": str(row["issue_title"]),
            "run_id": str(row["run_id"]),
            "title": str(row["title"]),
            "message": str(row["message"]),
            "issue_url": str(row["issue_url"]),
            "pr_url": str(row["pr_url"]),
            "acknowledged": bool(row["acknowledged"]),
            "acknowledged_at": str(row["acknowledged_at"]) or None,
            "delivery_results": delivery,
            "created_at": str(row["created_at"]),
        }

    def record_notification(
        self,
        *,
        kind: str,
        title: str,
        message: str,
        severity: str = "urgent",
        target_repo: str = "",
        issue_number: int | None = None,
        issue_title: str = "",
        run_id: str = "",
        issue_url: str = "",
        pr_url: str = "",
        created_at: str | None = None,
        acknowledged: bool = False,
    ) -> dict[str, Any]:
        ts = created_at or datetime.now(UTC).isoformat()
        ack_at = ts if acknowledged else ""
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO notifications (
                    kind, severity, target_repo, issue_number, issue_title, run_id,
                    title, message, issue_url, pr_url, acknowledged, acknowledged_at,
                    delivery_results_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?)
                """,
                (
                    kind,
                    severity,
                    target_repo,
                    issue_number,
                    issue_title,
                    run_id,
                    title,
                    message,
                    issue_url,
                    pr_url,
                    1 if acknowledged else 0,
                    ack_at,
                    ts,
                ),
            )
            notif_id = int(cur.lastrowid or 0)
            row = conn.execute(
                "SELECT * FROM notifications WHERE id = ?",
                (notif_id,),
            ).fetchone()
        assert row is not None
        return self._row_to_notification(row)

    def get_notification(self, notification_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM notifications WHERE id = ?",
                (notification_id,),
            ).fetchone()
        return self._row_to_notification(row) if row is not None else None

    def has_notification_for_run(self, run_id: str, kind: str | None = None) -> bool:
        if not run_id:
            return False
        with self._connect() as conn:
            if kind:
                row = conn.execute(
                    "SELECT 1 FROM notifications WHERE run_id = ? AND kind = ? LIMIT 1",
                    (run_id, kind),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT 1 FROM notifications WHERE run_id = ? LIMIT 1",
                    (run_id,),
                ).fetchone()
        return row is not None

    def list_notifications(
        self,
        *,
        limit: int = 50,
        unread_only: bool = False,
        since_id: int | None = None,
        target_repo: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if unread_only:
            clauses.append("acknowledged = 0")
        if since_id is not None and since_id > 0:
            clauses.append("id > ?")
            params.append(since_id)
        if target_repo:
            clauses.append("lower(target_repo) = lower(?)")
            params.append(target_repo)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 200)))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM notifications {where_sql} ORDER BY id DESC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_notification(row) for row in rows]

    def count_unread_notifications(self, target_repo: str | None = None) -> int:
        with self._connect() as conn:
            if target_repo:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM notifications "
                    "WHERE acknowledged = 0 AND lower(target_repo) = lower(?)",
                    (target_repo,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM notifications WHERE acknowledged = 0"
                ).fetchone()
        return int(row["cnt"]) if row is not None else 0

    def latest_notification_id(self, target_repo: str | None = None) -> int:
        with self._connect() as conn:
            if target_repo:
                row = conn.execute(
                    "SELECT COALESCE(MAX(id), 0) AS max_id FROM notifications "
                    "WHERE lower(target_repo) = lower(?)",
                    (target_repo,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT COALESCE(MAX(id), 0) AS max_id FROM notifications"
                ).fetchone()
        return int(row["max_id"]) if row is not None else 0

    def acknowledge_notification(self, notification_id: int) -> dict[str, Any] | None:
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            conn.execute(
                "UPDATE notifications SET acknowledged = 1, acknowledged_at = ? "
                "WHERE id = ? AND acknowledged = 0",
                (now, notification_id),
            )
            row = conn.execute(
                "SELECT * FROM notifications WHERE id = ?",
                (notification_id,),
            ).fetchone()
        return self._row_to_notification(row) if row is not None else None

    def acknowledge_all_notifications(self, target_repo: str | None = None) -> int:
        now = datetime.now(UTC).isoformat()
        with self._connect() as conn:
            if target_repo:
                cur = conn.execute(
                    "UPDATE notifications SET acknowledged = 1, acknowledged_at = ? "
                    "WHERE acknowledged = 0 AND lower(target_repo) = lower(?)",
                    (now, target_repo),
                )
            else:
                cur = conn.execute(
                    "UPDATE notifications SET acknowledged = 1, acknowledged_at = ? "
                    "WHERE acknowledged = 0",
                    (now,),
                )
        return int(cur.rowcount or 0)

    def update_notification_delivery(
        self,
        notification_id: int,
        delivery_results: list[dict[str, Any]],
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE notifications SET delivery_results_json = ? WHERE id = ?",
                (json.dumps(delivery_results), notification_id),
            )

