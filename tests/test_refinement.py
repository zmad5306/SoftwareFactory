"""Comprehensive tests for Frontier providers, 3-layer ContextComposer, Refinement Studio engine, DoR, and API."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from vibefab.audit import AuditStore
from vibefab.config import (
    CollisionHotspotConfig,
    FactoryConfig,
    SanitizationConfig,
)
from vibefab.frontier import (
    AntigravityFrontierProvider,
    CustomCommandFrontierProvider,
    FrontierTurnRequest,
    build_repo_refinement_context,
    compose_refinement_prompt,
    default_frontier_registry,
    discover_agent_files,
    discover_refinement_overlay_skill,
    load_bundled_core_skill,
)
from vibefab.github_client import InMemoryGitHubControlPlane
from vibefab.refinement import (
    DraftEpic,
    DraftStory,
    RefinementDraft,
    RefinementEngine,
    RefinementStore,
    probe_open_pr_collisions,
    probe_sequence_counters,
    run_deterministic_dor_checks,
    run_sanitization_scan,
    toposort_draft_stories,
)
from vibefab.ui.runtime import FactoryRuntimeManager
from vibefab.ui.server import create_app


def _make_sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sample-repo"
    (repo / "crates" / "veil-server" / "migrations").mkdir(parents=True)
    (repo / "crates" / "veil-server" / "src").mkdir(parents=True)
    (repo / ".agents" / "skills" / "factory-refinement" / "references").mkdir(parents=True)
    (repo / ".agents" / "rules").mkdir(parents=True)

    (repo / "AGENTS.md").write_text("# Root Agents\nUse strict fail-closed error handling.\n", encoding="utf-8")
    (repo / "crates" / "veil-server" / "AGENTS.md").write_text(
        "# Server Agents\nZero network I/O inside DB transactions.\n", encoding="utf-8"
    )
    (repo / ".agents" / "rules" / "security.md").write_text("Never log raw keys.\n", encoding="utf-8")
    (repo / "crates" / "veil-server" / "migrations" / "0013_init.sql").write_text("-- init\n", encoding="utf-8")
    (repo / "crates" / "veil-server" / "migrations" / "0014_audit_idx.sql").write_text("-- idx\n", encoding="utf-8")
    (repo / "crates" / "veil-server" / "src" / "http.rs").write_text("pub fn router() {}\n", encoding="utf-8")

    (repo / ".factory.yml").write_text(
        """\
stack: rust
commands:
  lint: "cargo fmt --all -- --check && cargo clippy --workspace -- -D warnings"
  test: "cargo test --workspace"
protected_paths:
  - "scripts/audit-unsafe.sh"
refinement:
  skill: "factory-refinement"
  adr_dir: "docs/adr"
  layer_order:
    - "crates/veil-crypto/**"
    - "crates/veil-server/**"
  collision_hotspots:
    - path: "crates/veil-server/migrations/**"
      kind: "sequential_migration"
      pattern: "^(\\\\d{4})_.*\\\\.sql$"
    - path: "crates/veil-server/src/http.rs"
      kind: "central_router"
  frozen_boundaries:
    - "deny.toml"
  sanitization:
    enabled: true
    forbidden_patterns:
      - "secret-internal-repo"
  standing_invariants:
    - "Zero .await while unwrapped keys are live."
""",
        encoding="utf-8",
    )
    (repo / ".agents" / "skills" / "factory-refinement" / "SKILL.md").write_text(
        """\
