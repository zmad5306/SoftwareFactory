"""Unit and integration tests for Risk-Tiered Frontier Adversarial Security Review and Diff Integrity Guards."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from conftest import ScriptedGateway, json_response, push_main_commit

from vibefab.audit import (
    AuditStore,
    aggregate_provenance_summaries,
    classify_role_event,
    compute_run_provenance,
)
from vibefab.config import (
    AdversarialSecurityConfig,
    ExternalUATConfig,
    FactoryConfig,
    TargetRepoConfig,
)
from vibefab.frontier import (
    FrontierProviderError,
    FrontierTurnRequest,
    FrontierTurnResult,
    MockFrontierProvider,
)
from vibefab.github_client import InMemoryGitHubControlPlane
from vibefab.integrity import run_diff_integrity_guards
from vibefab.llm import LLMResponse, ToolCallRequest
from vibefab.models import (
    ArchitectOutput,
    ParsedIssueMetadata,
    PullRequestInfo,
    RoleName,
    RunSummary,
    StatusLabel,
    TokenUsage,
)
from vibefab.orchestrator import FactoryOrchestrator
from vibefab.routing import plan_specialist_reviews
from vibefab.uat.custom_command import MockExternalUATProvider
from vibefab.uat.executor import execute_external_uat
from vibefab.ui.runtime import FactoryRuntimeManager

# ---------------------------------------------------------------------------
# 1. Config & Routing Tests
# ---------------------------------------------------------------------------


def test_adversarial_security_and_target_config_defaults_and_example_yaml() -> None:
    cfg = FactoryConfig(target_repo="org/app")
    assert cfg.adversarial_security.enabled is True
    assert cfg.adversarial_security.effort == "high"
    assert cfg.adversarial_security.timeout_seconds == 600
    assert cfg.adversarial_security.trigger_on_protected_paths is True
    assert cfg.adversarial_security.on_provider_error == "fallback_local"
    assert set(cfg.adversarial_security.trigger_on_risk_surfaces) == {
        "crypto",
        "auth",
        "keystore",
        "protocol",
        "session",
        "concurrency",
    }
    # Read-only provider defaults (reusing _default_rescope_providers)
    assert cfg.adversarial_security.provider_options("codex")["sandbox"] == "read-only"

    # Provider default model resolution
    claude_adv = AdversarialSecurityConfig(provider="claude")
    assert claude_adv.model == "opus"

    target = TargetRepoConfig()
    assert "**/crypto/**" in target.adversarial_security_paths
    assert "**/*crypto*/**" in target.adversarial_security_paths
    assert "**/keystore*" in target.adversarial_security_paths
    assert "**/conformance*.rs" in target.conformance_suites
    assert target.ban_production_stubs is True

    # vibefab.example.yml parses cleanly with adversarial_security section
    example_path = Path(__file__).resolve().parent.parent / "vibefab.example.yml"
    loaded = FactoryConfig.from_yaml(example_path)
    assert loaded.adversarial_security.enabled is True
    assert loaded.adversarial_security.on_provider_error == "fallback_local"


def test_routing_triggers_adversarial_security_only_on_high_risk_diffs() -> None:
    target = TargetRepoConfig()
    adv_cfg = AdversarialSecurityConfig()

    # Routine diff: stays local-only
    routine = plan_specialist_reviews(
        changed_files=["src/math/calculator.py", "tests/test_calculator.py"],
        protected_paths=target.protected_paths,
        architect_risk_surfaces=[],
        adversarial_security_paths=target.adversarial_security_paths,
        trigger_on_protected_paths=adv_cfg.trigger_on_protected_paths,
        adversarial_risk_surfaces=adv_cfg.trigger_on_risk_surfaces,
    )
    assert routine.adversarial_security_required is False
    assert routine.adversarial_security_paths_hit == []
    assert routine.adversarial_security_reasons == []
    assert routine.reviewers == [RoleName.CODE_REVIEW]

    # High-risk crypto path hit
    crypto_plan = plan_specialist_reviews(
        changed_files=["crates/veil-crypto/src/aead.rs", "crates/veil-crypto/src/keystore.rs"],
        protected_paths=target.protected_paths,
        architect_risk_surfaces=[],
        adversarial_security_paths=target.adversarial_security_paths,
        trigger_on_protected_paths=adv_cfg.trigger_on_protected_paths,
        adversarial_risk_surfaces=adv_cfg.trigger_on_risk_surfaces,
    )
    assert crypto_plan.adversarial_security_required is True
    assert crypto_plan.adversarial_security_paths_hit == [
        "crates/veil-crypto/src/aead.rs",
        "crates/veil-crypto/src/keystore.rs",
    ]
    assert RoleName.SECURITY_REVIEW in crypto_plan.reviewers
    assert any("adversarial security paths" in r for r in crypto_plan.adversarial_security_reasons)

    # Protected path trigger can be disabled via trigger_on_protected_paths=False
    workflow_only = plan_specialist_reviews(
        changed_files=[".github/workflows/ci.yml"],
        protected_paths=target.protected_paths,
        architect_risk_surfaces=[],
        adversarial_security_paths=target.adversarial_security_paths,
        trigger_on_protected_paths=False,
        adversarial_risk_surfaces=adv_cfg.trigger_on_risk_surfaces,
    )
    assert workflow_only.protected_paths_hit == [".github/workflows/ci.yml"]
    assert workflow_only.adversarial_security_required is False

    # Plan risk_surfaces triggers adversarial security even on generic path
    surface_plan = plan_specialist_reviews(
        changed_files=["src/worker/pool.rs"],
        protected_paths=[],
        architect_risk_surfaces=["concurrency", "protocol"],
        adversarial_security_paths=target.adversarial_security_paths,
        trigger_on_protected_paths=True,
        adversarial_risk_surfaces=adv_cfg.trigger_on_risk_surfaces,
    )
    assert surface_plan.adversarial_security_required is True
    assert RoleName.SECURITY_REVIEW in surface_plan.reviewers
    assert any("concurrency" in r and "protocol" in r for r in surface_plan.adversarial_security_reasons)


def test_architect_output_accepts_adversarial_risk_surfaces() -> None:
    out = ArchitectOutput(
        decision="proceed",
        plan_summary="Harden HKDF key wrap",
        risk_surfaces=["Security", "CRYPTO", "concurrency", "crypto"],
    )
    assert out.risk_surfaces == ["security", "crypto", "concurrency"]


# ---------------------------------------------------------------------------
# 2. Frontier Adversarial Security Review Execution, Fallback & Provenance
# ---------------------------------------------------------------------------


def _make_auth_issue_handler(
    *,
    write_file_path: str = "auth/session.py",
    initial_content: str = "def verify_token(a: str, b: str) -> bool:\n    return a == b\n",
    rework_content: str = "import hmac\n\ndef verify_token(a: str, b: str) -> bool:\n    return hmac.compare_digest(a, b)\n",
    risk_surfaces: list[str] | None = None,
) -> Any:
    build_calls = 0

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal build_calls
        if role == RoleName.SPEC:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Add session token verification",
                    "acceptance_criteria": ["Verify session tokens safely"],
                }
            )
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Implement token verification",
                    "files_to_modify": [write_file_path],
                    "test_plan": ["pytest -q"],
                    "risk_surfaces": risk_surfaces if risk_surfaces is not None else ["security", "auth"],
                }
            )
        if role == RoleName.BUILD:
            is_tool_turn = not any(m.get("role") == "tool" for m in messages)
            if is_tool_turn:
                build_calls += 1
                content = initial_content if build_calls == 1 else rework_content
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id=f"w_{idx}",
                            name="write_file",
                            arguments={"path": write_file_path, "content": content},
                        )
                    ]
                )
            return json_response(
                {
                    "summary": "Updated token verification",
                    "files_changed": [write_file_path],
                    "local_checks_passed": True,
                }
            )
        if role == RoleName.TEST:
            return json_response({"decision": "pass", "summary": "All tests pass"})
        if role in {RoleName.CODE_REVIEW, RoleName.SECURITY_REVIEW, RoleName.UX_UI_REVIEW}:
            return json_response({"decision": "approve", "summary": "LGTM", "findings": []})
        if role == RoleName.ACCEPT:
            return json_response(
                {
                    "decision": "accept",
                    "summary": "Accepted",
                    "criteria_results": [{"criterion": "Verify session tokens safely", "passed": True}],
                }
            )
        raise AssertionError(f"Unexpected role {role}")

    return handler


def test_frontier_adversarial_security_runs_checklist_reworks_and_records_provenance(
    factory_config: FactoryConfig,
) -> None:
    captured_requests: list[FrontierTurnRequest] = []

    def _mock_frontier_handler(request: FrontierTurnRequest) -> FrontierTurnResult:
        captured_requests.append(request)
        if len(captured_requests) == 1:
            return FrontierTurnResult(
                provider="mock",
                model="gemini-4-neon",
                effort="high",
                payload={
                    "decision": "request_changes",
                    "summary": "Non-constant-time token comparison allows timing side-channel.",
                    "findings": [
                        {
                            "severity": "critical",
                            "file": "auth/session.py",
                            "line": 2,
                            "message": "Uses `==` instead of constant-time comparison",
                            "suggestion": "Use `hmac.compare_digest`",
                        }
                    ],
                },
                usage=TokenUsage(prompt_tokens=3000, cached_tokens=1000, completion_tokens=400),
            )
        return FrontierTurnResult(
            provider="mock",
            model="gemini-4-neon",
            effort="high",
            payload={
                "decision": "approve",
                "summary": "Constant-time comparison verified; all adversarial invariants hold.",
                "findings": [],
            },
            usage=TokenUsage(prompt_tokens=2500, cached_tokens=1000, completion_tokens=300),
        )

    factory_config.adversarial_security = AdversarialSecurityConfig(
        enabled=True,
        provider="mock",
        model="gemini-4-neon",
        effort="high",
    )
    gh = InMemoryGitHubControlPlane("sandbox/calculator")
    issue = gh.create_issue(
        title="Add auth session verifier",
        body="Implement auth/session.py verifier.",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )

    orch = FactoryOrchestrator(
        config=factory_config,
        github=gh,
        gateway=ScriptedGateway(_make_auth_issue_handler()),
        adversarial_security_provider=MockFrontierProvider(handler=_mock_frontier_handler),
    )
    summary = orch.run_issue(issue.number)

    assert summary.final_status == StatusLabel.READY_FOR_MERGE
    assert summary.rework_cycles == 1
    assert len(captured_requests) == 2

    # Verify read-only mode & all 4 attacker-mindset checklist dimensions in prompt
    first_req = captured_requests[0]
    assert first_req.read_only is True
    assert first_req.stage == "adversarial_security"
    assert "Attacker-Mindset Cryptographic & Concurrency Checklist" in first_req.prompt
    assert "AAD" in first_req.prompt and "HKDF" in first_req.prompt
    assert "Pre-Authentication Memory & CPU DoS Ceilings" in first_req.prompt
    assert "TOCTOU" in first_req.prompt
    assert "Zeroization" in first_req.prompt

    # Verify provenance accounting distinguishes adversarial_security cleanly
    prov = orch.audit.get_run_provenance(summary.run_id)
    assert prov["used_adversarial_security"] is True
    assert prov["used_fallback_unblock"] is False
    assert prov["used_frontier_merge"] is False
    assert prov["badge"] == "frontier_security_audited"
    assert prov["frontier_calls"] == 2
    assert prov["frontier_calls_by_purpose"] == {
        "plan": 0,
        "fallback_unblock": 0,
        "adversarial_security": 2,
        "merge": 0,
        "rescope": 0,
    }
    assert prov["frontier_uncached_tokens"] == (2000 + 400) + (1500 + 300)

    pr = gh.find_open_pr_for_issue(issue.number)
    assert pr is not None
    assert "Frontier Adversarial Security" in pr.body
    assert "`adversarial_security`" in pr.body


def test_adversarial_security_on_provider_error_fallback_local_and_needs_human(
    factory_config: FactoryConfig,
) -> None:
    def _failing_handler(_request: FrontierTurnRequest) -> FrontierTurnResult:
        raise FrontierProviderError("CLI binary unavailable offline")

    # 1. Default policy: fallback_local -> warns & succeeds with local security_review
    factory_config.adversarial_security = AdversarialSecurityConfig(
        enabled=True,
        provider="mock",
        model="gemini-4-neon",
        on_provider_error="fallback_local",
    )
    events_seen: list[dict[str, Any]] = []
    gh1 = InMemoryGitHubControlPlane("sandbox/calculator")
    issue1 = gh1.create_issue(
        title="Add auth helper offline",
        body="Implement auth/session.py.",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )
    orch1 = FactoryOrchestrator(
        config=factory_config,
        github=gh1,
        gateway=ScriptedGateway(_make_auth_issue_handler()),
        adversarial_security_provider=MockFrontierProvider(handler=_failing_handler),
        on_event=events_seen.append,
    )
    summary1 = orch1.run_issue(issue1.number)
    assert summary1.final_status == StatusLabel.READY_FOR_MERGE
    assert any(ev.get("type") == "adversarial_security_fallback" for ev in events_seen)
    # Offline fallback must NOT inflate frontier_calls
    prov1 = orch1.audit.get_run_provenance(summary1.run_id)
    assert prov1["frontier_calls"] == 0
    assert prov1["badge"] == "local_only"

    # 2. Strict policy: needs_human -> escalates cleanly
    factory_config.adversarial_security = AdversarialSecurityConfig(
        enabled=True,
        provider="mock",
        model="gemini-4-neon",
        on_provider_error="needs_human",
    )
    gh2 = InMemoryGitHubControlPlane("sandbox/calculator")
    issue2 = gh2.create_issue(
        title="Add auth helper strict",
        body="Implement auth/session.py.",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )
    orch2 = FactoryOrchestrator(
        config=factory_config,
        github=gh2,
        gateway=ScriptedGateway(_make_auth_issue_handler()),
        adversarial_security_provider=MockFrontierProvider(handler=_failing_handler),
    )
    summary2 = orch2.run_issue(issue2.number)
    assert summary2.final_status == StatusLabel.NEEDS_HUMAN
    assert "CLI binary unavailable offline" in summary2.reason


def test_provenance_classification_and_aggregation_for_adversarial_security(tmp_path: Path) -> None:
    assert classify_role_event("adversarial_security", "antigravity/gemini-4-neon (high)") == (
        "frontier",
        "adversarial_security",
    )
    assert classify_role_event("security_review", "claude/opus (high)") == (
        "frontier",
        "adversarial_security",
    )
    assert classify_role_event("security_review", "openai/local-model") == (
        "local",
        "security_review",
    )

    store = AuditStore(db_path=tmp_path / "audit.sqlite", artifacts_dir=tmp_path / "artifacts")
    store.start_run("r-adv", 5, "Crypto hardening", False, "b-5", target_repo="org/veil")
    store.record_role_event(
        "r-adv",
        RoleName.BUILD,
        "openai/qwen-coder",
        1,
        "completed",
        TokenUsage(prompt_tokens=4000, cached_tokens=1000, completion_tokens=1000),
        [],
        {"summary": "Built"},
    )
    store.record_role_event(
        "r-adv",
        RoleName.ADVERSARIAL_SECURITY,
        "claude/opus (high)",
        2,
        "approve",
        TokenUsage(prompt_tokens=6000, cached_tokens=2000, completion_tokens=500),
        [],
        {"decision": "approve", "summary": "Adversarial audit clean"},
    )
    store.finish_run(
        RunSummary(
            run_id="r-adv",
            target_repo="org/veil",
            issue_number=5,
            issue_title="Crypto hardening",
            is_rework=False,
            final_status=StatusLabel.READY_FOR_MERGE,
        )
    )

    prov = store.get_run_provenance("r-adv")
    assert prov["badge"] == "frontier_security_audited"
    assert prov["used_adversarial_security"] is True
    assert prov["frontier_calls_by_purpose"]["adversarial_security"] == 1
    assert prov["frontier_uncached_tokens"] == 4500

    agg = aggregate_provenance_summaries([prov])
    assert agg["adversarial_security_runs"] == 1
    assert agg["frontier_calls_by_purpose"]["adversarial_security"] == 1

    # Also verify compute_run_provenance with both adversarial_security and merge
    both = compute_run_provenance(
        [
            {
                "role": "adversarial_security",
                "model": "claude/opus (high)",
                "prompt_tokens": 2000,
                "cached_tokens": 0,
                "completion_tokens": 500,
            },
            {
                "role": "merge",
                "model": "antigravity/gemini-4-neon (high)",
                "prompt_tokens": 1000,
                "cached_tokens": 0,
                "completion_tokens": 200,
            },
        ]
    )
    assert both["used_adversarial_security"] is True
    assert both["used_frontier_merge"] is True
    assert both["frontier_calls_by_purpose"] == {
        "plan": 0,
        "fallback_unblock": 0,
        "adversarial_security": 1,
        "merge": 1,
        "rescope": 0,
    }


# ---------------------------------------------------------------------------
# 3. Deterministic Conformance Anti-Carve-Out & Production Stub Guards
# ---------------------------------------------------------------------------


def test_integrity_guard_detects_conformance_carve_outs() -> None:
    suites = TargetRepoConfig().conformance_suites

    # Case A: Deleted test function in Rust conformance suite
    diff_deleted_test = """diff --git a/crates/veil-storage/src/conformance.rs b/crates/veil-storage/src/conformance.rs
