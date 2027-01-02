"""Tests for the Frontier Block Resolver (diagnosis, deterministic verification, daemon, CLI, and Web API)."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from typer.testing import CliRunner

from vibefab.audit import AuditStore, compute_run_provenance
from vibefab.block_resolver import (
    BLOCK_RESOLVER_COMMENT_MARKER,
    count_prior_block_resolutions,
    merge_depends_on_into_body,
)
from vibefab.cli import app as cli_app
from vibefab.config import BlockResolverConfig, FactoryConfig
from vibefab.frontier.base import (
    FrontierProvider,
    FrontierProviderError,
    FrontierTurnRequest,
    FrontierTurnResult,
)
from vibefab.frontier.claude import ClaudeFrontierProvider
from vibefab.github_client import InMemoryGitHubControlPlane
from vibefab.models import ArchitectOutput, RoleName, RunSummary, StatusLabel, TokenUsage
from vibefab.orchestrator import FactoryOrchestrator
from vibefab.plan_cache import load_cached_plan, save_cached_plan
from vibefab.scheduler import build_queue_snapshot, select_next_work_items
from vibefab.ui.runtime import FactoryRuntimeManager
from vibefab.ui.server import create_app


class _ScriptedFrontierProvider(FrontierProvider):
    """Test FrontierProvider that runs an optional worktree callback and returns a scripted payload."""

    name = "mock"
    default_model = "mock-frontier"
    default_effort = "high"

    def __init__(
        self,
        *,
        payload: dict[str, Any] | None = None,
        on_turn: Callable[[FrontierTurnRequest], None] | None = None,
        error: str | None = None,
    ) -> None:
        super().__init__()
        self._payload = payload or {}
        self._on_turn = on_turn
        self._error = error
        self.requests: list[FrontierTurnRequest] = []

    def is_available(self) -> tuple[bool, str]:
        return True, "scripted"

    def run_turn(
        self,
        request: FrontierTurnRequest,
        *,
        on_event: Callable[[dict[str, Any]], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> FrontierTurnResult:
        self.requests.append(request)
        if self._error:
            raise FrontierProviderError(self._error)
        if self._on_turn is not None:
            self._on_turn(request)
        return FrontierTurnResult(
            provider="mock",
            model=request.model or "mock-frontier",
            effort=request.effort or "high",
            payload=dict(self._payload),
            raw_text=json.dumps(self._payload),
            usage=TokenUsage(prompt_tokens=400, completion_tokens=150, estimated_cost_usd=0.012),
            duration_seconds=0.1,
        )


def _base_payload(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "category": "code_or_test_failure",
        "action": "code_fix_applied",
        "root_cause": "Missing subtract function caused tests to fail.",
        "resolution_summary": "Implemented subtract() in calculator.py and added passing unit test.",
        "evidence": ["calculator.py:subtract", "pytest -q exited 0"],
        "commit_message": "fix: implement subtract and resolve blocked issue",
        "pr_title": "fix(#1): implement subtract",
        "updated_issue_title": "",
        "updated_issue_body": "",
        "prerequisites_to_create": [],
        "existing_prerequisite_numbers": [],
        "suggested_splits": [],
        "human_action_required": "",
        "suspected_factory_bug": False,
    }
    data.update(overrides)
    return data


def _make_config(origin: Path, tmp_path: Path, **br_overrides: Any) -> FactoryConfig:
    return FactoryConfig(
        target_repo="acme/calc",
        default_branch="main",
        state_dir=tmp_path / "state",
        repo_clone_url=str(origin),
        block_resolver=BlockResolverConfig(**br_overrides),
    )


def test_code_fix_applied_verifies_pushes_opens_pr_and_moves_to_ready_for_merge(
    disposable_repo: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    origin, _seed = disposable_repo
    cfg = _make_config(origin, tmp_path)
    gh = InMemoryGitHubControlPlane(repo="acme/calc")
    issue = gh.create_issue(
        title="Add subtract function",
        body="Implement `subtract(a, b)` in `calculator.py`.\n\n## Acceptance Criteria\n- `subtract(5, 2) == 3`",
        labels=[StatusLabel.NEEDS_HUMAN.value, "priority:P1"],
    )

    def _apply_fix(req: FrontierTurnRequest) -> None:
        calc = req.worktree_path / "calculator.py"
        calc.write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n\n"
            "def subtract(a: int, b: int) -> int:\n    return a - b\n",
            encoding="utf-8",
        )
        tests = req.worktree_path / "test_calculator.py"
        tests.write_text(
            "from calculator import add, subtract\n\n\n"
            "def test_add() -> None:\n    assert add(2, 3) == 5\n\n\n"
            "def test_subtract() -> None:\n    assert subtract(5, 2) == 3\n",
            encoding="utf-8",
        )

    provider = _ScriptedFrontierProvider(payload=_base_payload(), on_turn=_apply_fix)
    events: list[dict[str, Any]] = []
    orch = FactoryOrchestrator(
        config=cfg,
        github=gh,
        block_resolver_provider=provider,
        on_event=events.append,
    )

    summary = orch.run_block_resolver(issue.number)

    assert summary.final_status == StatusLabel.READY_FOR_MERGE
    assert summary.pr_number is not None
    assert summary.run_id.startswith(f"resolve-{issue.number}-")

    updated_issue = gh.get_issue(issue.number)
    assert updated_issue.has_label(StatusLabel.READY_FOR_MERGE.value)
    assert count_prior_block_resolutions(updated_issue) == 1
    assert gh.find_open_pr_for_issue(issue.number) is not None

    # Verify audit provenance and daily counter
    role_events = orch.audit.get_role_events(summary.run_id)
    assert len(role_events) == 1
    assert role_events[0]["role"] == RoleName.BLOCK_RESOLVER.value
    prov = compute_run_provenance(role_events)
    assert prov["used_block_resolver"] is True
    assert prov["frontier_calls_by_purpose"]["block_resolver"] == 1
    assert orch.audit.count_block_resolutions_since(hours=24, target_repo="acme/calc") == 1
    assert any(e.get("type") == "block_resolver_verification" and e.get("passed") for e in events)
    assert provider.requests[0].read_only is False


def test_code_fix_fails_closed_when_deterministic_verification_fails(
    disposable_repo: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    origin, _seed = disposable_repo
    cfg = _make_config(origin, tmp_path)
    gh = InMemoryGitHubControlPlane(repo="acme/calc")
    issue = gh.create_issue(
        title="Broken fix attempt",
        body="Fix failing test.",
        labels=[StatusLabel.NEEDS_HUMAN.value],
    )

    def _apply_broken_fix(req: FrontierTurnRequest) -> None:
        (req.worktree_path / "calculator.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a - b\n",
            encoding="utf-8",
        )

    provider = _ScriptedFrontierProvider(payload=_base_payload(), on_turn=_apply_broken_fix)
    orch = FactoryOrchestrator(config=cfg, github=gh, block_resolver_provider=provider)

    summary = orch.run_block_resolver(issue.number)

    assert summary.final_status == StatusLabel.NEEDS_HUMAN
    assert summary.pr_number is None
    assert "verification" in summary.reason.lower()
    assert gh.find_open_pr_for_issue(issue.number) is None
    assert gh.get_issue(issue.number).has_label(StatusLabel.NEEDS_HUMAN.value)


def test_code_fix_fails_closed_when_diff_is_empty(
    disposable_repo: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    origin, _seed = disposable_repo
    cfg = _make_config(origin, tmp_path)
    gh = InMemoryGitHubControlPlane(repo="acme/calc")
    issue = gh.create_issue(
        title="No-op code fix",
        body="Should fail closed.",
        labels=[StatusLabel.NEEDS_HUMAN.value],
    )

    provider = _ScriptedFrontierProvider(payload=_base_payload())
    orch = FactoryOrchestrator(config=cfg, github=gh, block_resolver_provider=provider)

    summary = orch.run_block_resolver(issue.number)

    assert summary.final_status == StatusLabel.NEEDS_HUMAN
    assert "zero code diff" in summary.reason.lower()


def test_create_prerequisites_dedupes_wires_depends_on_and_requeues(
    disposable_repo: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    origin, _seed = disposable_repo
    cfg = _make_config(origin, tmp_path)
    gh = InMemoryGitHubControlPlane(repo="acme/calc")
    existing_prereq = gh.create_issue(
        title="Add shared math helpers",
        body="Existing open issue.",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )
    blocked = gh.create_issue(
        title="Add matrix multiplication",
        body="Needs vector helpers and shared math helpers.",
        labels=[StatusLabel.BLOCKED.value, "priority:P2"],
    )

    provider = _ScriptedFrontierProvider(
        payload=_base_payload(
            category="missing_prerequisite",
            action="create_prerequisites_and_requeue",
            root_cause="Vector helper module does not exist yet.",
            resolution_summary="Created vector helper prerequisite and linked existing math helper.",
            prerequisites_to_create=[
                {
                    "title": "Add shared math helpers",  # duplicate of existing open issue!
                    "body": "Duplicate should not be recreated.",
                    "priority": "P1",
                },
                {
                    "title": "Implement vector dot product helper",
                    "body": "## Acceptance Criteria\n- Add `dot(u, v)` with tests.",
                    "priority": "P0",
                },
            ],
            existing_prerequisite_numbers=[],
        )
    )
    orch = FactoryOrchestrator(config=cfg, github=gh, block_resolver_provider=provider)

    summary = orch.run_block_resolver(blocked.number)

    assert summary.final_status == StatusLabel.READY
    all_issues = gh.list_issues(state="all")
    # Only 1 new prerequisite created (the duplicate title reused existing_prereq)
    assert len(all_issues) == 3
    new_prereq = [i for i in all_issues if i.number not in {existing_prereq.number, blocked.number}][0]
    assert new_prereq.has_label(StatusLabel.READY.value)
    assert new_prereq.has_label("priority:P0")

    updated_blocked = gh.get_issue(blocked.number)
    assert updated_blocked.has_label(StatusLabel.READY.value)
    assert f"#{existing_prereq.number}" in updated_blocked.body
    assert f"#{new_prereq.number}" in updated_blocked.body

    # Scheduler must now place blocked issue in waiting_on_dependencies!
    snap = build_queue_snapshot(all_issues)
    waiting = dict(snap.waiting_on_dependencies)
    assert blocked.number in waiting
    assert set(waiting[blocked.number]) == {existing_prereq.number, new_prereq.number}


def test_update_issue_route_rescope_close_already_done_and_invalidate_plan(
    disposable_repo: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    origin, _seed = disposable_repo
    cfg = _make_config(origin, tmp_path)
    gh = InMemoryGitHubControlPlane(repo="acme/calc")

    # 1. update_issue_and_requeue (also clears cached plan)
    iss_spec = gh.create_issue(
        title="Bad spec",
        body="References wrong path `calc_old.py`.",
        labels=[StatusLabel.BLOCKED.value],
    )
    save_cached_plan(
        cfg.plan_cache_dir,
        target_repo=cfg.target_repo,
        issue_number=iss_spec.number,
        fingerprint="fp-1",
        source_run_id="run-prior",
        source_model="local",
        source_route="local",
        architect_output=ArchitectOutput(
            decision="proceed",
            plan_summary="Initial plan",
            files_to_modify=["calculator.py"],
        ),
    )
    orch1 = FactoryOrchestrator(
        config=cfg,
        github=gh,
        block_resolver_provider=_ScriptedFrontierProvider(
            payload=_base_payload(
                category="spec_or_dependency_error",
                action="update_issue_and_requeue",
                updated_issue_title="Fixed spec",
                updated_issue_body="Use `calculator.py` instead.",
                resolution_summary="Corrected target module path.",
            )
        ),
    )
    s1 = orch1.run_block_resolver(iss_spec.number)
    assert s1.final_status == StatusLabel.READY
    assert gh.get_issue(iss_spec.number).title == "Fixed spec"
    assert "calculator.py" in gh.get_issue(iss_spec.number).body
    assert (
        load_cached_plan(
            cfg.plan_cache_dir,
            target_repo=cfg.target_repo,
            issue_number=iss_spec.number,
            expected_fingerprint="fp-1",
        )
        is None
    )

    # 2. route_to_rescope
    iss_big = gh.create_issue(
        title="Rewrite entire system",
        body="Too big.",
        labels=[StatusLabel.NEEDS_HUMAN.value],
    )
    orch2 = FactoryOrchestrator(
        config=cfg,
        github=gh,
        block_resolver_provider=_ScriptedFrontierProvider(
            payload=_base_payload(
                category="oversized_scope",
                action="route_to_rescope",
                suggested_splits=["Part 1: core", "Part 2: CLI"],
                resolution_summary="Needs decomposition.",
            )
        ),
    )
    s2 = orch2.run_block_resolver(iss_big.number)
    assert s2.final_status == StatusLabel.NEEDS_RESCOPE
    assert gh.get_issue(iss_big.number).has_label(StatusLabel.NEEDS_RESCOPE.value)

    # 3. close_already_done WITH evidence vs WITHOUT evidence
    iss_done = gh.create_issue(
        title="Implement add()",
        body="Add add(a, b).",
        labels=[StatusLabel.BLOCKED.value],
    )
    orch3 = FactoryOrchestrator(
        config=cfg,
        github=gh,
        block_resolver_provider=_ScriptedFrontierProvider(
            payload=_base_payload(
                category="already_implemented",
                action="close_already_done",
                evidence=["calculator.py:1 defines add(a, b)", "test_calculator.py:test_add passes"],
                resolution_summary="Already implemented on main.",
            )
        ),
    )
    s3 = orch3.run_block_resolver(iss_done.number)
    assert s3.final_status == StatusLabel.DONE
    assert gh.get_issue(iss_done.number).state == "closed"

    iss_no_ev = gh.create_issue(
        title="Claimed done without evidence",
        body="Needs proof.",
        labels=[StatusLabel.BLOCKED.value],
    )
    orch4 = FactoryOrchestrator(
        config=cfg,
        github=gh,
        block_resolver_provider=_ScriptedFrontierProvider(
            payload=_base_payload(
                category="already_implemented",
                action="close_already_done",
                evidence=[],
                resolution_summary="Looks done.",
            )
        ),
    )
    s4 = orch4.run_block_resolver(iss_no_ev.number)
    assert s4.final_status == StatusLabel.NEEDS_HUMAN
    assert gh.get_issue(iss_no_ev.number).state == "open"


def test_provider_error_and_human_escalation_fail_closed(
    disposable_repo: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    origin, _seed = disposable_repo
    cfg = _make_config(origin, tmp_path)
    gh = InMemoryGitHubControlPlane(repo="acme/calc")
    iss1 = gh.create_issue(title="Needs secret", body="Needs STRIPE_KEY.", labels=[StatusLabel.NEEDS_HUMAN.value])
    iss2 = gh.create_issue(title="Provider crash", body="Crash test.", labels=[StatusLabel.BLOCKED.value])

    orch_human = FactoryOrchestrator(
        config=cfg,
        github=gh,
        block_resolver_provider=_ScriptedFrontierProvider(
            payload=_base_payload(
                category="human_decision_required",
                action="escalate_needs_human",
                root_cause="Missing STRIPE_API_KEY in CI secrets.",
                resolution_summary="Cannot proceed without credentials.",
                human_action_required="Add STRIPE_API_KEY to repository secrets and re-queue.",
            )
        ),
    )
    s1 = orch_human.run_block_resolver(iss1.number)
    assert s1.final_status == StatusLabel.NEEDS_HUMAN
    assert any("STRIPE_API_KEY" in c.body for c in gh.get_issue(iss1.number).comments)

    orch_err = FactoryOrchestrator(
        config=cfg,
        github=gh,
        block_resolver_provider=_ScriptedFrontierProvider(error="CLI timed out"),
    )
    s2 = orch_err.run_block_resolver(iss2.number)
    assert s2.final_status == StatusLabel.NEEDS_HUMAN
    assert "CLI timed out" in s2.reason


def test_daemon_scheduler_and_caps_prevent_infinite_loops(
    disposable_repo: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    origin, _seed = disposable_repo
    gh = InMemoryGitHubControlPlane(repo="acme/calc")
    blocked = gh.create_issue(title="Blocked story", body="Stuck.", labels=[StatusLabel.BLOCKED.value])

    # Default run_in_daemon=False -> run_next() ignores blocked issue
    cfg_off = _make_config(origin, tmp_path / "off", run_in_daemon=False)
    orch_off = FactoryOrchestrator(
        config=cfg_off,
        github=gh,
        block_resolver_provider=_ScriptedFrontierProvider(
            payload=_base_payload(
                category="human_decision_required",
                action="escalate_needs_human",
                human_action_required="Needs human.",
            )
        ),
    )
    assert orch_off.run_next() is None

    # Enable run_in_daemon=True with max_attempts_per_issue=1 -> runs ONCE, then skips
    cfg_on = _make_config(
        origin,
        tmp_path / "on",
        run_in_daemon=True,
        max_attempts_per_issue=1,
        max_daily_resolutions=5,
    )
    orch_on = FactoryOrchestrator(
        config=cfg_on,
        github=gh,
        block_resolver_provider=_ScriptedFrontierProvider(
            payload=_base_payload(
                category="human_decision_required",
                action="escalate_needs_human",
                human_action_required="Still needs human.",
            )
        ),
    )
    first = orch_on.run_next()
    assert first is not None
    assert first.issue_number == blocked.number
    assert first.final_status == StatusLabel.NEEDS_HUMAN
    assert count_prior_block_resolutions(gh.get_issue(blocked.number)) == 1

    # Second run_next() must skip because max_attempts_per_issue=1 is reached
    assert orch_on.eligible_block_resolver_issues(gh.list_issues(state="all")) == []
    assert orch_on.run_next() is None

    # Verify scheduler marks resolve_block as non-GPU (requires_local_llm=False)
    iss_fresh = gh.create_issue(title="Another blocked", body="Stuck.", labels=[StatusLabel.BLOCKED.value])
    cands = select_next_work_items(
        gh.list_issues(state="all"),
        include_block_resolver=True,
        eligible_resolve_block_issues=[iss_fresh.number],
        allow_local_llm=False,
        allow_non_gpu=True,
    )
    assert len(cands) == 1
    assert cands[0].kind == "resolve_block"
    assert cands[0].issue_number == iss_fresh.number
    assert cands[0].requires_local_llm is False


def test_ui_api_overview_and_resolve_block_endpoint(tmp_path: Path) -> None:
    cfg = FactoryConfig(
        target_repo="acme/demo",
        state_dir=tmp_path / "state",
        block_resolver=BlockResolverConfig(provider="antigravity", model="gemini-4-neon", effort="high"),
    )
    gh = InMemoryGitHubControlPlane(repo="acme/demo")
    blocked = gh.create_issue(title="Stuck issue", body="Blocked.", labels=[StatusLabel.BLOCKED.value])
    closed = gh.create_issue(title="Closed issue", body="Done.", labels=[StatusLabel.DONE.value])
    gh.close_issue(closed.number)

    called: list[tuple[int, bool]] = []

    def _fake_runner(
        issue_number: int,
        provider: str | None,
        model: str | None,
        effort: str | None,
        force: bool,
        on_event: Callable[[dict[str, Any]], None],
    ) -> RunSummary:
        called.append((issue_number, force))
        gh.set_status_label(issue_number, StatusLabel.READY)
        return RunSummary(
            run_id=f"resolve-{issue_number}-test",
            target_repo="acme/demo",
            issue_number=issue_number,
            issue_title="Stuck issue",
            final_status=StatusLabel.READY,
            branch_name=f"vibefab/issue-{issue_number}-stuck-issue",
            reason="Resolved via mock runner.",
        )

    runtime = FactoryRuntimeManager(
        config=cfg,
        github=gh,
        audit=AuditStore(cfg.audit_db_path, cfg.audit_artifacts_dir),
        custom_block_resolver_runner=_fake_runner,
    )
    try:
        client = TestClient(create_app(runtime))
        ov = client.get("/api/overview").json()
        assert ov["block_resolver"]["enabled"] is True
        assert ov["block_resolver"]["provider"] == "antigravity"
        assert ov["block_resolver"]["run_in_daemon"] is False

        # Reject closed issue synchronously with 400
        bad = client.post("/api/actions/resolve-block", json={"issue_number": closed.number})
        assert bad.status_code == 400

        # Launch resolve-block on blocked issue
        resp = client.post("/api/actions/resolve-block", json={"issue_number": blocked.number})
        assert resp.status_code == 200
        body = resp.json()
        assert body["started"] is True
        assert body["mode"] == "block_resolver"
        assert body["issue_number"] == blocked.number

        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline and not called:
            time.sleep(0.02)
        assert called == [(blocked.number, True)]
    finally:
        runtime.close()


def test_merge_depends_on_into_body_and_claude_read_only_flag(tmp_path: Path) -> None:
    assert "Depends on: #2, #3" in merge_depends_on_into_body(
        "Summary text.", [2, 3], self_number=5
    )
    assert (
        merge_depends_on_into_body("Depends on: #1\n\nBody.", [2, 1, 5], self_number=5)
        == "Depends on: #1, #2\n\nBody."
    )

    claude = ClaudeFrontierProvider()
    cmd_ro, _, _ = claude.build_command(
        FrontierTurnRequest(prompt="diag", worktree_path=tmp_path, read_only=True)
    )
    assert "--permission-mode" not in cmd_ro

    cmd_rw, _, _ = claude.build_command(
        FrontierTurnRequest(prompt="fix", worktree_path=tmp_path, read_only=False)
    )
    assert "--permission-mode" in cmd_rw
    assert "acceptEdits" in cmd_rw


def test_cli_resolve_block_list_providers() -> None:
    runner = CliRunner()
    res = runner.invoke(cli_app, ["resolve-block", "--list-providers"])
    assert res.exit_code == 0
    assert "antigravity" in res.stdout
    assert "claude" in res.stdout
    assert "codex" in res.stdout


def test_block_resolver_marker_constant_present() -> None:
    assert BLOCK_RESOLVER_COMMENT_MARKER == "<!-- vibefab-block-resolver -->"


def test_merge_depends_on_preserves_yaml_meta_and_frontmatter() -> None:
    from vibefab.issue_parser import parse_issue_metadata
    from vibefab.models import GitHubIssue

    # Case 1: <!-- vibefab-meta --> with bracketed YAML list + merge_tier override
    body_meta = (
        "<!-- vibefab-meta\n"
        "depends_on: [#15]\n"
        "merge_tier: deep\n"
        "-->\n\n"
        "Implement feature.\n"
    )
    updated = merge_depends_on_into_body(body_meta, [8, 15], self_number=13)
    assert 'depends_on: ["#15", "#8"]' in updated
    meta = parse_issue_metadata(GitHubIssue(number=13, title="Test", body=updated))
    assert meta.depends_on == [8, 15]
    assert meta.uat.tier == "deep"

    # Case 2: <!-- factory-meta --> with scalar YAML value -> becomes valid YAML list
    body_factory = "<!-- factory-meta\ndepends_on: #4\nmerge_effort: xhigh\n-->\nBody."
    updated_factory = merge_depends_on_into_body(body_factory, [9], self_number=20)
    meta_factory = parse_issue_metadata(GitHubIssue(number=20, title="Test", body=updated_factory))
    assert meta_factory.depends_on == [4, 9]
    assert meta_factory.uat.effort == "xhigh"

    # Case 3: YAML frontmatter with integer list
    body_fm = "---\ndepends_on: [3]\npriority: P0\n---\n\nStory body."
    updated_fm = merge_depends_on_into_body(body_fm, [7], self_number=10)
    meta_fm = parse_issue_metadata(GitHubIssue(number=10, title="Test", body=updated_fm))
    assert meta_fm.depends_on == [3, 7]


def test_code_fix_fails_closed_on_production_stubs_and_protected_paths(
    disposable_repo: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    origin, _seed = disposable_repo
    cfg = _make_config(origin, tmp_path)
    gh = InMemoryGitHubControlPlane(repo="acme/calc")

    # 1. Production stub (raise NotImplementedError) must fail diff integrity guard
    iss_stub = gh.create_issue(
        title="Add multiply with stub",
        body="Implement multiply.",
        labels=[StatusLabel.NEEDS_HUMAN.value],
    )

    def _apply_stub(req: FrontierTurnRequest) -> None:
        (req.worktree_path / "calculator.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n\n\n"
            'def multiply(a: int, b: int) -> int:\n    raise NotImplementedError("TODO")\n',
            encoding="utf-8",
        )

    orch_stub = FactoryOrchestrator(
        config=cfg,
        github=gh,
        block_resolver_provider=_ScriptedFrontierProvider(payload=_base_payload(), on_turn=_apply_stub),
    )
    s_stub = orch_stub.run_block_resolver(iss_stub.number)
    assert s_stub.final_status == StatusLabel.NEEDS_HUMAN
    assert s_stub.pr_number is None
    assert "integrity" in s_stub.reason.lower()
    assert gh.find_open_pr_for_issue(iss_stub.number) is None

    # 2. Modifying a protected/frozen path (.github/workflows/ci.yml) must fail closed
    iss_prot = gh.create_issue(
        title="Touches workflow",
        body="Should not modify CI workflows.",
        labels=[StatusLabel.NEEDS_HUMAN.value],
    )

    def _touch_protected(req: FrontierTurnRequest) -> None:
        wf = req.worktree_path / ".github" / "workflows" / "ci.yml"
        wf.parent.mkdir(parents=True, exist_ok=True)
        wf.write_text("name: hacked\n", encoding="utf-8")

    orch_prot = FactoryOrchestrator(
        config=cfg,
        github=gh,
        block_resolver_provider=_ScriptedFrontierProvider(
            payload=_base_payload(), on_turn=_touch_protected
        ),
    )
    s_prot = orch_prot.run_block_resolver(iss_prot.number)
    assert s_prot.final_status == StatusLabel.NEEDS_HUMAN
    assert s_prot.pr_number is None
    assert "frozen/protected" in s_prot.reason.lower()
    assert gh.find_open_pr_for_issue(iss_prot.number) is None


def test_create_prerequisites_blocks_direct_and_transitive_cycles(
    disposable_repo: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    origin, _seed = disposable_repo
    cfg = _make_config(origin, tmp_path)
    gh = InMemoryGitHubControlPlane(repo="acme/calc")

    iss_a = gh.create_issue(title="Issue A", body="Root story.", labels=[StatusLabel.BLOCKED.value])
    iss_b = gh.create_issue(
        title="Issue B",
        body=f"Depends on: #{iss_a.number}\n",
        labels=[StatusLabel.READY.value],
    )
    iss_c = gh.create_issue(
        title="Issue C",
        body=f"Depends on: #{iss_b.number}\n",
        labels=[StatusLabel.READY.value],
    )

    # Linking iss_c (transitive cycle C -> B -> A) or iss_b (direct cycle B -> A) must fail closed
    orch = FactoryOrchestrator(
        config=cfg,
        github=gh,
        block_resolver_provider=_ScriptedFrontierProvider(
            payload=_base_payload(
                category="missing_prerequisite",
                action="create_prerequisites_and_requeue",
                existing_prerequisite_numbers=[iss_b.number, iss_c.number],
                prerequisites_to_create=[],
            )
        ),
    )
    summary = orch.run_block_resolver(iss_a.number)
    assert summary.final_status == StatusLabel.NEEDS_HUMAN
    assert "cycle" in summary.reason.lower()
    assert f"#{iss_b.number}" not in gh.get_issue(iss_a.number).body
    assert f"#{iss_c.number}" not in gh.get_issue(iss_a.number).body


def test_run_block_resolver_cleans_up_docker_workspace_and_records_finish_on_crash(
    disposable_repo: tuple[Path, Path],
    tmp_path: Path,
) -> None:
    import pytest

    from vibefab.config import ResolvedSandboxConfig
    from vibefab.workspace.base import WorkspaceHandle
    from vibefab.workspace.docker_runner import DockerWorkspaceRunner

    origin, _seed = disposable_repo
    gh = InMemoryGitHubControlPlane(repo="acme/calc")
    iss1 = gh.create_issue(title="Docker cleanup test", body="Body.", labels=[StatusLabel.BLOCKED.value])
    iss2 = gh.create_issue(title="Keep worktree stop test", body="Body.", labels=[StatusLabel.BLOCKED.value])
    iss3 = gh.create_issue(title="Crash audit finish test", body="Body.", labels=[StatusLabel.BLOCKED.value])

    class _FakeDockerRunner(DockerWorkspaceRunner):
        def __init__(self, inner: Any) -> None:
            self._inner = inner
            self.cleaned: list[int] = []
            self.stopped: list[int] = []

        def cleanup_workspace(self, handle: WorkspaceHandle) -> None:
            self.cleaned.append(handle.issue_number)
            self._inner.cleanup_workspace(handle)

        def stop_container(self, handle: WorkspaceHandle) -> None:
            self.stopped.append(handle.issue_number)

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    # 1. keep_worktree=False must call active_workspace.cleanup_workspace(handle)
    cfg1 = _make_config(origin, tmp_path / "docker_clean")
    orch1 = FactoryOrchestrator(
        config=cfg1,
        github=gh,
        keep_worktree=False,
        block_resolver_provider=_ScriptedFrontierProvider(
            payload=_base_payload(
                category="human_decision_required",
                action="escalate_needs_human",
                human_action_required="Needs review.",
            )
        ),
    )
    fake_docker1 = _FakeDockerRunner(orch1.workspace)
    orch1._resolve_workspace_for_run = lambda h, tc, *, run_id: (  # type: ignore[method-assign]
        fake_docker1,
        ResolvedSandboxConfig(backend="docker"),
    )
    orch1.run_block_resolver(iss1.number)
    assert fake_docker1.cleaned == [iss1.number]
    assert fake_docker1.stopped == []

    # 2. keep_worktree=True must call active_workspace.stop_container(handle)
    cfg2 = _make_config(origin, tmp_path / "docker_keep")
    orch2 = FactoryOrchestrator(
        config=cfg2,
        github=gh,
        keep_worktree=True,
        block_resolver_provider=_ScriptedFrontierProvider(
            payload=_base_payload(
                category="human_decision_required",
                action="escalate_needs_human",
                human_action_required="Needs review.",
            )
        ),
    )
    fake_docker2 = _FakeDockerRunner(orch2.workspace)
    orch2._resolve_workspace_for_run = lambda h, tc, *, run_id: (  # type: ignore[method-assign]
        fake_docker2,
        ResolvedSandboxConfig(backend="docker"),
    )
    orch2.run_block_resolver(iss2.number)
    assert fake_docker2.cleaned == []
    assert fake_docker2.stopped == [iss2.number]

    # 3. Uncaught exception in _resolve_workspace_for_run must finish audit run & emit run_finished
    cfg3 = _make_config(origin, tmp_path / "crash")
    events: list[dict[str, Any]] = []
    orch3 = FactoryOrchestrator(
        config=cfg3,
        github=gh,
        on_event=events.append,
        block_resolver_provider=_ScriptedFrontierProvider(payload=_base_payload()),
    )

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("docker daemon unavailable")

    orch3._resolve_workspace_for_run = _boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="docker daemon unavailable"):
        orch3.run_block_resolver(iss3.number)

    runs = orch3.audit.list_runs_for_issue(iss3.number, target_repo=cfg3.target_repo)
    assert len(runs) == 1
    assert runs[0].final_status == StatusLabel.NEEDS_HUMAN
    assert "docker daemon unavailable" in runs[0].reason
    assert any(ev.get("type") == "run_finished" for ev in events)


def test_factory_config_inherits_frontier_provider_options_into_block_resolver() -> None:
    """When `block_resolver` is omitted or lacks `providers`, FactoryConfig must inherit
    configured Antigravity/CLI provider options (e.g. headless SSH_CONNECTION &
    dangerously_skip_permissions) from fallback/merge rather than silently falling back."""
    cfg = FactoryConfig.model_validate(
        {
            "target_repo": "acme/calc",
            "fallback": {
                "enabled": True,
                "provider": "antigravity",
                "providers": {
                    "antigravity": {
                        "binary": "agy",
                        "mode": "auto",
                        "sandbox": False,
                        "dangerously_skip_permissions": True,
                        "env": {"SSH_CONNECTION": "127.0.0.1 0 127.0.0.1 22"},
                    }
                },
            },
        }
    )
    br_opts = cfg.block_resolver.provider_options("antigravity")
    assert br_opts["dangerously_skip_permissions"] is True
    assert br_opts["env"] == {"SSH_CONNECTION": "127.0.0.1 0 127.0.0.1 22"}

    # Explicit block_resolver.providers override is preserved untouched
    cfg_explicit = FactoryConfig.model_validate(
        {
            "target_repo": "acme/calc",
            "fallback": {
                "providers": {
                    "antigravity": {"dangerously_skip_permissions": True},
                }
            },
            "block_resolver": {
                "providers": {
                    "antigravity": {"dangerously_skip_permissions": False},
                }
            },
        }
    )
    assert cfg_explicit.block_resolver.provider_options("antigravity")["dangerously_skip_permissions"] is False


def test_count_prior_block_resolutions_ignores_provider_errors() -> None:
    """A transient/config Provider Error comment must not consume the issue's resolution attempt cap."""
    from vibefab.block_resolver import BLOCK_RESOLVER_COMMENT_MARKER, count_prior_block_resolutions
    from vibefab.models import GitHubIssue, IssueComment

    iss = GitHubIssue(
        number=84,
        title="Sandbox issue",
        comments=[
            IssueComment(
                id=1,
                body=f"{BLOCK_RESOLVER_COMMENT_MARKER}\n### VibeFab Frontier Block Resolver — Provider Error\n- Error: boom",
            )
        ],
    )
    assert count_prior_block_resolutions(iss) == 0

    iss.comments.append(
        IssueComment(
            id=2,
            body=f"{BLOCK_RESOLVER_COMMENT_MARKER}\n### VibeFab Frontier Block Resolver — Needs Human Input\n- Action: escalate",
        )
    )
    assert count_prior_block_resolutions(iss) == 1


