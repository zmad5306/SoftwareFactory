"""Focused unit & integration tests for the Planner-vs-Worker Local Harness Upgrade."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from conftest import ScriptedGateway, json_response
from fastapi.testclient import TestClient

from vibefab.audit import classify_role_event, compute_run_provenance
from vibefab.compass import build_symbol_compass
from vibefab.config import (
    ExternalUATConfig,
    FactoryConfig,
    GuardrailsConfig,
    RoleModelConfig,
    RouterConfig,
    TargetRepoCommands,
    TargetRepoConfig,
)
from vibefab.frontier import FrontierTurnRequest, FrontierTurnResult, MockFrontierProvider
from vibefab.github_client import InMemoryGitHubControlPlane
from vibefab.issue_parser import parse_issue_metadata
from vibefab.llm import (
    LLMResponse,
    ToolCallRequest,
    _compact_older_tool_messages,
    _resolve_context_compaction_threshold,
)
from vibefab.models import (
    ArchitectOutput,
    GitHubIssue,
    RoleName,
    StatusLabel,
    TokenUsage,
)
from vibefab.orchestrator import FactoryOrchestrator
from vibefab.roles.runner import (
    _run_deterministic_checks,
    resolve_targeted_test_command,
    run_developer,
    run_qa_tester,
)
from vibefab.router import evaluate_plan_route
from vibefab.safety import CostBudgetTracker
from vibefab.tools import (
    WRITE_EXEC_TOOLS,
    WorkspaceToolbox,
    build_plan_write_allowlist,
)
from vibefab.ui.runtime import FactoryRuntimeManager
from vibefab.ui.server import create_app
from vibefab.workspace.base import WorkspaceHandle
from vibefab.workspace.git_worktree import GitWorktreeRunner

# ---------------------------------------------------------------------------
# 1. Planner vs. Worker Router (`evaluate_plan_route`) & Frontier Plan E2E
# ---------------------------------------------------------------------------


def test_evaluate_plan_route_local_vs_frontier_and_tier_selection() -> None:
    cfg = FactoryConfig(target_repo="owner/veil", router=RouterConfig(enabled=True))
    target_cfg = TargetRepoConfig()

    # Low-risk routine story -> local_plan (0 Frontier tokens)
    low_issue = GitHubIssue(
        number=10,
        title="Add CSV export helper for reports",
        body="Modify `src/reports/csv_export.py` to support custom delimiters.",
        labels=[StatusLabel.READY.value, "priority:P2"],
    )
    low_dec = evaluate_plan_route(
        config=cfg,
        target_config=target_cfg,
        issue=low_issue,
        metadata=parse_issue_metadata(low_issue),
    )
    assert low_dec.route == "local_plan"
    assert low_dec.risk_level == "low"
    assert low_dec.frontier_tier == "none"
    assert low_dec.resolved_model == ""

    # High-risk story touching adversarial_security_paths -> frontier_plan at `standard` (NOT neon high!)
    high_issue = GitHubIssue(
        number=11,
        title="Rotate AEAD stream keys",
        body="Update `crates/veil-crypto/src/aead.rs` to bind epoch IDs into AAD.",
        labels=[StatusLabel.READY.value, "priority:P0"],
    )
    high_dec = evaluate_plan_route(
        config=cfg,
        target_config=target_cfg,
        issue=high_issue,
        metadata=parse_issue_metadata(high_issue),
    )
    assert high_dec.route == "frontier_plan"
    assert high_dec.risk_level == "high"
    assert high_dec.frontier_tier == "standard"
    assert high_dec.resolved_model == "gemini-helium"
    assert high_dec.resolved_effort == "medium"
    assert "crates/veil-crypto/src/aead.rs" in high_dec.matched_paths

    # Prior local failure on a low-risk issue -> frontier_plan at `fast` tier
    prior_fail_dec = evaluate_plan_route(
        config=cfg,
        target_config=target_cfg,
        issue=low_issue,
        metadata=parse_issue_metadata(low_issue),
        prior_failed_local_runs=1,
    )
    assert prior_fail_dec.route == "frontier_plan"
    assert prior_fail_dec.risk_level == "low"
    assert prior_fail_dec.frontier_tier == "fast"
    assert prior_fail_dec.resolved_model == "gemini-helium"
    assert prior_fail_dec.resolved_effort == "low"

    # Rework cycle on low-risk issue -> frontier_plan at `fast` tier
    rework_dec = evaluate_plan_route(
        config=cfg,
        target_config=target_cfg,
        issue=low_issue,
        metadata=parse_issue_metadata(low_issue),
        is_rework=True,
    )
    assert rework_dec.route == "frontier_plan"
    assert rework_dec.frontier_tier == "fast"

    # Medium-risk story (SQL migration): local_plan by default, frontier_plan (`fast`) when "medium" enabled
    med_issue = GitHubIssue(
        number=12,
        title="Add workspace index migration",
        body="Add `crates/veil-server/migrations/0004_workspace_idx.sql`.",
        labels=[StatusLabel.READY.value],
    )
    med_default = evaluate_plan_route(
        config=cfg,
        target_config=target_cfg,
        issue=med_issue,
        metadata=parse_issue_metadata(med_issue),
    )
    assert med_default.risk_level == "medium"
    assert med_default.route == "local_plan"

    cfg_med = FactoryConfig(
        target_repo="owner/veil",
        router=RouterConfig(
            enabled=True,
            frontier_plan_on_risk_levels=["medium", "high"],
        ),
    )
    med_enabled = evaluate_plan_route(
        config=cfg_med,
        target_config=target_cfg,
        issue=med_issue,
        metadata=parse_issue_metadata(med_issue),
    )
    assert med_enabled.route == "frontier_plan"
    assert med_enabled.frontier_tier == "fast"

    # Disabled frontier_plan_enabled -> always local_plan
    cfg_off = FactoryConfig(
        target_repo="owner/veil",
        router=RouterConfig(enabled=True, frontier_plan_enabled=False),
    )
    off_dec = evaluate_plan_route(
        config=cfg_off,
        target_config=target_cfg,
        issue=high_issue,
        metadata=parse_issue_metadata(high_issue),
        prior_failed_local_runs=2,
    )
    assert off_dec.route == "local_plan"
    assert off_dec.frontier_tier == "none"


def test_e2e_frontier_plan_hands_off_to_local_build_and_records_provenance(
    factory_config: FactoryConfig,
) -> None:
    factory_config.router = RouterConfig(
        enabled=True,
        frontier_plan_enabled=True,
        frontier_plan_on_risk_levels=["high"],
        local_auto_merge_enabled=False,
    )
    factory_config.external_uat = ExternalUATConfig(enabled=False)

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        number=1,
        title="Harden auth token check in calculator",
        body=(
            "Add constant-time token check to `calculator.py` and test in `test_calculator.py`.\n\n"
            "## Acceptance Criteria\n"
            "- [ ] calculator.py exports verify_token\n"
        ),
        labels=[StatusLabel.READY.value, "priority:P0", "risk:high"],
    )

    plan_requests: list[FrontierTurnRequest] = []

    def mock_frontier_plan(req: FrontierTurnRequest) -> FrontierTurnResult:
        plan_requests.append(req)
        assert req.read_only is True
        return FrontierTurnResult(
            provider="mock",
            model=req.model,
            effort=req.effort,
            payload={
                "decision": "proceed",
                "plan_summary": "Add verify_token helper to calculator.py and test it.",
                "files_to_modify": ["calculator.py", "test_calculator.py"],
                "test_plan": ["pytest test_calculator.py -q"],
                "build_brief": ["Add verify_token(a: str, b: str) -> bool using hmac.compare_digest"],
                "targeted_test_command": "pytest test_calculator.py -k test_verify_token -q",
                "risk_surfaces": ["security"],
                "conflict_resolution_strategy": "",
                "blocked_reason": "",
                "missing_prerequisites": [],
            },
            usage=TokenUsage(prompt_tokens=300, completion_tokens=120, estimated_cost_usd=0.002),
        )

    build_prompts_seen: list[str] = []

    def local_handler(role: RoleName, messages: list[dict[str, Any]], call_idx: int) -> LLMResponse:
        if role == RoleName.SPEC:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Add verify_token helper.",
                    "acceptance_criteria": ["calculator.py exports verify_token"],
                }
            )
        if role == RoleName.PLAN:
            raise AssertionError("Local Plan must NOT run when Frontier Plan succeeds!")
        if role == RoleName.BUILD:
            if call_idx == 0:
                build_prompts_seen.append(str(messages[1]["content"]))
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="tc-1",
                            name="write_file",
                            arguments={
                                "path": "calculator.py",
                                "content": (
                                    "import hmac\n\n\n"
                                    "def add(a: int, b: int) -> int:\n"
                                    "    return a + b\n\n\n"
                                    "def verify_token(a: str, b: str) -> bool:\n"
                                    "    return hmac.compare_digest(a, b)\n"
                                ),
                            },
                        ),
                        ToolCallRequest(
                            id="tc-2",
                            name="write_file",
                            arguments={
                                "path": "test_calculator.py",
                                "content": (
                                    "from calculator import add, verify_token\n\n\n"
                                    "def test_add() -> None:\n"
                                    "    assert add(2, 3) == 5\n\n\n"
                                    "def test_verify_token() -> None:\n"
                                    "    assert verify_token('abc', 'abc')\n"
                                    "    assert not verify_token('abc', 'xyz')\n"
                                ),
                            },
                        ),
                    ],
                    usage=TokenUsage(prompt_tokens=150, completion_tokens=80),
                )
            return json_response(
                {
                    "summary": "Implemented verify_token and tests.",
                    "files_changed": ["calculator.py", "test_calculator.py"],
                    "local_checks_passed": True,
                }
            )
        if role == RoleName.TEST:
            return json_response({"decision": "pass", "summary": "All tests passed."})
        if role in {RoleName.CODE_REVIEW, RoleName.SECURITY_REVIEW}:
            return json_response({"decision": "approve", "summary": "LGTM", "findings": []})
        if role == RoleName.ACCEPT:
            return json_response(
                {
                    "decision": "accept",
                    "summary": "Criteria satisfied.",
                    "criteria_results": [
                        {
                            "criterion": "calculator.py exports verify_token",
                            "passed": True,
                            "evidence": "Verified by pytest",
                        }
                    ],
                }
            )
        raise AssertionError(f"Unexpected role: {role}")

    orch = FactoryOrchestrator(
        config=factory_config,
        github=github,
        gateway=ScriptedGateway(local_handler),
        plan_provider=MockFrontierProvider(handler=mock_frontier_plan),
    )
    summary = orch.run_next()
    assert summary is not None
    assert summary.final_status == StatusLabel.READY_FOR_MERGE

    # Frontier Plan ran once at `standard` tier (gemini-helium / medium)
    assert len(plan_requests) == 1
    assert plan_requests[0].model == "gemini-helium"
    assert plan_requests[0].effort == "medium"

    # Build received both Symbol Compass (with existing `def add`) and Build Brief
    assert build_prompts_seen
    assert "## Symbol Compass (Auto-Extracted Public Interfaces)" in build_prompts_seen[0]
    assert "def add(a: int, b: int) -> int:" in build_prompts_seen[0]
    assert "## Issue-Specific Build Brief (Compiled by Plan)" in build_prompts_seen[0]

    # Audit provenance records Frontier Plan cleanly
    prov = orch.audit.get_run_provenance(summary.run_id)
    assert prov["frontier_calls"] == 1
    assert prov["frontier_calls_by_purpose"]["plan"] == 1
    assert prov["used_frontier_plan"] is True
    assert prov["badge"] == "frontier_planned"

    # Router decisions persisted on summary, AuditStore, and exposed via API
    assert summary.router_decisions is not None
    assert summary.router_decisions.plan is not None
    assert summary.router_decisions.plan.route == "frontier_plan"
    assert summary.router_decisions.plan.frontier_tier == "standard"

    runtime = FactoryRuntimeManager(config=factory_config, github=github, audit=orch.audit)
    client = TestClient(create_app(runtime))
    detail = client.get(f"/api/runs/{summary.run_id}").json()
    assert detail["router_decisions"]["plan"]["route"] == "frontier_plan"
    assert detail["provenance"]["frontier_calls_by_purpose"]["plan"] == 1


def test_e2e_frontier_plan_gracefully_falls_back_to_local_plan_on_error(
    factory_config: FactoryConfig,
) -> None:
    factory_config.router = RouterConfig(
        enabled=True,
        frontier_plan_enabled=True,
        frontier_plan_on_risk_levels=["high"],
    )
    factory_config.external_uat = ExternalUATConfig(enabled=False)

    github = InMemoryGitHubControlPlane("sandbox/calculator")
    github.create_issue(
        number=1,
        title="Crypto helper with failing Frontier Plan provider",
        body="Update `calculator.py`.\n\n## Acceptance Criteria\n- [ ] add works\n",
        labels=[StatusLabel.READY.value, "risk:high"],
    )

    def broken_frontier(_req: FrontierTurnRequest) -> FrontierTurnResult:
        raise RuntimeError("frontier provider offline")

    local_plan_called = False

    def local_handler(role: RoleName, messages: list[dict[str, Any]], call_idx: int) -> LLMResponse:
        nonlocal local_plan_called
        if role == RoleName.SPEC:
            return json_response(
                {"decision": "proceed", "summary": "ok", "acceptance_criteria": ["add works"]}
            )
        if role == RoleName.PLAN:
            local_plan_called = True
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Fallback local plan",
                    "files_to_modify": ["calculator.py"],
                    "test_plan": ["pytest -q"],
                }
            )
        if role == RoleName.BUILD:
            if call_idx == 0:
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id="tc-1",
                            name="write_file",
                            arguments={
                                "path": "calculator.py",
                                "content": (
                                    "def add(a: int, b: int) -> int:\n"
                                    "    return a + b\n"
                                ),
                            },
                        )
                    ]
                )
            return json_response(
                {"summary": "Updated calculator.py", "files_changed": ["calculator.py"], "local_checks_passed": True}
            )
        if role == RoleName.TEST:
            return json_response({"decision": "pass", "summary": "ok"})
        if role in {RoleName.CODE_REVIEW, RoleName.SECURITY_REVIEW}:
            return json_response({"decision": "approve", "summary": "ok", "findings": []})
        return json_response(
            {
                "decision": "accept",
                "summary": "ok",
                "criteria_results": [{"criterion": "add works", "passed": True, "evidence": "ok"}],
            }
        )

    events: list[dict[str, Any]] = []
    orch = FactoryOrchestrator(
        config=factory_config,
        github=github,
        gateway=ScriptedGateway(local_handler),
        plan_provider=MockFrontierProvider(handler=broken_frontier),
        on_event=events.append,
    )
    summary = orch.run_next()
    assert summary is not None
    assert summary.final_status == StatusLabel.READY_FOR_MERGE
    assert local_plan_called is True
    assert any(ev.get("type") == "frontier_plan_fallback" for ev in events)
    assert summary.router_decisions is not None
    assert summary.router_decisions.plan is not None
    assert summary.router_decisions.plan.route == "local_plan"

    prov = orch.audit.get_run_provenance(summary.run_id)
    assert prov["frontier_calls"] == 0
    assert prov["badge"] == "local_only"


def test_audit_classify_and_provenance_for_frontier_plan() -> None:
    assert classify_role_event("plan", "antigravity/gemini-helium (medium)") == ("frontier", "plan")
    assert classify_role_event("plan", "openai/qwen4:latest") == ("local", "plan")

    prov = compute_run_provenance(
        [
            {
                "role": "spec",
                "model": "openai/qwen4:latest",
                "prompt_tokens": 500,
                "cached_tokens": 0,
                "completion_tokens": 100,
            },
            {
                "role": "plan",
                "model": "antigravity/gemini-helium (medium)",
                "prompt_tokens": 800,
                "cached_tokens": 0,
                "completion_tokens": 200,
            },
            {
                "role": "build",
                "model": "openai/qwen4:latest",
                "prompt_tokens": 1200,
                "cached_tokens": 200,
                "completion_tokens": 300,
            },
        ]
    )
    assert prov["frontier_calls"] == 1
    assert prov["frontier_calls_by_purpose"]["plan"] == 1
    assert prov["used_frontier_plan"] is True
    assert prov["badge"] == "frontier_planned"


# ---------------------------------------------------------------------------
# 2. Enforced File Write Allowlist in `WorkspaceToolbox`
# ---------------------------------------------------------------------------


def test_toolbox_write_allowlist_blocks_out_of_scope_and_conformance_carveouts(
    tmp_path: Path,
) -> None:
    (tmp_path / "crates" / "veil-storage" / "src").mkdir(parents=True)
    (tmp_path / "crates" / "veil-storage" / "tests" / "conformance").mkdir(parents=True)
    (tmp_path / "crates" / "veil-crypto" / "src").mkdir(parents=True)

    s3_file = tmp_path / "crates" / "veil-storage" / "src" / "s3.rs"
    s3_file.write_text("pub fn put() {}\n", encoding="utf-8")
    conf_file = tmp_path / "crates" / "veil-storage" / "tests" / "conformance" / "mod.rs"
    conf_file.write_text("pub fn assert_conformance() {}\n", encoding="utf-8")
    crypto_file = tmp_path / "crates" / "veil-crypto" / "src" / "aead.rs"
    crypto_file.write_text("pub fn seal() {}\n", encoding="utf-8")

    allowed_paths, allowed_globs, denied_globs = build_plan_write_allowlist(
        ["crates/veil-storage/src/s3.rs"],
        test_plan=[
            "Add unit test in crates/veil-storage/tests/s3_unit.rs",
            "Run crates/veil-storage/tests/conformance/mod.rs",
        ],
        conformance_suites=TargetRepoConfig().conformance_suites,
    )

    runner = GitWorktreeRunner(clone_url=str(tmp_path), workspaces_dir=tmp_path / "ws")
    handle = WorkspaceHandle(
        issue_number=1, worktree_path=tmp_path, branch_name="b", base_branch="main"
    )
    toolbox = WorkspaceToolbox(
        runner,
        handle,
        allowed_tools=WRITE_EXEC_TOOLS | {"delete_file"},
        allowed_write_paths=allowed_paths,
        allowed_write_globs=allowed_globs,
        denied_write_globs=denied_globs,
    )

    # Planned file: allowed
    ok_edit = toolbox.execute(
        "edit_file",
        {
            "path": "crates/veil-storage/src/s3.rs",
            "old_text": "pub fn put() {}",
            "new_text": "pub fn put() { /* ok */ }",
        },
    )
    assert ok_edit.startswith("OK:")

    # New test file in same crate's `tests/` dir: allowed
    ok_test = toolbox.execute(
        "write_file",
        {
            "path": "crates/veil-storage/tests/s3_extra_test.rs",
            "content": "#[test] fn works() {}\n",
        },
    )
    assert ok_test.startswith("OK:")

    # Out-of-scope file in another crate: blocked with SAFETY_ERROR
    blocked_other = toolbox.execute(
        "edit_file",
        {
            "path": "crates/veil-crypto/src/aead.rs",
            "old_text": "seal",
            "new_text": "hack",
        },
    )
    assert blocked_other.startswith("SAFETY_ERROR:")
    assert "outside Plan's allowed write scope" in blocked_other

    # Shared conformance suite inside same crate's `tests/`: blocked unless explicitly in files_to_modify!
    blocked_conf = toolbox.execute(
        "edit_file",
        {
            "path": "crates/veil-storage/tests/conformance/mod.rs",
            "old_text": "assert_conformance",
            "new_text": "skip_conformance",
        },
    )
    assert blocked_conf.startswith("SAFETY_ERROR:")
    assert "conformance" in blocked_conf.lower()

    # Delete outside allowlist: blocked
    blocked_del = toolbox.execute("delete_file", {"path": "crates/veil-crypto/src/aead.rs"})
    assert blocked_del.startswith("SAFETY_ERROR:")

    # Explicit inclusion of conformance file in files_to_modify IS allowed
    exp_paths, exp_globs, exp_denied = build_plan_write_allowlist(
        ["crates/veil-storage/tests/conformance/mod.rs"],
        conformance_suites=TargetRepoConfig().conformance_suites,
    )
    tb_explicit = WorkspaceToolbox(
        runner,
        handle,
        allowed_tools=WRITE_EXEC_TOOLS,
        allowed_write_paths=exp_paths,
        allowed_write_globs=exp_globs,
        denied_write_globs=exp_denied,
    )
    ok_conf = tb_explicit.execute(
        "edit_file",
        {
            "path": "crates/veil-storage/tests/conformance/mod.rs",
            "old_text": "assert_conformance",
            "new_text": "assert_conformance_v2",
        },
    )
    assert ok_conf.startswith("OK:")

    # Empty files_to_modify -> allowlist inactive (never blocks Build!)
    empty_p, empty_g, empty_d = build_plan_write_allowlist([])
    assert empty_p == [] and empty_g == [] and empty_d == []
    tb_unrestricted = WorkspaceToolbox(
        runner,
        handle,
        allowed_tools=WRITE_EXEC_TOOLS,
        allowed_write_paths=empty_p,
        allowed_write_globs=empty_g,
        denied_write_globs=empty_d,
    )
    assert tb_unrestricted.write_allowlist_active is False
    ok_any = tb_unrestricted.execute(
        "write_file", {"path": "notes.txt", "content": "unrestricted\n"}
    )
    assert ok_any.startswith("OK:")


# ---------------------------------------------------------------------------
# 3. Deterministic Symbol Compass (`build_symbol_compass`)
# ---------------------------------------------------------------------------


def test_build_symbol_compass_extracts_signatures_only_across_languages_and_bounds_size(
    tmp_path: Path,
) -> None:
    rust_dir = tmp_path / "crates" / "veil-storage" / "src"
    rust_dir.mkdir(parents=True)
    (rust_dir / "backend.rs").write_text(
        """
