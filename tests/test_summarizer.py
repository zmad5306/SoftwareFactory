"""Tests for the local-model plain-English UI summarizer service, cache, config, and API."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from vibefab.audit import AuditStore
from vibefab.config import FactoryConfig, RoleModelConfig, SummarizerConfig
from vibefab.llm import LLMResponse
from vibefab.models import RoleName, TokenUsage
from vibefab.summarizer import (
    HumanSummarizerService,
    build_deterministic_fallback,
    clean_raw_text_for_summarizer,
    compute_summary_cache_key,
    sanitize_human_output,
)
from vibefab.ui.demo import create_demo_runtime
from vibefab.ui.runtime import FactoryRuntimeManager
from vibefab.ui.server import create_app


class _FakeSummarizerGateway:
    """Deterministic fake local LLM gateway for testing HumanSummarizerService."""

    def __init__(
        self,
        *,
        response_content: str = '{"summary": "Tests failed because the auth fixture file is missing.", "bullets": ["Add tests/fixtures/key.pem", "Re-run pytest"]}',
        delay_seconds: float = 0.0,
        raise_error: Exception | None = None,
    ) -> None:
        self.response_content = response_content
        self.delay_seconds = delay_seconds
        self.raise_error = raise_error
        self.calls: list[dict[str, Any]] = []
        self._lock = threading.Lock()

    def complete(
        self,
        role: RoleName,
        model_config: RoleModelConfig,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        if self.delay_seconds > 0:
            time.sleep(self.delay_seconds)
        with self._lock:
            self.calls.append(
                {
                    "role": role,
                    "model": model_config.model,
                    "reasoning_effort": model_config.reasoning_effort,
                    "messages": messages,
                }
            )
        if self.raise_error is not None:
            raise self.raise_error
        return LLMResponse(
            content=self.response_content,
            usage=TokenUsage(prompt_tokens=120, completion_tokens=30),
        )


def _make_config(tmp_path: Path, **overrides: Any) -> FactoryConfig:
    data: dict[str, Any] = {
        "target_repo": "owner/repo",
        "state_dir": tmp_path / "state",
    }
    data.update(overrides)
    return FactoryConfig(**data)


def test_clean_raw_text_strips_html_comments_markdown_and_json() -> None:
    raw_comment = (
        "<!-- vibefab-status -->\n"
        "### Escalation Diagnostic\n"
        "> [!WARNING]\n"
        "**Blocked Reason:** Missing `tests/fixtures/key.pem` in [auth suite](https://example.com).\n"
    )
    cleaned = clean_raw_text_for_summarizer(raw_comment, "issue_comment")
    assert "<!--" not in cleaned
    assert "**" not in cleaned
    assert "###" not in cleaned
    assert "`" not in cleaned
    assert "tests/fixtures/key.pem" in cleaned
    assert "auth suite" in cleaned

    stage_json = json.dumps(
        {
            "decision": "reject",
            "summary": "Found an unescaped SQL query in the search endpoint.",
            "findings": [
                {
                    "severity": "critical",
                    "file": "src/search.py",
                    "message": "User input is interpolated directly into SQL.",
                }
            ],
        }
    )
    cleaned_json = clean_raw_text_for_summarizer(stage_json, "stage_output")
    assert "Decision: reject" in cleaned_json
    assert "src/search.py" in cleaned_json
    assert "{" not in cleaned_json


def test_sanitize_human_output_strips_think_blocks_and_ai_prefixes() -> None:
    raw_sum = (
        "<think>Let me analyze the error carefully...</think>\n"
        "Here's a plain-English summary: **Tests failed** because `db.py` threw a timeout."
    )
    summary, bullets = sanitize_human_output(
        raw_sum,
        ["- **Fix:** Increase timeout", "- Fix: Increase timeout", "Check Postgres"],
    )
    assert "<think>" not in summary
    assert not summary.lower().startswith("here's")
    assert "**" not in summary
    assert "`" not in summary
    assert summary == "Tests failed because db.py threw a timeout."
    assert bullets == ["Fix: Increase timeout", "Check Postgres"]


def test_config_summarizer_model_resolution_precedence(tmp_path: Path) -> None:
    # 1. Default uses active profile default model and disables reasoning_effort
    cfg = _make_config(tmp_path)
    cfg.profiles["local"].default.reasoning_effort = "high"
    resolved_default = cfg.resolve_summarizer_model_config()
    assert resolved_default.model == "openai/local-model"
    assert resolved_default.reasoning_effort is None
    assert resolved_default.max_tool_steps == 1

    # 2. Profile roles.summarizer overrides profile default
    cfg.profiles["local"].roles[RoleName.SUMMARIZER] = {
        "model": "openai/qwen-3b-fast",
        "max_tokens": 200,
    }
    resolved_role = cfg.resolve_summarizer_model_config()
    assert resolved_role.model == "openai/qwen-3b-fast"
    assert resolved_role.max_tokens == 200

    # 3. Top-level summarizer.model overrides profile role
    cfg.summarizer = SummarizerConfig(model="openai/tiny-summarizer", api_base="http://127.0.0.1:9999/v1")
    resolved_top = cfg.resolve_summarizer_model_config()
    assert resolved_top.model == "openai/tiny-summarizer"
    assert resolved_top.api_base == "http://127.0.0.1:9999/v1"


def test_summarizer_caches_in_sqlite_and_handles_busy_deferral(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    gateway = _FakeSummarizerGateway()
    busy_flag = {"busy": True}

    svc = HumanSummarizerService(
        audit=audit,
        config_provider=lambda: cfg,
        worker_busy_provider=lambda: busy_flag["busy"],
        gateway=gateway,
    )

    verbose_text = (
        "<!-- vibefab-uat-review -->\n"
        "### Merge Gate Requested Changes\n"
        "The implementation exhibits a comprehensive lack of edge-case coverage around JWT expiry "
        "handling and fails to validate malformed bearer headers across the authentication boundary."
    )

    # While worker is busy, auto-summarize defers without touching the local LLM
    deferred = svc.summarize(text=verbose_text, kind="pr_comment")
    assert deferred["status"] == "deferred"
    assert len(gateway.calls) == 0
    assert "<!--" not in deferred["fallback"]

    # Manual force=True bypasses deferral and caches in SQLite
    forced = svc.summarize(text=verbose_text, kind="pr_comment", force=True)
    assert forced["status"] == "ready"
    assert forced["cached"] is False
    assert forced["summary"] == "Tests failed because the auth fixture file is missing."
    assert forced["bullets"] == ["Add tests/fixtures/key.pem", "Re-run pytest"]
    assert len(gateway.calls) == 1
    assert gateway.calls[0]["role"] == RoleName.SUMMARIZER

    # Subsequent call hits SQLite cache immediately EVEN while worker is still busy!
    cached_hit = svc.summarize(text=verbose_text, kind="pr_comment")
    assert cached_hit["status"] == "ready"
    assert cached_hit["cached"] is True
    assert len(gateway.calls) == 1

    # Batch lookup returns ready for cached item and passthrough for tiny plain text
    batch = svc.lookup_batch(
        [
            {"text": verbose_text, "kind": "pr_comment"},
            {"text": "Ready for Merge", "kind": "run_reason"},
        ]
    )
    k1 = compute_summary_cache_key(verbose_text, "pr_comment")
    k2 = compute_summary_cache_key("Ready for Merge", "run_reason")
    assert batch[k1]["status"] == "ready"
    assert batch[k1]["cached"] is True
    assert batch[k2]["status"] == "passthrough"
    assert batch[k2]["summary"] == "Ready for Merge"

    # regenerate=True deletes cache entry and calls local LLM again
    busy_flag["busy"] = False
    regen = svc.summarize(text=verbose_text, kind="pr_comment", regenerate=True)
    assert regen["status"] == "ready"
    assert regen["cached"] is False
    assert len(gateway.calls) == 2


def test_summarizer_single_flight_deduplicates_concurrent_requests(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    gateway = _FakeSummarizerGateway(delay_seconds=0.15)
    svc = HumanSummarizerService(
        audit=audit,
        config_provider=lambda: cfg,
        worker_busy_provider=lambda: False,
        gateway=gateway,
    )

    text = "### Architectural Failure\n" + ("Detailed stack trace line.\n" * 10)
    results: list[dict[str, Any]] = []

    def _run() -> None:
        results.append(svc.summarize(text=text, kind="qa_output"))

    t1 = threading.Thread(target=_run)
    t2 = threading.Thread(target=_run)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert len(results) == 2
    assert all(r["status"] == "ready" for r in results)
    assert len(gateway.calls) == 1


def test_summarizer_graceful_fallback_on_llm_error(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    gateway = _FakeSummarizerGateway(raise_error=ConnectionError("Ollama offline"))
    svc = HumanSummarizerService(
        audit=audit,
        config_provider=lambda: cfg,
        worker_busy_provider=lambda: False,
        gateway=gateway,
    )

    raw = "<!-- vibefab-status -->\n**Blocked Reason:** Database migration failed on column `user_id` because null rows exist in production."
    res = svc.summarize(text=raw, kind="issue_comment")
    assert res["status"] == "error"
    assert "Ollama offline" in (res.get("error") or "")
    assert "Database migration failed" in res["summary"]
    assert "<!--" not in res["summary"]


def test_summary_rest_endpoints_and_overview(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    gateway = _FakeSummarizerGateway(
        response_content='{"summary": "Auth middleware broke on expired tokens.", "bullets": ["Check exp claim in verify()"]}'
    )
    runtime = FactoryRuntimeManager(
        config=cfg,
        summarizer_gateway=gateway,
    )
    try:
        app = create_app(runtime)
        client = TestClient(app)

        ov = client.get("/api/overview")
        assert ov.status_code == 200
        ov_data = ov.json()
        assert "summarizer" in ov_data
        assert ov_data["summarizer"]["enabled"] is True
        assert ov_data["summarizer"]["model"] == "openai/local-model"
        assert "summarizer" not in ov_data["roles"]

        wall = (
            "## Review Feedback\n"
            "The JWT authentication middleware currently fails to validate expired tokens "
            "when clock skew exceeds zero seconds, causing silent 200 responses on stale sessions."
        )
        lookup_resp = client.post(
            "/api/summaries/lookup",
            json={"items": [{"text": wall, "kind": "pr_comment", "context": "PR #12"}]},
        )
        assert lookup_resp.status_code == 200
        lookup_items = lookup_resp.json()["items"]
        assert len(lookup_items) == 1
        entry = next(iter(lookup_items.values()))
        assert entry["status"] == "missing"
        assert entry["fallback"]

        gen_resp = client.post(
            "/api/summaries/summarize",
            json={"text": wall, "kind": "pr_comment", "context": "PR #12"},
        )
        assert gen_resp.status_code == 200
        gen_data = gen_resp.json()
        assert gen_data["status"] == "ready"
        assert gen_data["summary"] == "Auth middleware broke on expired tokens."
        assert gen_data["bullets"] == ["Check exp claim in verify()"]
        assert len(gateway.calls) == 1

        # Lookup now returns ready from SQLite cache
        lookup2 = client.post(
            "/api/summaries/lookup",
            json={"items": [{"text": wall, "kind": "pr_comment", "context": "PR #12"}]},
        )
        assert lookup2.status_code == 200
        entry2 = next(iter(lookup2.json()["items"].values()))
        assert entry2["status"] == "ready"
        assert entry2["cached"] is True
    finally:
        runtime.close()


def test_demo_mode_summarizer_works_without_local_server() -> None:
    runtime = create_demo_runtime()
    try:
        app = create_app(runtime)
        client = TestClient(app)
        res = client.post(
            "/api/summaries/summarize",
            json={
                "text": "<!-- vibefab-status -->\nExceeded maximum rework cycles (3) after rejection from `test`: missing test fixture `tests/fixtures/legacy_hmac_key.pem`.",
                "kind": "run_reason",
            },
        )
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "ready"
        assert data["model"] == "demo-local-summarizer"
        assert "Hit the retry limit" in data["summary"]
        assert "<!--" not in data["summary"]
    finally:
        runtime.close()


def test_build_deterministic_fallback_extracts_bullets_cleanly() -> None:
    raw = (
        "### Problem / Goal\n"
        "Add rate limiting to the login endpoint so brute force attacks are blocked.\n"
        "- Limit to 5 attempts per minute per IP\n"
        "- Return HTTP 429 with Retry-After header\n"
    )
    summary, bullets = build_deterministic_fallback(raw, "issue_description")
    assert "Add rate limiting" in summary
    assert len(bullets) == 2
    assert "Limit to 5 attempts" in bullets[0]
