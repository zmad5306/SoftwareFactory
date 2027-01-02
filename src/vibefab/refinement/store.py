"""SQLite persistence store for Refinement Studio sessions, turns, and harvested lessons."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from vibefab.models import TokenUsage
from vibefab.refinement.models import (
    DoRAuditReport,
    GroundingReport,
    PublishResult,
    RefinementDraft,
    RefinementLesson,
    RefinementPlan,
    RefinementSession,
    RefinementTurnRecord,
)


class RefinementStore:
    """Persists Refinement Studio state inside VibeFab's SQLite database."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS refinement_sessions (
                    id TEXT PRIMARY KEY,
                    repo_full_name TEXT NOT NULL,
                    base_branch TEXT NOT NULL DEFAULT 'main',
                    base_sha TEXT NOT NULL DEFAULT '',
                    title TEXT NOT NULL,
                    mode TEXT NOT NULL DEFAULT 'idea',
                    refinement_depth TEXT NOT NULL DEFAULT 'auto',
                    raw_input TEXT NOT NULL DEFAULT '',
                    source_issue_number INTEGER,
                    source_audit_id TEXT,
                    source_audit_finding_ids_json TEXT NOT NULL DEFAULT '[]',
                    adr_policy TEXT NOT NULL DEFAULT 'auto',
                    sanitization_enabled INTEGER NOT NULL DEFAULT 0,
                    grill_enabled INTEGER NOT NULL DEFAULT 0,
                    stage TEXT NOT NULL DEFAULT 'intake',
                    active_stage_running TEXT,
                    last_error TEXT,
                    provider TEXT NOT NULL DEFAULT 'antigravity',
                    model TEXT NOT NULL DEFAULT 'gemini-4-neon',
                    effort TEXT NOT NULL DEFAULT 'high',
                    overlay_skill TEXT,
                    frontier_conversation_id TEXT NOT NULL DEFAULT '',
                    grounding_json TEXT,
                    refinement_json TEXT,
                    adr_mode_selected TEXT NOT NULL DEFAULT 'adr_pr_first',
                    draft_json TEXT,
                    dor_report_json TEXT,
                    dor_fix_history_json TEXT NOT NULL DEFAULT '[]',
                    publish_result_json TEXT,
                    activities_json TEXT NOT NULL DEFAULT '[]',
                    total_usage_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_refinement_sessions_repo
                    ON refinement_sessions(repo_full_name, updated_at DESC);

                CREATE TABLE IF NOT EXISTS refinement_turns (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    effort TEXT NOT NULL,
                    skill_used TEXT NOT NULL DEFAULT '',
                    conversation_id TEXT NOT NULL DEFAULT '',
                    duration_seconds REAL NOT NULL DEFAULT 0.0,
                    usage_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'ok',
                    error_message TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (session_id) REFERENCES refinement_sessions(id) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS refinement_lessons (
                    id TEXT PRIMARY KEY,
                    repo_full_name TEXT NOT NULL,
                    title TEXT NOT NULL,
                    rule_text TEXT NOT NULL,
                    applies_to_globs_json TEXT NOT NULL DEFAULT '[]',
                    adversarial_test_template TEXT NOT NULL DEFAULT '',
                    evidence_run_ids_json TEXT NOT NULL DEFAULT '[]',
                    evidence_summary TEXT NOT NULL DEFAULT '',
                    occurrences INTEGER NOT NULL DEFAULT 1,
                    status TEXT NOT NULL DEFAULT 'pending',
                    promoted_target TEXT NOT NULL DEFAULT '.agents/skills/vibefab-refinement/references/learned-invariants.md',
                    promoted_pr_url TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_refinement_lessons_repo
                    ON refinement_lessons(repo_full_name, status, created_at DESC);
                """
            )
            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(refinement_sessions)").fetchall()
            }
            if "grill_enabled" not in existing_cols:
                conn.execute(
                    "ALTER TABLE refinement_sessions ADD COLUMN grill_enabled INTEGER NOT NULL DEFAULT 0"
                )
            if "dor_fix_history_json" not in existing_cols:
                conn.execute(
                    "ALTER TABLE refinement_sessions ADD COLUMN dor_fix_history_json TEXT NOT NULL DEFAULT '[]'"
                )
            if "refinement_depth" not in existing_cols:
                conn.execute(
                    "ALTER TABLE refinement_sessions ADD COLUMN refinement_depth TEXT NOT NULL DEFAULT 'auto'"
                )
            if "source_audit_id" not in existing_cols:
                conn.execute(
                    "ALTER TABLE refinement_sessions ADD COLUMN source_audit_id TEXT"
                )
            if "source_audit_finding_ids_json" not in existing_cols:
                conn.execute(
                    "ALTER TABLE refinement_sessions ADD COLUMN source_audit_finding_ids_json TEXT NOT NULL DEFAULT '[]'"
                )

    @staticmethod
    def _dump_opt(model: Any) -> str | None:
        if model is None:
            return None
        return json.dumps(model.model_dump(mode="json"))

    @staticmethod
    def _row_to_session(row: sqlite3.Row) -> RefinementSession:
        def _load(col: str, cls: Any) -> Any:
            raw = row[col]
            if not raw:
                return None
            return cls.model_validate(json.loads(raw))

        row_keys = set(row.keys())
        raw_audit_fids = (
            json.loads(row["source_audit_finding_ids_json"] or "[]")
            if "source_audit_finding_ids_json" in row_keys
            else []
        )
        return RefinementSession(
            id=row["id"],
            repo_full_name=row["repo_full_name"],
            base_branch=row["base_branch"],
            base_sha=row["base_sha"],
            title=row["title"],
            mode=row["mode"],
            refinement_depth=(
                row["refinement_depth"] if "refinement_depth" in row_keys and row["refinement_depth"] else "auto"
            ),
            raw_input=row["raw_input"],
            source_issue_number=row["source_issue_number"],
            source_audit_id=row["source_audit_id"] if "source_audit_id" in row_keys else None,
            source_audit_finding_ids=(
                [str(fid) for fid in raw_audit_fids if str(fid).strip()]
                if isinstance(raw_audit_fids, list)
                else []
            ),
            adr_policy=row["adr_policy"],
            sanitization_enabled=bool(row["sanitization_enabled"]),
            grill_enabled=bool(row["grill_enabled"]) if "grill_enabled" in row_keys else False,
            stage=row["stage"],
            active_stage_running=row["active_stage_running"],
            last_error=row["last_error"],
            provider=row["provider"],
            model=row["model"],
            effort=row["effort"],
            overlay_skill=row["overlay_skill"],
            frontier_conversation_id=row["frontier_conversation_id"],
            grounding=_load("grounding_json", GroundingReport),
            refinement=_load("refinement_json", RefinementPlan),
            adr_mode_selected=row["adr_mode_selected"],
            draft=_load("draft_json", RefinementDraft),
            dor_report=_load("dor_report_json", DoRAuditReport),
            dor_fix_history=(
                json.loads(row["dor_fix_history_json"] or "[]")
                if "dor_fix_history_json" in row_keys
                else []
            ),
            publish_result=_load("publish_result_json", PublishResult),
            activities=json.loads(row["activities_json"] or "[]"),
            total_usage=TokenUsage.model_validate(json.loads(row["total_usage_json"] or "{}")),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def save_session(self, session: RefinementSession) -> RefinementSession:
        now = datetime.now(UTC).isoformat()
        if not session.created_at:
            session.created_at = now
        session.updated_at = now
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO refinement_sessions (
                    id, repo_full_name, base_branch, base_sha, title, mode, refinement_depth, raw_input,
                    source_issue_number, source_audit_id, source_audit_finding_ids_json,
                    adr_policy, sanitization_enabled, grill_enabled, stage,
                    active_stage_running, last_error, provider, model, effort,
                    overlay_skill, frontier_conversation_id, grounding_json,
                    refinement_json, adr_mode_selected, draft_json, dor_report_json,
                    dor_fix_history_json, publish_result_json, activities_json, total_usage_json,
                    created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
                )
                """,
                (
                    session.id,
                    session.repo_full_name,
                    session.base_branch,
                    session.base_sha,
                    session.title,
                    session.mode,
                    session.refinement_depth,
                    session.raw_input,
                    session.source_issue_number,
                    session.source_audit_id,
                    json.dumps(list(session.source_audit_finding_ids)),
                    session.adr_policy,
                    1 if session.sanitization_enabled else 0,
                    1 if session.grill_enabled else 0,
                    session.stage,
                    session.active_stage_running,
                    session.last_error,
                    session.provider,
                    session.model,
                    session.effort,
                    session.overlay_skill,
                    session.frontier_conversation_id,
                    self._dump_opt(session.grounding),
                    self._dump_opt(session.refinement),
                    session.adr_mode_selected,
                    self._dump_opt(session.draft),
                    self._dump_opt(session.dor_report),
                    json.dumps(session.dor_fix_history[-20:]),
                    self._dump_opt(session.publish_result),
                    json.dumps(session.activities[-80:]),
                    json.dumps(session.total_usage.model_dump(mode="json")),
                    session.created_at,
                    session.updated_at,
                ),
            )
        return session

    def get_session(self, session_id: str) -> RefinementSession | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM refinement_sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
        return self._row_to_session(row) if row is not None else None

    @staticmethod
    def session_to_summary(session: RefinementSession | dict[str, Any]) -> dict[str, Any]:
        """Project a RefinementSession (or serialized dict) into a lightweight sidebar summary."""
        if isinstance(session, RefinementSession):
            draft = session.draft
            story_count = len(draft.stories) if draft is not None else 0
            dor_passed = (
                bool(session.dor_report.overall_passed)
                if session.dor_report is not None
                else None
            )
            pub = session.publish_result
            published_issue_count = (
                len(pub.story_issues) + (1 if pub.epic_issue is not None else 0)
                if pub is not None
                else 0
            )
            return {
                "id": session.id,
                "title": session.title,
                "mode": session.mode,
                "refinement_depth": session.refinement_depth,
                "stage": session.stage,
                "active_stage_running": session.active_stage_running,
                "repo_full_name": session.repo_full_name,
                "source_issue_number": session.source_issue_number,
                "source_audit_id": session.source_audit_id,
                "source_audit_finding_ids": list(session.source_audit_finding_ids),
                "provider": session.provider,
                "model": session.model,
                "effort": session.effort,
                "grill_enabled": session.grill_enabled,
                "adr_policy": session.adr_policy,
                "last_error": session.last_error,
                "created_at": session.created_at,
                "updated_at": session.updated_at,
                "story_count": story_count,
                "dor_passed": dor_passed,
                "published_issue_count": published_issue_count,
                "total_usage": session.total_usage.model_dump(mode="json"),
            }

        draft_dict = session.get("draft")
        if isinstance(draft_dict, dict) and isinstance(draft_dict.get("stories"), list):
            story_count = len(draft_dict["stories"])
        else:
            story_count = int(session.get("story_count") or 0)

        dor_dict = session.get("dor_report")
        if isinstance(dor_dict, dict) and "overall_passed" in dor_dict:
            dor_passed = bool(dor_dict["overall_passed"])
        else:
            raw_dor = session.get("dor_passed")
            dor_passed = None if raw_dor is None else bool(raw_dor)

        pub_dict = session.get("publish_result")
        if isinstance(pub_dict, dict):
            story_issues = pub_dict.get("story_issues")
            published_issue_count = (
                (len(story_issues) if isinstance(story_issues, list) else 0)
                + (1 if pub_dict.get("epic_issue") is not None else 0)
            )
        else:
            published_issue_count = int(session.get("published_issue_count") or 0)

        raw_usage = session.get("total_usage")
        usage_dict = (
            raw_usage
            if isinstance(raw_usage, dict)
            else TokenUsage().model_dump(mode="json")
        )
        raw_audit_fids = session.get("source_audit_finding_ids")

        return {
            "id": session.get("id", ""),
            "title": session.get("title", ""),
            "mode": session.get("mode", "idea"),
            "refinement_depth": session.get("refinement_depth", "auto"),
            "stage": session.get("stage", "intake"),
            "active_stage_running": session.get("active_stage_running"),
            "repo_full_name": session.get("repo_full_name", ""),
            "source_issue_number": session.get("source_issue_number"),
            "source_audit_id": session.get("source_audit_id"),
            "source_audit_finding_ids": (
                [str(fid) for fid in raw_audit_fids if str(fid).strip()]
                if isinstance(raw_audit_fids, list)
                else []
            ),
            "provider": session.get("provider", "antigravity"),
            "model": session.get("model", "gemini-4-neon"),
            "effort": session.get("effort", "high"),
            "grill_enabled": bool(session.get("grill_enabled", False)),
            "adr_policy": session.get("adr_policy", "auto"),
            "last_error": session.get("last_error"),
            "created_at": session.get("created_at", ""),
            "updated_at": session.get("updated_at", ""),
            "story_count": story_count,
            "dor_passed": dor_passed,
            "published_issue_count": published_issue_count,
            "total_usage": usage_dict,
        }

    def list_sessions(
        self,
        *,
        repo_full_name: str | None = None,
        limit: int = 50,
    ) -> list[RefinementSession]:
        with self._connect() as conn:
            if repo_full_name:
                rows = conn.execute(
                    """
                    SELECT * FROM refinement_sessions
                    WHERE lower(repo_full_name) = lower(?)
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (repo_full_name, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM refinement_sessions ORDER BY updated_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [self._row_to_session(r) for r in rows]

    def list_session_summaries(
        self,
        *,
        repo_full_name: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Return lightweight summary dicts without loading bulky grounding/draft/activities blobs."""
        select_cols = """
            id,
            title,
            mode,
            refinement_depth,
            stage,
            active_stage_running,
            repo_full_name,
            source_issue_number,
            source_audit_id,
            source_audit_finding_ids_json,
            provider,
            model,
            effort,
            grill_enabled,
            adr_policy,
            last_error,
            total_usage_json,
            created_at,
            updated_at,
            CASE
                WHEN draft_json IS NOT NULL AND draft_json != ''
                THEN COALESCE(json_array_length(draft_json, '$.stories'), 0)
                ELSE 0
            END AS story_count,
            CASE
                WHEN dor_report_json IS NOT NULL AND dor_report_json != ''
                THEN json_extract(dor_report_json, '$.overall_passed')
                ELSE NULL
            END AS dor_passed,
            CASE
                WHEN publish_result_json IS NOT NULL AND publish_result_json != ''
                THEN COALESCE(json_array_length(publish_result_json, '$.story_issues'), 0)
                     + CASE WHEN json_extract(publish_result_json, '$.epic_issue') IS NOT NULL THEN 1 ELSE 0 END
                ELSE 0
            END AS published_issue_count
        """
        with self._connect() as conn:
            if repo_full_name:
                rows = conn.execute(
                    f"""
                    SELECT {select_cols}
                    FROM refinement_sessions
                    WHERE lower(repo_full_name) = lower(?)
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (repo_full_name, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"""
                    SELECT {select_cols}
                    FROM refinement_sessions
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (limit,),
                ).fetchall()

        summaries: list[dict[str, Any]] = []
        for row in rows:
            raw_dor = row["dor_passed"]
            usage = TokenUsage.model_validate(json.loads(row["total_usage_json"] or "{}"))
            raw_audit_fids = json.loads(row["source_audit_finding_ids_json"] or "[]")
            summaries.append(
                {
                    "id": row["id"],
                    "title": row["title"],
                    "mode": row["mode"],
                    "refinement_depth": row["refinement_depth"] or "auto",
                    "stage": row["stage"],
                    "active_stage_running": row["active_stage_running"],
                    "repo_full_name": row["repo_full_name"],
                    "source_issue_number": row["source_issue_number"],
                    "source_audit_id": row["source_audit_id"],
                    "source_audit_finding_ids": (
                        [str(fid) for fid in raw_audit_fids if str(fid).strip()]
                        if isinstance(raw_audit_fids, list)
                        else []
                    ),
                    "provider": row["provider"],
                    "model": row["model"],
                    "effort": row["effort"],
                    "grill_enabled": bool(row["grill_enabled"]),
                    "adr_policy": row["adr_policy"],
                    "last_error": row["last_error"],
                    "created_at": row["created_at"],
                    "updated_at": row["updated_at"],
                    "story_count": int(row["story_count"] or 0),
                    "dor_passed": None if raw_dor is None else bool(raw_dor),
                    "published_issue_count": int(row["published_issue_count"] or 0),
                    "total_usage": usage.model_dump(mode="json"),
                }
            )
        return summaries

    def delete_session(self, session_id: str) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM refinement_sessions WHERE id = ?", (session_id,))
            conn.execute("DELETE FROM refinement_turns WHERE session_id = ?", (session_id,))
            return cur.rowcount > 0

    def record_turn(self, turn: RefinementTurnRecord) -> RefinementTurnRecord:
        now = turn.created_at or datetime.now(UTC).isoformat()
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO refinement_turns (
                    session_id, stage, provider, model, effort, skill_used,
                    conversation_id, duration_seconds, usage_json, status,
                    error_message, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    turn.session_id,
                    turn.stage,
                    turn.provider,
                    turn.model,
                    turn.effort,
                    turn.skill_used,
                    turn.conversation_id,
                    turn.duration_seconds,
                    json.dumps(turn.usage.model_dump(mode="json")),
                    turn.status,
                    turn.error_message,
                    now,
                ),
            )
            turn.id = int(cur.lastrowid or 0)
            turn.created_at = now
        return turn

    def list_turns(self, session_id: str) -> list[RefinementTurnRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM refinement_turns WHERE session_id = ? ORDER BY id ASC",
                (session_id,),
            ).fetchall()
        return [
            RefinementTurnRecord(
                id=row["id"],
                session_id=row["session_id"],
                stage=row["stage"],
                provider=row["provider"],
                model=row["model"],
                effort=row["effort"],
                skill_used=row["skill_used"],
                conversation_id=row["conversation_id"],
                duration_seconds=row["duration_seconds"],
                usage=TokenUsage.model_validate(json.loads(row["usage_json"] or "{}")),
                status=row["status"],
                error_message=row["error_message"],
                created_at=row["created_at"],
            )
            for row in rows
        ]

    @staticmethod
    def _row_to_lesson(row: sqlite3.Row) -> RefinementLesson:
        return RefinementLesson(
            id=row["id"],
            repo_full_name=row["repo_full_name"],
            title=row["title"],
            rule_text=row["rule_text"],
            applies_to_globs=json.loads(row["applies_to_globs_json"] or "[]"),
            adversarial_test_template=row["adversarial_test_template"],
            evidence_run_ids=json.loads(row["evidence_run_ids_json"] or "[]"),
            evidence_summary=row["evidence_summary"],
            occurrences=row["occurrences"],
            status=row["status"],
            promoted_target=row["promoted_target"],
            promoted_pr_url=row["promoted_pr_url"],
            created_at=row["created_at"],
        )

    def upsert_lesson(self, lesson: RefinementLesson) -> RefinementLesson:
        now = lesson.created_at or datetime.now(UTC).isoformat()
        lesson.created_at = now
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO refinement_lessons (
                    id, repo_full_name, title, rule_text, applies_to_globs_json,
                    adversarial_test_template, evidence_run_ids_json, evidence_summary,
                    occurrences, status, promoted_target, promoted_pr_url, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    lesson.id,
                    lesson.repo_full_name,
                    lesson.title,
                    lesson.rule_text,
                    json.dumps(lesson.applies_to_globs),
                    lesson.adversarial_test_template,
                    json.dumps(lesson.evidence_run_ids),
                    lesson.evidence_summary,
                    lesson.occurrences,
                    lesson.status,
                    lesson.promoted_target,
                    lesson.promoted_pr_url,
                    lesson.created_at,
                ),
            )
        return lesson

    def get_lesson(self, lesson_id: str) -> RefinementLesson | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM refinement_lessons WHERE id = ?",
                (lesson_id,),
            ).fetchone()
        return self._row_to_lesson(row) if row is not None else None

    def list_lessons(
        self,
        *,
        repo_full_name: str | None = None,
        status: str | None = None,
    ) -> list[RefinementLesson]:
        clauses: list[str] = []
        params: list[Any] = []
        if repo_full_name:
            clauses.append("lower(repo_full_name) = lower(?)")
            params.append(repo_full_name)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM refinement_lessons {where} ORDER BY created_at DESC",
                params,
            ).fetchall()
        return [self._row_to_lesson(r) for r in rows]

    def update_lesson_status(
        self,
        lesson_id: str,
        status: str,
        *,
        promoted_pr_url: str = "",
    ) -> RefinementLesson | None:
        lesson = self.get_lesson(lesson_id)
        if lesson is None:
            return None
        lesson.status = status  # type: ignore[assignment]
        if promoted_pr_url:
            lesson.promoted_pr_url = promoted_pr_url
        return self.upsert_lesson(lesson)