pub trait StorageBackend: Send + Sync {
    fn put(&self, key: &str, data: &[u8]) -> Result<(), StorageError>;
    fn get(&self, key: &str) -> Result<Vec<u8>, StorageError>;
}

pub struct LocalBackend {
    root: std::path::PathBuf,
}

pub enum StorageError {
    NotFound,
    InvalidConfig(String),
}

pub type BlobKey = String;

impl StorageBackend for LocalBackend {
    fn put(&self, key: &str, data: &[u8]) -> Result<(), StorageError> {
        let secret_body_marker = "SHOULD_NOT_APPEAR_RUST";
        Ok(())
    }
}

pub async fn open_backend(
    url: &str,
) -> Result<LocalBackend, StorageError> {
    let body_only = "HIDDEN_ASYNC_BODY";
    todo!()
}

#[cfg(test)]
mod tests {
    pub fn test_only_helper() {
        let x = "SKIP_CFG_TEST";
    }
}
""".lstrip(),
        encoding="utf-8",
    )
    (rust_dir / "error.rs").write_text(
        "pub struct ErrorContext {\n    pub code: u16,\n}\n",
        encoding="utf-8",
    )

    py_dir = tmp_path / "src" / "app"
    py_dir.mkdir(parents=True)
    (py_dir / "service.py").write_text(
        """