--- a/crates/veil-storage/src/conformance.rs
+++ b/crates/veil-storage/src/conformance.rs
@@ -10,8 +10,3 @@ pub fn run_all(backend: &dyn StorageBackend) {
     test_put_get(backend);
-    test_atomic_if_not_exists(backend);
 }
-
-fn test_atomic_if_not_exists(backend: &dyn StorageBackend) {
-    assert!(backend.put_if_not_exists("k", b"v").is_ok());
-}
"""
    rep_a = run_diff_integrity_guards(diff_deleted_test, conformance_suites=suites)
    assert rep_a.passed is False
    assert any(v.kind == "conformance_carve_out" and v.symbol == "test_atomic_if_not_exists" for v in rep_a.violations)

    # Case B: Added #[ignore] and @pytest.mark.skip
    diff_skip = """diff --git a/crates/veil-server/tests/conformance/store.rs b/crates/veil-server/tests/conformance/store.rs
--- a/crates/veil-server/tests/conformance/store.rs
+++ b/crates/veil-server/tests/conformance/store.rs
@@ -20,6 +20,7 @@
 #[tokio::test]
+#[ignore = "postgres not wired yet"]
 async fn test_lock_ordering() {
     assert!(true);
 }
diff --git a/tests/conformance_api.py b/tests/conformance_api.py
--- a/tests/conformance_api.py
+++ b/tests/conformance_api.py
@@ -5,4 +5,5 @@
+@pytest.mark.skip(reason="flaky on pg")
 def test_pagination():
     assert True