---
name: factory-refinement
description: Repo overlay policy for Veil-style Rust workspace.
factory_role: refinement
---
Always verify EMBEDDED_MIGRATIONS contiguous numbering and ZeroizeOnDrop.
""",
        encoding="utf-8",
    )
    (repo / ".agents" / "skills" / "factory-refinement" / "references" / "learned-invariants.md").write_text(
        "- Always assert HTTP status on server create calls.\n", encoding="utf-8"
    )
    return repo


def test_frontier_providers_and_command_building(tmp_path: Path) -> None:
    assert default_frontier_registry.has_provider("antigravity")
    assert default_frontier_registry.has_provider("agy")
    assert default_frontier_registry.has_provider("command")
    assert default_frontier_registry.has_provider("mock")

    agy = AntigravityFrontierProvider({"stream_json": True, "resume_sessions": True})
    req = FrontierTurnRequest(
        prompt="Ground this repo",
        worktree_path=tmp_path,
        model="neon",
        effort="xhigh",
        session_id="conv-abc-123",
    )
    schema_p = tmp_path / "schema.json"
    cmd, model, effort = agy.build_command(req, schema_path=schema_p)
    assert model == "gemini-4-neon"
    assert effort == "xhigh"
    assert "--resume" in cmd and "conv-abc-123" in cmd
    assert "--output-format" in cmd and "stream-json" in cmd
    assert "--json-schema" in cmd

    custom = CustomCommandFrontierProvider(
        {
            "command": ["claude", "-p", "{prompt}", "--model", "{model}"],
            "resume_command": ["claude", "--resume", "{session_id}", "-p", "{prompt}"],
        }
    )
    assert custom.capabilities.supports_session_resume is True
    assert custom._template_for_request(req)[0:3] == ["claude", "--resume", "{session_id}"]


def test_three_layer_context_composer_and_bundled_skills(tmp_path: Path) -> None:
    for skill_name in (
        "factory-refine",
        "factory-repo-scout",
        "factory-arch-refiner",
        "factory-story-slicer",
        "factory-dor-auditor",
        "factory-lesson-harvester",
    ):
        core = load_bundled_core_skill(skill_name)
        assert core is not None, f"Missing bundled core skill: {skill_name}"
        assert core.instructions

    repo = _make_sample_repo(tmp_path)
    agent_files = discover_agent_files(repo, touched_subdirs=["crates/veil-server/src/http.rs"])
    paths = [af.path for af in agent_files]
    assert "AGENTS.md" in paths
    assert ".agents/rules/security.md" in paths
    assert "crates/veil-server/AGENTS.md" in paths

    overlay = discover_refinement_overlay_skill(repo)
    assert overlay is not None
    assert overlay.name == "factory-refinement"
    assert "Always assert HTTP status" in overlay.learned_invariants

    ctx = build_repo_refinement_context(
        repo,
        touched_subdirs=["crates/veil-server/src/http.rs"],
        extra_invariants=["Custom promoted invariant"],
    )
    prompt, label = compose_refinement_prompt(
        core_skill_name="factory-story-slicer",
        repo_context=ctx,
        task_body="## Task\nSlice epoch rotation.",
        json_schema={"type": "object"},
    )
    assert label == "factory-story-slicer+factory-refinement"
    assert "Zero network I/O inside DB transactions." in prompt
    assert "EMBEDDED_MIGRATIONS" in prompt
    assert "Custom promoted invariant" in prompt
    assert "deny.toml" in prompt


def test_deterministic_probes_dag_sanitization_and_dor(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    ctx = build_repo_refinement_context(repo)

    seqs = probe_sequence_counters(repo, ctx.target_config.refinement.collision_hotspots)
    assert len(seqs) == 1
    assert seqs[0].current_max == "0014"
    assert seqs[0].next_available == "0015"

    gh = InMemoryGitHubControlPlane("zmad5306/VeilAITest")
    pr1 = gh.open_or_update_pr("factory/issue-138-mig", "main", "Mig 0014", "Closes #138")
    pr2 = gh.open_or_update_pr("factory/issue-140-http", "main", "HTTP route", "Closes #140")
    cols = probe_open_pr_collisions(
        [
            (pr1, ["crates/veil-server/migrations/0014_audit_idx.sql"]),
            (pr2, ["crates/veil-server/src/http.rs"]),
        ],
        [
            CollisionHotspotConfig(path="crates/veil-server/migrations/**", kind="sequential_migration"),
            CollisionHotspotConfig(path="crates/veil-server/src/http.rs", kind="central_router"),
        ],
    )
    assert cols[0].severity == "direct" and cols[0].issue_number == 138
    assert cols[1].severity == "soft"

    # Cycle detection
    cyclic = [
        DraftStory(key="S1", title="[Story] A", depends_on_keys=["S2"]),
        DraftStory(key="S2", title="[Story] B", depends_on_keys=["S1"]),
    ]
    _, err = toposort_draft_stories(cyclic)
    assert err is not None and "cycle" in err.lower()

    # Deterministic DoR catches vague AC, <3 adversarial cases, and sanitization leak
    bad_draft = RefinementDraft(
        epic=DraftEpic(title="[Epic] Test", summary="Refers to secret-internal-repo"),
        stories=[
            DraftStory(
                key="S1",
                title="[Story] Bad Card",
                target_modules=["crates/veil-server/src/http.rs"],
                contract_spec="POST /v1/x -> 200",
                frozen_boundaries=["deny.toml"],
                adversarial_edge_cases=["Only one edge case"],
                acceptance_criteria=["Endpoint works well"],
                verification_commands=["cargo test --workspace"],
            )
        ],
    )
    san = run_sanitization_scan(
        bad_draft,
        SanitizationConfig(enabled=True, forbidden_patterns=["secret-internal-repo"]),
    )
    assert san.passed is False

    dor = run_deterministic_dor_checks(
        draft=bad_draft,
        grounding=None,
        repo_path=repo,
        repo_context=ctx,
        sanitization_enabled=True,
    )
    assert dor.overall_passed is False
    gate_map = {g.gate_id: g.status for g in dor.stories[0].gates}
    assert gate_map[6] == "fail"  # <3 adversarial cases
    assert gate_map[7] == "fail"  # vague "works well"
    assert gate_map[10] == "fail"  # sanitization finding


def test_end_to_end_refinement_api_publish_and_lessons(tmp_path: Path) -> None:
    cfg = FactoryConfig(
        target_repo="zmad5306/VeilAITest",
        state_dir=tmp_path / ".factory-state",
    )
    gh = InMemoryGitHubControlPlane("zmad5306/VeilAITest")
    audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    runtime = FactoryRuntimeManager(config=cfg, github=gh, audit=audit, demo_mode=True)
    app = create_app(runtime)
    client = TestClient(app)

    # 1. Context probe
    ctx_resp = client.get("/api/refinement/context")
    assert ctx_resp.status_code == 200
    assert ctx_resp.json()["repo_full_name"] == "zmad5306/VeilAITest"

    # 2. Create session & run Stages 2 -> 3 (Grill Me) -> 4 -> 5
    sess = client.post(
        "/api/refinement/sessions",
        json={
            "title": "WKEK Epoch Rotation",
            "raw_input": "Add workspace key epoch rotation with 409 WKEK_EPOCH_STALE recovery.",
            "mode": "idea",
        },
    ).json()
    sid = sess["id"]
    assert sess["grill_enabled"] is True

    g_resp = client.post(f"/api/refinement/sessions/{sid}/ground")
    assert g_resp.status_code == 200
    assert g_resp.json()["grounding"]["detected_stack"] == "rust"

    c_resp = client.post(f"/api/refinement/sessions/{sid}/clarify")
    assert c_resp.status_code == 200
    grill = c_resp.json()["refinement"]["grill"]
    assert grill["active"] is True
    assert grill["completed"] is False
    assert grill["current_question"] is not None

    # Walk down the Grill Me design tree until shared understanding is reached
    cur_data = c_resp.json()
    turns = 0
    while not cur_data["refinement"]["grill"]["completed"]:
        q = cur_data["refinement"]["grill"]["current_question"]
        ans_resp = client.post(
            f"/api/refinement/sessions/{sid}/grill/answer",
            json={
                "selected_option_id": q["options"][0]["id"],
                "custom_answer": "Confirmed for v1" if turns == 0 else "",
            },
        )
        assert ans_resp.status_code == 200
        cur_data = ans_resp.json()
        turns += 1
        assert turns <= 5

    assert cur_data["refinement"]["grill"]["completed"] is True
    assert cur_data["refinement"]["grill"]["shared_understanding_summary"]
    cards = cur_data["refinement"]["decision_cards"]
    assert len(cards) == turns

    d_resp = client.post(
        f"/api/refinement/sessions/{sid}/decisions",
        json={
            "selections": {cards[0]["id"]: cards[0]["options"][0]["id"]},
            "adr_mode_selected": "adr_pr_first",
        },
    )
    assert d_resp.status_code == 200

    s_resp = client.post(f"/api/refinement/sessions/{sid}/slice")
    assert s_resp.status_code == 200
    assert len(s_resp.json()["draft"]["stories"]) == 3

    # Stage 5 DoR initially fails on S3 (demo has deliberate vague AC + 2 edge cases)
    dor_resp = client.post(f"/api/refinement/sessions/{sid}/dor-audit")
    assert dor_resp.status_code == 200
    assert dor_resp.json()["dor_report"]["overall_passed"] is False

    # Publishing as status:ready must be blocked while DoR fails
    blocked_pub = client.post(
        f"/api/refinement/sessions/{sid}/publish",
        json={"queue_label": "status:ready", "dry_run": False},
    )
    assert blocked_pub.status_code == 400

    # Auto-Fix repairs failing gates & re-audits to 10/10 PASS
    fix_resp = client.post(f"/api/refinement/sessions/{sid}/auto-fix")
    assert fix_resp.status_code == 200
    assert fix_resp.json()["dor_report"]["overall_passed"] is True

    # Dry-run preview
    dry_resp = client.post(
        f"/api/refinement/sessions/{sid}/publish",
        json={"queue_label": "status:ready", "dry_run": True},
    )
    assert dry_resp.status_code == 200
    assert dry_resp.json()["publish_result"]["dry_run"] is True
    assert len(dry_resp.json()["publish_result"]["mutations"]) >= 5

    # Live atomic publish creates Epic + 3 topologically wired Stories + Sub-issues + ADR PR
    pub_resp = client.post(
        f"/api/refinement/sessions/{sid}/publish",
        json={"queue_label": "status:ready", "adr_mode": "adr_pr_first", "dry_run": False},
    )
    assert pub_resp.status_code == 200
    pub_data = pub_resp.json()["publish_result"]
    assert pub_data["epic_issue"] is not None
    assert len(pub_data["story_issues"]) == 3
    assert pub_data["sub_issues_linked"] == 3
    assert pub_data["adr_pr_number"] is not None

    # Verify real GitHub issues have wired depends_on & Parent Epic
    s2_num = pub_data["story_issues"][1]["number"]
    s1_num = pub_data["story_issues"][0]["number"]
    s2_issue = gh.get_issue(s2_num)
    assert f"#{s1_num}" in s2_issue.body
    assert f"Parent Epic: #{pub_data['epic_issue']['number']}" in s2_issue.body

    # Lessons Harvester & Promotion
    les_resp = client.get("/api/refinement/lessons")
    assert les_resp.status_code == 200
    lessons = les_resp.json()["lessons"]
    assert len(lessons) >= 1
    prom_resp = client.post(
        f"/api/refinement/lessons/{lessons[0]['id']}/promote",
        json={"open_pr": True},
    )
    assert prom_resp.status_code == 200
    assert prom_resp.json()["lesson"]["status"] == "promoted"

    # Overlay Scaffold
    scaf_resp = client.post("/api/refinement/scaffold-overlay", json={"open_pr": False})
    assert scaf_resp.status_code == 200
    assert "vibefab_role: refinement" in scaf_resp.json()["content"]

    runtime.close()


def test_refinement_store_persistence_roundtrip(tmp_path: Path) -> None:
    store = RefinementStore(tmp_path / "refine.sqlite")
    cfg = FactoryConfig(target_repo="owner/repo", state_dir=tmp_path)
    gh = InMemoryGitHubControlPlane("owner/repo")
    engine = RefinementEngine(config=cfg, store=store, github_provider=lambda: gh, demo_mode=True)
    sess = engine.create_session(title="Persist Me", raw_input="Details")
    loaded = store.get_session(sess.id)
    assert loaded is not None
    assert loaded.title == "Persist Me"
    assert store.delete_session(sess.id) is True
    assert store.get_session(sess.id) is None


def test_antigravity_stream_json_nested_events_and_interrupted_error(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    import io
    import json

    import pytest

    from vibefab.frontier.antigravity import _summarize_stream_event
    from vibefab.frontier.base import FrontierProviderError

    # 1. Nested agy 1.6+ stream events summarize into live tool & status telemetry
    init_sum = _summarize_stream_event(
        {"event": "init", "conversation_id": "conv-1", "init": {"model": "gemini-4-neon"}}
    )
    assert init_sum is not None
    assert "gemini-4-neon" in init_sum["label"]

    tool_active = _summarize_stream_event(
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "state": "ACTIVE",
                "tool_name": "run_command",
                "tool_info": {"name": "run_command", "parameters": {"CommandLine": "ls -la"}},
            },
        }
    )
    assert tool_active is not None
    assert tool_active["kind"] == "tool"
    assert tool_active["status"] == "running"
    assert "ls -la" in tool_active["label"]

    tool_done = _summarize_stream_event(
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "state": "DONE",
                "tool_name": "view_file",
                "duration_seconds": 0.4,
                "tool_info": {
                    "name": "view_file",
                    "parameters": {"AbsolutePath": "/repo/crates/veil-storage/src/lib.rs"},
                },
            },
        }
    )
    assert tool_done is not None
    assert tool_done["status"] == "ok"
    assert "view_file" in tool_done["label"]

    # 2. Successful nested `result` event extracts structured_output, conversation_id, and usage
    success_lines = [
        json.dumps({"event": "init", "conversation_id": "conv-ok", "init": {"model": "gemini-4-neon"}})
        + "\n",
        json.dumps(
            {
                "event": "step_update",
                "step_update": {
                    "conversation_id": "conv-ok",
                    "step_type": "tool",
                    "state": "DONE",
                    "tool_name": "list_dir",
                    "tool_info": {"parameters": {"DirectoryPath": "."}},
                },
            }
        )
        + "\n",
        json.dumps(
            {
                "event": "result",
                "result": {
                    "conversation_id": "conv-ok",
                    "status": "SUCCESS",
                    "structured_output": {"candidate_modules": [], "summary": "grounded"},
                    "json_schema": {"type": "object", "title": "GroundingReport"},
                    "usage": {"input_tokens": 1200, "output_tokens": 300, "cache_read_tokens": 400},
                },
            }
        )
        + "\n",
    ]

    class _FakeProc:
        def __init__(self, lines: list[str], rc: int = 0) -> None:
            self.stdout = io.StringIO("".join(lines))
            self.stderr = io.StringIO("")
            self.returncode = rc
            self._done = False

        def poll(self) -> int | None:
            return self.returncode if self._done else None

        def wait(self) -> int:
            self._done = True
            return self.returncode

        def terminate(self) -> None:
            self._done = True

        def kill(self) -> None:
            self._done = True

    monkeypatch.setattr("shutil.which", lambda _b: "/usr/local/bin/agy")
    monkeypatch.setattr("subprocess.Popen", lambda *_a, **_k: _FakeProc(success_lines, 0))

    provider = AntigravityFrontierProvider({"stream_json": True})
    seen_events: list[dict[str, Any]] = []
    res = provider.run_turn(
        FrontierTurnRequest(
            prompt="Ground repo",
            worktree_path=tmp_path,
            required_keys=("candidate_modules",),
            stage="grounding",
        ),
        on_event=seen_events.append,
    )
    assert res.conversation_id == "conv-ok"
    assert res.payload == {"candidate_modules": [], "summary": "grounded"}
    assert res.usage.completion_tokens == 300
    assert any(e.get("tool") == "list_dir" for e in seen_events)

    # 3. Interrupted `result` raises a clean error (does NOT dump json_schema tail)
    interrupted_lines = [
        json.dumps(
            {
                "event": "result",
                "result": {
                    "conversation_id": "conv-int",
                    "json_schema": {"type": "object", "title": "GroundingReport"},
                    "usage": {"input_tokens": 5000, "output_tokens": 100},
                    "finished_reason": "interrupted",
                },
            }
        )
        + "\n",
    ]
    monkeypatch.setattr("subprocess.Popen", lambda *_a, **_k: _FakeProc(interrupted_lines, 0))
    with pytest.raises(FrontierProviderError) as exc_info:
        provider.run_turn(
            FrontierTurnRequest(
                prompt="Ground repo",
                worktree_path=tmp_path,
                required_keys=("candidate_modules",),
                stage="grounding",
            )
        )
    assert "interrupted" in str(exc_info.value).lower()
    assert "GroundingReport" not in str(exc_info.value)


def test_runtime_resolve_local_repo_syncs_managed_workspace_to_origin_main(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    import subprocess

    from vibefab.ui.runtime import FactoryRuntimeManager

    # Create a bare origin repo with commit 1, clone it into workspaces/owner_demo/repo,
    # then push commit 2 (adding AGENTS.md, .vibefab.yml, and vibefab_role overlay) to origin
    # while leaving the base clone checkout behind on commit 1.
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", "-b", "main", str(origin)], check=True, capture_output=True)

    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(origin), str(seed)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.email", "t@t.local"], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.name", "Test"], check=True)
    (seed / "README.md").write_text("# demo\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-m", "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed), "push", "-u", "origin", "main"], check=True, capture_output=True)

    # Use a relative state_dir (just like real factory.yml `.factory-state`) to ensure
    # `git -C <base_clone> worktree add` always resolves to an absolute path.
    monkeypatch.chdir(tmp_path)
    state_dir = Path(".factory-state")
    managed_clone = state_dir / "workspaces" / "owner_demo" / "repo"
    managed_clone.parent.mkdir(parents=True)
    subprocess.run(["git", "clone", str(origin), str(managed_clone)], check=True, capture_output=True)

    # Push commit 2 to origin while managed_clone stays behind on commit 1
    (seed / "AGENTS.md").write_text("# Agent Rules\nAlways test.\n", encoding="utf-8")
    (seed / ".vibefab.yml").write_text("stack: rust\n", encoding="utf-8")
    ov = seed / ".agents" / "skills" / "demo-refine" / "SKILL.md"
    ov.parent.mkdir(parents=True)
    ov.write_text("---\nname: demo-refine\nvibefab_role: refinement\n---\n# Rules\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-m", "add agents and overlay"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed), "push", "origin", "main"], check=True, capture_output=True)

    cfg = FactoryConfig(target_repo="owner/demo", default_branch="main", state_dir=state_dir)
    gh = InMemoryGitHubControlPlane("owner/demo")
    runtime = FactoryRuntimeManager(config=cfg, github=gh, demo_mode=False)
    try:
        resolved = runtime._resolve_local_repo_path("owner/demo")
        assert resolved is not None
        assert resolved.is_absolute()
        assert not (managed_clone / ".factory-state").exists()
        assert (resolved / "AGENTS.md").is_file()
        assert (resolved / ".vibefab.yml").is_file()

        ctx_payload = runtime.get_refinement_context()
        assert ctx_payload["local_repo_found"] is True
        assert ctx_payload["detected_stack"] == "rust"
        assert ctx_payload["factory_yml_found"] is True
        assert "AGENTS.md" in ctx_payload["agent_files"]
        assert ctx_payload["overlay_skill"] is not None
        assert ctx_payload["overlay_skill"]["name"] == "demo-refine"
    finally:
        runtime.close()


def test_publish_existing_issue_single_story_updates_in_place_and_clears_blocked(
    tmp_path: Path,
) -> None:
    from vibefab.refinement.models import DraftEpic, DraftStory, RefinementDraft, RefinementSession
    from vibefab.refinement.publisher import build_publish_plan, publish_refinement_session

    gh = InMemoryGitHubControlPlane("owner/demo")
    src = gh.create_issue(
        title="[Story] Old Under-Specified Driver",
        body="needs detail",
        labels=["story", "area:storage", "status:needs-human", "priority:P1"],
    )
    assert src.number == 1

    session = RefinementSession(
        id="refine-inplace",
        repo_full_name="owner/demo",
        mode="existing_issue",
        source_issue_number=src.number,
        title="Refine Issue #1",
        draft=RefinementDraft(
            epic=DraftEpic(create_epic=False, title="", summary=""),
            stories=[
                DraftStory(
                    key="S1",
                    title="[Story] Google Drive Blind Storage Driver",
                    priority="P1",
                    labels=["area:storage", "phase-1"],
                    problem_goal="Refined driver spec.",
                    acceptance_criteria=["Driver implements StorageBackend"],
                    verification_commands=["cargo test -p veil-storage"],
                )
            ],
        ),
    )

    plan = build_publish_plan(session, queue_label="status:ready")
    assert any(m.kind == "update_story" for m in plan.mutations)
    assert not any(m.kind == "create_story" for m in plan.mutations)

    result = publish_refinement_session(session, gh, queue_label="status:ready")
    assert result.updated_source_issue == src.number
    assert result.superseded_source_issue is None
    assert len(result.story_issues) == 1
    assert result.story_issues[0].number == src.number

    # No duplicate issue was created; original issue was updated in place & moved to status:ready
    all_issues = gh.list_issues(state="all")
    assert len(all_issues) == 1
    refreshed = gh.get_issue(src.number)
    assert refreshed.state == "open"
    assert refreshed.title == "[Story] Google Drive Blind Storage Driver"
    assert "Refined driver spec." in refreshed.body
    assert "status:ready" in refreshed.labels
    assert "status:needs-human" not in refreshed.labels
    assert any("refined this issue in place" in c.body.lower() for c in refreshed.comments)


def test_publish_existing_issue_multi_story_split_closes_and_supersedes_source(
    tmp_path: Path,
) -> None:
    from vibefab.refinement.models import DraftEpic, DraftStory, RefinementDraft, RefinementSession
    from vibefab.refinement.publisher import build_publish_plan, publish_refinement_session

    gh = InMemoryGitHubControlPlane("owner/demo")
    src = gh.create_issue(
        title="[Story] Giant Unscoped Feature",
        body="too big",
        labels=["story", "area:storage", "status:blocked", "priority:P1"],
    )

    session = RefinementSession(
        id="refine-split",
        repo_full_name="owner/demo",
        mode="existing_issue",
        source_issue_number=src.number,
        title="Split Issue #1",
        draft=RefinementDraft(
            epic=DraftEpic(create_epic=False, title="", summary=""),
            stories=[
                DraftStory(
                    key="S1",
                    title="[Story] Part 1 Core Types",
                    priority="P1",
                    labels=["area:storage"],
                    depends_on_issues=[src.number],  # should be stripped so child never deadlocks on parent
                    problem_goal="Part 1.",
                    acceptance_criteria=["Core types compile"],
                    verification_commands=["cargo test"],
                ),
                DraftStory(
                    key="S2",
                    title="[Story] Part 2 HTTP Driver",
                    priority="P1",
                    labels=["area:storage"],
                    depends_on_keys=["S1"],
                    problem_goal="Part 2.",
                    acceptance_criteria=["Driver passes conformance"],
                    verification_commands=["cargo test"],
                ),
            ],
        ),
    )

    plan = build_publish_plan(session, queue_label="status:ready")
    assert sum(1 for m in plan.mutations if m.kind == "create_story") == 2
    assert any(m.kind == "supersede_source_issue" for m in plan.mutations)

    result = publish_refinement_session(session, gh, queue_label="status:ready")
    assert result.updated_source_issue is None
    assert result.superseded_source_issue == src.number
    assert [r.number for r in result.story_issues] == [2, 3]

    # Original issue is closed, status:blocked stripped, and replacement links commented
    old = gh.get_issue(src.number)
    assert old.state == "closed"
    assert not any(lbl.startswith("status:") for lbl in old.labels)
    assert any("#2" in c.body and "#3" in c.body for c in old.comments)

    # First child did not deadlock on superseded parent #1
    s1 = gh.get_issue(2)
    assert "depends_on: [#1]" not in s1.body
    s2 = gh.get_issue(3)
    assert "depends_on: [#2]" in s2.body


def test_publish_existing_issue_split_rewires_downstream_dependents(tmp_path: Path) -> None:
    from vibefab.issue_parser import parse_issue_metadata
    from vibefab.refinement.models import DraftEpic, DraftStory, RefinementDraft, RefinementSession
    from vibefab.refinement.publisher import publish_refinement_session

    gh = InMemoryGitHubControlPlane("owner/demo")
    src = gh.create_issue(
        number=63,
        title="[Story] Google Drive Monolith",
        body="too big",
        labels=["story", "area:storage", "status:needs-human", "priority:P1"],
    )
    downstream = gh.create_issue(
        number=65,
        title="[Story] Downstream Consumer",
        body="<!-- vibefab-meta\ndepends_on: [#63]\n-->\n\nDepends on: #63\n",
        labels=["story", "status:ready", "priority:P1"],
    )

    session = RefinementSession(
        id="refine-rewire",
        repo_full_name="owner/demo",
        mode="existing_issue",
        source_issue_number=src.number,
        title="Split Issue #63",
        draft=RefinementDraft(
            epic=DraftEpic(create_epic=False, title="", summary=""),
            stories=[
                DraftStory(
                    key="S1",
                    title="[Story] Google Drive JSON & Config",
                    priority="P1",
                    labels=["area:storage"],
                    problem_goal="Zero-dep JSON & config.",
                    acceptance_criteria=["Unit tests pass"],
                    verification_commands=["cargo test"],
                ),
                DraftStory(
                    key="S2",
                    title="[Story] Google Drive Backend & Conformance",
                    priority="P1",
                    labels=["area:storage"],
                    depends_on_keys=["S1"],
                    problem_goal="Backend and tests.",
                    acceptance_criteria=["Conformance tests pass"],
                    verification_commands=["cargo test"],
                ),
            ],
        ),
    )

    result = publish_refinement_session(session, gh, queue_label="status:ready")
    assert result.superseded_source_issue == 63
    assert result.rewired_dependents == [65]
    terminal_num = result.story_issues[-1].number

    refreshed_downstream = gh.get_issue(downstream.number)
    assert parse_issue_metadata(refreshed_downstream).depends_on == [terminal_num]
    assert f"Depends on: #{terminal_num}" in refreshed_downstream.body
    old = gh.get_issue(63)
    assert old.state == "closed"
    assert f"#{terminal_num}" in old.comments[-1].body


def test_refinement_existing_issue_injects_prior_failed_run_history_into_prompts(
    tmp_path: Path,
) -> None:
    from vibefab.audit import AuditStore
    from vibefab.frontier.base import FrontierProvider, FrontierProviderRegistry, FrontierTurnResult
    from vibefab.models import RoleName, RunSummary, StatusLabel, TokenUsage

    audit = AuditStore(db_path=tmp_path / "audit.sqlite", artifacts_dir=tmp_path / "runs")
    run_id = "issue-63-failed-1"
    audit.start_run(
        run_id=run_id,
        issue_number=63,
        issue_title="[Story] Google Drive Driver",
        is_rework=False,
        branch_name="vibefab/issue-63",
        target_repo="owner/demo",
    )
    audit.record_role_event(
        run_id=run_id,
        role=RoleName.QA_TESTER,
        model="openai/qwen4:latest",
        iteration=4,
        decision="fail",
        usage=TokenUsage(prompt_tokens=15000, cached_tokens=5000, completion_tokens=500),
        transcript=[],
        structured_output={
            "decision": "fail",
            "summary": "Missing tests/conformance_google_drive.rs; 0 of 10 conformance tests exist.",
            "failures": ["AC #2 unmet: conformance_google_drive.rs does not exist."],
        },
    )
    audit.finish_run(
        RunSummary(
            run_id=run_id,
            target_repo="owner/demo",
            issue_number=63,
            issue_title="[Story] Google Drive Driver",
            branch_name="vibefab/issue-63",
            is_rework=False,
            final_status=StatusLabel.NEEDS_HUMAN,
            rework_cycles=3,
            reason="Token cap exceeded: 2000089 uncached tokens (9479074 total) > 2000000",
            usage=TokenUsage(prompt_tokens=9361123, cached_tokens=7478985, completion_tokens=117951),
        )
    )

    seen_prompts: dict[str, str] = {}

    class _RecordingFrontier(FrontierProvider):
        name = "recording"
        default_model = "rec-model"

        def is_available(self) -> tuple[bool, str]:
            return True, "ok"

        def run_turn(self, request: FrontierTurnRequest, **_kwargs: Any) -> FrontierTurnResult:
            seen_prompts[request.stage] = request.prompt
            if request.stage == "grounding":
                payload: dict[str, Any] = {
                    "detected_stack": "rust",
                    "candidate_modules": [{"path": "crates/veil-storage/src/lib.rs"}],
                    "summary": "Grounded.",
                }
            elif request.stage == "clarifying":
                payload = {"needs_human_input": False, "decision_cards": [], "inline_technical_decisions": []}
            elif request.stage == "slicing":
                payload = {
                    "epic": {"create_epic": False, "title": "", "summary": ""},
                    "stories": [
                        {
                            "key": "S1",
                            "title": "[Story] Part 1 JSON",
                            "priority": "P1",
                            "labels": ["story"],
                            "target_modules": ["crates/veil-storage/src/lib.rs"],
                            "acceptance_criteria": ["Parses JSON"],
                            "verification_commands": ["cargo test"],
                        }
                    ],
                }
            else:
                payload = {"overall_passed": False, "stories": [], "summary": "Gate 1 fail"}
            return FrontierTurnResult(
                provider=self.name, model="rec-model", effort="high", payload=payload
            )

    reg = FrontierProviderRegistry()
    reg.register("recording", _RecordingFrontier)

    gh = InMemoryGitHubControlPlane("owner/demo")
    gh.create_issue(
        number=63,
        title="[Story] Google Drive Driver",
        body="Build Drive driver",
        labels=["story", "status:needs-human"],
    )
    cfg = FactoryConfig(target_repo="owner/demo", state_dir=tmp_path)
    cfg.refinement.provider = "recording"
    cfg.refinement.model = "rec-model"
    cfg.refinement.grounding_mode = "frontier"
    store = RefinementStore(db_path=tmp_path / "audit.sqlite")
    engine = RefinementEngine(
        config=cfg,
        store=store,
        github_provider=lambda: gh,
        audit_store=audit,
        registry=reg,
        demo_mode=False,
    )
    sess = engine.create_session(
        title="Refine Issue #63",
        raw_input="Build Drive driver",
        mode="existing_issue",
        source_issue_number=63,
        grill_enabled=False,
    )
    engine.run_grounding(sess.id)
    engine.run_clarify(sess.id)
    engine.run_slice(sess.id)
    engine.run_dor_audit(sess.id)

    for stage in ("grounding", "clarifying", "slicing", "dor_audit"):
        prompt = seen_prompts[stage]
        assert "Prior Autonomous Execution Failure History (Issue #63)" in prompt
        assert "Token cap exceeded: 2000089 uncached tokens" in prompt
        assert "conformance_google_drive.rs" in prompt
        assert "PRIOR-FAILURE REFINEMENT GUIDANCE" in prompt
        assert "Multi-Step Local" in prompt


def test_sync_refinement_stage_broadcasts_running_state(tmp_path: Path) -> None:
    cfg = FactoryConfig(
        target_repo="zmad5306/VeilAITest",
        state_dir=tmp_path / ".factory-state",
    )
    gh = InMemoryGitHubControlPlane("zmad5306/VeilAITest")
    audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    runtime = FactoryRuntimeManager(config=cfg, github=gh, audit=audit, demo_mode=True)

    events: list[dict[str, object]] = []
    orig_broadcast = runtime.broadcast

    def _capture(ev: dict[str, object]) -> None:
        events.append(ev)
        orig_broadcast(ev)

    runtime.broadcast = _capture  # type: ignore[method-assign]
    try:
        sess = runtime.create_refinement_session(
            {"title": "Broadcast Test", "raw_input": "Details", "mode": "idea"}
        )
        events.clear()
        runtime.run_refinement_ground(sess["id"], async_run=False)
        session_events = [e for e in events if e.get("type") == "refinement_session_updated"]
        assert len(session_events) >= 2
        assert session_events[0]["active_stage_running"] == "grounding"
        assert session_events[-1]["active_stage_running"] is None
        assert session_events[-1]["stage"] == "grounding"
    finally:
        runtime.close()


def test_grill_me_skill_loading_discovery_and_prompt_composition(tmp_path: Path) -> None:
    from vibefab.frontier import discover_grill_me_skill

    for alias in ("vibefab-grill-me", "factory-grill-me", "grill-me"):
        core = load_bundled_core_skill(alias)
        assert core is not None, f"Missing core skill for alias {alias}"
        assert core.name == "vibefab-grill-me"
        assert "design tree" in core.instructions.lower()

    repo = _make_sample_repo(tmp_path)
    custom_dir = repo / ".agents" / "skills" / "grill-me"
    custom_dir.mkdir(parents=True)
    (custom_dir / "SKILL.md").write_text(
        "---\nname: grill-me\ndescription: Custom repo grill skill\n---\n"
        "Always interrogate rollback strategy before finalizing.\n",
        encoding="utf-8",
    )

    found = discover_grill_me_skill(repo, include_user_home=False)
    assert found is not None
    assert found.name == "grill-me"
    assert found.source == "repo_grill_me"

    ctx = build_repo_refinement_context(repo)
    prompt, label = compose_refinement_prompt(
        core_skill_name="vibefab-grill-me",
        repo_context=ctx,
        task_body="## Task\nGrill new feature.",
        json_schema={"type": "object"},
    )
    assert "vibefab-grill-me+grill-me" in label
    assert "Always interrogate rollback strategy" in prompt
    assert "Control Plane Ownership" in prompt


def test_grill_me_mode_defaults_wrap_up_and_non_idea_arch_refiner(tmp_path: Path) -> None:
    cfg = FactoryConfig(
        target_repo="owner/demo",
        state_dir=tmp_path / ".factory-state",
    )
    store = RefinementStore(db_path=cfg.audit_db_path)
    gh = InMemoryGitHubControlPlane("owner/demo")
    engine = RefinementEngine(
        config=cfg,
        store=store,
        github_provider=lambda: gh,
        demo_mode=True,
    )

    # Brand new feature (`idea`) automatically enables Grill Me
    idea_sess = engine.create_session(title="Live Collaboration Mode", raw_input="Add multi-cursor editing", mode="idea")
    assert idea_sess.grill_enabled is True
    idea_sess = engine.run_grounding(idea_sess.id)
    idea_sess = engine.run_clarify(idea_sess.id)
    assert idea_sess.refinement is not None
    assert idea_sess.refinement.grill is not None
    assert idea_sess.refinement.grill.active is True
    assert idea_sess.refinement.grill.completed is False
    assert idea_sess.refinement.grill.current_question is not None

    # Early wrap-up locks current answer and marks interview complete
    wrapped = engine.answer_grill_question(
        idea_sess.id,
        selected_option_id=idea_sess.refinement.grill.current_question.options[0].id,
        custom_answer="Start with opt-in workspace toggle",
        finish_early=True,
    )
    assert wrapped.refinement is not None
    assert wrapped.refinement.grill is not None
    assert wrapped.refinement.grill.completed is True
    assert wrapped.refinement.grill.wrapped_up_early is True
    assert len(wrapped.refinement.grill.exchanges) == 1
    assert len(wrapped.refinement.decision_cards) == 1
    assert "opt-in workspace toggle" in wrapped.refinement.grill.exchanges[0].answer_summary

    # Follow-up probe re-opens completed interview cleanly
    reopened = engine.answer_grill_question(
        idea_sess.id,
        custom_answer="Offline conflict resolution",
        finish_early=False,
    )
    assert reopened.refinement is not None and reopened.refinement.grill is not None
    assert reopened.refinement.grill.completed is False
    assert reopened.refinement.grill.current_question is not None
    assert "Offline conflict resolution" in reopened.refinement.grill.current_question.question

    # Non-idea modes default to single-shot vibefab-arch-refiner (grill_enabled=False)
    for other_mode in ("bug", "security", "existing_issue", "refactor"):
        s = engine.create_session(title=f"Handle {other_mode}", raw_input="details", mode=other_mode)  # type: ignore[arg-type]
        assert s.grill_enabled is False
    bug_sess = engine.create_session(title="Fix crash on null", raw_input="stacktrace", mode="bug")
    bug_sess = engine.run_grounding(bug_sess.id)
    bug_sess = engine.run_clarify(bug_sess.id)
    assert bug_sess.refinement is not None
    assert bug_sess.refinement.grill is None
    assert len(bug_sess.refinement.decision_cards) >= 1


def test_grill_me_live_provider_invokes_grill_skill_and_feeds_slice(tmp_path: Path) -> None:
    from vibefab.frontier import FrontierProvider, FrontierProviderRegistry, FrontierTurnResult
    from vibefab.models import TokenUsage

    repo = _make_sample_repo(tmp_path)
    recorded_requests: list[FrontierTurnRequest] = []

    class _StubGrillProvider(FrontierProvider):
        name = "stub"
        default_model = "stub-model"

        def is_available(self) -> tuple[bool, str]:
            return True, "stub"

        def run_turn(
            self,
            request: FrontierTurnRequest,
            *,
            on_event: Any = None,
            cancel_event: Any = None,
        ) -> FrontierTurnResult:
            recorded_requests.append(request)
            if request.stage == "grounding":
                payload: dict[str, Any] = {
                    "detected_stack": "rust",
                    "candidate_modules": [{"path": "crates/veil-server/src/http.rs", "role": "HTTP"}],
                    "summary": "Grounded.",
                }
            elif request.stage == "clarifying" and "Interview Transcript So Far" not in request.prompt:
                payload = {
                    "interview_complete": False,
                    "current_branch": "Retention Policy",
                    "codebase_context": "Checked crates/veil-server/src/http.rs.",
                    "current_question": {
                        "id": "q-retention",
                        "title": "Audit Log Retention Window",
                        "category": "Retention Policy",
                        "question": "How long should audit events be retained before pruning?",
                        "why_it_matters": "Controls table partitioning and migration schema.",
                        "options": [
                            {
                                "id": "90-days",
                                "label": "90 days with background pruning",
                                "pros": ["Bounded disk growth"],
                                "cons": ["Needs scheduled job"],
                                "recommended": True,
                            },
                            {
                                "id": "forever",
                                "label": "Retain indefinitely",
                                "pros": ["Zero pruning complexity"],
                                "cons": ["Unbounded storage"],
                                "recommended": False,
                            },
                        ],
                    },
                    "resolved_branches": [],
                    "remaining_branches": ["Access Control"],
                }
            elif request.stage == "clarifying":
                payload = {
                    "interview_complete": True,
                    "current_branch": "",
                    "current_question": None,
                    "resolved_branches": ["Retention Policy", "Access Control"],
                    "remaining_branches": [],
                    "shared_understanding_summary": "Retain audit logs 90 days with admin-only export.",
                    "inline_technical_decisions": ["Prune job uses bounded batch delete."],
                }
            else:
                payload = {
                    "epic": {"create_epic": True, "title": "[Epic] Audit Export", "summary": "Export"},
                    "stories": [
                        {
                            "key": "S1",
                            "title": "[Story] Audit retention migration",
                            "target_modules": ["crates/veil-server/src/http.rs"],
                            "contract_spec": "GET /v1/audit -> 200",
                            "non_goals": ["UI"],
                            "frozen_boundaries": ["deny.toml"],
                            "adversarial_edge_cases": ["A", "B", "C"],
                            "acceptance_criteria": ["Passes tests"],
                            "verification_commands": ["cargo test --workspace"],
                        }
                    ],
                }
            return FrontierTurnResult(
                provider="stub",
                model="stub-model",
                effort="high",
                payload=payload,
                conversation_id="conv-grill-1",
                usage=TokenUsage(prompt_tokens=100, completion_tokens=50),
                skill_used=request.skill_name,
            )

    reg = FrontierProviderRegistry()
    reg.register("stub", _StubGrillProvider)
    cfg = FactoryConfig(
        target_repo="owner/demo",
        state_dir=tmp_path / ".factory-state",
    )
    cfg.refinement.provider = "stub"
    store = RefinementStore(db_path=cfg.audit_db_path)
    gh = InMemoryGitHubControlPlane("owner/demo")
    engine = RefinementEngine(
        config=cfg,
        store=store,
        github_provider=lambda: gh,
        repo_path_resolver=lambda _: repo,
        registry=reg,
        demo_mode=False,
    )

    sess = engine.create_session(title="Audit Export", raw_input="Export audit logs", mode="idea")
    assert sess.grill_enabled is True
    sess = engine.run_grounding(sess.id)
    sess = engine.run_clarify(sess.id)
    assert sess.refinement is not None and sess.refinement.grill is not None
    assert sess.refinement.grill.completed is False
    assert sess.refinement.grill.current_question is not None
    assert sess.refinement.grill.current_question.id == "q-retention"

    sess = engine.answer_grill_question(sess.id, selected_option_id="90-days", custom_answer="Admin-only export")
    assert sess.refinement is not None and sess.refinement.grill is not None
    assert sess.refinement.grill.completed is True
    assert "90 days" in sess.refinement.grill.shared_understanding_summary

    sess = engine.run_slice(sess.id)
    assert sess.draft is not None and len(sess.draft.stories) == 1

    clarify_reqs = [r for r in recorded_requests if r.stage == "clarifying"]
    assert len(clarify_reqs) == 2
    assert clarify_reqs[0].skill_name.startswith("vibefab-grill-me")
    assert clarify_reqs[1].session_id == "conv-grill-1"
    assert "Admin-only export" in clarify_reqs[1].prompt

    slice_req = next(r for r in recorded_requests if r.stage == "slicing")
    assert "Grill Me Shared Understanding & Locked Q&A Transcript" in slice_req.prompt
    assert "Retain audit logs 90 days with admin-only export." in slice_req.prompt


def test_refinement_store_migrates_legacy_db_missing_grill_enabled(tmp_path: Path) -> None:
    import sqlite3

    db_path = tmp_path / "legacy.db"
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """
            CREATE TABLE refinement_sessions (
                id TEXT PRIMARY KEY,
                repo_full_name TEXT NOT NULL,
                base_branch TEXT NOT NULL DEFAULT 'main',
                base_sha TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                mode TEXT NOT NULL DEFAULT 'idea',
                raw_input TEXT NOT NULL DEFAULT '',
                source_issue_number INTEGER,
                adr_policy TEXT NOT NULL DEFAULT 'auto',
                sanitization_enabled INTEGER NOT NULL DEFAULT 0,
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
                publish_result_json TEXT,
                activities_json TEXT NOT NULL DEFAULT '[]',
                total_usage_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            INSERT INTO refinement_sessions (id, repo_full_name, title, created_at, updated_at)
            VALUES ('legacy-1', 'owner/demo', 'Legacy Session', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
            """
        )

    store = RefinementStore(db_path=db_path)
    loaded = store.get_session("legacy-1")
    assert loaded is not None
    assert loaded.grill_enabled is False
    loaded.grill_enabled = True
    store.save_session(loaded)
    reloaded = store.get_session("legacy-1")
    assert reloaded is not None
    assert reloaded.grill_enabled is True


def test_concurrent_refinement_sessions_isolate_stage_status_and_events(tmp_path: Path) -> None:
    import threading

    import pytest

    from vibefab.audit import AuditStore
    from vibefab.config import FactoryConfig
    from vibefab.ui.demo import InMemoryGitHubControlPlane
    from vibefab.ui.runtime import FactoryRuntimeManager

    cfg = FactoryConfig(
        target_repo="zmad5306/VeilAITest",
        state_dir=tmp_path / ".factory-state",
    )
    gh = InMemoryGitHubControlPlane("zmad5306/VeilAITest")
    audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    runtime = FactoryRuntimeManager(config=cfg, github=gh, audit=audit, demo_mode=True)

    events: list[dict[str, object]] = []
    events_lock = threading.Lock()
    orig_broadcast = runtime.broadcast

    def _capture(ev: dict[str, object]) -> None:
        with events_lock:
            events.append(ev)
        orig_broadcast(ev)

    runtime.broadcast = _capture  # type: ignore[method-assign]

    sess_a_entered = threading.Event()
    release_sess_a = threading.Event()
    orig_load_ctx = runtime.refinement_engine._load_repo_context

    def _gated_load_ctx(session, *, touched_subdirs=None):  # type: ignore[no-untyped-def]
        if session.source_issue_number == 101:
            sess_a_entered.set()
            assert release_sess_a.wait(timeout=5.0)
        return orig_load_ctx(session, touched_subdirs=touched_subdirs)

    runtime.refinement_engine._load_repo_context = _gated_load_ctx  # type: ignore[method-assign]

    try:
        sess_a = runtime.create_refinement_session(
            {
                "title": "Refine Issue #101",
                "raw_input": "Re-refine issue 101",
                "mode": "existing_issue",
                "source_issue_number": 101,
            }
        )
        sess_b = runtime.create_refinement_session(
            {
                "title": "Refine Issue #102",
                "raw_input": "Re-refine issue 102",
                "mode": "existing_issue",
                "source_issue_number": 102,
            }
        )
        with events_lock:
            events.clear()

        result_a: dict[str, object] = {}
        err_a: list[BaseException] = []

        def _run_a() -> None:
            try:
                result_a.update(runtime.run_refinement_ground(sess_a["id"], async_run=False))
            except BaseException as exc:  # noqa: BLE001
                err_a.append(exc)

        t_a = threading.Thread(target=_run_a, daemon=True)
        t_a.start()
        assert sess_a_entered.wait(timeout=5.0)

        # Same-session concurrent stage must fail fast without overwriting running stage
        with pytest.raises(RuntimeError, match="already running"):
            runtime.run_refinement_clarify(sess_a["id"], async_run=False)

        # Different session must run independently while Session A is still in-flight
        res_b = runtime.run_refinement_ground(sess_b["id"], async_run=False)
        assert res_b["id"] == sess_b["id"]
        assert res_b["stage"] == "grounding"
        assert res_b["active_stage_running"] is None

        # Session A must STILL be marked running grounding in persistence
        mid_a = runtime.get_refinement_session(sess_a["id"])
        assert mid_a["active_stage_running"] == "grounding"

        release_sess_a.set()
        t_a.join(timeout=5.0)
        assert not err_a
        assert result_a["id"] == sess_a["id"]
        assert result_a["stage"] == "grounding"
        assert result_a["active_stage_running"] is None

        with events_lock:
            a_updates = [
                e
                for e in events
                if e.get("type") == "refinement_session_updated" and e.get("session_id") == sess_a["id"]
            ]
            b_updates = [
                e
                for e in events
                if e.get("type") == "refinement_session_updated" and e.get("session_id") == sess_b["id"]
            ]
        # Session A never received a bogus "clarifying" running preview
        assert [e["active_stage_running"] for e in a_updates] == ["grounding", None]
        assert [e["active_stage_running"] for e in b_updates] == ["grounding", None]
    finally:
        release_sess_a.set()
        runtime.close()


def test_publish_session_broadcasts_publishing_stage_and_clears_on_complete(tmp_path: Path) -> None:
    from vibefab.audit import AuditStore
    from vibefab.config import FactoryConfig
    from vibefab.ui.demo import InMemoryGitHubControlPlane
    from vibefab.ui.runtime import FactoryRuntimeManager

    cfg = FactoryConfig(
        target_repo="zmad5306/VeilAITest",
        state_dir=tmp_path / ".factory-state",
    )
    gh = InMemoryGitHubControlPlane("zmad5306/VeilAITest")
    audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    runtime = FactoryRuntimeManager(config=cfg, github=gh, audit=audit, demo_mode=True)

    events: list[dict[str, object]] = []
    orig_broadcast = runtime.broadcast

    def _capture(ev: dict[str, object]) -> None:
        events.append(ev)
        orig_broadcast(ev)

    runtime.broadcast = _capture  # type: ignore[method-assign]
    try:
        sess = runtime.create_refinement_session(
            {"title": "Publish Stage Test", "raw_input": "Details", "mode": "bug", "grill_enabled": False}
        )
        sid = sess["id"]
        runtime.run_refinement_ground(sid, async_run=False)
        runtime.run_refinement_clarify(sid, async_run=False)
        runtime.run_refinement_slice(sid, async_run=False)
        runtime.run_refinement_dor_audit(sid, async_run=False)
        events.clear()

        published = runtime.publish_refinement_session(sid, queue_label="status:backlog", dry_run=False)
        assert published["session"]["stage"] == "published"
        assert published["session"]["active_stage_running"] is None

        pub_updates = [
            e
            for e in events
            if e.get("type") == "refinement_session_updated" and e.get("session_id") == sid
        ]
        assert [e["active_stage_running"] for e in pub_updates] == ["publishing", None]
    finally:
        runtime.close()


def _make_seeded_live_engine(
    tmp_path: Path,
    provider_cls: type[Any],
) -> tuple[RefinementEngine, Any]:
    from vibefab.frontier.base import FrontierProviderRegistry
    from vibefab.refinement.models import (
        CandidateModule,
        DecisionCard,
        DecisionOption,
        DoRAuditReport,
        DoRGateResult,
        FrozenBoundaryItem,
        GroundingReport,
        OpenPRCollision,
        RefinementPlan,
        SequenceCounter,
        StoryDoRReport,
    )

    repo = _make_sample_repo(tmp_path)
    reg = FrontierProviderRegistry()
    reg.register("stub", provider_cls)
    cfg = FactoryConfig(target_repo="owner/demo", state_dir=tmp_path / ".factory-state")
    cfg.refinement.provider = "stub"
    cfg.refinement.model = "stub-model"
    store = RefinementStore(db_path=cfg.audit_db_path)
    gh = InMemoryGitHubControlPlane("owner/demo")
    engine = RefinementEngine(
        config=cfg,
        store=store,
        github_provider=lambda: gh,
        repo_path_resolver=lambda _: repo,
        registry=reg,
        demo_mode=False,
    )
    sess = engine.create_session(
        title="Epoch Rotation Engine",
        raw_input="Implement fail-closed WKEK epoch rotation with 409 CONFLICT_STALE_STATE recovery.",
        mode="idea",
        grill_enabled=False,
    )
    sess.grounding = GroundingReport(
        base_sha="deadbeef",
        detected_stack="rust",
        candidate_modules=[
            CandidateModule(path="crates/veil-server/src/http.rs", role="HTTP router"),
        ],
        sequence_counters=[
            SequenceCounter(
                name="sql_migrations",
                current_max="0014",
                next_available="0015",
                location="crates/veil-server/migrations/",
            )
        ],
        open_pr_collisions=[
            OpenPRCollision(
                pr_number=145,
                issue_number=140,
                pr_title="Add health route",
                severity="soft",
                overlapping_paths=["crates/veil-server/src/http.rs"],
                recommendation="Note rebase point.",
            )
        ],
        frozen_boundaries=[
            FrozenBoundaryItem(path="deny.toml", source=".factory.yml", reason="Dependency policy"),
            FrozenBoundaryItem(path="scripts/audit-unsafe.sh", source=".factory.yml", reason="Unsafe gate"),
        ],
        verification_commands={
            "lint": "cargo fmt --all -- --check && cargo clippy --workspace -- -D warnings",
            "test": "cargo test --workspace",
        },
        summary="Grounded against sample rust workspace.",
    )
    sess.refinement = RefinementPlan(
        needs_human_input=False,
        decision_cards=[
            DecisionCard(
                id="conflict-code",
                title="Stale Epoch Error Semantics",
                category="API Contract",
                question="What status code should stale epoch commits return?",
                options=[
                    DecisionOption(
                        id="http-409",
                        label="Return HTTP 409 CONFLICT_STALE_STATE with current_epoch",
                        recommended=True,
                    ),
                    DecisionOption(id="http-412", label="Return HTTP 412", recommended=False),
                ],
                selected_option_id="http-409",
                custom_answer="Always include retry_after_ms=0 in payload",
            )
        ],
        inline_technical_decisions=[
            "Zero .await while unwrapped cryptographic keys are live.",
            "Lock parent workspace row FOR UPDATE before child epoch rows.",
        ],
    )
    sess.adr_mode_selected = "adr_pr_first"
    sess.draft = RefinementDraft(
        epic=DraftEpic(
            create_epic=True,
            title="[Epic] Epoch Rotation Engine",
            summary="Coordinate epoch rotation safely across server and client.",
            milestone="Phase 2",
            labels=["epic", "phase-2"],
            adr_reference="docs/adr/ADR-0019-epoch.md",
        ),
        stories=[
            DraftStory(
                key="S1",
                title="[Story] Core Epoch Envelope Types",
                layer="Core",
                wave=1,
                depends_on_keys=[],
                priority="P0",
                labels=["story", "area:crypto"],
                problem_goal="Define epoch envelope types with redacted Debug.",
                target_modules=["crates/veil-server/src/http.rs"],
                contract_spec="EpochEnvelope { version: u16, epoch: u64 }",
                invariants=["Redacted Debug prints [REDACTED]"],
                non_goals=["HTTP routes (S2)"],
                frozen_boundaries=["deny.toml", "scripts/audit-unsafe.sh"],
                adversarial_edge_cases=[
                    "Epoch downgrade -> fail closed with EpochDowngrade",
                    "Truncated payload -> MalformedEnvelope",
                    "Oversized >64KB payload -> PayloadTooLarge",
                ],
                acceptance_criteria=[
                    "Unit tests verify encode/decode roundtrip",
                    "Negative tests assert downgrade, truncation, and oversized rejection",
                ],
                verification_commands=[
                    "cargo fmt --all -- --check && cargo clippy --workspace -- -D warnings",
                    "cargo test --workspace",
                ],
            ),
            DraftStory(
                key="S2",
                title="[Story] Server Epoch Rotation Endpoint",
                layer="Server",
                wave=2,
                depends_on_keys=["S1"],
                depends_on_issues=[138],
                reserved_sequence="mig 0015",
                priority="P1",
                labels=["story", "area:server"],
                problem_goal="Expose POST /v1/epoch/rotate returning 409 on stale epoch.",
                target_modules=["crates/veil-server/src/http.rs"],
                contract_spec="POST /v1/epoch/rotate -> 201 or 409 CONFLICT_STALE_STATE",
                invariants=["Lock workspace row FOR UPDATE first"],
                non_goals=["Client retry loop (S3)"],
                frozen_boundaries=["deny.toml", "scripts/audit-unsafe.sh"],
                adversarial_edge_cases=[
                    "Stale epoch -> 409 CONFLICT_STALE_STATE",
                    "Concurrent rotation race -> single 201 winner, loser 409",
                    "Non-admin caller -> 403 FORBIDDEN",
                ],
                acceptance_criteria=[
                    "Integration tests assert 201, 409, and 403 paths",
                    "Concurrency race test passes with zero SQL deadlocks",
                ],
                verification_commands=[
                    "cargo fmt --all -- --check && cargo clippy --workspace -- -D warnings",
                    "cargo test --workspace",
                ],
            ),
            DraftStory(
                key="S3",
                title="[Story] Client 409 Recovery Loop",
                layer="Client",
                wave=3,
                depends_on_keys=["S2"],
                priority="P1",
                labels=["story", "area:client"],
                problem_goal="Retry 409 CONFLICT_STALE_STATE up to 2 times.",
                target_modules=["crates/veil-server/src/http.rs"],
                contract_spec="Retry on 409 max 2 times; preserve staged blob on 408/429/5xx.",
                invariants=["Bounded retry cap of 2"],
                non_goals=["Server endpoints (S2)"],
                frozen_boundaries=["deny.toml", "scripts/audit-unsafe.sh"],
                adversarial_edge_cases=[
                    "Transient 503 -> preserves staged blob",
                ],
                acceptance_criteria=[
                    "Client recovery works well",
                ],
                verification_commands=[
                    "cargo fmt --all -- --check && cargo clippy --workspace -- -D warnings",
                    "cargo test --workspace",
                ],
            ),
        ],
    )
    # S1: all pass; S2: 1 advisory "warn" (0 fails); S3: Gate 6 & Gate 7 "fail"
    sess.dor_report = DoRAuditReport(
        overall_passed=False,
        failing_gate_count=2,
        warning_gate_count=1,
        stories=[
            StoryDoRReport(
                story_key="S1",
                passed=True,
                gates=[DoRGateResult(gate_id=i, status="pass") for i in range(1, 11)],
            ),
            StoryDoRReport(
                story_key="S2",
                passed=True,
                gates=[
                    DoRGateResult(
                        gate_id=i,
                        status="warn" if i == 4 else "pass",
                        evidence="Advisory path note on S2" if i == 4 else "ok",
                    )
                    for i in range(1, 11)
                ],
            ),
            StoryDoRReport(
                story_key="S3",
                passed=False,
                gates=[
                    DoRGateResult(
                        gate_id=i,
                        status="fail" if i in (6, 7) else "pass",
                        evidence=(
                            "Only 1 adversarial edge case (need >= 3)"
                            if i == 6
                            else ("Vague AC wording 'works well'" if i == 7 else "ok")
                        ),
                    )
                    for i in range(1, 11)
                ],
            ),
        ],
        summary="S3 failed gates 6 and 7; S2 has advisory warn on gate 4.",
        auditor_model="stub-model",
    )
    sess.frontier_conversation_id = "conv-prior-1"
    store.save_session(sess)
    return engine, sess


def test_auto_fix_dor_injects_grounded_context_targets_fail_only_and_preserves_passing_stories(
    tmp_path: Path,
) -> None:
    from vibefab.frontier.base import FrontierProvider, FrontierTurnResult
    from vibefab.models import TokenUsage

    recorded: list[FrontierTurnRequest] = []

    class _SurgicalStubProvider(FrontierProvider):
        name = "stub"
        default_model = "stub-model"

        def is_available(self) -> tuple[bool, str]:
            return True, "ok"

        def run_turn(self, request: FrontierTurnRequest, **_kwargs: Any) -> FrontierTurnResult:
            recorded.append(request)
            if request.stage == "auto_fix_dor":
                # Return ONLY S3 (intentionally dropping verification_commands/frozen_boundaries
                # to test metadata preservation, AND trying to sneak a mutated S1 which MUST be ignored).
                payload: dict[str, Any] = {
                    "patched_stories": [
                        {
                            "key": "S1",
                            "title": "[Story] CORRUPTED S1 THAT MUST BE IGNORED",
                            "target_modules": [],
                        },
                        {
                            "key": "S3",
                            "title": "[Story] Client 409 Recovery Loop",
                            "layer": "Client",
                            "wave": 3,
                            "depends_on_keys": [],  # accidentally dropped -> must be restored!
                            "priority": "P1",
                            "labels": ["story", "area:client"],
                            "problem_goal": "Retry 409 CONFLICT_STALE_STATE up to 2 times.",
                            "target_modules": ["crates/veil-server/src/http.rs"],
                            "contract_spec": "Retry on 409 max 2 times; preserve staged blob on 408/429/5xx.",
                            "invariants": ["Bounded retry cap of 2"],
                            "non_goals": ["Server endpoints (S2)"],
                            "frozen_boundaries": [],  # accidentally dropped -> must be restored!
                            "adversarial_edge_cases": [
                                "Transient 503 -> preserves staged blob without rollback",
                                "3 consecutive 409 responses -> fails closed with RetryExhausted",
                                "Definitive 400 response -> rolls back staged blob deterministically",
                            ],
                            "acceptance_criteria": [
                                "Integration test verifies 409 recovery succeeds within 2 retries",
                                "Negative tests verify 503 preservation, 400 rollback, and RetryExhausted",
                            ],
                            "verification_commands": [],  # accidentally dropped -> must be restored!
                        },
                    ],
                    "epic": None,
                    "fix_notes": [
                        "S3 Gate 6: Added 2 concrete negative failure modes (total 3).",
                        "S3 Gate 7: Replaced vague AC with objective integration test criteria.",
                    ],
                }
            else:
                # Cold DoR audit passes everything
                payload = {
                    "overall_passed": True,
                    "failing_gate_count": 0,
                    "warning_gate_count": 0,
                    "stories": [
                        {
                            "story_key": k,
                            "passed": True,
                            "gates": [{"gate_id": i, "status": "pass", "evidence": "ok"} for i in range(1, 11)],
                        }
                        for k in ("S1", "S2", "S3")
                    ],
                    "summary": "All 3 stories pass 10/10 DoR gates.",
                }
            return FrontierTurnResult(
                provider="stub",
                model="stub-model",
                effort="high",
                payload=payload,
                conversation_id="conv-prior-1",
                usage=TokenUsage(prompt_tokens=100, completion_tokens=50),
            )

    engine, sess = _make_seeded_live_engine(tmp_path, _SurgicalStubProvider)
    assert sess.draft is not None
    orig_s1 = sess.draft.stories[0].model_dump()
    orig_s2 = sess.draft.stories[1].model_dump()
    orig_epic = sess.draft.epic.model_dump()

    fixed = engine.run_auto_fix_dor(sess.id)
    assert fixed.draft is not None
    assert fixed.dor_report is not None
    assert fixed.dor_report.overall_passed is True

    # 1. Verify auto_fix_dor prompt received full grounded context & locked decisions
    fix_req = next(r for r in recorded if r.stage == "auto_fix_dor")
    assert "Implement fail-closed WKEK epoch rotation" in fix_req.prompt
    assert "deny.toml" in fix_req.prompt
    assert "scripts/audit-unsafe.sh" in fix_req.prompt
    assert "0015" in fix_req.prompt
    assert "cargo fmt --all -- --check" in fix_req.prompt
    assert "Return HTTP 409 CONFLICT_STALE_STATE with current_epoch" in fix_req.prompt
    assert "Always include retry_after_ms=0 in payload" in fix_req.prompt
    assert "Lock parent workspace row FOR UPDATE before child epoch rows." in fix_req.prompt
    assert fix_req.required_keys == ("patched_stories",)

    # 2. Verify only "fail" gates targeted (S2's advisory "warn" gate is NOT in Failing Gates)
    assert "Advisory path note on S2" not in fix_req.prompt
    assert "Vague AC wording" in fix_req.prompt

    # 3. Verify passing stories S1 and S2 + Epic remained byte-for-byte intact
    by_key = {st.key: st for st in fixed.draft.stories}
    assert by_key["S1"].model_dump() == orig_s1
    assert by_key["S2"].model_dump() == orig_s2
    assert fixed.draft.epic.model_dump() == orig_epic

    # 4. Verify S3 was fixed AND accidentally dropped metadata was deterministically restored
    assert len(by_key["S3"].adversarial_edge_cases) == 3
    assert by_key["S3"].depends_on_keys == ["S2"]
    assert by_key["S3"].frozen_boundaries == ["deny.toml", "scripts/audit-unsafe.sh"]
    assert len(by_key["S3"].verification_commands) == 2

    # 5. Verify cold DoR audit ran with resume_session=False (session_id=None),
    # received locked decisions AND Prior Auto-Fix Context
    audit_req = next(r for r in recorded if r.stage == "dor_audit")
    assert audit_req.session_id is None
    assert "Locked Human & Architectural Decisions" in audit_req.prompt
    assert "Return HTTP 409 CONFLICT_STALE_STATE with current_epoch" in audit_req.prompt
    assert "Lock parent workspace row FOR UPDATE before child epoch rows." in audit_req.prompt
    assert "Prior Auto-Fix Context" in audit_req.prompt
    assert "S3 [gates 6, 7]" in audit_req.prompt
    assert "S3 Gate 6: Added 2 concrete negative failure modes" in audit_req.prompt
    assert len(fixed.dor_fix_history) == 1


def test_auto_fix_dor_skips_llm_when_only_warn_gates_exist(tmp_path: Path) -> None:
    from vibefab.frontier.base import FrontierProvider, FrontierTurnResult
    from vibefab.refinement.models import DoRAuditReport, DoRGateResult, StoryDoRReport

    stages_called: list[str] = []

    class _WarnOnlyStubProvider(FrontierProvider):
        name = "stub"
        default_model = "stub-model"

        def is_available(self) -> tuple[bool, str]:
            return True, "ok"

        def run_turn(self, request: FrontierTurnRequest, **_kwargs: Any) -> FrontierTurnResult:
            stages_called.append(request.stage)
            return FrontierTurnResult(
                provider="stub",
                model="stub-model",
                effort="high",
                payload={
                    "overall_passed": True,
                    "stories": [
                        {
                            "story_key": k,
                            "passed": True,
                            "gates": [{"gate_id": i, "status": "pass"} for i in range(1, 11)],
                        }
                        for k in ("S1", "S2")
                    ],
                    "summary": "Pass.",
                },
            )

    engine, sess = _make_seeded_live_engine(tmp_path, _WarnOnlyStubProvider)
    assert sess.draft is not None
    # Keep only S1 and S2 (both pass deterministically), give S2 a single advisory "warn"
    sess.draft.stories = sess.draft.stories[:2]
    orig_stories = [st.model_dump() for st in sess.draft.stories]
    sess.dor_report = DoRAuditReport(
        overall_passed=True,
        failing_gate_count=0,
        warning_gate_count=1,
        stories=[
            StoryDoRReport(
                story_key="S1",
                passed=True,
                gates=[DoRGateResult(gate_id=i, status="pass") for i in range(1, 11)],
            ),
            StoryDoRReport(
                story_key="S2",
                passed=True,
                gates=[
                    DoRGateResult(gate_id=i, status="warn" if i == 4 else "pass")
                    for i in range(1, 11)
                ],
            ),
        ],
    )
    engine.store.save_session(sess)

    res = engine.run_auto_fix_dor(sess.id)
    assert stages_called == ["dor_audit"]
    assert res.draft is not None
    assert [st.model_dump() for st in res.draft.stories] == orig_stories


def test_auto_fix_dor_restructure_mode_splits_failing_story_and_preserves_metadata(
    tmp_path: Path,
) -> None:
    from vibefab.frontier.base import FrontierProvider, FrontierTurnResult
    from vibefab.refinement.models import DoRAuditReport, DoRGateResult, StoryDoRReport

    recorded: list[FrontierTurnRequest] = []

    class _RestructureStubProvider(FrontierProvider):
        name = "stub"
        default_model = "stub-model"

        def is_available(self) -> tuple[bool, str]:
            return True, "ok"

        def run_turn(self, request: FrontierTurnRequest, **_kwargs: Any) -> FrontierTurnResult:
            recorded.append(request)
            if request.stage == "auto_fix_dor":
                # Split failing S1 into S1a -> S1b and update downstream S2 depends_on_keys to ["S1b"],
                # while intentionally omitting epic metadata and S1b/S2 verification_commands to test preservation.
                return FrontierTurnResult(
                    provider="stub",
                    model="stub-model",
                    effort="high",
                    payload={
                        "epic": {"create_epic": False, "title": "", "summary": ""},
                        "stories": [
                            {
                                "key": "S1a",
                                "title": "[Story] Core Epoch Envelope Structs",
                                "depends_on_keys": [],
                                "labels": ["story"],
                                "problem_goal": "Define envelope structs.",
                                "target_modules": ["crates/veil-server/src/http.rs"],
                                "contract_spec": "EpochEnvelope struct",
                                "non_goals": ["Codec (S1b)"],
                                "frozen_boundaries": [],  # must inherit fallback
                                "adversarial_edge_cases": ["A", "B", "C"],
                                "acceptance_criteria": ["Unit test 1", "Unit test 2"],
                                "verification_commands": [],  # must inherit fallback
                            },
                            {
                                "key": "S1b",
                                "title": "[Story] Core Epoch Codec & Validation",
                                "depends_on_keys": ["S1a"],
                                "labels": ["story"],
                                "problem_goal": "Implement fail-closed codec.",
                                "target_modules": ["crates/veil-server/src/http.rs"],
                                "contract_spec": "encode/decode canonical bytes",
                                "non_goals": ["HTTP endpoints (S2)"],
                                "frozen_boundaries": ["deny.toml"],
                                "adversarial_edge_cases": ["Downgrade", "Truncated", "Oversized"],
                                "acceptance_criteria": ["Roundtrip test", "Negative tests"],
                                "verification_commands": [],
                            },
                            {
                                "key": "S2",
                                "title": "[Story] Server Epoch Rotation Endpoint",
                                "depends_on_keys": ["S1b"],
                                "depends_on_issues": [],  # accidentally dropped -> must be restored!
                                "reserved_sequence": "",  # accidentally dropped -> must be restored!
                                "labels": ["story", "area:server"],
                                "problem_goal": "Expose POST /v1/epoch/rotate returning 409 on stale epoch.",
                                "target_modules": ["crates/veil-server/src/http.rs"],
                                "contract_spec": "POST /v1/epoch/rotate -> 201 or 409 CONFLICT_STALE_STATE",
                                "non_goals": ["Client retry loop"],
                                "frozen_boundaries": [],  # accidentally dropped -> must be restored!
                                "adversarial_edge_cases": [
                                    "Stale epoch -> 409",
                                    "Concurrent race -> single winner",
                                    "Non-admin -> 403",
                                ],
                                "acceptance_criteria": [
                                    "Integration tests assert 201, 409, and 403 paths",
                                    "Concurrency race test passes with zero SQL deadlocks",
                                ],
                                "verification_commands": [],  # accidentally dropped -> must be restored!
                            },
                        ],
                    },
                )
            return FrontierTurnResult(
                provider="stub",
                model="stub-model",
                effort="high",
                payload={
                    "overall_passed": True,
                    "stories": [
                        {
                            "story_key": k,
                            "passed": True,
                            "gates": [{"gate_id": i, "status": "pass"} for i in range(1, 11)],
                        }
                        for k in ("S1a", "S1b", "S2")
                    ],
                    "summary": "Split stories pass 10/10.",
                },
            )

    engine, sess = _make_seeded_live_engine(tmp_path, _RestructureStubProvider)
    assert sess.draft is not None
    sess.draft.stories = sess.draft.stories[:2]  # S1 and S2
    orig_epic = sess.draft.epic.model_dump()
    # Mark S1 failing Gate 1 (PR Size -> triggers restructure mode) while S2 passes
    sess.dor_report = DoRAuditReport(
        overall_passed=False,
        failing_gate_count=1,
        stories=[
            StoryDoRReport(
                story_key="S1",
                passed=False,
                gates=[
                    DoRGateResult(
                        gate_id=i,
                        status="fail" if i == 1 else "pass",
                        evidence="Story S1 bundles structs + codec (>600 LOC); split." if i == 1 else "ok",
                    )
                    for i in range(1, 11)
                ],
            ),
            StoryDoRReport(
                story_key="S2",
                passed=True,
                gates=[DoRGateResult(gate_id=i, status="pass") for i in range(1, 11)],
            ),
        ],
    )
    engine.store.save_session(sess)

    fixed = engine.run_auto_fix_dor(sess.id)
    assert fixed.draft is not None
    assert fixed.dor_report is not None and fixed.dor_report.overall_passed is True

    fix_req = next(r for r in recorded if r.stage == "auto_fix_dor")
    assert fix_req.required_keys == ("stories",)
    assert "Restructure / Split Mode" in fix_req.prompt

    by_key = {st.key: st for st in fixed.draft.stories}
    assert list(by_key.keys()) == ["S1a", "S1b", "S2"]
    assert by_key["S1b"].depends_on_keys == ["S1a"]
    assert by_key["S2"].depends_on_keys == ["S1b"]
    # Epic and dropped metadata restored deterministically
    assert fixed.draft.epic.model_dump() == orig_epic
    assert by_key["S1a"].frozen_boundaries == ["deny.toml", "scripts/audit-unsafe.sh"]
    assert len(by_key["S1a"].verification_commands) == 2
    assert by_key["S2"].depends_on_issues == [138]
    assert by_key["S2"].reserved_sequence == "mig 0015"
    assert by_key["S2"].frozen_boundaries == ["deny.toml", "scripts/audit-unsafe.sh"]
    assert len(by_key["S2"].verification_commands) == 2


def test_refine_story_uses_grounded_context_and_preserves_siblings_verbatim(
    tmp_path: Path,
) -> None:
    from vibefab.frontier.base import FrontierProvider, FrontierTurnResult

    recorded: list[FrontierTurnRequest] = []

    class _RefineStubProvider(FrontierProvider):
        name = "stub"
        default_model = "stub-model"

        def is_available(self) -> tuple[bool, str]:
            return True, "ok"

        def run_turn(self, request: FrontierTurnRequest, **_kwargs: Any) -> FrontierTurnResult:
            recorded.append(request)
            return FrontierTurnResult(
                provider="stub",
                model="stub-model",
                effort="high",
                payload={
                    "patched_stories": [
                        {
                            "key": "S3",
                            "title": "[Story] Client 409 Recovery Loop",
                            "target_modules": ["crates/veil-server/src/http.rs"],
                            "contract_spec": "Retry on 409 max 2 times; preserve staged blob on 408/429/5xx.",
                            "adversarial_edge_cases": [
                                "Transient 503 -> preserves staged blob",
                                "3 consecutive 409 -> RetryExhausted",
                                "400 Bad Request -> rolls back staged blob",
                            ],
                            "acceptance_criteria": [
                                "Integration test verifies 409 recovery succeeds within 2 retries",
                                "Negative tests assert 503 preservation and 400 rollback",
                            ],
                            # Intentionally omit frozen_boundaries, verification_commands, depends_on_keys
                            "frozen_boundaries": [],
                            "verification_commands": [],
                            "depends_on_keys": [],
                        }
                    ],
                    "epic": None,
                    "fix_notes": ["Tightened adversarial edge cases on S3."],
                },
            )

    engine, sess = _make_seeded_live_engine(tmp_path, _RefineStubProvider)
    assert sess.draft is not None
    orig_s1 = sess.draft.stories[0].model_dump()
    orig_s2 = sess.draft.stories[1].model_dump()
    orig_epic = sess.draft.epic.model_dump()

    updated = engine.refine_story(
        sess.id,
        "S3",
        action="tighten_edge_cases",
        instruction="Ensure 409 retry cap and 503 preservation are covered.",
    )
    assert updated.draft is not None
    assert len(recorded) == 1
    req = recorded[0]
    assert req.required_keys == ("patched_stories",)
    assert "Implement fail-closed WKEK epoch rotation" in req.prompt
    assert "deny.toml" in req.prompt
    assert "Return HTTP 409 CONFLICT_STALE_STATE with current_epoch" in req.prompt

    by_key = {st.key: st for st in updated.draft.stories}
    assert by_key["S1"].model_dump() == orig_s1
    assert by_key["S2"].model_dump() == orig_s2
    assert updated.draft.epic.model_dump() == orig_epic
    assert len(by_key["S3"].adversarial_edge_cases) == 3
    assert by_key["S3"].depends_on_keys == ["S2"]
    assert by_key["S3"].frozen_boundaries == ["deny.toml", "scripts/audit-unsafe.sh"]
    assert len(by_key["S3"].verification_commands) == 2


def test_dor_audit_cold_context_includes_locked_decisions_and_grill_qa(tmp_path: Path) -> None:
    from vibefab.frontier.base import FrontierProvider, FrontierTurnResult
    from vibefab.refinement.models import (
        DecisionCard,
        DecisionOption,
        GrillExchange,
        GrillInterviewState,
    )

    recorded: list[FrontierTurnRequest] = []

    class _AuditStubProvider(FrontierProvider):
        name = "stub"
        default_model = "stub-model"

        def is_available(self) -> tuple[bool, str]:
            return True, "ok"

        def run_turn(self, request: FrontierTurnRequest, **_kwargs: Any) -> FrontierTurnResult:
            recorded.append(request)
            return FrontierTurnResult(
                provider="stub",
                model="stub-model",
                effort="high",
                payload={
                    "overall_passed": True,
                    "stories": [
                        {
                            "story_key": k,
                            "passed": True,
                            "gates": [{"gate_id": i, "status": "pass"} for i in range(1, 11)],
                        }
                        for k in ("S1", "S2")
                    ],
                    "summary": "Cold audit respected locked user decisions.",
                },
            )

    engine, sess = _make_seeded_live_engine(tmp_path, _AuditStubProvider)
    assert sess.draft is not None and sess.refinement is not None
    sess.draft.stories = sess.draft.stories[:2]
    sess.refinement.grill = GrillInterviewState(
        active=True,
        completed=True,
        shared_understanding_summary="Use fail-closed HTTP 409 with zero-wait retry hint.",
        exchanges=[
            GrillExchange(
                turn=1,
                branch="Conflict Semantics",
                question=DecisionCard(
                    id="q1",
                    title="Retry Backoff",
                    question="Should client sleep before retrying 409?",
                    options=[DecisionOption(id="no-sleep", label="Immediate bounded retry (max 2)", recommended=True)],
                    selected_option_id="no-sleep",
                ),
                answer_summary="Immediate bounded retry (max 2) with zero sleep",
            )
        ],
    )
    engine.store.save_session(sess)

    audited = engine.run_dor_audit(sess.id)
    assert audited.dor_report is not None and audited.dor_report.overall_passed is True
    assert len(recorded) == 1
    req = recorded[0]
    assert req.session_id is None  # cold context
    assert "Locked Human & Architectural Decisions" in req.prompt
    assert "Return HTTP 409 CONFLICT_STALE_STATE with current_epoch" in req.prompt
    assert "Always include retry_after_ms=0 in payload" in req.prompt
    assert "Zero .await while unwrapped cryptographic keys are live." in req.prompt
    assert "Grill Me Shared Understanding & Locked Q&A Transcript" in req.prompt
    assert "Immediate bounded retry (max 2) with zero sleep" in req.prompt
    assert "do NOT flag locked user decisions as Gate 3 ambiguities" in req.prompt


def test_auto_fix_dor_restructure_guards_passing_story_against_deterministic_regression(
    tmp_path: Path,
) -> None:
    from vibefab.frontier.base import FrontierProvider, FrontierTurnResult
    from vibefab.refinement.models import DoRAuditReport, DoRGateResult, StoryDoRReport

    class _RegressingRestructureProvider(FrontierProvider):
        name = "stub"
        default_model = "stub-model"

        def is_available(self) -> tuple[bool, str]:
            return True, "ok"

        def run_turn(self, request: FrontierTurnRequest, **_kwargs: Any) -> FrontierTurnResult:
            if request.stage == "auto_fix_dor":
                # Split S1 into S1a + S1b, rewire S2 -> S1b, BUT accidentally regress passing S2
                # by shrinking adversarial_edge_cases to 1 and introducing vague AC "works well".
                return FrontierTurnResult(
                    provider="stub",
                    model="stub-model",
                    effort="high",
                    payload={
                        "epic": {"create_epic": True, "title": "[Epic] Epoch Rotation Engine"},
                        "stories": [
                            {
                                "key": "S1a",
                                "title": "[Story] Core Epoch Structs",
                                "depends_on_keys": [],
                                "labels": ["story"],
                                "problem_goal": "Structs.",
                                "target_modules": ["crates/veil-server/src/http.rs"],
                                "contract_spec": "EpochEnvelope",
                                "frozen_boundaries": ["deny.toml"],
                                "adversarial_edge_cases": ["A", "B", "C"],
                                "acceptance_criteria": ["Test 1", "Test 2"],
                                "verification_commands": ["cargo test --workspace"],
                            },
                            {
                                "key": "S1b",
                                "title": "[Story] Core Epoch Codec",
                                "depends_on_keys": ["S1a"],
                                "labels": ["story"],
                                "problem_goal": "Codec.",
                                "target_modules": ["crates/veil-server/src/http.rs"],
                                "contract_spec": "Codec bytes",
                                "frozen_boundaries": ["deny.toml"],
                                "adversarial_edge_cases": ["A", "B", "C"],
                                "acceptance_criteria": ["Test 1", "Test 2"],
                                "verification_commands": ["cargo test --workspace"],
                            },
                            {
                                "key": "S2",
                                "title": "[Story] Server Epoch Rotation Endpoint",
                                "depends_on_keys": ["S1b"],
                                "labels": ["story"],
                                "problem_goal": "Server.",
                                "target_modules": ["crates/veil-server/src/http.rs"],
                                "contract_spec": "POST /v1/epoch/rotate",
                                "frozen_boundaries": ["deny.toml"],
                                "adversarial_edge_cases": ["Only one left"],  # Gate 6 regression!
                                "acceptance_criteria": ["Endpoint works well"],  # Gate 7 regression!
                                "verification_commands": ["cargo test --workspace"],
                            },
                        ],
                    },
                )
            return FrontierTurnResult(
                provider="stub",
                model="stub-model",
                effort="high",
                payload={
                    "overall_passed": True,
                    "stories": [
                        {
                            "story_key": k,
                            "passed": True,
                            "gates": [{"gate_id": i, "status": "pass"} for i in range(1, 11)],
                        }
                        for k in ("S1a", "S1b", "S2")
                    ],
                    "summary": "Pass.",
                },
            )

    engine, sess = _make_seeded_live_engine(tmp_path, _RegressingRestructureProvider)
    assert sess.draft is not None
    sess.draft.stories = sess.draft.stories[:2]
    orig_s2_cases = list(sess.draft.stories[1].adversarial_edge_cases)
    orig_s2_acs = list(sess.draft.stories[1].acceptance_criteria)
    sess.dor_report = DoRAuditReport(
        overall_passed=False,
        failing_gate_count=1,
        stories=[
            StoryDoRReport(
                story_key="S1",
                passed=False,
                gates=[
                    DoRGateResult(gate_id=i, status="fail" if i == 2 else "pass")
                    for i in range(1, 11)
                ],
            ),
            StoryDoRReport(
                story_key="S2",
                passed=True,
                gates=[DoRGateResult(gate_id=i, status="pass") for i in range(1, 11)],
            ),
        ],
    )
    engine.store.save_session(sess)

    fixed = engine.run_auto_fix_dor(sess.id)
    assert fixed.draft is not None
    assert fixed.dor_report is not None and fixed.dor_report.overall_passed is True
    by_key = {st.key: st for st in fixed.draft.stories}
    # S2 kept its rewired depends_on_keys=["S1b"] while non-DAG regressions were reverted cleanly
    assert by_key["S2"].depends_on_keys == ["S1b"]
    assert by_key["S2"].adversarial_edge_cases == orig_s2_cases
    assert by_key["S2"].acceptance_criteria == orig_s2_acs
    assert any(
        "Deterministic regression guard" in str(act.get("label", ""))
        for act in fixed.activities
    )


def test_deterministic_grounding_zero_frontier_tokens_and_nested_migrations_and_pr_collisions(
    tmp_path: Path,
) -> None:
    """Default deterministic grounding uses 0 Frontier tokens, discovers real paths, nested migrations, and PR collisions."""
    from vibefab.frontier import FrontierProvider, FrontierProviderRegistry, FrontierTurnResult

    repo = _make_sample_repo(tmp_path)
    (repo / "crates" / "veil-storage" / "migrations").mkdir(parents=True)
    (repo / "crates" / "veil-storage" / "migrations" / "0007_blob_gc.sql").write_text(
        "-- blob gc\n", encoding="utf-8"
    )
    (repo / "crates" / "veil-storage" / "src").mkdir(parents=True)
    (repo / "crates" / "veil-storage" / "src" / "webdav.rs").write_text(
        "pub fn put_blob() {}\n", encoding="utf-8"
    )

    frontier_calls = 0

    class _FailIfCalledProvider(FrontierProvider):
        name = "antigravity"
        default_model = "gemini-4-neon"

        def is_available(self) -> tuple[bool, str]:
            return True, "ok"

        def run_turn(self, req: FrontierTurnRequest, **kwargs: Any) -> FrontierTurnResult:
            nonlocal frontier_calls
            frontier_calls += 1
            raise AssertionError("Frontier provider must NOT be called during deterministic grounding!")

    reg = FrontierProviderRegistry()
    reg.register("antigravity", _FailIfCalledProvider)

    gh = InMemoryGitHubControlPlane("owner/veil")
    seeded_pr = gh.open_or_update_pr(
        head_branch="vibefab/issue-105",
        base_branch="main",
        title="feat: add webdav retry header",
        body="Touches webdav and http router",
    )
    gh.set_pr_files(
        seeded_pr.number,
        ["crates/veil-storage/src/webdav.rs", "crates/veil-server/src/http.rs"],
    )

    cfg = FactoryConfig(target_repo="owner/veil", state_dir=tmp_path / ".state")
    assert cfg.refinement.grounding_mode == "deterministic"
    cfg.refinement.provider = "antigravity"
    store = RefinementStore(db_path=cfg.audit_db_path)
    engine = RefinementEngine(
        config=cfg,
        store=store,
        github_provider=lambda: gh,
        repo_path_resolver=lambda _r: repo,
        registry=reg,
        demo_mode=False,
    )

    sess = engine.create_session(
        title="Fix WebDAV 302 redirect handling in veil-storage",
        raw_input="Update `crates/veil-storage/src/webdav.rs` and `crates/veil-server/src/http.rs` to reject 302 redirects.",
        mode="bug",
    )
    grounded = engine.run_grounding(sess.id)

    assert frontier_calls == 0
    assert grounded.total_usage.prompt_tokens == 0
    assert grounded.total_usage.completion_tokens == 0
    assert grounded.grounding is not None
    assert grounded.grounding.grounding_mode == "deterministic"
    paths = [m.path for m in grounded.grounding.candidate_modules]
    assert "crates/veil-storage/src/webdav.rs" in paths
    assert "crates/veil-server/src/http.rs" in paths
    # Both configured migration dir (0014 -> 0015) and nested auto-scanned migration dir (0007 -> 0008) detected
    next_avails = {sc.location: sc.next_available for sc in grounded.grounding.sequence_counters}
    assert any(v == "0015" for v in next_avails.values())
    assert any(v == "0008" for v in next_avails.values())
    # Open PR overlapping candidate modules is flagged with overlapping paths
    pr_cols = [c for c in grounded.grounding.open_pr_collisions if c.pr_number == seeded_pr.number]
    assert len(pr_cols) == 1
    assert pr_cols[0].severity in ("direct", "soft")
    assert "crates/veil-storage/src/webdav.rs" in pr_cols[0].overlapping_paths
    assert any(fb.path == "deny.toml" for fb in grounded.grounding.frozen_boundaries)
    assert any("cargo test --workspace" in cmd for cmd in grounded.grounding.verification_commands.values())


def test_local_llm_grounding_uses_local_gateway_and_falls_back_gracefully(tmp_path: Path) -> None:
    """grounding_mode='local' enriches deterministic grounding via 1 local LLM call (0 Frontier tokens) and falls back cleanly on error."""
    import json
    from types import SimpleNamespace

    from vibefab.frontier import FrontierProvider, FrontierProviderRegistry, FrontierTurnResult
    from vibefab.models import TokenUsage

    repo = _make_sample_repo(tmp_path)
    frontier_calls = 0

    class _NoFrontier(FrontierProvider):
        name = "antigravity"
        default_model = "gemini-4-neon"

        def is_available(self) -> tuple[bool, str]:
            return True, "ok"

        def run_turn(self, req: FrontierTurnRequest, **kwargs: Any) -> FrontierTurnResult:
            nonlocal frontier_calls
            frontier_calls += 1
            raise AssertionError("Frontier should not be called in local grounding mode")

    reg = FrontierProviderRegistry()
    reg.register("antigravity", _NoFrontier)

    local_calls = 0

    class _FakeLocalGateway:
        def __init__(self, should_fail: bool = False) -> None:
            self.should_fail = should_fail

        def complete(self, **kwargs: Any) -> Any:
            nonlocal local_calls
            local_calls += 1
            if self.should_fail:
                raise RuntimeError("local llama.cpp server offline")
            payload = {
                "summary": "Local LLM verified http.rs router and migration sequence 0015.",
                "module_notes": [
                    {
                        "path": "crates/veil-server/src/http.rs",
                        "role": "Primary Axum HTTP router for server endpoints",
                        "pattern_notes": "Follows fail-closed error extractor pattern.",
                    }
                ],
            }
            return SimpleNamespace(content=json.dumps(payload), usage=TokenUsage())

    gh = InMemoryGitHubControlPlane("owner/veil")
    cfg = FactoryConfig(target_repo="owner/veil", state_dir=tmp_path / ".state")
    cfg.refinement.grounding_mode = "local"
    cfg.refinement.provider = "antigravity"
    store = RefinementStore(db_path=cfg.audit_db_path)

    engine = RefinementEngine(
        config=cfg,
        store=store,
        github_provider=lambda: gh,
        repo_path_resolver=lambda _r: repo,
        registry=reg,
        local_gateway=_FakeLocalGateway(should_fail=False),  # type: ignore[arg-type]
        demo_mode=False,
    )
    sess = engine.create_session(title="Harden HTTP router", raw_input="Tighten crates/veil-server/src/http.rs", mode="security")
    grounded = engine.run_grounding(sess.id)
    assert frontier_calls == 0
    assert local_calls == 1
    assert grounded.total_usage.prompt_tokens == 0
    assert grounded.grounding is not None
    assert grounded.grounding.grounding_mode == "local"
    assert "Local LLM verified http.rs router" in grounded.grounding.summary
    assert any(m.role == "Primary Axum HTTP router for server endpoints" for m in grounded.grounding.candidate_modules)
    assert any("fail-closed" in m.pattern_notes for m in grounded.grounding.candidate_modules)

    # Graceful fallback when local LLM errors out
    engine_fallback = RefinementEngine(
        config=cfg,
        store=store,
        github_provider=lambda: gh,
        repo_path_resolver=lambda _r: repo,
        registry=reg,
        local_gateway=_FakeLocalGateway(should_fail=True),  # type: ignore[arg-type]
        demo_mode=False,
    )
    sess2 = engine_fallback.create_session(title="Harden HTTP router 2", raw_input="Fix crates/veil-server/src/http.rs", mode="bug")
    grounded2 = engine_fallback.run_grounding(sess2.id)
    assert frontier_calls == 0
    assert local_calls == 2
    assert grounded2.grounding is not None
    assert grounded2.grounding.grounding_mode == "deterministic"


def test_refinement_depth_auto_routing_and_frontier_tier_resolution() -> None:
    """Verify auto depth routing rules and provider-aware fast/standard Frontier tier defaults + overrides."""
    from vibefab.config import RefinementConfig
    from vibefab.refinement.deterministic import resolve_effective_refinement_depth
    from vibefab.refinement.models import CandidateModule, GroundingReport, RefinementSession

    # Provider-aware tier defaults
    rc = RefinementConfig()
    assert rc.resolve_frontier_tier("antigravity", "fast") == ("gemini-4-hydrogen", "medium")
    assert rc.resolve_frontier_tier("antigravity", "standard") == ("gemini-4-neon", "medium")
    assert rc.resolve_frontier_tier("claude", "fast") == ("sonnet", "low")
    assert rc.resolve_frontier_tier("claude", "standard") == ("sonnet", "medium")
    assert rc.resolve_frontier_tier("codex", "fast") == ("default", "low")
    assert rc.resolve_frontier_tier("codex", "standard") == ("default", "medium")

    # Explicit overrides win
    rc_override = RefinementConfig(
        fast_model="custom-fast",
        fast_effort="low",
        standard_model="custom-std",
        standard_effort="medium",
    )
    assert rc_override.resolve_frontier_tier("antigravity", "fast") == ("custom-fast", "low")
    assert rc_override.resolve_frontier_tier("antigravity", "standard") == ("custom-std", "medium")

    # Auto routing rules
    for fast_mode in ("bug", "security", "existing_issue"):
        s = RefinementSession(id="s1", repo_full_name="owner/veil", title="Fix", raw_input="Fix bug", mode=fast_mode, refinement_depth="auto")  # type: ignore[arg-type]
        assert resolve_effective_refinement_depth(s) == "fast"

    # Narrow single-component idea routes to fast
    narrow_grounding = GroundingReport(
        candidate_modules=[
            CandidateModule(path="crates/veil-storage/src/webdav.rs"),
            CandidateModule(path="crates/veil-storage/src/http_bounds.rs"),
        ]
    )
    s_narrow = RefinementSession(
        id="s2",
        repo_full_name="owner/veil",
        title="Add header bound check",
        raw_input="Check response header length in webdav.",
        mode="idea",
        refinement_depth="auto",
        grounding=narrow_grounding,
    )
    assert resolve_effective_refinement_depth(s_narrow) == "fast"

    # Multi-subsystem idea/refactor routes to full
    wide_grounding = GroundingReport(
        candidate_modules=[
            CandidateModule(path="crates/veil-crypto/src/aead.rs"),
            CandidateModule(path="crates/veil-server/src/http.rs"),
            CandidateModule(path="crates/veil-desktop/src/main.rs"),
        ]
    )
    s_wide = RefinementSession(
        id="s3",
        repo_full_name="owner/veil",
        title="Cross-cutting Epic",
        raw_input="Overhaul crypto, server, and desktop protocols.",
        mode="idea",
        refinement_depth="auto",
        grounding=wide_grounding,
    )
    assert resolve_effective_refinement_depth(s_wide) == "full"

    # Explicit overrides ignore auto heuristics
    s_wide.refinement_depth = "fast"
    assert resolve_effective_refinement_depth(s_wide) == "fast"
    s_bug_full = RefinementSession(id="s4", repo_full_name="owner/veil", title="Bug", raw_input="Bug", mode="bug", refinement_depth="full")
    assert resolve_effective_refinement_depth(s_bug_full) == "full"


def test_run_fast_refine_single_frontier_call_deterministic_repair_optional_cold_dor_and_auto_publish(
    tmp_path: Path,
) -> None:
    """1-Shot Fast Refine uses 0 tokens for grounding/DoR, 1 Frontier call at fast/standard tier, repairs trivial omissions, and supports optional cold DoR + auto_publish."""
    from vibefab.frontier import FrontierProvider, FrontierProviderRegistry, FrontierTurnResult
    from vibefab.models import TokenUsage

    repo = _make_sample_repo(tmp_path)
    recorded_calls: list[FrontierTurnRequest] = []

    class _FastRecordingProvider(FrontierProvider):
        name = "antigravity"
        default_model = "gemini-4-neon"

        def is_available(self) -> tuple[bool, str]:
            return True, "ok"

        def run_turn(self, req: FrontierTurnRequest, **kwargs: Any) -> FrontierTurnResult:
            recorded_calls.append(req)
            if req.stage == "fast_refine":
                # Intentionally omit `[Story]` prefix, `story` label, `frozen_boundaries`, `verification_commands`, and `non_goals`
                # so we prove deterministic auto-repair fixes all trivial omissions without burning Frontier fix loops!
                return FrontierTurnResult(
                    provider=self.name,
                    model=req.model,
                    effort=req.effort,
                    usage=TokenUsage(prompt_tokens=1800, completion_tokens=400, estimated_cost_usd=0.01),
                    payload={
                        "epic": {
                            "create_epic": False,
                            "title": "[Epic] Fast Fix",
                            "summary": "Single-story bug fix",
                            "labels": ["epic"],
                            "milestone": "",
                        },
                        "stories": [
                            {
                                "key": "S1",
                                "title": "Fix HTTP router error status code",
                                "depends_on_keys": [],
                                "external_depends_on": [],
                                "labels": ["bug"],
                                "priority": "P0",
                                "estimated_loc": 120,
                                "problem_goal": "Return 400 instead of 500 on malformed request bodies in http.rs.",
                                "target_modules": ["crates/veil-server/src/http.rs"],
                                "contract_spec": "Validate JSON body size and return HTTP 400 Bad Request on malformed payload.",
                                "non_goals": [],
                                "frozen_boundaries": [],
                                "adversarial_edge_cases": [
                                    "Oversized request body exceeding limit returns 413 without allocating full buffer.",
                                    "Truncated UTF-8 body returns 400 with redacted error message.",
                                    "Empty Content-Type header is rejected fail-closed with 415.",
                                ],
                                "acceptance_criteria": [
                                    "Unit test `test_malformed_body_returns_400` verifies HTTP 400 response.",
                                    "Unit test `test_oversized_body_returns_413` verifies bounded streaming rejection.",
                                ],
                                "verification_commands": [],
                            }
                        ],
                    },
                )
            if req.stage == "dor_audit":
                return FrontierTurnResult(
                    provider=self.name,
                    model=req.model,
                    effort=req.effort,
                    usage=TokenUsage(prompt_tokens=900, completion_tokens=200, estimated_cost_usd=0.005),
                    payload={
                        "overall_passed": True,
                        "summary": "Cold Frontier second opinion passed.",
                        "stories": [
                            {
                                "story_key": "S1",
                                "passed": True,
                                "gates": [
                                    {"gate_id": i, "status": "pass", "evidence": "Verified cold."}
                                    for i in range(1, 11)
                                ],
                            }
                        ],
                    },
                )
            raise AssertionError(f"Unexpected Frontier stage: {req.stage}")

    reg = FrontierProviderRegistry()
    reg.register("antigravity", _FastRecordingProvider)

    gh = InMemoryGitHubControlPlane("owner/veil")
    cfg = FactoryConfig(target_repo="owner/veil", state_dir=tmp_path / ".state")
    cfg.refinement.provider = "antigravity"
    cfg.refinement.model = "gemini-4-neon"
    cfg.refinement.effort = "high"  # Heavy default — fast_refine must NOT use neon/high!
    store = RefinementStore(db_path=cfg.audit_db_path)
    engine = RefinementEngine(
        config=cfg,
        store=store,
        github_provider=lambda: gh,
        repo_path_resolver=lambda _r: repo,
        registry=reg,
        demo_mode=False,
    )

    # 1. Bug mode -> uses `fast` tier (gemini-4-hydrogen / medium)
    bug_sess = engine.create_session(
        title="Fix malformed body 500 in http.rs",
        raw_input="Malformed body triggers 500 in crates/veil-server/src/http.rs.",
        mode="bug",
        refinement_depth="auto",
    )
    fast_res = engine.run_fast_refine(bug_sess.id)
    assert len(recorded_calls) == 1
    assert recorded_calls[0].stage == "fast_refine"
    assert recorded_calls[0].model == "gemini-4-hydrogen"
    assert recorded_calls[0].effort == "medium"
    assert fast_res.grounding is not None and fast_res.grounding.grounding_mode == "deterministic"
    assert fast_res.draft is not None and len(fast_res.draft.stories) == 1
    story = fast_res.draft.stories[0]
    # Verify deterministic auto-repair filled every trivial omission
    assert story.title.startswith("[Story] ")
    assert "story" in story.labels
    assert "deny.toml" in story.frozen_boundaries
    assert any("cargo test --workspace" in cmd for cmd in story.verification_commands)
    assert len(story.non_goals) >= 1
    # Deterministic DoR passed and moved straight to ready_to_publish with 0 Frontier DoR tokens
    assert fast_res.dor_report is not None
    assert fast_res.dor_report.auditor_model == "deterministic"
    assert fast_res.dor_report.overall_passed is True
    assert fast_res.stage == "ready_to_publish"

    # Optional manual Cold Frontier DoR Audit still works afterward
    cold_res = engine.run_dor_audit(bug_sess.id)
    assert len(recorded_calls) == 2
    assert recorded_calls[1].stage == "dor_audit"
    assert cold_res.dor_report is not None
    assert cold_res.dor_report.auditor_model != "deterministic"
    assert cold_res.dor_report.overall_passed is True

    # 2. Security mode + auto_publish=True -> uses `standard` tier (gemini-4-neon / medium, NOT high!) and publishes directly
    sec_sess = engine.create_session(
        title="Harden HTTP body limit",
        raw_input="Enforce strict body size cap in crates/veil-server/src/http.rs.",
        mode="security",
        refinement_depth="fast",
    )
    sec_res = engine.run_fast_refine(
        sec_sess.id,
        auto_publish=True,
        queue_label="status:ready",
        priority_override="P0",
    )
    assert len(recorded_calls) == 3
    assert recorded_calls[2].stage == "fast_refine"
    assert recorded_calls[2].model == "gemini-4-neon"
    assert recorded_calls[2].effort == "medium"
    assert sec_res.stage == "published"
    assert sec_res.publish_result is not None
    assert len(sec_res.publish_result.story_issues) == 1
    pub_num = sec_res.publish_result.story_issues[0].number
    gh_issue = gh.get_issue(pub_num)
    assert "status:ready" in gh_issue.labels
    assert "priority:P0" in gh_issue.labels


def test_fast_refine_injects_prior_failed_run_history(tmp_path: Path) -> None:
    """1-Shot Fast Refine injects prior failed run history for existing_issue sessions."""
    from vibefab.frontier import FrontierProvider, FrontierProviderRegistry, FrontierTurnResult
    from vibefab.models import RunSummary, StatusLabel

    repo = _make_sample_repo(tmp_path)
    audit = AuditStore(db_path=tmp_path / "audit.sqlite", artifacts_dir=tmp_path / "runs")
    audit.start_run(
        run_id="run-fail-77",
        issue_number=77,
        issue_title="[Story] HTTP timeout guard",
        is_rework=False,
        branch_name="vibefab/issue-77",
        target_repo="owner/veil",
    )
    audit.finish_run(
        RunSummary(
            run_id="run-fail-77",
            target_repo="owner/veil",
            issue_number=77,
            issue_title="[Story] HTTP timeout guard",
            is_rework=False,
            final_status=StatusLabel.NEEDS_HUMAN,
            reason="Token cap exceeded while modifying http.rs",
        )
    )

    seen_prompt = ""

    class _CapturePromptProvider(FrontierProvider):
        name = "antigravity"
        default_model = "gemini-4-neon"

        def is_available(self) -> tuple[bool, str]:
            return True, "ok"

        def run_turn(self, req: FrontierTurnRequest, **kwargs: Any) -> FrontierTurnResult:
            nonlocal seen_prompt
            seen_prompt = req.prompt
            return FrontierTurnResult(
                provider=self.name,
                model=req.model,
                effort=req.effort,
                payload={
                    "epic": {"create_epic": False, "title": "[Epic] Fix", "summary": "Fix"},
                    "stories": [
                        {
                            "key": "S1",
                            "title": "[Story] Bounded HTTP timeout guard",
                            "depends_on_keys": [],
                            "labels": ["story"],
                            "problem_goal": "Enforce bounded read timeout in http.rs.",
                            "target_modules": ["crates/veil-server/src/http.rs"],
                            "contract_spec": "Apply 30s timeout.",
                            "adversarial_edge_cases": ["Slowloris stalled socket", "Zero-byte body", "EOF mid-header"],
                            "acceptance_criteria": ["Unit test verifies 408 timeout", "Unit test verifies normal 200"],
                        }
                    ],
                },
            )

    reg = FrontierProviderRegistry()
    reg.register("antigravity", _CapturePromptProvider)

    gh = InMemoryGitHubControlPlane("owner/veil")
    gh.create_issue(number=77, title="[Story] HTTP timeout guard", body="Add timeout guard.", labels=["story", "status:needs-human"])
    cfg = FactoryConfig(target_repo="owner/veil", state_dir=tmp_path)
    cfg.refinement.provider = "antigravity"
    store = RefinementStore(db_path=tmp_path / "audit.sqlite")
    engine = RefinementEngine(
        config=cfg,
        store=store,
        github_provider=lambda: gh,
        repo_path_resolver=lambda _r: repo,
        audit_store=audit,
        registry=reg,
        demo_mode=False,
    )
    sess = engine.create_session(
        title="Refine Issue #77",
        raw_input="Add bounded timeout guard.",
        mode="existing_issue",
        source_issue_number=77,
    )
    engine.run_fast_refine(sess.id)
    assert "Prior Autonomous Execution Failure History (Issue #77)" in seen_prompt
    assert "Token cap exceeded while modifying http.rs" in seen_prompt


def test_fast_refine_api_endpoint_and_store_migration(tmp_path: Path) -> None:
    """Verify POST /api/refinement/sessions/{id}/fast-refine and legacy SQLite refinement_depth migration."""
    import sqlite3

    # 1. Legacy DB migration adds refinement_depth cleanly
    legacy_db = tmp_path / "legacy.sqlite"
    with sqlite3.connect(legacy_db) as conn:
        conn.execute(
            """
            CREATE TABLE refinement_sessions (
                id TEXT PRIMARY KEY,
                repo_full_name TEXT NOT NULL,
                title TEXT NOT NULL,
                mode TEXT NOT NULL,
                stage TEXT NOT NULL,
                source_issue_number INTEGER,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                effort TEXT NOT NULL,
                adr_policy TEXT NOT NULL,
                active_stage_running TEXT,
                last_error TEXT,
                session_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.commit()
    migrated_store = RefinementStore(db_path=legacy_db)
    with sqlite3.connect(legacy_db) as conn:
        cols = {row[1] for row in conn.execute("PRAGMA table_info(refinement_sessions)").fetchall()}
    assert "refinement_depth" in cols
    assert migrated_store.list_sessions() == []

    # 2. Fast Refine API endpoint (sync + auto_publish)
    cfg = FactoryConfig(
        target_repo="zmad5306/VeilAITest",
        state_dir=tmp_path / ".factory-state",
    )
    gh = InMemoryGitHubControlPlane("zmad5306/VeilAITest")
    audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    runtime = FactoryRuntimeManager(config=cfg, github=gh, audit=audit, demo_mode=True)
    app = create_app(runtime)
    client = TestClient(app)
    try:
        ctx_resp = client.get("/api/refinement/context")
        assert ctx_resp.status_code == 200
        ctx = ctx_resp.json()
        assert ctx["grounding_mode"] == "deterministic"
        assert ctx["refinement_depth"] == "fast"
        assert ctx["require_cold_dor_audit"] is False
        assert ctx["enable_legacy_dor_audit"] is False

        create_resp = client.post(
            "/api/refinement/sessions",
            json={
                "title": "Fix race condition in upload finalize",
                "raw_input": "Make upload finalize idempotent.",
                "mode": "bug",
                "refinement_depth": "fast",
            },
        )
        assert create_resp.status_code == 200
        sess_id = create_resp.json()["id"]
        assert create_resp.json()["refinement_depth"] == "fast"

        fast_resp = client.post(
            f"/api/refinement/sessions/{sess_id}/fast-refine",
            json={"auto_publish": True, "queue_label": "status:ready"},
        )
        assert fast_resp.status_code == 200, fast_resp.text
        data = fast_resp.json()
        assert data["stage"] == "published"
        assert data["dor_report"]["auditor_model"] == "deterministic"
        assert data["dor_report"]["overall_passed"] is True
        assert data["publish_result"] is not None
        assert len(data["publish_result"]["story_issues"]) >= 1
    finally:
        runtime.close()


def test_slim_intake_quick_draft_and_guided_publish_without_cold_dor(tmp_path: Path) -> None:
    """Both Quick Draft (1-Shot) and Guided Spec (Grill Me) publish straight to status:ready with deterministic checks only."""
    cfg = FactoryConfig(
        target_repo="owner/demo",
        state_dir=tmp_path / ".factory-state",
    )
    assert cfg.refinement.grounding_mode == "deterministic"
    assert cfg.refinement.refinement_depth == "fast"
    assert cfg.refinement.require_cold_dor_audit is False
    assert cfg.refinement.enable_legacy_dor_audit is False

    store = RefinementStore(db_path=cfg.audit_db_path)
    gh = InMemoryGitHubControlPlane("owner/demo")
    engine = RefinementEngine(
        config=cfg,
        store=store,
        github_provider=lambda: gh,
        demo_mode=True,
    )

    # Path 1 (Default): 1-Shot Quick Draft -> publish directly with zero cold DoR audit
    quick = engine.create_session(
        title="Fix OAuth token refresh retry",
        raw_input="Retry 401 once after refreshing access token.",
        mode="bug",
    )
    assert quick.refinement_depth == "fast"
    drafted = engine.run_fast_refine(quick.id, auto_publish=False)
    assert drafted.stage == "ready_to_publish"
    assert drafted.dor_report is not None
    assert drafted.dor_report.auditor_model == "deterministic"
    assert drafted.dor_report.overall_passed is True

    published_quick, res_quick = engine.publish_session(
        drafted.id,
        queue_label="status:ready",
        dry_run=False,
    )
    assert published_quick.stage == "published"
    assert len(res_quick.story_issues) >= 1

    # Path 2 (Optional): Guided Spec (Grill Me) -> Draft -> Publish without cold DoR audit
    from vibefab.frontier import FrontierProvider, FrontierProviderRegistry, FrontierTurnResult
    from vibefab.models import TokenUsage

    repo = _make_sample_repo(tmp_path)
    recorded_stages: list[str] = []

    class _StubGuidedProvider(FrontierProvider):
        name = "stub"
        default_model = "stub-model"

        def is_available(self) -> tuple[bool, str]:
            return True, "stub"

        def run_turn(
            self,
            request: FrontierTurnRequest,
            *,
            on_event: Any = None,
            cancel_event: Any = None,
        ) -> FrontierTurnResult:
            recorded_stages.append(request.stage)
            if request.stage == "clarifying" and "Interview Transcript So Far" not in request.prompt:
                payload: dict[str, Any] = {
                    "interview_complete": False,
                    "current_branch": "Upload Protocol",
                    "codebase_context": "Inspected storage drivers.",
                    "current_question": {
                        "id": "q-upload",
                        "title": "Upload Session Threshold",
                        "category": "Upload Protocol",
                        "question": "Use resumable upload sessions for blobs >5 MiB?",
                        "why_it_matters": "Matches Google Drive API best practices.",
                        "options": [
                            {
                                "id": "resumable",
                                "label": "Resumable upload sessions >5 MiB",
                                "pros": ["Reliable large uploads"],
                                "cons": ["Extra init request"],
                                "recommended": True,
                            },
                            {
                                "id": "multipart",
                                "label": "Single multipart upload",
                                "pros": ["Simpler"],
                                "cons": ["Fails on large blobs"],
                                "recommended": False,
                            },
                        ],
                    },
                    "resolved_branches": [],
                    "remaining_branches": [],
                }
            elif request.stage == "clarifying":
                payload = {
                    "interview_complete": True,
                    "current_branch": "",
                    "current_question": None,
                    "resolved_branches": ["Upload Protocol"],
                    "remaining_branches": [],
                    "shared_understanding_summary": "Use Google Drive resumable upload sessions >5 MiB.",
                    "inline_technical_decisions": ["Fail closed on redirects."],
                }
            else:
                payload = {
                    "epic": {"create_epic": False, "title": "", "summary": ""},
                    "stories": [
                        {
                            "key": "S1",
                            "title": "[Story] Google Drive Storage Driver",
                            "problem_goal": "Implement complete StorageBackend for Google Drive.",
                            "target_modules": ["crates/veil-server/src/http.rs"],
                            "contract_spec": "POST /upload/drive/v3/files?uploadType=resumable -> 200; GET -> 200.",
                            "invariants": ["Fail closed on 3xx redirects", "Redact OAuth tokens in Debug"],
                            "non_goals": ["Desktop UI picker"],
                            "frozen_boundaries": ["deny.toml"],
                            "adversarial_edge_cases": [
                                "401 expired token -> fail closed",
                                "302 redirect -> fail closed",
                                "Oversized blob >64 MiB -> rejected before upload",
                            ],
                            "acceptance_criteria": [
                                "Google Drive StorageBackend passes full conformance suite",
                                "cargo test --workspace passes cleanly",
                            ],
                            "verification_commands": ["cargo test --workspace"],
                        }
                    ],
                }
            return FrontierTurnResult(
                provider="stub",
                model="stub-model",
                effort="high",
                payload=payload,
                conversation_id="conv-guided-1",
                usage=TokenUsage(prompt_tokens=100, completion_tokens=50),
                skill_used=request.skill_name,
            )

    reg = FrontierProviderRegistry()
    reg.register("stub", _StubGuidedProvider)
    cfg_guided = FactoryConfig(
        target_repo="owner/demo",
        state_dir=tmp_path / ".factory-state-guided",
    )
    cfg_guided.refinement.provider = "stub"
    gh_guided = InMemoryGitHubControlPlane("owner/demo")
    guided_engine = RefinementEngine(
        config=cfg_guided,
        store=RefinementStore(db_path=cfg_guided.audit_db_path),
        github_provider=lambda: gh_guided,
        repo_path_resolver=lambda _: repo,
        registry=reg,
        demo_mode=False,
    )

    guided = guided_engine.create_session(
        title="Google Drive Storage Driver",
        raw_input="Implement StorageBackend for Google Drive.",
        mode="idea",
        refinement_depth="guided",
        grill_enabled=True,
    )
    assert guided.refinement_depth == "guided"
    assert guided.grill_enabled is True
    guided_engine.run_grounding(guided.id)
    clarified = guided_engine.run_clarify(guided.id)
    assert clarified.refinement is not None
    assert clarified.refinement.grill is not None
    assert clarified.refinement.grill.active is True

    guided_engine.answer_grill_question(guided.id, finish_early=True)
    sliced = guided_engine.run_slice(guided.id)
    assert sliced.stage == "ready_to_publish"
    assert sliced.dor_report is not None
    assert sliced.dor_report.auditor_model == "deterministic"
    assert sliced.dor_report.overall_passed is True
    assert "dor_audit" not in recorded_stages
    assert "auto_fix_dor" not in recorded_stages

    published_guided, res_guided = guided_engine.publish_session(
        guided.id,
        queue_label="status:ready",
        dry_run=False,
    )
    assert published_guided.stage == "published"
    assert len(res_guided.story_issues) == 1


def test_require_cold_dor_audit_enforcement_and_legacy_endpoints(tmp_path: Path) -> None:
    """require_cold_dor_audit=True enforces cold audit; legacy dor-audit & auto-fix endpoints remain backward compatible."""
    cfg = FactoryConfig(
        target_repo="owner/demo",
        state_dir=tmp_path / ".factory-state",
    )
    cfg.refinement.require_cold_dor_audit = True
    cfg.refinement.enable_legacy_dor_audit = False

    gh = InMemoryGitHubControlPlane("owner/demo")
    audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    runtime = FactoryRuntimeManager(config=cfg, github=gh, audit=audit, demo_mode=True)
    client = TestClient(create_app(runtime))
    try:
        ctx = client.get("/api/refinement/context").json()
        assert ctx["require_cold_dor_audit"] is True
        assert ctx["enable_legacy_dor_audit"] is False

        sess_id = client.post(
            "/api/refinement/sessions",
            json={"title": "Strict Audit Story", "raw_input": "Add audit log export.", "mode": "bug"},
        ).json()["id"]

        fast = client.post(
            f"/api/refinement/sessions/{sess_id}/fast-refine",
            json={"auto_publish": False},
        )
        assert fast.status_code == 200
        assert fast.json()["dor_report"]["auditor_model"] == "deterministic"

        # Blocked on status:ready when require_cold_dor_audit=True and only deterministic DoR ran
        blocked = client.post(
            f"/api/refinement/sessions/{sess_id}/publish",
            json={"queue_label": "status:ready", "dry_run": False},
        )
        assert blocked.status_code == 400
        assert "cold Frontier DoR Audit" in blocked.text

        # Legacy dor-audit and auto-fix endpoints remain callable even when enable_legacy_dor_audit=False
        audited = client.post(f"/api/refinement/sessions/{sess_id}/dor-audit", json={})
        assert audited.status_code == 200
        assert audited.json()["dor_report"]["auditor_model"] != "deterministic"

        fixed = client.post(f"/api/refinement/sessions/{sess_id}/auto-fix", json={})
        assert fixed.status_code == 200

        # Now status:ready publish succeeds
        pub = client.post(
            f"/api/refinement/sessions/{sess_id}/publish",
            json={"queue_label": "status:ready", "dry_run": False},
        )
        assert pub.status_code == 200
        assert pub.json()["session"]["stage"] == "published"
    finally:
        runtime.close()

