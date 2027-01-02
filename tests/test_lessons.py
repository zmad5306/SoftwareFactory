"""Unit tests for deterministic closed-loop lesson harvesting, persistence, formatting, CLI, and refresh hooks."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from vibefab.audit import AuditStore
from vibefab.cli import app
from vibefab.config import FactoryConfig, LessonsConfig
from vibefab.lessons import (
    StandingLesson,
    format_lessons_for_prompt,
    harvest_recurring_lessons,
    lessons_store_path,
    load_checked_in_lessons,
    load_persisted_lessons,
    load_repo_standing_lessons,
    maybe_refresh_repo_lessons,
    render_standing_lessons_section,
)
from vibefab.models import RoleName, TokenUsage
from vibefab.system_audit import SystemAuditFinding, SystemAuditReport


def _make_audit_store(tmp_path: Path) -> AuditStore:
    return AuditStore(
        tmp_path / "audit.sqlite",
        tmp_path / "runs",
        system_audits_dir=tmp_path / "system-audits",
    )


def _seed_merge_rejection(
    audit: AuditStore,
    *,
    run_id: str,
    target_repo: str,
    issue_number: int,
    findings: list[dict[str, object]],
    summary: str = "Changes requested",
    main_drift: bool = False,
) -> None:
    audit.start_run(
        run_id=run_id,
        issue_number=issue_number,
        issue_title=f"Issue #{issue_number}",
        is_rework=False,
        branch_name=f"vibefab/issue-{issue_number}",
        target_repo=target_repo,
    )
    so: dict[str, object] = {
        "verdict": {
            "decision": "request_changes",
            "summary": summary,
            "feedback": summary,
            "criteria_results": [],
            "findings": findings,
        },
    }
    if main_drift:
        so["main_drift"] = True
    audit.record_role_event(
        run_id=run_id,
        role=RoleName.MERGE,
        model="antigravity/gemini-4-neon (high)",
        iteration=1,
        decision="request_changes",
        usage=TokenUsage(),
        transcript=[],
        structured_output=so,
    )


def test_harvest_recurring_lessons_extracts_deduplicates_and_persists(tmp_path: Path) -> None:
    audit = _make_audit_store(tmp_path)
    repo = "zmad5306/VeilAITest"

    # Two Merge Gate rejections citing TOCTOU across .await + one unbounded HTTP body read
    _seed_merge_rejection(
        audit,
        run_id="run-1",
        target_repo=repo,
        issue_number=101,
        findings=[
            {
                "severity": "critical",
                "file": "crates/server/src/sessions.rs",
                "line": 88,
                "message": "TOCTOU check-then-act race across .await when revoking session",
                "suggestion": "Perform session check and revocation in a single atomic DB transaction",
            },
            {
                "severity": "major",
                "file": "crates/server/src/upload.rs",
                "line": 42,
                "message": "Unbounded HTTP body read allows OOM DoS",
                "suggestion": "Cap body bytes with DefaultBodyLimit before buffering",
            },
        ],
    )
    _seed_merge_rejection(
        audit,
        run_id="run-2",
        target_repo=repo,
        issue_number=102,
        findings=[
            {
                "severity": "major",
                "file": "crates/server/src/tokens.rs",
                "line": 55,
                "message": "Non-transactional lock boundary causes TOCTOU race across .await",
                "suggestion": "Use an atomic transaction",
            },
            {
                "severity": "major",
                "file": "crates/client/src/http.rs",
                "line": 19,
                "message": "Default HTTP redirect following leaks Authorization header across hosts",
                "suggestion": "Configure reqwest::redirect::Policy::none()",
            },
            {
                "severity": "minor",
                "file": "crates/client/src/http.rs",
                "line": 99,
                "message": "Minor variable naming nit",
                "suggestion": "Rename foo to bar",
            },
        ],
    )
    # Operational main-drift deferral should be ignored
    _seed_merge_rejection(
        audit,
        run_id="run-drift",
        target_repo=repo,
        issue_number=103,
        findings=[],
        summary="Main branch drifted during merge",
        main_drift=True,
    )

    # Local Security Review rejection on another run + cross-repo run that must NOT bleed in
    audit.start_run(
        run_id="run-3",
        issue_number=104,
        issue_title="Hardening",
        is_rework=False,
        branch_name="vibefab/issue-104",
        target_repo=repo,
    )
    audit.record_role_event(
        run_id="run-3",
        role=RoleName.SECURITY_REVIEW,
        model="openai/local-model",
        iteration=4,
        decision="reject",
        usage=TokenUsage(),
        transcript=[],
        structured_output={
            "decision": "reject",
            "summary": "Unbounded read and fail-open fallback",
            "findings": [
                {
                    "severity": "critical",
                    "file": "crates/server/src/stream.rs",
                    "line": 12,
                    "message": "read_to_end without size limit causes memory exhaustion",
                    "suggestion": "Use take(MAX_BYTES) before reading",
                },
                {
                    "severity": "major",
                    "file": "crates/server/src/isolation.rs",
                    "line": 77,
                    "message": "Fail-open fallback allows unauthenticated access when strict isolation fails",
                    "suggestion": "Fail closed and return 403/500",
                },
            ],
        },
    )

    # Different repo should be strictly isolated
    _seed_merge_rejection(
        audit,
        run_id="run-other",
        target_repo="other/repo",
        issue_number=9,
        findings=[
            {
                "severity": "critical",
                "file": "src/other.rs",
                "line": 1,
                "message": "Replay attack allows superseded key generation acceptance",
                "suggestion": "Reject superseded keys",
            }
        ],
    )

    # System Audit critical/high findings (including cross-platform #[cfg] + low finding ignored)
    audit.save_system_audit(
        SystemAuditReport(
            audit_id="audit-001",
            target_repo=repo,
            status="completed",
            overall_grade="B-",
            created_at="2027-01-02T12:00:00+00:00",
            findings=[
                SystemAuditFinding(
                    id="F-01",
                    severity="critical",
                    category="adversarial_security",
                    component="server",
                    title="Unbounded HTTP body read in ingest handler",
                    description="Handler buffers full HTTP request body without size limit (OOM DoS).",
                    evidence_paths=["crates/server/src/ingest.rs"],
                    recommended_fix="Enforce explicit body limit before buffering.",
                ),
                SystemAuditFinding(
                    id="F-02",
                    severity="high",
                    category="architecture",
                    component="client",
                    title="Cross-platform #[cfg(unix)] unused import breaks Windows clippy",
                    description="Import is unused when compiling with non-unix target_os.",
                    evidence_paths=["crates/client/src/fs.rs"],
                    recommended_fix="Guard imports with matching #[cfg(unix)].",
                ),
                SystemAuditFinding(
                    id="F-03",
                    severity="low",
                    category="test_hygiene",
                    component="docs",
                    title="Minor doc typo",
                    description="Low severity doc note.",
                ),
            ],
        )
    )

    lessons = harvest_recurring_lessons(
        audit,
        repo,
        state_dir=tmp_path,
        persist=True,
    )

    by_key = {(les.category, les.pattern_key): les for les in lessons}

    # Unbounded read appeared across merge_gate + security_review + system_audit -> 3x deduplicated
    dos_lesson = by_key[("security_dos", "unbounded_read_oom")]
    assert dos_lesson.occurrences == 3
    assert dos_lesson.sources == ["merge_gate", "security_review", "system_audit"]
    assert dos_lesson.last_seen != ""

    # TOCTOU appeared in 2 merge rejections -> 2x deduplicated
    toctou_lesson = by_key[("security_concurrency", "toctou_await_race")]
    assert toctou_lesson.occurrences == 2
    assert toctou_lesson.sources == ["merge_gate"]

    # HTTP redirect, fail-open, and cross-platform #[cfg] captured
    assert ("security_http_ssrf", "http_redirect_ssrf") in by_key
    assert ("security_auth_fail_open", "fail_open_fallback") in by_key
    assert ("cross_platform_cfg", "cfg_unused_import_clippy") in by_key

    # Other repo's replay pattern must NOT appear; minor/low findings & main_drift must NOT appear
    assert ("security_concurrency", "replay_revocation_race") not in by_key
    assert not any("naming nit" in les.rule.lower() for les in lessons)
    assert not any("doc typo" in les.rule.lower() for les in lessons)
    assert not any("drifted" in les.rule.lower() for les in lessons)

    # Ranking: highest occurrence counts come first
    assert lessons[0].pattern_key == "unbounded_read_oom"
    assert lessons[1].pattern_key == "toctou_await_race"

    # Persisted JSON file exists and reloads cleanly
    store_file = lessons_store_path(tmp_path, repo)
    assert store_file.is_file()
    reloaded = load_persisted_lessons(tmp_path, repo)
    assert [(item.category, item.pattern_key, item.occurrences) for item in reloaded] == [
        (item.category, item.pattern_key, item.occurrences) for item in lessons
    ]


def test_format_lessons_for_prompt_respects_max_items_and_max_chars() -> None:
    lessons = [
        StandingLesson(
            id=f"les-{i:02d}",
            category="security_concurrency" if i % 2 == 0 else "security_dos",
            pattern_key=f"pattern_{i}",
            rule=f"Invariant #{i}: enforce deterministic transactional checks and strict bounds across every handler.",
            occurrences=20 - i,
            last_seen="2027-01-02T12:00:00+00:00",
            sources=["merge_gate"],
        )
        for i in range(20)
    ]

    formatted_items = format_lessons_for_prompt(lessons, max_items=5, max_chars=5000)
    lines = [ln for ln in formatted_items.splitlines() if ln.strip()]
    assert len(lines) == 5
    assert lines[0].startswith("- [security_concurrency] (20x) Invariant #0:")

    formatted_chars = format_lessons_for_prompt(lessons, max_items=20, max_chars=260)
    assert formatted_chars
    assert len(formatted_chars) <= 260
    assert all(ln.startswith("- [") for ln in formatted_chars.splitlines())

    # Single huge lesson still strictly respects max_chars
    huge = [
        StandingLesson(
            id="les-huge",
            category="api_contract",
            pattern_key="huge",
            rule="x" * 500,
            occurrences=2,
        )
    ]
    clipped = format_lessons_for_prompt(huge, max_items=1, max_chars=80)
    assert len(clipped) <= 80
    assert clipped.endswith("…")

    assert format_lessons_for_prompt([]) == ""
    assert render_standing_lessons_section([]) == ""


def test_load_checked_in_and_merged_standing_lessons(tmp_path: Path) -> None:
    repo = "zmad5306/VeilAITest"
    repo_dir = tmp_path / "repo"
    (repo_dir / ".vibefab").mkdir(parents=True)
    (repo_dir / ".vibefab" / "lessons.md").write_text(
        "# Standing Repo Lessons\n\n"
        "## Cross-Platform\n"
        "- Guard all Unix-only imports with `#[cfg(unix)]` so Windows clippy stays green.\n"
        "- [api_contract] Keep OpenAPI schema in sync with every new Axum handler.\n",
        encoding="utf-8",
    )

    checked = load_checked_in_lessons(repo_dir)
    assert len(checked) == 2
    assert checked[0].pinned is True
    assert checked[0].category == "cross_platform_cfg"
    assert checked[1].category == "api_contract"

    # Persist harvested lessons including an overlapping cross_platform_cfg pattern + a new TOCTOU lesson
    audit = _make_audit_store(tmp_path)
    _seed_merge_rejection(
        audit,
        run_id="r1",
        target_repo=repo,
        issue_number=1,
        findings=[
            {
                "severity": "major",
                "file": "src/lib.rs",
                "line": 10,
                "message": "Unused import under #[cfg(unix)] breaks Windows clippy",
                "suggestion": "Add #[cfg(unix)]",
            },
            {
                "severity": "critical",
                "file": "src/auth.rs",
                "line": 20,
                "message": "TOCTOU check-then-act race across .await",
                "suggestion": "Use atomic transaction",
            },
        ],
    )
    harvest_recurring_lessons(audit, repo, state_dir=tmp_path, persist=True)

    merged = load_repo_standing_lessons(tmp_path, repo, repo_path=repo_dir, max_items=12)
    # Pinned lessons appear first and overlapping cross_platform_cfg is deduplicated
    assert merged[0].pinned is True
    assert merged[1].pinned is True
    cfg_entries = [m for m in merged if m.category == "cross_platform_cfg"]
    assert len(cfg_entries) == 1
    assert any(m.pattern_key == "toctou_await_race" for m in merged)


def test_maybe_refresh_repo_lessons_respects_cadence_and_disabled_flag(tmp_path: Path) -> None:
    repo = "owner/app"
    cfg = FactoryConfig(
        target_repo=repo,
        state_dir=tmp_path / "state",
        lessons=LessonsConfig(
            enabled=True,
            refresh_every_n_merge_gates=2,
            refresh_every_n_system_audits=1,
        ),
    )
    audit = AuditStore(
        cfg.audit_db_path,
        cfg.audit_artifacts_dir,
        system_audits_dir=cfg.system_audits_dir,
    )

    # Zero merge gates / audits -> no refresh yet
    assert maybe_refresh_repo_lessons(audit, cfg) is None

    # 1st merge gate rejection -> initial snapshot created
    _seed_merge_rejection(
        audit,
        run_id="m1",
        target_repo=repo,
        issue_number=1,
        findings=[
            {
                "severity": "critical",
                "file": "src/a.rs",
                "line": 1,
                "message": "TOCTOU race across .await",
                "suggestion": "Use atomic DB transaction",
            }
        ],
    )
    first = maybe_refresh_repo_lessons(audit, cfg)
    assert first is not None and len(first) == 1

    # 2nd merge gate (delta = 1 < 2) -> skipped until threshold reached
    _seed_merge_rejection(
        audit,
        run_id="m2",
        target_repo=repo,
        issue_number=2,
        findings=[
            {
                "severity": "critical",
                "file": "src/b.rs",
                "line": 2,
                "message": "Unbounded HTTP body read allows OOM DoS",
                "suggestion": "Add size limit",
            }
        ],
    )
    assert maybe_refresh_repo_lessons(audit, cfg) is None

    # 3rd merge gate (delta = 2 >= 2) -> refreshes deterministically
    _seed_merge_rejection(
        audit,
        run_id="m3",
        target_repo=repo,
        issue_number=3,
        findings=[
            {
                "severity": "major",
                "file": "src/c.rs",
                "line": 3,
                "message": "Default HTTP redirect following causes SSRF",
                "suggestion": "Disable redirects",
            }
        ],
    )
    refreshed = maybe_refresh_repo_lessons(audit, cfg)
    assert refreshed is not None
    assert len(refreshed) == 3

    # Disabled config skips refresh unless forced
    cfg.lessons.enabled = False
    audit.save_system_audit(
        SystemAuditReport(
            audit_id="sa-1",
            target_repo=repo,
            status="completed",
            overall_grade="B",
            findings=[
                SystemAuditFinding(
                    id="F-1",
                    severity="high",
                    category="adversarial_security",
                    component="auth",
                    title="Fail-open auth fallback",
                    description="Falls back to unauthenticated mode on error.",
                )
            ],
        )
    )
    assert maybe_refresh_repo_lessons(audit, cfg) is None
    forced = maybe_refresh_repo_lessons(audit, cfg, force=True)
    assert forced is not None
    assert any(item.pattern_key == "fail_open_fallback" for item in forced)


def test_cli_lessons_harvest_and_show(tmp_path: Path) -> None:
    repo = "owner/demo"
    state_dir = tmp_path / "state"
    cfg_path = tmp_path / "vibefab.yml"
    cfg_path.write_text(
        f"target_repo: {repo}\nstate_dir: {state_dir}\n",
        encoding="utf-8",
    )
    cfg = FactoryConfig.from_yaml(cfg_path)
    audit = AuditStore(
        cfg.audit_db_path,
        cfg.audit_artifacts_dir,
        system_audits_dir=cfg.system_audits_dir,
    )
    _seed_merge_rejection(
        audit,
        run_id="cli-run-1",
        target_repo=repo,
        issue_number=7,
        findings=[
            {
                "severity": "critical",
                "file": "src/client.rs",
                "line": 14,
                "message": "Default HTTP redirect following causes SSRF credential leak",
                "suggestion": "Use Policy::none()",
            }
        ],
    )

    runner = CliRunner()
    res_harvest = runner.invoke(app, ["lessons", "harvest", "-c", str(cfg_path), "--json"])
    assert res_harvest.exit_code == 0, res_harvest.output
    harvest_data = json.loads(res_harvest.output)
    assert harvest_data["count"] == 1
    assert harvest_data["lessons"][0]["pattern_key"] == "http_redirect_ssrf"

    res_show = runner.invoke(app, ["lessons", "show", "-c", str(cfg_path), "--json"])
    assert res_show.exit_code == 0, res_show.output
    show_data = json.loads(res_show.output)
    assert show_data["count"] == 1
    assert "http_redirect_ssrf" in show_data["lessons"][0]["pattern_key"]
    assert "[security_http_ssrf]" in show_data["prompt_preview"]