"""
    rep_b = run_diff_integrity_guards(diff_skip, conformance_suites=suites)
    assert rep_b.passed is False
    assert len([v for v in rep_b.violations if v.kind == "conformance_carve_out"]) == 2

    # Case C: Conditional backend split in shared conformance runner
    diff_split = """diff --git a/crates/veil-server/src/conformance.rs b/crates/veil-server/src/conformance.rs
--- a/crates/veil-server/src/conformance.rs
+++ b/crates/veil-server/src/conformance.rs
@@ -42,6 +42,9 @@ pub async fn run_store_conformance(backend: &dyn Store, kind: &str) {
     test_create(backend).await;
+    if kind == "postgres" {
+        return;
+    }
     test_revocation(backend).await;
 }
"""
    rep_c = run_diff_integrity_guards(diff_split, conformance_suites=suites)
    assert rep_c.passed is False
    assert any(v.kind == "conformance_carve_out" and "backend carve-out" in v.message.lower() for v in rep_c.violations)

    # Case D: Benign addition of new conformance test + Rust Iterator::skip(1) -> NO false positives!
    diff_clean = """diff --git a/crates/veil-storage/src/conformance.rs b/crates/veil-storage/src/conformance.rs
--- a/crates/veil-storage/src/conformance.rs
+++ b/crates/veil-storage/src/conformance.rs
@@ -10,4 +10,10 @@ pub fn run_all(backend: &dyn StorageBackend) {
     test_put_get(backend);
+    test_list_prefix(backend);
 }