class AuthService:
    def __init__(self, secret: str) -> None:
        self._secret = "SHOULD_NOT_APPEAR_PY"

    async def verify(
        self,
        token: str,
    ) -> bool:
        inner_val = "HIDDEN_PY_BODY"
        return bool(token)


def build_router(strict: bool = True) -> dict[str, str]:
    hidden = "NO_PY_TOP_BODY"
    return {}
""".lstrip(),
        encoding="utf-8",
    )

    ts_dir = tmp_path / "ui" / "src"
    ts_dir.mkdir(parents=True)
    (ts_dir / "api.ts").write_text(
        """
export interface RunDecision {
  route: string
}

export type RiskTier = 'low' | 'medium' | 'high'

export class ApiClient {
  fetch() {
    return 'SHOULD_NOT_APPEAR_TS'
  }
}

export async function fetchRuns(
  limit: number,
): Promise<RunDecision[]> {
  const hidden = 'HIDDEN_TS_BODY'
  return []
}
""".lstrip(),
        encoding="utf-8",
    )

    compass = build_symbol_compass(
        tmp_path,
        [
            "crates/veil-storage/src/backend.rs",
            "src/app/service.py",
            "ui/src/api.ts",
        ],
        max_chars=6000,
    )
    assert compass.startswith("## Symbol Compass (Auto-Extracted Public Interfaces)")
    # Rust signatures + sibling error.rs present, bodies & #[cfg(test)] stripped
    assert "pub trait StorageBackend: Send + Sync" in compass
    assert "fn put(&self, key: &str, data: &[u8]) -> Result<(), StorageError>;" in compass
    assert "pub struct LocalBackend" in compass
    assert "pub enum StorageError" in compass
    assert "pub type BlobKey = String;" in compass
    assert "impl StorageBackend for LocalBackend" in compass
    assert "pub async fn open_backend( url: &str, ) -> Result<LocalBackend, StorageError>" in compass
    assert "crates/veil-storage/src/error.rs" in compass
    assert "pub struct ErrorContext" in compass
    assert "SHOULD_NOT_APPEAR_RUST" not in compass
    assert "HIDDEN_ASYNC_BODY" not in compass
    assert "test_only_helper" not in compass

    # Python signatures present, bodies stripped
    assert "class AuthService:" in compass
    assert "async def verify( self, token: str, ) -> bool:" in compass
    assert "def build_router(strict: bool = True) -> dict[str, str]:" in compass
    assert "SHOULD_NOT_APPEAR_PY" not in compass
    assert "HIDDEN_PY_BODY" not in compass

    # TS signatures present, bodies stripped
    assert "export interface RunDecision" in compass
    assert "export type RiskTier = 'low' | 'medium' | 'high'" in compass
    assert "export class ApiClient" in compass
    assert "export async function fetchRuns( limit: number, ): Promise<RunDecision[]>" in compass
    assert "SHOULD_NOT_APPEAR_TS" not in compass
    assert "HIDDEN_TS_BODY" not in compass

    # Strict max_chars bound
    bounded = build_symbol_compass(
        tmp_path,
        ["crates/veil-storage/src/backend.rs", "src/app/service.py", "ui/src/api.ts"],
        max_chars=260,
    )
    assert len(bounded) <= 260
    assert bounded.startswith("## Symbol Compass")


# ---------------------------------------------------------------------------
# 4. Two-Tier Verification Loop (`targeted_test_command` in Build, full in Test)
# ---------------------------------------------------------------------------


def test_two_tier_verification_targeted_in_build_full_in_test_and_unsafe_ignored(
    tmp_path: Path,
) -> None:
    (tmp_path / "test_a.py").write_text("def test_alpha():\n    assert True\n", encoding="utf-8")
    (tmp_path / "test_b.py").write_text("def test_beta():\n    assert True\n", encoding="utf-8")

    # Unsafe targeted_test_command fails safe to ""
    assert resolve_targeted_test_command("pytest && rm -rf /", tmp_path) == ""
    assert resolve_targeted_test_command("sudo pytest -q", tmp_path) == ""
    assert resolve_targeted_test_command("pytest test_a.py -q", tmp_path) == "pytest test_a.py -q"

    runner = GitWorktreeRunner(clone_url=str(tmp_path), workspaces_dir=tmp_path / "ws")
    handle = WorkspaceHandle(
        issue_number=1, worktree_path=tmp_path, branch_name="b", base_branch="main"
    )
    target_cfg = TargetRepoConfig(
        stack="python",
        commands=TargetRepoCommands(test="pytest -q"),
    )

    # _run_deterministic_checks with safe targeted command runs targeted and marks test_scope="targeted"
    ev_targeted, failures, _unres, passed = _run_deterministic_checks(
        workspace=runner,
        handle=handle,
        target_config=target_cfg,
        timeout=30,
        role=RoleName.BUILD,
        event_prefix="dev_command",
        targeted_test_command="pytest test_a.py -q",
    )
    assert passed is True and not failures
    assert len(ev_targeted) == 1
    assert ev_targeted[0].command == "pytest test_a.py -q"
    assert ev_targeted[0].test_scope == "targeted"

    # Unsafe targeted command falls back safely to full `target_config.commands.test`
    ev_fallback, failures_fb, _unres_fb, passed_fb = _run_deterministic_checks(
        workspace=runner,
        handle=handle,
        target_config=target_cfg,
        timeout=30,
        role=RoleName.BUILD,
        event_prefix="dev_command",
        targeted_test_command="pytest && rm -rf /",
    )
    assert passed_fb is True and not failures_fb
    assert ev_fallback[0].command == "pytest -q"
    assert ev_fallback[0].test_scope == "full"

    # End-to-end check: run_developer uses targeted_test_command while run_qa_tester runs full suite
    cfg = FactoryConfig(target_repo="sandbox/two-tier")
    issue = GitHubIssue(number=1, title="Two-tier test", body="Test two-tier loop")
    arch_out = ArchitectOutput(
        decision="proceed",
        plan_summary="Update test_a.py",
        files_to_modify=["test_a.py"],
        targeted_test_command="pytest test_a.py -q",
    )
    budget = CostBudgetTracker(cfg.guardrails)

    dev_gw = ScriptedGateway(
        lambda role, msgs, idx: json_response(
            {"summary": "done", "files_changed": ["test_a.py"], "local_checks_passed": True}
        )
    )
    dev_out, _tr, _u = run_developer(
        gateway=dev_gw,
        config=cfg,
        workspace=runner,
        handle=handle,
        target_config=target_cfg,
        issue=issue,
        po_output=None,
        architect_output=arch_out,
        conflict_info=None,
        rework_feedback="",
        rework_cycle=0,
        budget=budget,
    )
    assert dev_out.local_checks_passed is True
    assert dev_out.command_evidence[0].command == "pytest test_a.py -q"
    assert dev_out.command_evidence[0].test_scope == "targeted"

    qa_gw = ScriptedGateway(
        lambda role, msgs, idx: json_response({"decision": "pass", "summary": "all green"})
    )
    qa_out, _qtr, _qu = run_qa_tester(
        gateway=qa_gw,
        config=cfg,
        workspace=runner,
        handle=handle,
        target_config=target_cfg,
        issue=issue,
        po_output=None,
        budget=budget,
        architect_output=arch_out,
    )
    assert qa_out.decision == "pass"
    assert qa_out.command_evidence[0].command == "pytest -q"
    assert qa_out.command_evidence[0].test_scope == "full"


# ---------------------------------------------------------------------------
# 5. Earlier Context Compaction & Command Output Caps
# ---------------------------------------------------------------------------


def test_earlier_context_compaction_threshold_and_stub_preservation(tmp_path: Path) -> None:
    # Default without num_ctx is 48,000 tokens
    assert _resolve_context_compaction_threshold(RoleModelConfig()) == 48_000

    # With num_ctx=65536 -> min(48_000, int(65536 * 0.65)) = 42_598
    assert (
        _resolve_context_compaction_threshold(RoleModelConfig(extra_body={"num_ctx": 65536}))
        == 42_598
    )

    # With num_ctx=32768 -> min(48_000, int(32768 * 0.65)) = 21_299
    assert (
        _resolve_context_compaction_threshold(RoleModelConfig(extra_body={"num_ctx": 32768}))
        == 21_299
    )

    # Per-role context_compaction_tokens override always wins
    assert (
        _resolve_context_compaction_threshold(
            RoleModelConfig(context_compaction_tokens=15_000, extra_body={"num_ctx": 65536}),
            guardrails=GuardrailsConfig(default_context_compaction_tokens=18_000),
        )
        == 15_000
    )

    # Guardrails default_context_compaction_tokens override applies when role override is None
    assert (
        _resolve_context_compaction_threshold(
            RoleModelConfig(),
            guardrails=GuardrailsConfig(default_context_compaction_tokens=14_000),
        )
        == 14_000
    )

    # Default keeps newest 10 tool messages intact (so multi-file reads don't thrash)
    # and preserves first line, error line, and last line in compacted older messages.
    verbose_output = (
        "exit_code=1 duration=4.2s\n"
        + ("Compiling crate_foo v0.1.0\n" * 40)
        + "error[E0308]: mismatched types in src/lib.rs:42\n"
        + ("   | note: expected u32, found String\n" * 15)
        + "test result: FAILED. 10 passed; 1 failed\n"
    )
    msgs: list[dict[str, Any]] = [
        {"role": "tool", "name": "run_command", "content": verbose_output},
        {"role": "tool", "name": "read_file", "content": "r1\n" + ("line\n" * 200) + "end1\n"},
        *[
            {"role": "tool", "name": "read_file", "content": f"recent-{i} " + ("x" * 700)}
            for i in range(1, 11)
        ],
    ]
    compacted_count, chars_saved = _compact_older_tool_messages(msgs)
    assert compacted_count == 2
    assert chars_saved > 0

    first_stub = str(msgs[0]["content"])
    assert "exit_code=1 duration=4.2s" in first_stub
    assert "error[E0308]: mismatched types" in first_stub
    assert "[compacted " in first_stub
    assert "test result: FAILED. 10 passed; 1 failed" in first_stub

    # The 10 most recent tool messages remain uncompacted
    for recent_idx in range(2, 12):
        assert "[compacted " not in str(msgs[recent_idx]["content"])

    # WorkspaceToolbox run_command caps noisy output while preserving tail summary
    runner = GitWorktreeRunner(clone_url=str(tmp_path), workspaces_dir=tmp_path / "ws")
    handle = WorkspaceHandle(
        issue_number=1, worktree_path=tmp_path, branch_name="b", base_branch="main"
    )
    tb = WorkspaceToolbox(
        runner,
        handle,
        allowed_tools=WRITE_EXEC_TOOLS,
        max_command_output_chars=2000,
    )
    cmd_out = tb.execute(
        "run_command",
        {
            "command": (
                "python3 -c \"print('HEAD_MARKER'); print('x' * 5000); print('TAIL_ERROR_SUMMARY')\""
            )
        },
    )
    assert len(cmd_out) <= 2000
    assert "HEAD_MARKER" in cmd_out
    assert "TAIL_ERROR_SUMMARY" in cmd_out
    assert "chars omitted from middle" in cmd_out


def test_zero_edit_rework_build_is_nudged_and_rejected(
    tmp_path: Path, factory_config: FactoryConfig
) -> None:
    """A rework Build pass that makes zero file changes must NOT pass local_checks_passed."""
    import subprocess

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "t@e.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    (repo / "app.py").write_text("def ok():\n    return True\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    runner = GitWorktreeRunner(clone_url=str(repo), workspaces_dir=tmp_path / "ws")
    handle = WorkspaceHandle(
        issue_number=36,
        worktree_path=repo,
        branch_name="vibefab/issue-36",
        base_branch="main",
        is_rework=True,
    )
    target_cfg = TargetRepoConfig(
        stack="python",
        commands=TargetRepoCommands(test="python3 -c 'import app; assert app.ok()'"),
    )
    issue = GitHubIssue(number=36, title="Rework test", body="Fix edge case.")
    arch_out = ArchitectOutput(
        decision="proceed",
        summary="Fix app.py",
        files_to_modify=["app.py"],
        implementation_steps=["Update app.py"],
    )

    nudge_seen = False

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal nudge_seen
        if any("[No Changes Applied]" in str(m.get("content") or "") for m in messages):
            nudge_seen = True
        return json_response(
            {
                "summary": "Read app.py without editing.",
                "files_changed": [],
                "local_checks_passed": True,
                "notes": "",
            }
        )

    out, _tx, _usage = run_developer(
        gateway=ScriptedGateway(handler),
        config=factory_config,
        workspace=runner,
        handle=handle,
        target_config=target_cfg,
        issue=issue,
        po_output=None,
        architect_output=arch_out,
        conflict_info=None,
        rework_feedback="Please handle empty input in app.py",
        rework_cycle=1,
        budget=CostBudgetTracker(factory_config.guardrails),
    )
    assert nudge_seen is True
    assert out.local_checks_passed is False
    assert any("zero file modifications" in f for f in out.failures)