def test_antigravity_error_envelope_surfaces_detail_and_stderr(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """When agy exits with status=error/finished_reason=error and no output, include the
    envelope error message and stderr snippet in FrontierProviderError."""
    import io
    import json

    import pytest

    from vibefab.frontier.antigravity import AntigravityFrontierProvider
    from vibefab.frontier.base import FrontierProviderError

    provider = AntigravityFrontierProvider(options={"binary": "agy", "stream_json": True})
    monkeypatch.setattr(provider, "is_available", lambda: (True, "ok"))

    err_line = json.dumps(
        {
            "event": "result",
            "result": {
                "status": "error",
                "finished_reason": "error",
                "error": {"message": "Headless auth requires SSH_CONNECTION"},
            },
        }
    )

    class _FakeProc:
        def __init__(self, *_a: Any, **_kw: Any) -> None:
            self.stdout = io.StringIO(err_line + "\n")
            self.stderr = io.StringIO("warning: permission_mode fallback\n")
            self.returncode = 1

        def poll(self) -> int:
            return self.returncode

        def wait(self, timeout: float | None = None) -> int:
            del timeout
            return self.returncode

    monkeypatch.setattr("subprocess.Popen", _FakeProc)

    req = FrontierTurnRequest(
        prompt="Diagnose #84",
        worktree_path=tmp_path,
        model="gemini-4-neon",
        effort="high",
        stage="block_resolver",
    )
    with pytest.raises(FrontierProviderError) as exc_info:
        provider.run_turn(req)
    msg = str(exc_info.value)
    assert "Headless auth requires SSH_CONNECTION" in msg
    assert "permission_mode fallback" in msg


def test_select_eligible_block_resolver_issues_hydrates_comments_and_checks_audit(
    tmp_path: Path,
) -> None:
    """When list_issues() omits comment bodies (like real GitHub REST API),
    select_eligible_block_resolver_issues must consult SQLite audit history AND hydrate
    comments via get_issue() so capped issues are NEVER re-dispatched in a loop."""
    from vibefab.audit import AuditStore
    from vibefab.block_resolver import (
        BLOCK_RESOLVER_COMMENT_MARKER,
        select_eligible_block_resolver_issues,
    )
    from vibefab.models import GitHubIssue, IssueComment, RoleName, TokenUsage

    cfg = FactoryConfig(target_repo="acme/veil")
    cfg.block_resolver.enabled = True
    cfg.block_resolver.max_attempts_per_issue = 1
    cfg.block_resolver.max_daily_resolutions = 5
    audit = AuditStore(tmp_path / "audit.db", tmp_path / "artifacts")

    # Simulate GitHub list_issues() returning comments=[] for all 3 blocked/needs-human issues
    list_stub_30 = GitHubIssue(number=30, title="Already resolved by comment", labels=[StatusLabel.NEEDS_HUMAN.value])
    list_stub_68 = GitHubIssue(number=68, title="Already resolved in audit DB", labels=[StatusLabel.NEEDS_HUMAN.value])
    list_stub_84 = GitHubIssue(number=84, title="Freshly blocked (eligible)", labels=[StatusLabel.NEEDS_HUMAN.value])

    # Record a non-error block_resolver run in SQLite for #68, and only a provider error for #84
    audit.start_run(
        run_id="resolve-68-1",
        issue_number=68,
        issue_title="#68",
        is_rework=False,
        branch_name="b68",
        target_repo="acme/veil",
    )
    audit.record_role_event(
        run_id="resolve-68-1",
        role=RoleName.BLOCK_RESOLVER,
        model="antigravity/gemini-4-neon",
        iteration=1,
        decision="escalate_needs_human",
        usage=TokenUsage(),
        transcript=[],
        structured_output={},
    )
    audit.start_run(
        run_id="resolve-84-err",
        issue_number=84,
        issue_title="#84",
        is_rework=False,
        branch_name="b84",
        target_repo="acme/veil",
    )
    audit.record_role_event(
        run_id="resolve-84-err",
        role=RoleName.BLOCK_RESOLVER,
        model="antigravity/gemini-4-neon",
        iteration=1,
        decision="error",
        usage=TokenUsage(),
        transcript=[],
        structured_output={},
    )

    fetched_calls: list[int] = []

    class _StubGitHub:
        def get_issue(self, number: int) -> GitHubIssue:
            fetched_calls.append(number)
            if number == 30:
                return GitHubIssue(
                    number=30,
                    title="Already resolved by comment",
                    labels=[StatusLabel.NEEDS_HUMAN.value],
                    comments=[
                        IssueComment(
                            id=10,
                            body=f"{BLOCK_RESOLVER_COMMENT_MARKER}\n### VibeFab Frontier Block Resolver — Needs Human Input",
                        )
                    ],
                )
            return GitHubIssue(number=number, title=f"Issue #{number}", labels=[StatusLabel.NEEDS_HUMAN.value])

    eligible = select_eligible_block_resolver_issues(
        issues=[list_stub_30, list_stub_68, list_stub_84],
        open_prs=[],
        github=_StubGitHub(),  # type: ignore[arg-type]
        audit=audit,
        config=cfg,
    )
    # #30 excluded via hydrated comment, #68 excluded via SQLite audit WITHOUT calling get_issue(68),
    # #84 remains eligible (provider error does not consume attempt cap or daily quota)
    assert eligible == [84]
    assert 68 not in fetched_calls
    assert 30 in fetched_calls
    assert audit.count_block_resolutions_since(hours=24, target_repo="acme/veil") == 1


def test_block_resolver_skips_rescoped_parents_and_caps_repeated_provider_timeouts(
    tmp_path: Path,
) -> None:
    """Rescoped parent issues (even if mislabeled status:needs-human) and issues with 2+
    provider/timeout errors in 24h must be excluded from daemon auto-resolution."""
    from vibefab.audit import AuditStore
    from vibefab.block_resolver import (
        BLOCK_RESOLVER_COMMENT_MARKER,
        is_rescoped_tracking_parent,
        select_eligible_block_resolver_issues,
    )
    from vibefab.models import GitHubIssue, IssueComment, RoleName, TokenUsage

    cfg = FactoryConfig(target_repo="acme/veil")
    cfg.block_resolver.enabled = True
    cfg.block_resolver.max_attempts_per_issue = 1
    audit = AuditStore(tmp_path / "audit.db", tmp_path / "artifacts")

    # #68 is mislabeled status:needs-human, but has open child #92 (split_from: #68)
    parent_68 = GitHubIssue(number=68, title="Parent story", labels=[StatusLabel.NEEDS_HUMAN.value])
    child_92 = GitHubIssue(
        number=92,
        title="Child story",
        body="<!-- vibefab-meta\nsplit_from: #68\n-->\nChild body.",
        labels=[StatusLabel.NEEDS_HUMAN.value],
    )
    # #30 has rescope sub-issue comment even without open children listed
    parent_30 = GitHubIssue(
        number=30,
        title="Parent with rescope comment",
        labels=[StatusLabel.NEEDS_HUMAN.value],
        comments=[
            IssueComment(
                id=1,
                body="<!-- vibefab-rescope -->\n### VibeFab Automated Rescope — Sub-Issues Linked\n<!-- vibefab-sub-issues: [82, 84] -->",
            )
        ],
    )
    # #77 hit 2 consecutive 900s timeouts in audit DB -> must stop looping
    timeout_77 = GitHubIssue(number=77, title="Timing out story", labels=[StatusLabel.NEEDS_HUMAN.value])
    for idx in (1, 2):
        audit.start_run(
            run_id=f"resolve-77-t{idx}",
            issue_number=77,
            issue_title="#77",
            is_rework=False,
            branch_name="b77",
            target_repo="acme/veil",
        )
        audit.record_role_event(
            run_id=f"resolve-77-t{idx}",
            role=RoleName.BLOCK_RESOLVER,
            model="antigravity/gemini-4-neon",
            iteration=1,
            decision="error",
            usage=TokenUsage(),
            transcript=[],
            structured_output={"error": "timed out after 900s"},
        )

    # #88 hit 2 Provider Error comments on GitHub -> must also stop looping
    comment_err_88 = GitHubIssue(
        number=88,
        title="Repeated provider error comments",
        labels=[StatusLabel.NEEDS_HUMAN.value],
        comments=[
            IssueComment(id=20, body=f"{BLOCK_RESOLVER_COMMENT_MARKER}\n### VibeFab Frontier Block Resolver — Provider Error"),
            IssueComment(id=21, body=f"{BLOCK_RESOLVER_COMMENT_MARKER}\n### VibeFab Frontier Block Resolver — Provider Error"),
        ],
    )

    assert is_rescoped_tracking_parent(parent_68, [parent_68, child_92]) is True
    assert is_rescoped_tracking_parent(parent_30, [parent_30]) is True
    assert is_rescoped_tracking_parent(child_92, [parent_68, child_92]) is False

    class _NoopGitHub:
        def get_issue(self, number: int) -> GitHubIssue:
            return {68: parent_68, 92: child_92, 30: parent_30, 77: timeout_77, 88: comment_err_88}[number]

    eligible = select_eligible_block_resolver_issues(
        issues=[parent_68, child_92, parent_30, timeout_77, comment_err_88],
        open_prs=[],
        github=_NoopGitHub(),  # type: ignore[arg-type]
        audit=audit,
        config=cfg,
    )
    assert eligible == [92]