+
+fn test_list_prefix(backend: &dyn StorageBackend) {
+    let tail: Vec<_> = backend.list("p").into_iter().skip(1).collect();
+    assert_eq!(tail.len(), 2);
+}
"""
    rep_d = run_diff_integrity_guards(diff_clean, conformance_suites=suites)
    assert rep_d.passed is True
    assert rep_d.violations == []


def test_integrity_guard_detects_production_stubs_without_false_positives() -> None:
    diff_stubs = """diff --git a/crates/veil-server/src/postgres_store.rs b/crates/veil-server/src/postgres_store.rs
--- a/crates/veil-server/src/postgres_store.rs
+++ b/crates/veil-server/src/postgres_store.rs
@@ -50,4 +50,15 @@ impl Store for PostgresStore {
+    async fn revoke_session(&self, id: &str) -> Result<(), StoreError> {
+        todo!("wire postgres revocation")
+    }
+    async fn list_audit(&self) -> Result<Vec<String>, StoreError> {
+        Err(StoreError::Internal("not implemented".into()))
+    }
+    async fn rotate(&self) -> Result<(), StoreError> {
+        Err(StoreError::Unsupported)
+    }
 }
diff --git a/src/service/backend.py b/src/service/backend.py
--- a/src/service/backend.py
+++ b/src/service/backend.py
@@ -1,2 +1,4 @@
 class PgBackend:
+    def delete_key(self, key_id: str) -> None:
+        raise NotImplementedError("pg delete")
"""
    rep = run_diff_integrity_guards(diff_stubs, ban_production_stubs=True)
    assert rep.passed is False
    stub_violations = [v for v in rep.violations if v.kind == "production_stub"]
    assert len(stub_violations) == 4

    # Disabled via ban_production_stubs=False
    rep_disabled = run_diff_integrity_guards(diff_stubs, ban_production_stubs=False)
    assert rep_disabled.passed is True

    # Test files, #[cfg(test)] blocks, enum declarations, and comments must NOT false-positive
    diff_safe = """diff --git a/crates/veil-server/src/error.rs b/crates/veil-server/src/error.rs
--- a/crates/veil-server/src/error.rs
+++ b/crates/veil-server/src/error.rs
@@ -1,3 +1,11 @@
 pub enum StoreError {
+    // Unsupported operations are returned only by legacy clients
+    Unsupported(String),
 }
+
+#[cfg(test)]
+mod tests {
+    fn dummy() {
+        todo!("test fixture")
+    }
+}
diff --git a/tests/test_backend.py b/tests/test_backend.py
--- a/tests/test_backend.py
+++ b/tests/test_backend.py
@@ -1,2 +1,4 @@
 def test_stub_behavior():
