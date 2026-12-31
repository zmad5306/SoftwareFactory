"""Comprehensive CLI tests for Refinement Studio (`vibefab refine ...`) parity."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from vibefab.audit import AuditStore
from vibefab.cli import app
from vibefab.config import FactoryConfig
from vibefab.github_client import InMemoryGitHubControlPlane
from vibefab.models import RunSummary, StatusLabel
from vibefab.refinement.store import RefinementStore

runner = CliRunner()


def _init_sample_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@local"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo_dir, check=True)
    (repo_dir / "AGENTS.md").write_text("# Agents\nKeep diffs minimal.\n", encoding="utf-8")
    (repo_dir / ".vibefab.yml").write_text(
        "stack: python\n"
        "commands:\n"
        "  lint: 'ruff check .'\n"
        "  test: 'pytest -q'\n",
        encoding="utf-8",
    )
    (repo_dir / "src" / "gateway").mkdir(parents=True, exist_ok=True)
    (repo_dir / "src" / "gateway" / "models.py").write_text("x = 1\n", encoding="utf-8")
    (repo_dir / "src" / "gateway" / "routes.py").write_text("y = 2\n", encoding="utf-8")
    (repo_dir / "tests").mkdir(exist_ok=True)
    (repo_dir / "tests" / "test_gateway.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)


def _write_config(tmp_path: Path, *, repo: str = "owner/demo") -> Path:
    cfg_path = tmp_path / "vibefab.yml"
    cfg_path.write_text(
        f"target_repo: '{repo}'\n"
        f"default_branch: 'main'\n"
        f"state_dir: '{tmp_path / 'state'}'\n"
        f"refinement:\n"
        f"  provider: 'mock'\n"
        f"  model: 'mock-frontier'\n",
        encoding="utf-8",
    )
    return cfg_path


def _patch_in_memory_github(
    monkeypatch: pytest.MonkeyPatch,
    repo: str = "owner/demo",
) -> InMemoryGitHubControlPlane:
    gh = InMemoryGitHubControlPlane(repo=repo)

    def _fake_rest_client(*args: Any, **kwargs: Any) -> InMemoryGitHubControlPlane:
        return gh

    monkeypatch.setattr("vibefab.refinement.cli.RestGitHubClient", _fake_rest_client)
    return gh


def test_refine_help_and_providers_and_legacy_shorthand(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = tmp_path / "repo"
    _init_sample_repo(repo_dir)
    cfg_path = _write_config(tmp_path)
    _patch_in_memory_github(monkeypatch)

    help_res = runner.invoke(app, ["refine", "--help"])
    assert help_res.exit_code == 0, help_res.output
    for sub in ("context", "providers", "new", "run", "resume", "list", "show", "decide", "story", "fix", "publish", "lessons", "scaffold-overlay"):
        assert sub in help_res.output

    # Legacy shorthand `vibefab refine --list-providers`
    legacy_prov = runner.invoke(app, ["refine", "--list-providers", "--config", str(cfg_path)])
    assert legacy_prov.exit_code == 0, legacy_prov.output
    assert "mock" in legacy_prov.output

    # Subcommand `vibefab refine providers --json`
    prov_json = runner.invoke(app, ["refine", "providers", "--config", str(cfg_path), "--json"])
    assert prov_json.exit_code == 0, prov_json.output
    parsed_providers = json.loads(prov_json.output)
    assert any(p["name"] == "mock" for p in parsed_providers)

    # Legacy shorthand `vibefab refine "IDEA" ...` routes to `run`
    shorthand_res = runner.invoke(
        app,
        [
            "refine",
            "Add OAuth2 PKCE login flow",
            "--config",
            str(cfg_path),
            "--repo-path",
            str(repo_dir),
            "--no-interactive",
            "--dry-run",
            "--json",
        ],
    )
    assert shorthand_res.exit_code == 0, shorthand_res.output
    payload = json.loads(shorthand_res.output)
    assert payload["session"]["refinement_depth"] == "fast"
    assert payload["session"]["stage"] in ("dor_audit", "ready_to_publish")
    assert payload["publish_result"]["dry_run"] is True
    assert len(payload["publish_result"]["mutations"]) >= 2


def test_refine_context_inspects_local_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = tmp_path / "repo"
    _init_sample_repo(repo_dir)
    cfg_path = _write_config(tmp_path)
    _patch_in_memory_github(monkeypatch)

    res = runner.invoke(
        app,
        ["refine", "context", "--config", str(cfg_path), "--repo-path", str(repo_dir), "--json"],
    )
    assert res.exit_code == 0, res.output
    ctx = json.loads(res.output)
    assert ctx["repo_full_name"] == "owner/demo"
    assert ctx["local_repo_found"] is True
    assert ctx["detected_stack"] == "python"
    assert "AGENTS.md" in ctx["agent_files"]


def test_refine_full_stage_by_stage_lifecycle_edit_story_fix_and_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = tmp_path / "repo"
    _init_sample_repo(repo_dir)
    cfg_path = _write_config(tmp_path)
    gh = _patch_in_memory_github(monkeypatch)

    req_file = tmp_path / "req.md"
    req_file.write_text("Fix race condition in gateway upload commit protocol.", encoding="utf-8")

    # 1. Create session with mode=bug, adr-policy=adr_pr_first, sanitize, --no-grill
    new_res = runner.invoke(
        app,
        [
            "refine",
            "new",
            "--title",
            "Gateway commit race fix",
            "--input-file",
            str(req_file),
            "--mode",
            "bug",
            "--adr-policy",
            "adr_pr_first",
            "--sanitize",
            "--no-grill",
            "--config",
            str(cfg_path),
            "--repo-path",
            str(repo_dir),
            "--json",
        ],
    )
    assert new_res.exit_code == 0, new_res.output
    session_data = json.loads(new_res.output)
    session_id = session_data["id"]
    prefix = session_id.removeprefix("refine-")[:6]
    assert session_data["mode"] == "bug"
    assert session_data["adr_policy"] == "adr_pr_first"
    assert session_data["sanitization_enabled"] is True
    assert session_data["grill_enabled"] is False

    # 2. List sessions
    list_res = runner.invoke(app, ["refine", "list", "--config", str(cfg_path), "--json"])
    assert list_res.exit_code == 0, list_res.output
    listed = json.loads(list_res.output)
    assert any(s["id"] == session_id for s in listed)

    # 3. Ground using unique prefix
    ground_res = runner.invoke(
        app,
        ["refine", "ground", prefix, "--config", str(cfg_path), "--repo-path", str(repo_dir)],
    )
    assert ground_res.exit_code == 0, ground_res.output
    assert "Stage 2 Grounding" in ground_res.output

    # 4. Clarify (non-interactive -> produces Decision Cards + ADR proposal)
    clarify_res = runner.invoke(
        app,
        [
            "refine",
            "clarify",
            prefix,
            "--no-interactive",
            "--config",
            str(cfg_path),
            "--repo-path",
            str(repo_dir),
            "--json",
        ],
    )
    assert clarify_res.exit_code == 0, clarify_res.output
    clarified = json.loads(clarify_res.output)
    cards = clarified["refinement"]["decision_cards"]
    assert len(cards) >= 1
    first_card_id = cards[0]["id"]
    first_opt_id = cards[0]["options"][0]["id"]

    # 5. Decide via flags (--select, --adr-mode, --adr-file)
    adr_file = tmp_path / "custom_adr.md"
    adr_file.write_text("# ADR: Custom Race Fix\n\nFail-closed 409 contract.\n", encoding="utf-8")
    decide_res = runner.invoke(
        app,
        [
            "refine",
            "decide",
            prefix,
            "--select",
            f"{first_card_id}={first_opt_id}",
            "--adr-mode",
            "inline_with_stories",
            "--adr-file",
            str(adr_file),
            "--accept-recommended",
            "--config",
            str(cfg_path),
            "--json",
        ],
    )
    assert decide_res.exit_code == 0, decide_res.output
    decided = json.loads(decide_res.output)
    assert decided["adr_mode_selected"] == "inline_with_stories"
    assert "Custom Race Fix" in decided["refinement"]["adr_proposal"]["markdown"]

    # 6. Slice & inspect show (--story, --markdown)
    slice_res = runner.invoke(
        app,
        ["refine", "slice", prefix, "--config", str(cfg_path), "--repo-path", str(repo_dir), "--json"],
    )
    assert slice_res.exit_code == 0, slice_res.output
    sliced = json.loads(slice_res.output)
    stories = sliced["draft"]["stories"]
    assert len(stories) >= 2
    first_key = stories[0]["key"]

    show_story = runner.invoke(
        app,
        ["refine", "show", prefix, "--story", first_key, "--config", str(cfg_path)],
    )
    assert show_story.exit_code == 0, show_story.output
    assert f"Story [{first_key}]" in show_story.output

    show_md = runner.invoke(
        app,
        ["refine", "show", prefix, "--story", first_key, "--markdown", "--config", str(cfg_path)],
    )
    assert show_md.exit_code == 0, show_md.output
    assert "<!-- vibefab-meta" in show_md.output
    assert "## Acceptance Criteria" in show_md.output

    # 7. Refine single story (split)
    refine_res = runner.invoke(
        app,
        [
            "refine",
            "story",
            prefix,
            first_key,
            "--action",
            "split",
            "--config",
            str(cfg_path),
            "--repo-path",
            str(repo_dir),
            "--json",
        ],
    )
    assert refine_res.exit_code == 0, refine_res.output
    refined = json.loads(refine_res.output)
    assert len(refined["draft"]["stories"]) == len(stories) + 1

    # 8. Edit single story via $EDITOR (mock click.edit) & reject invalid JSON safely
    def _bad_editor(text: str | None = None, **kwargs: Any) -> str:
        return "{not-valid-json"

    monkeypatch.setattr("vibefab.refinement.cli.click.edit", _bad_editor)
    bad_edit = runner.invoke(
        app,
        ["refine", "edit", prefix, "--story", first_key, "--config", str(cfg_path), "--repo-path", str(repo_dir)],
    )
    assert bad_edit.exit_code == 1
    assert "Invalid DraftStory JSON" in bad_edit.output

    def _break_dor_editor(text: str | None = None, **kwargs: Any) -> str:
        assert text is not None
        data = json.loads(text)
        data["adversarial_edge_cases"] = []  # triggers DoR gate 6 failure
        return json.dumps(data, indent=2)

    monkeypatch.setattr("vibefab.refinement.cli.click.edit", _break_dor_editor)
    ok_edit = runner.invoke(
        app,
        ["refine", "edit", prefix, "--story", first_key, "--config", str(cfg_path), "--repo-path", str(repo_dir)],
    )
    assert ok_edit.exit_code == 0, ok_edit.output

    # 9. Update metadata + run Stage 5 DoR Audit (should fail because edge cases were wiped)
    upd_res = runner.invoke(
        app,
        ["refine", "update", prefix, "--title", "Updated Race Fix", "--config", str(cfg_path), "--json"],
    )
    assert upd_res.exit_code == 0, upd_res.output
    assert json.loads(upd_res.output)["title"] == "Updated Race Fix"

    audit_res = runner.invoke(
        app,
        ["refine", "audit", prefix, "--config", str(cfg_path), "--repo-path", str(repo_dir), "--json"],
    )
    assert audit_res.exit_code == 0, audit_res.output
    audited = json.loads(audit_res.output)
    assert audited["dor_report"]["overall_passed"] is False

    # Publishing as status:ready must fail closed before fix
    blocked_pub = runner.invoke(
        app,
        ["refine", "publish", prefix, "--config", str(cfg_path), "--repo-path", str(repo_dir)],
    )
    assert blocked_pub.exit_code == 1
    assert "DoR Gate blocked" in blocked_pub.output

    # 10. Auto-Fix DoR gates -> passes DoR!
    fix_res = runner.invoke(
        app,
        ["refine", "fix", prefix, "--config", str(cfg_path), "--repo-path", str(repo_dir), "--json"],
    )
    assert fix_res.exit_code == 0, fix_res.output
    fixed = json.loads(fix_res.output)
    assert fixed["dor_report"]["overall_passed"] is True
    assert fixed["stage"] == "ready_to_publish"

    # 11. Dry-run publish then real publish
    dry_pub = runner.invoke(
        app,
        ["refine", "publish", prefix, "--dry-run", "--config", str(cfg_path), "--repo-path", str(repo_dir), "--json"],
    )
    assert dry_pub.exit_code == 0, dry_pub.output
    assert json.loads(dry_pub.output)["publish_result"]["dry_run"] is True
    assert len(gh.list_issues()) == 0

    live_pub = runner.invoke(
        app,
        ["refine", "publish", prefix, "--config", str(cfg_path), "--repo-path", str(repo_dir), "--json"],
    )
    assert live_pub.exit_code == 0, live_pub.output
    pub_payload = json.loads(live_pub.output)
    assert pub_payload["session"]["stage"] == "published"
    assert len(pub_payload["publish_result"]["story_issues"]) == len(refined["draft"]["stories"])
    assert len(gh.list_issues()) >= len(refined["draft"]["stories"])


def test_refine_grill_step_by_step_and_interactive_resume_cancel_delete(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = tmp_path / "repo"
    _init_sample_repo(repo_dir)
    cfg_path = _write_config(tmp_path)
    _patch_in_memory_github(monkeypatch)

    # Create a grill-enabled session and pause at Stage 3
    new_res = runner.invoke(
        app,
        [
            "refine",
            "new",
            "Add webhook retries with dead-letter queue",
            "--mode",
            "idea",
            "--grill",
            "--config",
            str(cfg_path),
            "--repo-path",
            str(repo_dir),
            "--json",
        ],
    )
    assert new_res.exit_code == 0, new_res.output
    sid = json.loads(new_res.output)["id"]

    assert runner.invoke(
        app, ["refine", "ground", sid, "--config", str(cfg_path), "--repo-path", str(repo_dir)]
    ).exit_code == 0

    cl_res = runner.invoke(
        app,
        ["refine", "clarify", sid, "--no-interactive", "--config", str(cfg_path), "--repo-path", str(repo_dir), "--json"],
    )
    assert cl_res.exit_code == 0, cl_res.output
    cl_data = json.loads(cl_res.output)
    assert cl_data["refinement"]["grill"]["active"] is True
    assert cl_data["refinement"]["grill"]["completed"] is False

    # Answer one grill turn with custom text, then wrap up early
    g1 = runner.invoke(
        app,
        [
            "refine",
            "grill",
            sid,
            "--answer",
            "Use exponential backoff with max 5 attempts",
            "--config",
            str(cfg_path),
            "--repo-path",
            str(repo_dir),
            "--json",
        ],
    )
    assert g1.exit_code == 0, g1.output
    g1_data = json.loads(g1.output)
    assert len(g1_data["refinement"]["grill"]["exchanges"]) == 1

    g2 = runner.invoke(
        app,
        [
            "refine",
            "grill",
            sid,
            "--finish-early",
            "--config",
            str(cfg_path),
            "--repo-path",
            str(repo_dir),
            "--json",
        ],
    )
    assert g2.exit_code == 0, g2.output
    assert json.loads(g2.output)["refinement"]["grill"]["completed"] is True

    # Simulate a stale running lock and verify cancel / --force behavior
    cfg_loaded = FactoryConfig.from_yaml(cfg_path)
    store = RefinementStore(db_path=cfg_loaded.audit_db_path)
    sess = store.get_session(sid)
    assert sess is not None
    sess.active_stage_running = "slicing"
    store.save_session(sess)

    blocked_resume = runner.invoke(
        app,
        ["refine", "resume", sid, "--config", str(cfg_path), "--repo-path", str(repo_dir)],
    )
    assert blocked_resume.exit_code == 1
    assert "marked as running" in blocked_resume.output

    cancel_res = runner.invoke(app, ["refine", "cancel", sid, "--config", str(cfg_path)])
    assert cancel_res.exit_code == 0, cancel_res.output
    assert "Cleared active stage lock" in cancel_res.output

    # Resume through slicing + DoR audit + dry-run publish
    resume_res = runner.invoke(
        app,
        [
            "refine",
            "resume",
            sid,
            "--auto-fix",
            "--dry-run",
            "--config",
            str(cfg_path),
            "--repo-path",
            str(repo_dir),
            "--json",
        ],
    )
    assert resume_res.exit_code == 0, resume_res.output
    resumed = json.loads(resume_res.output)
    assert resumed["session"]["dor_report"]["overall_passed"] is True
    assert resumed["publish_result"]["dry_run"] is True

    # Delete session
    del_res = runner.invoke(app, ["refine", "delete", sid, "--yes", "--config", str(cfg_path)])
    assert del_res.exit_code == 0, del_res.output
    missing = runner.invoke(app, ["refine", "show", sid, "--config", str(cfg_path)])
    assert missing.exit_code == 1


def test_refine_interactive_tty_decision_cards_and_grill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = tmp_path / "repo"
    _init_sample_repo(repo_dir)
    cfg_path = _write_config(tmp_path)
    _patch_in_memory_github(monkeypatch)
    monkeypatch.setattr("vibefab.refinement.cli._is_interactive_tty", lambda: True)

    # Interactive Decision Cards prompt (with --no-grill)
    new_res = runner.invoke(
        app,
        [
            "refine",
            "new",
            "Design protocol architecture for sync",
            "--mode",
            "refactor",
            "--adr-policy",
            "adr_pr_first",
            "--no-grill",
            "--config",
            str(cfg_path),
            "--repo-path",
            str(repo_dir),
            "--json",
        ],
    )
    sid = json.loads(new_res.output)["id"]
    runner.invoke(app, ["refine", "ground", sid, "--config", str(cfg_path), "--repo-path", str(repo_dir)])
    runner.invoke(
        app,
        ["refine", "clarify", sid, "--no-interactive", "--config", str(cfg_path), "--repo-path", str(repo_dir)],
    )

    # Provide answers for decision cards + ADR mode + "n" to edit ADR
    decide_tty = runner.invoke(
        app,
        ["refine", "decide", sid, "--config", str(cfg_path)],
        input="1\nCustom invariant note\ninline_with_stories\nn\n",
    )
    assert decide_tty.exit_code == 0, decide_tty.output
    cfg_loaded = FactoryConfig.from_yaml(cfg_path)
    store = RefinementStore(db_path=cfg_loaded.audit_db_path)
    updated = store.get_session(sid)
    assert updated is not None
    assert updated.adr_mode_selected == "inline_with_stories"

    # Interactive TTY Grill Me loop
    grill_new = runner.invoke(
        app,
        [
            "refine",
            "new",
            "Build interactive CLI sync",
            "--mode",
            "idea",
            "--grill",
            "--config",
            str(cfg_path),
            "--repo-path",
            str(repo_dir),
            "--json",
        ],
    )
    gsid = json.loads(grill_new.output)["id"]
    runner.invoke(app, ["refine", "ground", gsid, "--config", str(cfg_path), "--repo-path", str(repo_dir)])
    grill_tty = runner.invoke(
        app,
        ["refine", "clarify", gsid, "--config", str(cfg_path), "--repo-path", str(repo_dir)],
        input="1\ndone\n",
    )
    assert grill_tty.exit_code == 0, grill_tty.output
    gsess = store.get_session(gsid)
    assert gsess is not None
    assert gsess.refinement is not None
    assert gsess.refinement.grill is not None
    assert gsess.refinement.grill.completed is True


def test_refine_lessons_and_scaffold_overlay_cli(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = tmp_path / "repo"
    _init_sample_repo(repo_dir)
    cfg_path = _write_config(tmp_path)
    _patch_in_memory_github(monkeypatch)

    # Seed a problem run in AuditStore so harvest_lessons produces a lesson
    cfg_loaded = FactoryConfig.from_yaml(cfg_path)
    audit = AuditStore(
        db_path=cfg_loaded.audit_db_path,
        artifacts_dir=cfg_loaded.audit_artifacts_dir,
    )
    audit.start_run(
        run_id="run-fail-1",
        issue_number=7,
        issue_title="Add auth endpoint",
        is_rework=False,
        branch_name="vibefab/issue-7",
        target_repo="owner/demo",
    )
    audit.finish_run(
        RunSummary(
            run_id="run-fail-1",
            target_repo="owner/demo",
            issue_number=7,
            issue_title="Add auth endpoint",
            is_rework=False,
            branch_name="vibefab/issue-7",
            final_status=StatusLabel.NEEDS_HUMAN,
            rework_cycles=2,
            reason="Missing 401 negative test on unauthenticated caller",
        )
    )

    # Harvest via `vibefab refine lessons harvest`
    harv = runner.invoke(
        app,
        ["refine", "lessons", "harvest", "--config", str(cfg_path), "--repo-path", str(repo_dir), "--json"],
    )
    assert harv.exit_code == 0, harv.output
    lessons = json.loads(harv.output)
    assert len(lessons) >= 1
    les_id = lessons[0]["id"]
    les_prefix = les_id.removeprefix("les-")[:5]

    # Legacy `vibefab harvest-lessons` still works
    legacy_harv = runner.invoke(
        app,
        ["harvest-lessons", "--config", str(cfg_path), "--repo-path", str(repo_dir)],
    )
    assert legacy_harv.exit_code == 0, legacy_harv.output
    assert "Harvested" in legacy_harv.output

    # List pending lessons
    list_pending = runner.invoke(
        app,
        ["refine", "lessons", "list", "--status", "pending", "--config", str(cfg_path), "--json"],
    )
    assert list_pending.exit_code == 0, list_pending.output
    assert any(item["id"] == les_id for item in json.loads(list_pending.output))

    # Promote lesson (opens PR on InMemoryGitHubControlPlane)
    prom = runner.invoke(
        app,
        [
            "refine",
            "lessons",
            "promote",
            les_prefix,
            "--open-pr",
            "--config",
            str(cfg_path),
            "--repo-path",
            str(repo_dir),
            "--json",
        ],
    )
    assert prom.exit_code == 0, prom.output
    promoted = json.loads(prom.output)
    assert promoted["status"] == "promoted"
    assert promoted["promoted_pr_url"]

    # Dismiss lesson
    dism = runner.invoke(
        app,
        ["refine", "lessons", "dismiss", les_prefix, "--config", str(cfg_path), "--json"],
    )
    assert dism.exit_code == 0, dism.output
    assert json.loads(dism.output)["status"] == "dismissed"

    # Scaffold overlay: --write creates file, refuses overwrite without --force, succeeds with --force & --open-pr
    scaf_write = runner.invoke(
        app,
        [
            "refine",
            "scaffold-overlay",
            "--write",
            "--config",
            str(cfg_path),
            "--repo-path",
            str(repo_dir),
        ],
    )
    assert scaf_write.exit_code == 0, scaf_write.output
    overlay_file = repo_dir / ".agents" / "skills" / "vibefab-refinement" / "SKILL.md"
    assert overlay_file.is_file()
    assert "vibefab-refinement" in overlay_file.read_text(encoding="utf-8")

    scaf_conflict = runner.invoke(
        app,
        [
            "refine",
            "scaffold-overlay",
            "--write",
            "--config",
            str(cfg_path),
            "--repo-path",
            str(repo_dir),
        ],
    )
    assert scaf_conflict.exit_code == 1
    assert "already exists" in scaf_conflict.output

    scaf_pr = runner.invoke(
        app,
        [
            "refine",
            "scaffold-overlay",
            "--write",
            "--force",
            "--open-pr",
            "--config",
            str(cfg_path),
            "--repo-path",
            str(repo_dir),
            "--json",
        ],
    )
    assert scaf_pr.exit_code == 0, scaf_pr.output
    scaf_data = json.loads(scaf_pr.output)
    assert scaf_data["pr_url"]
    assert scaf_data["written_path"] == str(overlay_file.resolve())


def test_refine_cli_validation_errors(tmp_path: Path) -> None:
    cfg_path = _write_config(tmp_path)

    bad_mode = runner.invoke(
        app, ["refine", "new", "Idea", "--mode", "bogus", "--config", str(cfg_path)]
    )
    assert bad_mode.exit_code == 2
    assert "Invalid mode" in bad_mode.output

    bad_flags = runner.invoke(
        app, ["refine", "run", "Idea", "--dry-run", "--publish", "--config", str(cfg_path)]
    )
    assert bad_flags.exit_code == 2

    bad_refine = runner.invoke(
        app, ["refine", "story", "refine-missing", "S1", "--action", "custom", "--config", str(cfg_path)]
    )
    assert bad_refine.exit_code == 2
    assert "--instruction" in bad_refine.output


def test_refine_cli_fast_command_and_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = tmp_path / "repo"
    _init_sample_repo(repo_dir)
    cfg_path = _write_config(tmp_path)
    gh = _patch_in_memory_github(monkeypatch)

    # 1. Create a bug session and run `vibefab refine fast <id> --json`
    new_res = runner.invoke(
        app,
        [
            "refine",
            "new",
            "Return 400 on malformed JSON in src/gateway/routes.py",
            "--title",
            "Fix gateway 500 error",
            "--mode",
            "bug",
            "--depth",
            "fast",
            "--config",
            str(cfg_path),
            "--repo-path",
            str(repo_dir),
            "--json",
        ],
    )
    assert new_res.exit_code == 0, new_res.output
    sess_id = json.loads(new_res.output)["id"]

    fast_res = runner.invoke(
        app,
        [
            "refine",
            "fast",
            sess_id,
            "--config",
            str(cfg_path),
            "--repo-path",
            str(repo_dir),
            "--json",
        ],
    )
    assert fast_res.exit_code == 0, fast_res.output
    fast_data = json.loads(fast_res.output)
    assert fast_data["session"]["stage"] == "ready_to_publish"
    assert fast_data["session"]["grounding"]["grounding_mode"] == "deterministic"
    assert fast_data["session"]["dor_report"]["auditor_model"] == "deterministic"
    assert fast_data["session"]["dor_report"]["overall_passed"] is True

    # 2. Run `vibefab refine fast <id> --publish --json` and verify GitHub issues queued
    fast_pub = runner.invoke(
        app,
        [
            "refine",
            "fast",
            sess_id,
            "--publish",
            "--queue-label",
            "status:ready",
            "--config",
            str(cfg_path),
            "--repo-path",
            str(repo_dir),
            "--json",
        ],
    )
    assert fast_pub.exit_code == 0, fast_pub.output
    pub_data = json.loads(fast_pub.output)
    assert pub_data["session"]["stage"] == "published"
    assert pub_data["publish_result"] is not None
    assert len(pub_data["publish_result"]["story_issues"]) >= 1
    assert len(gh.list_issues(state="open")) >= 1


def test_refine_cli_guided_depth_skips_cold_dor_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_dir = tmp_path / "repo"
    _init_sample_repo(repo_dir)
    cfg_path = _write_config(tmp_path)
    gh = _patch_in_memory_github(monkeypatch)

    res = runner.invoke(
        app,
        [
            "refine",
            "Design offline sync engine",
            "--depth",
            "guided",
            "--no-interactive",
            "--queue-label",
            "status:backlog",
            "--publish",
            "--config",
            str(cfg_path),
            "--repo-path",
            str(repo_dir),
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.output)
    assert data["session"]["refinement_depth"] == "guided"
    assert data["session"]["stage"] == "published"
    assert data["session"]["dor_report"]["auditor_model"] == "deterministic"
    assert len(gh.list_issues(state="open")) >= 1


