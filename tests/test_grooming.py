"""Comprehensive tests for Frontier providers, 3-layer ContextComposer, Grooming Studio engine, DoR, and API."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from software_factory.audit import AuditStore
from software_factory.config import (
    CollisionHotspotConfig,
    FactoryConfig,
    SanitizationConfig,
)
from software_factory.frontier import (
    AntigravityFrontierProvider,
    CustomCommandFrontierProvider,
    FrontierTurnRequest,
    build_repo_grooming_context,
    compose_grooming_prompt,
    default_frontier_registry,
    discover_agent_files,
    discover_grooming_overlay_skill,
    load_bundled_core_skill,
)
from software_factory.github_client import InMemoryGitHubControlPlane
from software_factory.grooming import (
    DraftEpic,
    DraftStory,
    GroomingDraft,
    GroomingEngine,
    GroomingStore,
    probe_open_pr_collisions,
    probe_sequence_counters,
    run_deterministic_dor_checks,
    run_sanitization_scan,
    toposort_draft_stories,
)
from software_factory.ui.runtime import FactoryRuntimeManager
from software_factory.ui.server import create_app


def _make_sample_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "sample-repo"
    (repo / "crates" / "veil-server" / "migrations").mkdir(parents=True)
    (repo / "crates" / "veil-server" / "src").mkdir(parents=True)
    (repo / ".agents" / "skills" / "factory-grooming" / "references").mkdir(parents=True)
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
grooming:
  skill: "factory-grooming"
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
    (repo / ".agents" / "skills" / "factory-grooming" / "SKILL.md").write_text(
        """\
---
name: factory-grooming
description: Repo overlay policy for Veil-style Rust workspace.
factory_role: grooming
---
Always verify EMBEDDED_MIGRATIONS contiguous numbering and ZeroizeOnDrop.
""",
        encoding="utf-8",
    )
    (repo / ".agents" / "skills" / "factory-grooming" / "references" / "learned-invariants.md").write_text(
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
        "factory-groom",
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

    overlay = discover_grooming_overlay_skill(repo)
    assert overlay is not None
    assert overlay.name == "factory-grooming"
    assert "Always assert HTTP status" in overlay.learned_invariants

    ctx = build_repo_grooming_context(
        repo,
        touched_subdirs=["crates/veil-server/src/http.rs"],
        extra_invariants=["Custom promoted invariant"],
    )
    prompt, label = compose_grooming_prompt(
        core_skill_name="factory-story-slicer",
        repo_context=ctx,
        task_body="## Task\nSlice epoch rotation.",
        json_schema={"type": "object"},
    )
    assert label == "factory-story-slicer+factory-grooming"
    assert "Zero network I/O inside DB transactions." in prompt
    assert "EMBEDDED_MIGRATIONS" in prompt
    assert "Custom promoted invariant" in prompt
    assert "deny.toml" in prompt


def test_deterministic_probes_dag_sanitization_and_dor(tmp_path: Path) -> None:
    repo = _make_sample_repo(tmp_path)
    ctx = build_repo_grooming_context(repo)

    seqs = probe_sequence_counters(repo, ctx.target_config.grooming.collision_hotspots)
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
    bad_draft = GroomingDraft(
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


def test_end_to_end_grooming_api_publish_and_lessons(tmp_path: Path) -> None:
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
    ctx_resp = client.get("/api/grooming/context")
    assert ctx_resp.status_code == 200
    assert ctx_resp.json()["repo_full_name"] == "zmad5306/VeilAITest"

    # 2. Create session & run Stages 2 -> 3 -> 4 -> 5
    sess = client.post(
        "/api/grooming/sessions",
        json={
            "title": "WKEK Epoch Rotation",
            "raw_input": "Add workspace key epoch rotation with 409 WKEK_EPOCH_STALE recovery.",
            "mode": "idea",
        },
    ).json()
    sid = sess["id"]

    g_resp = client.post(f"/api/grooming/sessions/{sid}/ground")
    assert g_resp.status_code == 200
    assert g_resp.json()["grounding"]["detected_stack"] == "rust"

    c_resp = client.post(f"/api/grooming/sessions/{sid}/clarify")
    assert c_resp.status_code == 200
    cards = c_resp.json()["refinement"]["decision_cards"]
    assert len(cards) >= 1

    d_resp = client.post(
        f"/api/grooming/sessions/{sid}/decisions",
        json={
            "selections": {cards[0]["id"]: cards[0]["options"][0]["id"]},
            "adr_mode_selected": "adr_pr_first",
        },
    )
    assert d_resp.status_code == 200

    s_resp = client.post(f"/api/grooming/sessions/{sid}/slice")
    assert s_resp.status_code == 200
    assert len(s_resp.json()["draft"]["stories"]) == 3

    # Stage 5 DoR initially fails on S3 (demo has deliberate vague AC + 2 edge cases)
    dor_resp = client.post(f"/api/grooming/sessions/{sid}/dor-audit")
    assert dor_resp.status_code == 200
    assert dor_resp.json()["dor_report"]["overall_passed"] is False

    # Publishing as status:ready must be blocked while DoR fails
    blocked_pub = client.post(
        f"/api/grooming/sessions/{sid}/publish",
        json={"queue_label": "status:ready", "dry_run": False},
    )
    assert blocked_pub.status_code == 400

    # Auto-Fix repairs failing gates & re-audits to 10/10 PASS
    fix_resp = client.post(f"/api/grooming/sessions/{sid}/auto-fix")
    assert fix_resp.status_code == 200
    assert fix_resp.json()["dor_report"]["overall_passed"] is True

    # Dry-run preview
    dry_resp = client.post(
        f"/api/grooming/sessions/{sid}/publish",
        json={"queue_label": "status:ready", "dry_run": True},
    )
    assert dry_resp.status_code == 200
    assert dry_resp.json()["publish_result"]["dry_run"] is True
    assert len(dry_resp.json()["publish_result"]["mutations"]) >= 5

    # Live atomic publish creates Epic + 3 topologically wired Stories + Sub-issues + ADR PR
    pub_resp = client.post(
        f"/api/grooming/sessions/{sid}/publish",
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
    les_resp = client.get("/api/grooming/lessons")
    assert les_resp.status_code == 200
    lessons = les_resp.json()["lessons"]
    assert len(lessons) >= 1
    prom_resp = client.post(
        f"/api/grooming/lessons/{lessons[0]['id']}/promote",
        json={"open_pr": True},
    )
    assert prom_resp.status_code == 200
    assert prom_resp.json()["lesson"]["status"] == "promoted"

    # Overlay Scaffold
    scaf_resp = client.post("/api/grooming/scaffold-overlay", json={"open_pr": False})
    assert scaf_resp.status_code == 200
    assert "factory_role: grooming" in scaf_resp.json()["content"]

    runtime.close()


def test_grooming_store_persistence_roundtrip(tmp_path: Path) -> None:
    store = GroomingStore(tmp_path / "groom.sqlite")
    cfg = FactoryConfig(target_repo="owner/repo", state_dir=tmp_path)
    gh = InMemoryGitHubControlPlane("owner/repo")
    engine = GroomingEngine(config=cfg, store=store, github_provider=lambda: gh, demo_mode=True)
    sess = engine.create_session(title="Persist Me", raw_input="Details")
    loaded = store.get_session(sess.id)
    assert loaded is not None
    assert loaded.title == "Persist Me"
    assert store.delete_session(sess.id) is True
    assert store.get_session(sess.id) is None