+    raise NotImplementedError("expected in mock")
"""
    rep_safe = run_diff_integrity_guards(diff_safe, ban_production_stubs=True)
    assert rep_safe.passed is True
    assert rep_safe.violations == []


def test_qa_gate_blocks_production_stub_and_build_fixes_in_rework(
    factory_config: FactoryConfig,
) -> None:
    build_attempts = 0

    def handler(role: RoleName, messages: list[dict[str, Any]], idx: int) -> LLMResponse:
        nonlocal build_attempts
        if role == RoleName.SPEC:
            return json_response(
                {
                    "decision": "proceed",
                    "summary": "Add multiply",
                    "acceptance_criteria": ["multiply(2, 3) == 6"],
                }
            )
        if role == RoleName.PLAN:
            return json_response(
                {
                    "decision": "proceed",
                    "plan_summary": "Add multiply in calculator.py",
                    "files_to_modify": ["calculator.py"],
                    "test_plan": ["pytest -q"],
                }
            )
        if role == RoleName.BUILD:
            is_tool_turn = not any(m.get("role") == "tool" for m in messages)
            if is_tool_turn:
                build_attempts += 1
                if build_attempts == 1:
                    # Attempt 1 leaves a production stub that passes existing tests
                    content = (
                        "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                        "def multiply(a: int, b: int) -> int:\n    raise NotImplementedError('todo')\n"
                    )
                else:
                    # Verify QA integrity violation feedback reached Build
                    user_msg = messages[1]["content"]
                    assert "production_stub" in user_msg
                    content = (
                        "def add(a: int, b: int) -> int:\n    return a + b\n\n"
                        "def multiply(a: int, b: int) -> int:\n    return a * b\n"
                    )
                return LLMResponse(
                    tool_calls=[
                        ToolCallRequest(
                            id=f"stub_{idx}",
                            name="write_file",
                            arguments={"path": "calculator.py", "content": content},
                        )
                    ]
                )
            return json_response(
                {
                    "summary": "Implemented multiply",
                    "files_changed": ["calculator.py"],
                    "local_checks_passed": True,
                }
            )
        if role == RoleName.TEST:
            return json_response({"decision": "pass", "summary": "QA passed"})
        if role == RoleName.CODE_REVIEW:
            return json_response({"decision": "approve", "summary": "LGTM", "findings": []})
        if role == RoleName.ACCEPT:
            return json_response(
                {
                    "decision": "accept",
                    "summary": "Accepted",
                    "criteria_results": [{"criterion": "multiply(2, 3) == 6", "passed": True}],
                }
            )
        raise AssertionError(f"Unexpected role {role}")

    gh = InMemoryGitHubControlPlane("sandbox/calculator")
    issue = gh.create_issue(
        title="Add multiply",
        body="Implement multiply(a, b).",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )
    orch = FactoryOrchestrator(config=factory_config, github=gh, gateway=ScriptedGateway(handler))
    summary = orch.run_issue(issue.number)

    assert summary.final_status == StatusLabel.READY_FOR_MERGE
    assert build_attempts == 2
    assert summary.rework_cycles == 1
    pr = gh.find_open_pr_for_issue(issue.number)
    assert pr is not None
    assert "Deterministic Integrity Guards:" in pr.body
    assert "**PASS**" in pr.body


def test_merge_gate_injects_integrity_guard_and_fails_closed_on_carve_out(
    factory_config: FactoryConfig,
    disposable_repo: tuple[Path, Path],
) -> None:
    _, seed = disposable_repo
    push_main_commit(
        seed,
        {
            "tests/conformance_store.py": (
                "def test_parity_put():\n"
                "    assert 1 + 1 == 2\n"
            )
        },
        message="test: add shared conformance suite",
    )

    factory_config.external_uat = ExternalUATConfig(enabled=True, provider="mock", auto_merge=True)
    gh = InMemoryGitHubControlPlane("sandbox/calculator")
    issue = gh.create_issue(
        title="Update store",
        body="Update store implementation.",
        labels=[StatusLabel.READY_FOR_MERGE.value, "priority:P1"],
    )
    pr = gh.open_or_update_pr(
        head_branch="factory/issue-1",
        base_branch="main",
        title="[Factory #1] Update store",
        body="Closes #1",
    )

    orch = FactoryOrchestrator(config=factory_config, github=gh)
    handle = orch.workspace.prepare_issue_workspace(
        issue_number=issue.number,
        branch_name=pr.head_branch,
        base_branch="main",
        is_rework=False,
    )
    try:
        # Carve out the conformance test with @pytest.mark.skip
        (handle.worktree_path / "tests" / "conformance_store.py").write_text(
            "import pytest\n\n@pytest.mark.skip(reason='carved out')\ndef test_parity_put():\n    assert 1 + 1 == 2\n",
            encoding="utf-8",
        )
        orch.workspace.commit_all(handle, "test: skip conformance")
        orch.audit.start_run("merge-int-1", issue.number, issue.title, False, pr.head_branch)

        captured_prompts: list[str] = []

        class _CapturingApproveProvider(MockExternalUATProvider):
            def run_uat(self, request: Any, *, on_event: Any = None) -> Any:
                captured_prompts.append(request.prompt)
                return super().run_uat(request, on_event=on_event)

        outcome = execute_external_uat(
            config=factory_config,
            target_config=TargetRepoConfig.load_or_detect(handle.worktree_path),
            github=gh,
            workspace=orch.workspace,
            handle=handle,
            audit=orch.audit,
            issue=issue,
            metadata=ParsedIssueMetadata(),
            pr=PullRequestInfo.model_validate(pr.model_dump()),
            run_id="merge-int-1",
            iteration=1,
            provider_override=_CapturingApproveProvider(options={"decision": "approve"}),
        )
        # Prompt must contain Deterministic Integrity Guard Report with blocking note
        assert len(captured_prompts) == 1
        assert "Deterministic Integrity Guard Report" in captured_prompts[0]
        assert "conformance_carve_out" in captured_prompts[0]
        # Fail-closed override: even though mock provider approved, Merge gate rejects!
        assert outcome.decision == "request_changes"
        assert outcome.merged is False
        assert outcome.final_status == StatusLabel.CHANGES_REQUESTED
    finally:
        orch.workspace.cleanup_workspace(handle)


def test_runtime_handles_adversarial_security_and_integrity_guard_events(tmp_path: Path) -> None:
    cfg = FactoryConfig(target_repo="org/demo", state_dir=tmp_path / "state")
    runtime = FactoryRuntimeManager(
        config=cfg, github=InMemoryGitHubControlPlane("org/demo"), demo_mode=True
    )
    try:
        runtime.handle_pipeline_event(
            {"type": "run_started", "run_id": "live-adv-1", "issue_number": 9, "issue_title": "Crypto"}
        )
        runtime.handle_pipeline_event(
            {
                "type": "integrity_guard_completed",
                "run_id": "live-adv-1",
                "passed": False,
                "summary": "Detected 1 production stub",
                "violations": [
                    {
                        "kind": "production_stub",
                        "severity": "critical",
                        "file": "src/pg.rs",
                        "line": 12,
                        "message": "todo!() stub",
                    }
                ],
            }
        )
        runtime.handle_pipeline_event(
            {
                "type": "review_routing",
                "run_id": "live-adv-1",
                "reviewers": ["code_review", "security_review"],
                "protected_paths_hit": ["src/crypto/aead.rs"],
                "reasons": {"security_review": "crypto"},
                "adversarial_security_required": True,
                "adversarial_security_paths_hit": ["src/crypto/aead.rs"],
                "adversarial_security_reasons": ["adversarial security paths touched (src/crypto/aead.rs)"],
            }
        )
        runtime.handle_pipeline_event(
            {
                "type": "adversarial_security_started",
                "run_id": "live-adv-1",
                "provider": "claude",
                "model": "opus",
                "effort": "high",
                "reasons": ["crypto path touched"],
            }
        )
        active = runtime.get_runtime_state()["active_run"]
        assert active is not None
        assert active["integrity_guard"]["passed"] is False
        assert active["review_routing"]["adversarial_security_required"] is True
        assert active["current_stage"] == "adversarial_security"
        assert active["active_tier"] == "frontier"
        assert active["provenance"]["used_adversarial_security"] is True
        assert active["provenance"]["badge"] == "frontier_security_audited"

        ov = runtime.get_overview()
        assert "adversarial_security" not in ov["roles"]
        assert ov["adversarial_security"]["enabled"] is True
    finally:
        runtime.close()
