"""Interactive `--demo` sandbox environment for previewing and testing `factory ui`."""

from __future__ import annotations

import logging
import tempfile
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from vibefab.audit import AuditStore
from vibefab.config import FactoryConfig, GuardrailsConfig
from vibefab.github_client import STATUS_COMMENT_MARKER, InMemoryGitHubControlPlane
from vibefab.issue_parser import branch_name_for_issue, parse_issue_metadata
from vibefab.models import (
    RoleName,
    RunSummary,
    StatusLabel,
    ThroughputStats,
    TokenUsage,
)
from vibefab.refinement.models import CreatedIssueRef, PublishResult, RefinementSession
from vibefab.refinement.store import RefinementStore
from vibefab.scheduler import select_next_work_item
from vibefab.ui.runtime import FactoryRuntimeManager

logger = logging.getLogger(__name__)

_SAMPLE_DIFF_RATE_LIMIT = """\
diff --git a/src/auth/rate_limit.py b/src/auth/rate_limit.py
new file mode 100644
index 0000000..b91d42e
--- /dev/null
+++ b/src/auth/rate_limit.py
@@ -0,0 +1,52 @@
+\"\"\"Sliding-window rate limiter middleware for public authentication routes.\"\"\"
+
+from __future__ import annotations
+
+import time
+from collections import defaultdict, deque
+from dataclasses import dataclass
+
+
+@dataclass(frozen=True)
+class RateLimitDecision:
+    allowed: bool
+    remaining: int
+    retry_after_seconds: int
+
+
+class SlidingWindowLimiter:
+    def __init__(self, max_requests: int = 60, window_seconds: int = 60) -> None:
+        self.max_requests = max_requests
+        self.window_seconds = window_seconds
+        self._buckets: dict[str, deque[float]] = defaultdict(deque)
+
+    def check(self, key: str, now: float | None = None) -> RateLimitDecision:
+        ts = time.monotonic() if now is None else now
+        cutoff = ts - self.window_seconds
+        bucket = self._buckets[key]
+        while bucket and bucket[0] <= cutoff:
+            bucket.popleft()
+        if len(bucket) >= self.max_requests:
+            retry_after = max(1, int(self.window_seconds - (ts - bucket[0])) + 1)
+            return RateLimitDecision(allowed=False, remaining=0, retry_after_seconds=retry_after)
+        bucket.append(ts)
+        return RateLimitDecision(
+            allowed=True,
+            remaining=self.max_requests - len(bucket),
+            retry_after_seconds=0,
+        )
diff --git a/tests/test_rate_limit.py b/tests/test_rate_limit.py
new file mode 100644
index 0000000..31f0a12
--- /dev/null
+++ b/tests/test_rate_limit.py
@@ -0,0 +1,22 @@
+from src.auth.rate_limit import SlidingWindowLimiter
+
+
+def test_sliding_window_blocks_over_limit() -> None:
+    limiter = SlidingWindowLimiter(max_requests=2, window_seconds=60)
+    assert limiter.check("ip:1.2.3.4", now=100.0).allowed is True
+    assert limiter.check("ip:1.2.3.4", now=110.0).allowed is True
+    blocked = limiter.check("ip:1.2.3.4", now=120.0)
+    assert blocked.allowed is False
+    assert blocked.retry_after_seconds > 0
+
+
+def test_sliding_window_recovers_after_window() -> None:
+    limiter = SlidingWindowLimiter(max_requests=1, window_seconds=30)
+    assert limiter.check("ip:9.9.9.9", now=10.0).allowed is True
+    assert limiter.check("ip:9.9.9.9", now=41.0).allowed is True
"""


def _seed_demo_issues(github: InMemoryGitHubControlPlane) -> None:
    github.ensure_factory_labels()

    # Closed foundation issues (#1, #2)
    github.create_issue(
        number=1,
        title="Bootstrap core service layout and Pydantic config schema",
        state="closed",
        labels=["priority:P0"],
        body=(
            "## Summary\nSet up FastAPI service skeleton, settings loader, and pytest harness.\n\n"
            "## Acceptance Criteria\n"
            "- [x] `pyproject.toml` and `src/gateway/` package layout initialized\n"
            "- [x] `pytest -q` and `ruff check .` pass cleanly\n"
        ),
    )
    github.create_issue(
        number=2,
        title="Implement cryptographic token signer and key rotation helper",
        state="closed",
        labels=["priority:P0"],
        body=(
            "<!-- vibefab-meta\ndepends_on: [#1]\n-->\n\n"
            "## Summary\nCreate Ed25519/HS256 signing utility with key-id (`kid`) lookup.\n\n"
            "## Acceptance Criteria\n"
            "- [x] Sign and verify payload claims with expiration checks\n"
            "- [x] Support dual active keys during rotation windows\n"
        ),
    )

    # Preempting rework issue (#3) with open PR #101 + reviewer feedback
    github.create_issue(
        number=3,
        title="Add JWT bearer authentication middleware for API routes",
        labels=["status:changes-requested", "priority:P1"],
        body=(
            "<!-- vibefab-meta\ndepends_on: [#2]\n-->\n\n"
            "## Summary\nProtect `/v1/*` routes using Bearer JWT tokens verified via `TokenSigner`.\n\n"
            "## Acceptance Criteria\n"
            "- [ ] Requests without `Authorization: Bearer <token>` return HTTP 401\n"
            "- [ ] Explicitly reject `alg: none` tokens and unknown key IDs\n"
            "- [ ] Include `WWW-Authenticate: Bearer` response header on 401\n"
            "- [ ] Unit & integration tests cover valid, expired, malformed, and `alg: none` tokens\n"
        ),
    )
    pr_3 = github.open_or_update_pr(
        head_branch=branch_name_for_issue(3, "Add JWT bearer authentication middleware for API routes"),
        base_branch="main",
        title="[Factory #3] Add JWT bearer authentication middleware for API routes",
        body="Closes #3\n\n> [!WARNING]\n> **Protected Path Modified:** `src/auth/middleware.py`\n\nInitial JWT bearer middleware implementation.",
    )
    github.add_pr_comment(
        pr_3.number,
        "Please explicitly reject `alg: none` headers before signature verification and return `WWW-Authenticate: Bearer` on all 401 responses.",
        author="staff-reviewer",
    )

    # Eligible Ready issues (#4 P0, #5 P1)
    github.create_issue(
        number=4,
        title="Add idempotency key store for charge creation endpoints",
        labels=["status:ready", "priority:P0"],
        body=(
            "<!-- vibefab-meta\ndepends_on: [#1]\n-->\n\n"
            "## Summary\nPrevent duplicate charges by caching request fingerprints and responses by `Idempotency-Key` header.\n\n"
            "## Acceptance Criteria\n"
            "- [ ] Duplicate keys with identical payload replay cached response with `Idempotency-Replayed: true`\n"
            "- [ ] Duplicate keys with mismatched payload return HTTP 409 Conflict\n"
            "- [ ] Keys expire cleanly after configurable TTL (default 24h)\n"
        ),
    )
    github.create_issue(
        number=5,
        title="Implement structured webhook delivery retries with exponential backoff",
        labels=["status:ready", "priority:P1"],
        body=(
            "<!-- vibefab-meta\ndepends_on: [#1]\n-->\n\n"
            "## Summary\nDeliver outbound merchant webhooks with jittered exponential backoff and dead-letter logging.\n\n"
            "## Acceptance Criteria\n"
            "- [ ] Retries 5xx/timeout responses up to 5 attempts with capped backoff\n"
            "- [ ] Marks 4xx client responses as non-retryable\n"
            "- [ ] Persists delivery attempts with latency and HTTP status code\n"
        ),
    )

    # Waiting on dependencies (#6 waits on #3 & #4; #7 waits on #5 & #6)
    github.create_issue(
        number=6,
        title="Expose POST /v1/charges endpoint with auth and idempotency checks",
        labels=["status:ready", "priority:P1"],
        body=(
            "<!-- vibefab-meta\ndepends_on: [#3, #4]\n-->\n\n"
            "## Summary\nWire authenticated charge creation API guarded by the idempotency store.\n\n"
            "## Acceptance Criteria\n"
            "- [ ] Rejects unauthenticated requests via JWT middleware\n"
            "- [ ] Enforces `Idempotency-Key` header and persists charge record\n"
            "- [ ] Returns normalized receipt JSON with HTTP 201\n"
        ),
    )
    github.create_issue(
        number=7,
        title="Emit signed charge.succeeded webhooks on payment capture",
        labels=["status:ready", "priority:P2"],
        body=(
            "<!-- vibefab-meta\ndepends_on: [#5, #6]\n-->\n\n"
            "## Summary\nTrigger HMAC-signed merchant webhook events whenever a charge settles.\n\n"
            "## Acceptance Criteria\n"
            "- [ ] Emits `charge.succeeded` event envelope with `X-Signature-256` header\n"
            "- [ ] Enqueues delivery through retry worker without blocking capture response\n"
        ),
    )

    # Blocked by Architect (#8)
    github.create_issue(
        number=8,
        title="Add multi-currency FX settlement ledger exporter",
        labels=["status:blocked", "priority:P2"],
        body=(
            "<!-- vibefab-meta\ndepends_on: [#1]\n-->\n\n"
            "## Summary\nExport daily settled multi-currency batches into accounting CSV and Parquet files.\n\n"
            "## Acceptance Criteria\n"
            "- [ ] Reads double-entry postings from `LedgerAccount` repository\n"
            "- [ ] Converts minor units accurately using ECB settlement rates\n"
        ),
    )
    github.upsert_status_comment(
        8,
        (
            f"{STATUS_COMMENT_MARKER}\n"
            "### VibeFab Status\n"
            "- **State:** `status:blocked`\n"
            "- **Phase:** `plan`\n"
            "- **Run ID:** `issue-8-demo-blocked`\n\n"
            "**Blocked Reason:** Target repository does not yet contain `src/billing/ledger.py` or a `LedgerAccount` model required for double-entry postings.\n"
            "**Missing Prerequisites:**\n"
            "- Define `LedgerAccount` and `Posting` schema in `src/billing/ledger.py`\n"
        ),
    )

    # Escalated Needs-Human (#9)
    github.create_issue(
        number=9,
        title="Migrate legacy HMAC webhook verifier to dual-key window",
        labels=["status:needs-human", "priority:P1"],
        body=(
            "<!-- vibefab-meta\ndepends_on: [#2]\n-->\n\n"
            "## Summary\nAllow legacy SHA-1 and new SHA-256 webhook signatures during the 14-day migration window.\n\n"
            "## Acceptance Criteria\n"
            "- [ ] Verifies both primary and secondary signing secrets in constant time\n"
            "- [ ] Integration test verifies fixture payloads signed with legacy test cert\n"
        ),
    )
    github.upsert_status_comment(
        9,
        (
            f"{STATUS_COMMENT_MARKER}\n"
            "### VibeFab Status\n"
            "- **State:** `status:needs-human`\n"
            "- **Phase:** `rework_router`\n"
            "- **Run ID:** `issue-9-demo-human`\n"
            "- **Rework Cycles:** `3/3`\n\n"
            "**Escalation Diagnostic:** Exceeded maximum rework cycles (3) after rejection from `test`. Integration fixture `tests/fixtures/legacy_hmac_key.pem` is missing from repository.\n"
        ),
    )

    # Ready for Merge (#10) with PR #101/102 + downstream dependent (#11)
    github.create_issue(
        number=10,
        title="Add rate limiter middleware for public auth endpoints",
        labels=["status:ready-for-merge", "priority:P1"],
        body=(
            "<!-- vibefab-meta\ndepends_on: [#1, #2]\n-->\n\n"
            "## Summary\nProtect `/auth/token` and `/auth/refresh` from credential stuffing with a sliding-window limiter.\n\n"
            "## Acceptance Criteria\n"
            "- [ ] Limits requests per client IP with configurable window and burst cap\n"
            "- [ ] Returns HTTP 429 with `Retry-After` header when limit is exceeded\n"
            "- [ ] Recovers automatically after window expires\n"
            "- [ ] Unit tests cover allow, throttle, and recovery paths\n"
        ),
    )
    pr_10 = github.open_or_update_pr(
        head_branch=branch_name_for_issue(10, "Add rate limiter middleware for public auth endpoints"),
        base_branch="main",
        title="[Factory #10] Add rate limiter middleware for public auth endpoints",
        body=(
            "Closes #10\n\n"
            "> [!WARNING]\n"
            "> **Protected Path Modified:** `src/auth/rate_limit.py`. Security review was automatically enforced.\n\n"
            "## Summary\nImplemented `SlidingWindowLimiter` in `src/auth/rate_limit.py` with full unit tests.\n"
        ),
    )
    github.upsert_status_comment(
        10,
        (
            f"{STATUS_COMMENT_MARKER}\n"
            "### VibeFab Status\n"
            "- **State:** `status:ready-for-merge`\n"
            "- **Phase:** `publish`\n"
            "- **Run ID:** `issue-10-demo-uat`\n"
            f"- **Pull Request:** {pr_10.html_url}\n\n"
            "Test, Review (Code + Security), and Accept phases all passed."
        ),
    )

    github.create_issue(
        number=11,
        title="Expose rate-limit headers and Prometheus metrics",
        labels=["status:ready", "priority:P2"],
        body=(
            "<!-- vibefab-meta\ndepends_on: [#10]\n-->\n\n"
            "## Summary\nAdd `X-RateLimit-Remaining` headers and `auth_rate_limited_total` Prometheus counter.\n\n"
            "## Acceptance Criteria\n"
            "- [ ] Attaches `X-RateLimit-Limit` and `X-RateLimit-Remaining` headers on auth responses\n"
            "- [ ] Increments counter labeled by route when HTTP 429 is emitted\n"
        ),
    )

    # Merged PR for closed foundation Issue #2 to showcase full multi-run lifecycle in demo mode
    pr_2 = github.open_or_update_pr(
        head_branch=branch_name_for_issue(
            2, "Implement cryptographic token signer and key rotation helper"
        ),
        base_branch="main",
        title="[Factory #2] Implement cryptographic token signer and key rotation helper",
        body="Closes #2\n\nImplemented Ed25519/HS256 signer with constant-time verification and dual-key grace window.",
    )
    github.merge_pr(pr_2.number)
    github.set_status_label(2, StatusLabel.DONE)


def _seed_demo_audit_history(audit: AuditStore, github: InMemoryGitHubControlPlane) -> None:
    now = datetime.now(UTC)
    pr_10 = github.find_open_pr_for_issue(10)

    # --- Run 1: Issue #10 (Ready for UAT, 1 rework cycle, full artifacts + diff) ---
    run1_id = "issue-10-demo-uat"
    t1_start = (now - timedelta(minutes=34)).isoformat()
    t1_end = (now - timedelta(minutes=29)).isoformat()
    audit.start_run(
        run_id=run1_id,
        issue_number=10,
        issue_title="Add rate limiter middleware for public auth endpoints",
        is_rework=False,
        branch_name=pr_10.head_branch if pr_10 else "vibefab/issue-10-rate-limiter",
        target_repo=github.repo,
    )
    audit.record_role_event(
        run_id=run1_id,
        role=RoleName.PRODUCT_OWNER,
        model="openai/qwen3-coder-30b",
        iteration=1,
        decision="proceed",
        usage=TokenUsage(prompt_tokens=1420, cached_tokens=510, completion_tokens=310, estimated_cost_usd=0.0012),
        transcript=[
            {"role": "system", "content": "You are the Product Owner validating issue scope and AC."},
            {"role": "user", "content": "Review Issue #10: Add rate limiter middleware for public auth endpoints."},
            {"role": "assistant", "content": '{"decision": "proceed", "summary": "Scope is clear and all prerequisites (#1, #2) are closed."}'},
        ],
        structured_output={
            "decision": "proceed",
            "summary": "Scope is well-bounded with 4 verifiable acceptance criteria.",
            "acceptance_criteria": [
                "Limits requests per client IP with configurable window and burst cap",
                "Returns HTTP 429 with Retry-After header when limit is exceeded",
                "Recovers automatically after window expires",
                "Unit tests cover allow, throttle, and recovery paths",
            ],
            "out_of_scope": ["Distributed Redis cluster backend (tracked separately)"],
        },
    )
    audit.record_role_event(
        run_id=run1_id,
        role=RoleName.ARCHITECT,
        model="openai/qwen3-coder-30b",
        iteration=2,
        decision="proceed",
        usage=TokenUsage(prompt_tokens=2840, cached_tokens=1180, completion_tokens=540, estimated_cost_usd=0.0021),
        transcript=[
            {"role": "system", "content": "You are the Architect producing a concrete file-level plan."},
            {"role": "assistant", "content": "Tool call: list_files(path='src/auth') -> ['__init__.py', 'signer.py']"},
            {"role": "assistant", "content": '{"decision": "proceed", "risk_surfaces": ["security"], "files_to_modify": ["src/auth/rate_limit.py", "tests/test_rate_limit.py"]}'},
        ],
        structured_output={
            "decision": "proceed",
            "plan_summary": "Add in-memory SlidingWindowLimiter in src/auth/rate_limit.py using monotonic timestamps and unit tests.",
            "files_to_modify": ["src/auth/rate_limit.py", "tests/test_rate_limit.py"],
            "test_plan": ["ruff check .", "mypy src", "pytest -q"],
            "risk_surfaces": ["security"],
        },
    )
    audit.record_role_event(
        run_id=run1_id,
        role=RoleName.DEVELOPER,
        model="openai/qwen3-coder-30b",
        iteration=3,
        decision="completed",
        usage=TokenUsage(prompt_tokens=5120, cached_tokens=2640, completion_tokens=1490, estimated_cost_usd=0.0041),
        transcript=[
            {"role": "assistant", "content": "Tool call: write_file(path='src/auth/rate_limit.py')"},
            {"role": "assistant", "content": "Tool call: write_file(path='tests/test_rate_limit.py')"},
            {"role": "assistant", "content": "Tool call: run_command(cmd='pytest -q') -> 2 passed in 0.14s"},
        ],
        structured_output={
            "summary": "Implemented SlidingWindowLimiter and unit tests.",
            "files_changed": ["src/auth/rate_limit.py", "tests/test_rate_limit.py"],
            "local_checks_passed": True,
        },
    )
    audit.record_role_event(
        run_id=run1_id,
        role=RoleName.QA_TESTER,
        model="deterministic-gate",
        iteration=4,
        decision="fail",
        usage=TokenUsage(prompt_tokens=0, cached_tokens=0, completion_tokens=0, estimated_cost_usd=0.0),
        transcript=[],
        structured_output={
            "decision": "fail",
            "summary": "Deterministic pre-review gate failed on ruff lint (short-circuited before LLM review).",
            "failures": ["src/auth/rate_limit.py:4:8 F401 `math` imported but unused"],
            "command_evidence": [
                {
                    "name": "lint",
                    "command": "ruff check .",
                    "exit_code": 1,
                    "stdout": "src/auth/rate_limit.py:4:8: F401 [*] `math` imported but unused\nFound 1 error.",
                    "stderr": "",
                    "duration_seconds": 0.18,
                }
            ],
        },
    )
    audit.record_role_event(
        run_id=run1_id,
        role=RoleName.DEVELOPER,
        model="openai/qwen3-coder-30b",
        iteration=5,
        decision="completed",
        usage=TokenUsage(prompt_tokens=3610, cached_tokens=2100, completion_tokens=420, estimated_cost_usd=0.0022),
        transcript=[
            {"role": "assistant", "content": "Tool call: edit_file(path='src/auth/rate_limit.py') — removed unused math import"},
            {"role": "assistant", "content": "Tool call: run_command(cmd='ruff check . && pytest -q') -> All checks passed"},
        ],
        structured_output={
            "summary": "Removed unused import flagged by Pre-Review QA Gate and re-verified.",
            "files_changed": ["src/auth/rate_limit.py"],
            "local_checks_passed": True,
        },
    )
    audit.record_role_event(
        run_id=run1_id,
        role=RoleName.QA_TESTER,
        model="openai/qwen3-coder-30b",
        iteration=6,
        decision="pass",
        usage=TokenUsage(prompt_tokens=1980, cached_tokens=940, completion_tokens=280, estimated_cost_usd=0.0014),
        transcript=[
            {"role": "assistant", "content": "All deterministic verification commands passed (lint, typecheck, test)."},
        ],
        structured_output={
            "decision": "pass",
            "summary": "All verification commands passed cleanly with zero regressions.",
            "failures": [],
            "command_evidence": [
                {"name": "lint", "command": "ruff check .", "exit_code": 0, "stdout": "All checks passed!", "stderr": "", "duration_seconds": 0.16},
                {"name": "typecheck", "command": "mypy src", "exit_code": 0, "stdout": "Success: no issues found in 14 source files", "stderr": "", "duration_seconds": 1.42},
                {"name": "test", "command": "pytest -q", "exit_code": 0, "stdout": "18 passed in 0.41s", "stderr": "", "duration_seconds": 0.48},
            ],
        },
    )
    audit.record_role_event(
        run_id=run1_id,
        role=RoleName.CODE_REVIEWER,
        model="openai/qwen3-coder-30b",
        iteration=7,
        decision="approve",
        usage=TokenUsage(prompt_tokens=2610, cached_tokens=1100, completion_tokens=360, estimated_cost_usd=0.0018),
        transcript=[
            {"role": "assistant", "content": "Reviewed diff against Architect plan. Clean O(1) amortized deque eviction and monotonic clock."},
        ],
        structured_output={
            "decision": "approve",
            "summary": "Clean, readable implementation using monotonic clock and immutable RateLimitDecision.",
            "findings": [
                {
                    "severity": "minor",
                    "file": "src/auth/rate_limit.py",
                    "line": 21,
                    "message": "Consider adding periodic eviction for stale idle IP buckets if deployed with high cardinality.",
                    "suggestion": "Track in follow-up observability issue #11 or add LRU bound.",
                }
            ],
        },
    )
    audit.record_role_event(
        run_id=run1_id,
        role=RoleName.SECURITY_REVIEWER,
        model="openai/qwen3-coder-30b",
        iteration=8,
        decision="approve",
        usage=TokenUsage(prompt_tokens=2490, cached_tokens=1050, completion_tokens=330, estimated_cost_usd=0.0017),
        transcript=[
            {"role": "assistant", "content": "Triggered via protected_paths (`**/auth/**`) and Architect security risk surface. Verified monotonic clock prevents NTP bypass."},
        ],
        structured_output={
            "decision": "approve",
            "summary": "Protected path `src/auth/rate_limit.py` verified: monotonic clock prevents wall-clock skew bypass and retry_after is clamped >= 1s.",
            "findings": [],
        },
    )
    audit.record_role_event(
        run_id=run1_id,
        role=RoleName.INTERNAL_UAT,
        model="openai/qwen3-coder-30b",
        iteration=9,
        decision="accept",
        usage=TokenUsage(prompt_tokens=2780, cached_tokens=1210, completion_tokens=390, estimated_cost_usd=0.0019),
        transcript=[
            {"role": "assistant", "content": "Verified all 4 acceptance criteria against diff, QA logs, and specialist reviews."},
        ],
        structured_output={
            "decision": "accept",
            "summary": "All 4 acceptance criteria satisfied with automated test proof and specialist sign-off.",
            "criteria_results": [
                {"criterion": "Limits requests per client IP with configurable window and burst cap", "passed": True, "evidence": "SlidingWindowLimiter.__init__(max_requests, window_seconds)"},
                {"criterion": "Returns HTTP 429 with Retry-After header when limit is exceeded", "passed": True, "evidence": "RateLimitDecision.retry_after_seconds verified"},
                {"criterion": "Recovers automatically after window expires", "passed": True, "evidence": "test_sliding_window_recovers_after_window passes"},
                {"criterion": "Unit tests cover allow, throttle, and recovery paths", "passed": True, "evidence": "pytest -q: 18 passed"},
            ],
            "feedback": "",
        },
    )
    audit.save_diff_artifact(run1_id, _SAMPLE_DIFF_RATE_LIMIT)
    audit.finish_run(
        RunSummary(
            run_id=run1_id,
            target_repo=github.repo,
            issue_number=10,
            issue_title="Add rate limiter middleware for public auth endpoints",
            is_rework=False,
            final_status=StatusLabel.READY_FOR_MERGE,
            branch_name=pr_10.head_branch if pr_10 else "vibefab/issue-10-rate-limiter",
            pr_number=pr_10.number if pr_10 else 102,
            pr_url=pr_10.html_url if pr_10 else "",
            rework_cycles=1,
            usage=TokenUsage(
                prompt_tokens=22850,
                cached_tokens=10730,
                completion_tokens=4120,
                estimated_cost_usd=0.0164,
            ),
            throughput=ThroughputStats(
                avg_tokens_per_second=58.4,
                max_tokens_per_second=79.2,
                generation_seconds=70.55,
                timed_completion_tokens=4120,
                samples=8,
            ),
            reason="Ready for Merge",
            started_at=t1_start,
            finished_at=t1_end,
        )
    )

    # --- Run 2: Issue #9 (Needs Human after 3 rework cycles) ---
    run2_id = "issue-9-demo-human"
    audit.start_run(
        run_id=run2_id,
        issue_number=9,
        issue_title="Migrate legacy HMAC webhook verifier to dual-key window",
        is_rework=False,
        branch_name="vibefab/issue-9-migrate-legacy-hmac-webhook",
        target_repo=github.repo,
    )
    audit.record_role_event(
        run_id=run2_id,
        role=RoleName.SPEC,
        model="openai/qwen3-coder-30b",
        iteration=1,
        decision="proceed",
        usage=TokenUsage(prompt_tokens=1300, cached_tokens=400, completion_tokens=240, estimated_cost_usd=0.0010),
        transcript=[{"role": "assistant", "content": "Validated dual-key migration requirements."}],
        structured_output={"decision": "proceed", "summary": "Acceptance criteria clear."},
    )
    audit.record_role_event(
        run_id=run2_id,
        role=RoleName.TEST,
        model="deterministic-gate",
        iteration=2,
        decision="fail",
        usage=TokenUsage(prompt_tokens=0, cached_tokens=0, completion_tokens=0, estimated_cost_usd=0.0),
        transcript=[],
        structured_output={
            "decision": "fail",
            "summary": "Integration fixture tests/fixtures/legacy_hmac_key.pem missing.",
            "failures": ["FileNotFoundError: tests/fixtures/legacy_hmac_key.pem"],
            "command_evidence": [
                {
                    "name": "test",
                    "command": "pytest -q",
                    "exit_code": 1,
                    "stdout": "FAILED tests/test_hmac_migration.py::test_legacy_fixture - FileNotFoundError: tests/fixtures/legacy_hmac_key.pem",
                    "stderr": "",
                    "duration_seconds": 0.62,
                }
            ],
        },
    )
    audit.finish_run(
        RunSummary(
            run_id=run2_id,
            target_repo=github.repo,
            issue_number=9,
            issue_title="Migrate legacy HMAC webhook verifier to dual-key window",
            is_rework=False,
            final_status=StatusLabel.NEEDS_HUMAN,
            branch_name="vibefab/issue-9-migrate-legacy-hmac-webhook",
            rework_cycles=3,
            usage=TokenUsage(
                prompt_tokens=34200,
                cached_tokens=14100,
                completion_tokens=6820,
                estimated_cost_usd=0.0295,
            ),
            throughput=ThroughputStats(
                avg_tokens_per_second=49.8,
                max_tokens_per_second=71.5,
                generation_seconds=136.95,
                timed_completion_tokens=6820,
                samples=11,
            ),
            reason="Exceeded maximum rework cycles (3) after rejection from `test`: missing test fixture `tests/fixtures/legacy_hmac_key.pem`.",
            started_at=(now - timedelta(hours=1, minutes=10)).isoformat(),
            finished_at=(now - timedelta(hours=1, minutes=2)).isoformat(),
        )
    )
    audit.record_notification(
        kind="needs_human",
        severity="urgent",
        target_repo=github.repo,
        issue_number=9,
        issue_title="Migrate legacy HMAC webhook verifier to dual-key window",
        run_id=run2_id,
        title="Human needed: #9 Migrate legacy HMAC webhook verifier to dual-key window",
        message=(
            f"[{github.repo}] Exceeded maximum rework cycles (3) after rejection from `test`: "
            "missing test fixture `tests/fixtures/legacy_hmac_key.pem`."
        ),
        issue_url=f"https://github.com/{github.repo}/issues/9",
        created_at=(now - timedelta(hours=1, minutes=2)).isoformat(),
    )

    # --- Run 3: Issue #8 (Blocked at Architect) ---
    run3_id = "issue-8-demo-blocked"
    audit.start_run(
        run_id=run3_id,
        issue_number=8,
        issue_title="Add multi-currency FX settlement ledger exporter",
        is_rework=False,
        branch_name="vibefab/issue-8-add-multi-currency-fx-settlement",
        target_repo=github.repo,
    )
    audit.record_role_event(
        run_id=run3_id,
        role=RoleName.PRODUCT_OWNER,
        model="openai/qwen3-coder-30b",
        iteration=1,
        decision="proceed",
        usage=TokenUsage(prompt_tokens=1180, cached_tokens=320, completion_tokens=210, estimated_cost_usd=0.0009),
        transcript=[{"role": "assistant", "content": "Issue scope verified; handing off to Architect to verify ledger schema presence."}],
        structured_output={"decision": "proceed", "summary": "Proceed to Architect for repo prerequisite check."},
    )
    audit.record_role_event(
        run_id=run3_id,
        role=RoleName.ARCHITECT,
        model="openai/qwen3-coder-30b",
        iteration=2,
        decision="blocked",
        usage=TokenUsage(prompt_tokens=2150, cached_tokens=880, completion_tokens=340, estimated_cost_usd=0.0016),
        transcript=[
            {"role": "assistant", "content": "Tool call: search_code(query='LedgerAccount') -> 0 matches"},
            {"role": "assistant", "content": "Missing prerequisite LedgerAccount model; marking issue status:blocked."},
        ],
        structured_output={
            "decision": "blocked",
            "blocked_reason": "Target repository does not yet contain `src/billing/ledger.py` or a `LedgerAccount` model.",
            "missing_prerequisites": ["Define LedgerAccount and Posting schema in src/billing/ledger.py"],
        },
    )
    audit.finish_run(
        RunSummary(
            run_id=run3_id,
            target_repo=github.repo,
            issue_number=8,
            issue_title="Add multi-currency FX settlement ledger exporter",
            is_rework=False,
            final_status=StatusLabel.BLOCKED,
            branch_name="vibefab/issue-8-add-multi-currency-fx-settlement",
            rework_cycles=0,
            usage=TokenUsage(
                prompt_tokens=3330,
                cached_tokens=1200,
                completion_tokens=550,
                estimated_cost_usd=0.0025,
            ),
            throughput=ThroughputStats(
                avg_tokens_per_second=62.5,
                max_tokens_per_second=68.0,
                generation_seconds=8.8,
                timed_completion_tokens=550,
                samples=2,
            ),
            reason="Target repository does not yet contain `src/billing/ledger.py` or a `LedgerAccount` model.",
            started_at=(now - timedelta(hours=2, minutes=15)).isoformat(),
            finished_at=(now - timedelta(hours=2, minutes=13)).isoformat(),
        )
    )

    # --- Issue #2 Rich Multi-Run Lifecycle Fixture ---
    # Refined -> Run #1 (Security Review loopback + Fallback Unblock + PR opened -> Merge Gate request_changes)
    # -> Run #2 Rework -> Merge Gate approve & PR Merged
    pr_2 = next(
        (p for p in github._prs.values() if "issue-2-" in p.head_branch),
        None,
    )
    pr_2_branch = (
        pr_2.head_branch
        if pr_2 is not None
        else branch_name_for_issue(2, "Implement cryptographic token signer and key rotation helper")
    )
    pr_2_num = pr_2.number if pr_2 is not None else 102
    pr_2_url = pr_2.html_url if pr_2 is not None else f"https://github.com/{github.repo}/pull/{pr_2_num}"

    run2_init_id = "issue-2-demo-initial"
    audit.start_run(
        run_id=run2_init_id,
        issue_number=2,
        issue_title="Implement cryptographic token signer and key rotation helper",
        is_rework=False,
        branch_name=pr_2_branch,
        target_repo=github.repo,
    )
    audit.record_role_event(
        run_id=run2_init_id,
        role=RoleName.SPEC,
        model="openai/qwen3-coder-30b",
        iteration=1,
        decision="proceed",
        usage=TokenUsage(prompt_tokens=1340, cached_tokens=420, completion_tokens=260, estimated_cost_usd=0.0011),
        transcript=[{"role": "assistant", "content": "Validated signing and dual-key rotation acceptance criteria."}],
        structured_output={
            "decision": "proceed",
            "summary": "Scope verified: Ed25519/HS256 token signer with kid lookup and rotation grace window.",
        },
    )
    audit.record_role_event(
        run_id=run2_init_id,
        role=RoleName.PLAN,
        model="openai/qwen3-coder-30b",
        iteration=2,
        decision="proceed",
        usage=TokenUsage(prompt_tokens=2560, cached_tokens=980, completion_tokens=480, estimated_cost_usd=0.0019),
        transcript=[{"role": "assistant", "content": "Planned src/auth/signer.py and tests/test_signer.py."}],
        structured_output={
            "decision": "proceed",
            "plan_summary": "Implement TokenSigner in src/auth/signer.py with kid registry and rotation tests.",
            "risk_surfaces": ["security"],
        },
    )
    audit.record_role_event(
        run_id=run2_init_id,
        role=RoleName.BUILD,
        model="openai/qwen3-coder-30b",
        iteration=3,
        decision="completed",
        usage=TokenUsage(prompt_tokens=4980, cached_tokens=2300, completion_tokens=1320, estimated_cost_usd=0.0039),
        transcript=[{"role": "assistant", "content": "Implemented initial TokenSigner and tests."}],
        structured_output={
            "summary": "Implemented TokenSigner with HS256/Ed25519 signing and key registry.",
            "files_changed": ["src/auth/signer.py", "tests/test_signer.py"],
        },
    )
    audit.record_role_event(
        run_id=run2_init_id,
        role=RoleName.TEST,
        model="openai/qwen3-coder-30b",
        iteration=4,
        decision="pass",
        usage=TokenUsage(prompt_tokens=1750, cached_tokens=820, completion_tokens=220, estimated_cost_usd=0.0012),
        transcript=[{"role": "assistant", "content": "pytest, ruff, mypy all green."}],
        structured_output={
            "decision": "pass",
            "summary": "All unit tests and static checks passed (14 passed).",
        },
    )
    audit.record_role_event(
        run_id=run2_init_id,
        role=RoleName.CODE_REVIEW,
        model="openai/qwen3-coder-30b",
        iteration=5,
        decision="approve",
        usage=TokenUsage(prompt_tokens=2210, cached_tokens=940, completion_tokens=280, estimated_cost_usd=0.0015),
        transcript=[{"role": "assistant", "content": "Code structure is clean and well-typed."}],
        structured_output={
            "decision": "approve",
            "summary": "Clean modular API and readable test coverage.",
            "findings": [],
        },
    )
    audit.record_role_event(
        run_id=run2_init_id,
        role=RoleName.SECURITY_REVIEW,
        model="openai/qwen3-coder-30b",
        iteration=6,
        decision="reject",
        usage=TokenUsage(prompt_tokens=2480, cached_tokens=1010, completion_tokens=390, estimated_cost_usd=0.0018),
        transcript=[{"role": "assistant", "content": "Rejected: timing side-channel in signature comparison."}],
        structured_output={
            "decision": "reject",
            "summary": "Non-constant-time signature comparison (`sig == expected`) exposes timing side-channel.",
            "findings": [
                {
                    "severity": "critical",
                    "file": "src/auth/signer.py",
                    "line": 48,
                    "message": "Use hmac.compare_digest instead of `==` when verifying MAC signatures.",
                }
            ],
        },
    )
    audit.record_role_event(
        run_id=run2_init_id,
        role=RoleName.BUILD,
        model="openai/qwen3-coder-30b",
        iteration=7,
        decision="fail",
        usage=TokenUsage(prompt_tokens=3890, cached_tokens=2100, completion_tokens=610, estimated_cost_usd=0.0026),
        transcript=[{"role": "assistant", "content": "Local build stalled trying to reconcile bytes/str digest comparison."}],
        structured_output={
            "decision": "fail",
            "summary": "Local build stalled on TypeError in constant-time digest helper; escalated to Fallback Unblock.",
            "failures": ["TypeError: a bytes-like object is required, not 'str' in src/auth/signer.py:48"],
        },
    )
    audit.record_role_event(
        run_id=run2_init_id,
        role=RoleName.FALLBACK_UNBLOCK,
        model="antigravity/gemini-4-neon (high)",
        iteration=8,
        decision="completed",
        usage=TokenUsage(prompt_tokens=4200, cached_tokens=1200, completion_tokens=840, estimated_cost_usd=0.0145),
        transcript=[{"role": "assistant", "content": "Replaced digest check with hmac.compare_digest on normalized ASCII bytes."}],
        structured_output={
            "summary": "[Fallback Unblock] Fixed constant-time hmac.compare_digest signature verification and added timing-safe test.",
            "files_changed": ["src/auth/signer.py", "tests/test_signer.py"],
        },
    )
    audit.record_role_event(
        run_id=run2_init_id,
        role=RoleName.TEST,
        model="openai/qwen3-coder-30b",
        iteration=9,
        decision="pass",
        usage=TokenUsage(prompt_tokens=1680, cached_tokens=790, completion_tokens=210, estimated_cost_usd=0.0011),
        transcript=[{"role": "assistant", "content": "All 16 tests pass."}],
        structured_output={"decision": "pass", "summary": "Full verification suite passed (16 passed)."},
    )
    audit.record_role_event(
        run_id=run2_init_id,
        role=RoleName.CODE_REVIEW,
        model="openai/qwen3-coder-30b",
        iteration=10,
        decision="approve",
        usage=TokenUsage(prompt_tokens=2120, cached_tokens=960, completion_tokens=250, estimated_cost_usd=0.0014),
        transcript=[{"role": "assistant", "content": "Approved updated diff."}],
        structured_output={"decision": "approve", "summary": "Clean fix after fallback unblock.", "findings": []},
    )
    audit.record_role_event(
        run_id=run2_init_id,
        role=RoleName.SECURITY_REVIEW,
        model="openai/qwen3-coder-30b",
        iteration=11,
        decision="approve",
        usage=TokenUsage(prompt_tokens=2290, cached_tokens=990, completion_tokens=270, estimated_cost_usd=0.0016),
        transcript=[{"role": "assistant", "content": "Verified hmac.compare_digest usage."}],
        structured_output={
            "decision": "approve",
            "summary": "Constant-time signature verification confirmed; no remaining security findings.",
            "findings": [],
        },
    )
    audit.record_role_event(
        run_id=run2_init_id,
        role=RoleName.ACCEPT,
        model="openai/qwen3-coder-30b",
        iteration=12,
        decision="accept",
        usage=TokenUsage(prompt_tokens=2410, cached_tokens=1050, completion_tokens=310, estimated_cost_usd=0.0017),
        transcript=[{"role": "assistant", "content": "All criteria satisfied."}],
        structured_output={"decision": "accept", "summary": "All acceptance criteria verified; opening PR."},
    )
    audit.record_role_event(
        run_id=run2_init_id,
        role=RoleName.MERGE,
        model="antigravity/gemini-4-neon (high)",
        iteration=13,
        decision="request_changes",
        usage=TokenUsage(prompt_tokens=5100, cached_tokens=1400, completion_tokens=680, estimated_cost_usd=0.0185),
        transcript=[{"role": "assistant", "content": "Merge gate requested changes on rotation overlap handling."}],
        structured_output={
            "verdict": {
                "decision": "request_changes",
                "summary": "Dual-key rotation grace period rejects tokens signed by the outgoing key when clock skew exceeds 5s.",
                "findings": [
                    {
                        "severity": "critical",
                        "file": "src/auth/signer.py",
                        "line": 74,
                        "message": "Outgoing key lookup fails when rotated_at is within the active grace window.",
                    },
                    {
                        "severity": "major",
                        "file": "src/auth/signer.py",
                        "line": 91,
                        "message": "Reject unknown `kid` with typed InvalidKeyIdError instead of raw KeyError.",
                    },
                    {
                        "severity": "major",
                        "file": "tests/test_signer.py",
                        "line": 62,
                        "message": "Add regression test for dual-key verification during overlap window.",
                    },
                ],
            }
        },
    )
    audit.finish_run(
        RunSummary(
            run_id=run2_init_id,
            target_repo=github.repo,
            issue_number=2,
            issue_title="Implement cryptographic token signer and key rotation helper",
            is_rework=False,
            final_status=StatusLabel.CHANGES_REQUESTED,
            branch_name=pr_2_branch,
            pr_number=pr_2_num,
            pr_url=pr_2_url,
            rework_cycles=1,
            usage=TokenUsage(
                prompt_tokens=37010,
                cached_tokens=13960,
                completion_tokens=6120,
                estimated_cost_usd=0.0528,
            ),
            throughput=ThroughputStats(
                avg_tokens_per_second=56.2,
                max_tokens_per_second=76.8,
                generation_seconds=108.9,
                timed_completion_tokens=6120,
                samples=11,
            ),
            reason=(
                "External UAT requested changes (round 1/3, antigravity/gemini-4-neon (high)): "
                "Dual-key rotation grace period rejects tokens signed by the outgoing key."
            ),
            started_at=(now - timedelta(hours=3, minutes=40)).isoformat(),
            finished_at=(now - timedelta(hours=3, minutes=27)).isoformat(),
        )
    )

    run2_rework_id = "issue-2-demo-rework"
    audit.start_run(
        run_id=run2_rework_id,
        issue_number=2,
        issue_title="Implement cryptographic token signer and key rotation helper",
        is_rework=True,
        branch_name=pr_2_branch,
        target_repo=github.repo,
    )
    audit.record_role_event(
        run_id=run2_rework_id,
        role=RoleName.PLAN,
        model="openai/qwen3-coder-30b",
        iteration=1,
        decision="proceed",
        usage=TokenUsage(prompt_tokens=2380, cached_tokens=1040, completion_tokens=390, estimated_cost_usd=0.0017),
        transcript=[{"role": "assistant", "content": "Re-entered at Plan to address 3 merge gate findings."}],
        structured_output={
            "decision": "proceed",
            "plan_summary": "Add dual-key grace window check, typed InvalidKeyIdError, and overlap regression test.",
            "risk_surfaces": ["security"],
        },
    )
    audit.record_role_event(
        run_id=run2_rework_id,
        role=RoleName.BUILD,
        model="openai/qwen3-coder-30b",
        iteration=2,
        decision="completed",
        usage=TokenUsage(prompt_tokens=4120, cached_tokens=2240, completion_tokens=880, estimated_cost_usd=0.0029),
        transcript=[{"role": "assistant", "content": "Updated signer rotation window and added tests."}],
        structured_output={
            "summary": "Fixed dual-key rotation overlap window, added InvalidKeyIdError, and added overlap tests.",
            "files_changed": ["src/auth/signer.py", "tests/test_signer.py"],
        },
    )
    audit.record_role_event(
        run_id=run2_rework_id,
        role=RoleName.TEST,
        model="openai/qwen3-coder-30b",
        iteration=3,
        decision="pass",
        usage=TokenUsage(prompt_tokens=1640, cached_tokens=780, completion_tokens=190, estimated_cost_usd=0.0011),
        transcript=[{"role": "assistant", "content": "19 passed."}],
        structured_output={"decision": "pass", "summary": "All 19 tests, ruff, and mypy checks passed."},
    )
    audit.record_role_event(
        run_id=run2_rework_id,
        role=RoleName.CODE_REVIEW,
        model="openai/qwen3-coder-30b",
        iteration=4,
        decision="approve",
        usage=TokenUsage(prompt_tokens=2040, cached_tokens=950, completion_tokens=240, estimated_cost_usd=0.0014),
        transcript=[{"role": "assistant", "content": "Clean rework diff."}],
        structured_output={"decision": "approve", "summary": "All merge gate review comments cleanly resolved.", "findings": []},
    )
    audit.record_role_event(
        run_id=run2_rework_id,
        role=RoleName.SECURITY_REVIEW,
        model="openai/qwen3-coder-30b",
        iteration=5,
        decision="approve",
        usage=TokenUsage(prompt_tokens=2190, cached_tokens=980, completion_tokens=250, estimated_cost_usd=0.0015),
        transcript=[{"role": "assistant", "content": "Rotation grace window bounded and constant-time verified."}],
        structured_output={"decision": "approve", "summary": "Dual-key rotation grace window verified safe.", "findings": []},
    )
    audit.record_role_event(
        run_id=run2_rework_id,
        role=RoleName.ACCEPT,
        model="openai/qwen3-coder-30b",
        iteration=6,
        decision="accept",
        usage=TokenUsage(prompt_tokens=2260, cached_tokens=1020, completion_tokens=260, estimated_cost_usd=0.0016),
        transcript=[{"role": "assistant", "content": "Rework verified."}],
        structured_output={"decision": "accept", "summary": "All acceptance criteria and merge findings resolved."},
    )
    audit.record_role_event(
        run_id=run2_rework_id,
        role=RoleName.MERGE,
        model="antigravity/gemini-4-neon (high)",
        iteration=7,
        decision="approve",
        usage=TokenUsage(prompt_tokens=4420, cached_tokens=1650, completion_tokens=510, estimated_cost_usd=0.0152),
        transcript=[{"role": "assistant", "content": "Approved and merged PR."}],
        structured_output={
            "verdict": {
                "decision": "approve",
                "summary": f"All findings resolved, dual-key overlap verified; merged PR #{pr_2_num}.",
                "findings": [],
            }
        },
    )
    audit.finish_run(
        RunSummary(
            run_id=run2_rework_id,
            target_repo=github.repo,
            issue_number=2,
            issue_title="Implement cryptographic token signer and key rotation helper",
            is_rework=True,
            final_status=StatusLabel.DONE,
            branch_name=pr_2_branch,
            pr_number=pr_2_num,
            pr_url=pr_2_url,
            rework_cycles=0,
            usage=TokenUsage(
                prompt_tokens=19050,
                cached_tokens=8660,
                completion_tokens=2720,
                estimated_cost_usd=0.0254,
            ),
            throughput=ThroughputStats(
                avg_tokens_per_second=61.4,
                max_tokens_per_second=81.0,
                generation_seconds=44.3,
                timed_completion_tokens=2720,
                samples=6,
            ),
            reason=f"Merge gate approved (antigravity/gemini-4-neon (high)) and merged PR #{pr_2_num}.",
            started_at=(now - timedelta(hours=3, minutes=18)).isoformat(),
            finished_at=(now - timedelta(hours=3, minutes=11)).isoformat(),
        )
    )

    # --- Issue #3 Initial Run (explains why #3 is currently in status:changes-requested) ---
    pr_3 = github.find_open_pr_for_issue(3)
    run3_init_id = "issue-3-demo-initial"
    audit.start_run(
        run_id=run3_init_id,
        issue_number=3,
        issue_title="Add JWT bearer authentication middleware for API routes",
        is_rework=False,
        branch_name=(
            pr_3.head_branch
            if pr_3 is not None
            else branch_name_for_issue(3, "Add JWT bearer authentication middleware for API routes")
        ),
        target_repo=github.repo,
    )
    audit.record_role_event(
        run_id=run3_init_id,
        role=RoleName.SPEC,
        model="openai/qwen3-coder-30b",
        iteration=1,
        decision="proceed",
        usage=TokenUsage(prompt_tokens=1380, cached_tokens=450, completion_tokens=260, estimated_cost_usd=0.0011),
        transcript=[{"role": "assistant", "content": "Scope validated for JWT bearer auth middleware."}],
        structured_output={"decision": "proceed", "summary": "Validated 4 JWT middleware acceptance criteria."},
    )
    audit.record_role_event(
        run_id=run3_init_id,
        role=RoleName.PLAN,
        model="openai/qwen3-coder-30b",
        iteration=2,
        decision="proceed",
        usage=TokenUsage(prompt_tokens=2490, cached_tokens=1020, completion_tokens=440, estimated_cost_usd=0.0018),
        transcript=[{"role": "assistant", "content": "Planned src/auth/middleware.py."}],
        structured_output={
            "decision": "proceed",
            "plan_summary": "Protect /v1/* routes with JWT middleware in src/auth/middleware.py.",
            "risk_surfaces": ["security"],
        },
    )
    audit.record_role_event(
        run_id=run3_init_id,
        role=RoleName.BUILD,
        model="openai/qwen3-coder-30b",
        iteration=3,
        decision="completed",
        usage=TokenUsage(prompt_tokens=4760, cached_tokens=2180, completion_tokens=1210, estimated_cost_usd=0.0037),
        transcript=[{"role": "assistant", "content": "Implemented JWT bearer middleware."}],
        structured_output={"summary": "Implemented JWT bearer middleware and route guard tests."},
    )
    audit.record_role_event(
        run_id=run3_init_id,
        role=RoleName.TEST,
        model="openai/qwen3-coder-30b",
        iteration=4,
        decision="pass",
        usage=TokenUsage(prompt_tokens=1720, cached_tokens=810, completion_tokens=210, estimated_cost_usd=0.0012),
        transcript=[{"role": "assistant", "content": "Tests green."}],
        structured_output={"decision": "pass", "summary": "Lint, mypy, and unit tests passed."},
    )
    audit.record_role_event(
        run_id=run3_init_id,
        role=RoleName.CODE_REVIEW,
        model="openai/qwen3-coder-30b",
        iteration=5,
        decision="approve",
        usage=TokenUsage(prompt_tokens=2150, cached_tokens=920, completion_tokens=260, estimated_cost_usd=0.0015),
        transcript=[{"role": "assistant", "content": "Approved."}],
        structured_output={"decision": "approve", "summary": "Middleware wiring looks clean.", "findings": []},
    )
    audit.record_role_event(
        run_id=run3_init_id,
        role=RoleName.ACCEPT,
        model="openai/qwen3-coder-30b",
        iteration=6,
        decision="accept",
        usage=TokenUsage(prompt_tokens=2280, cached_tokens=980, completion_tokens=280, estimated_cost_usd=0.0016),
        transcript=[{"role": "assistant", "content": "Accepted; opening PR."}],
        structured_output={"decision": "accept", "summary": "Internal acceptance passed; opened PR."},
    )
    audit.record_role_event(
        run_id=run3_init_id,
        role=RoleName.MERGE,
        model="antigravity/gemini-4-neon (high)",
        iteration=7,
        decision="request_changes",
        usage=TokenUsage(prompt_tokens=4680, cached_tokens=1350, completion_tokens=590, estimated_cost_usd=0.0168),
        transcript=[{"role": "assistant", "content": "Merge gate requested explicit alg:none rejection and WWW-Authenticate header."}],
        structured_output={
            "verdict": {
                "decision": "request_changes",
                "summary": "Missing explicit `alg: none` rejection and `WWW-Authenticate: Bearer` header on 401.",
                "findings": [
                    {
                        "severity": "critical",
                        "file": "src/auth/middleware.py",
                        "line": 34,
                        "message": "Reject `alg: none` headers before signature verification.",
                    },
                    {
                        "severity": "major",
                        "file": "src/auth/middleware.py",
                        "line": 51,
                        "message": "Include `WWW-Authenticate: Bearer` header on all HTTP 401 responses.",
                    },
                ],
            }
        },
    )
    audit.finish_run(
        RunSummary(
            run_id=run3_init_id,
            target_repo=github.repo,
            issue_number=3,
            issue_title="Add JWT bearer authentication middleware for API routes",
            is_rework=False,
            final_status=StatusLabel.CHANGES_REQUESTED,
            branch_name=pr_3.head_branch if pr_3 is not None else "vibefab/issue-3-jwt-middleware",
            pr_number=pr_3.number if pr_3 is not None else 100,
            pr_url=pr_3.html_url if pr_3 is not None else "",
            rework_cycles=0,
            usage=TokenUsage(
                prompt_tokens=19460,
                cached_tokens=7710,
                completion_tokens=3250,
                estimated_cost_usd=0.0277,
            ),
            throughput=ThroughputStats(
                avg_tokens_per_second=59.1,
                max_tokens_per_second=78.4,
                generation_seconds=55.0,
                timed_completion_tokens=3250,
                samples=6,
            ),
            reason=(
                "External UAT requested changes (round 1/3, antigravity/gemini-4-neon (high)): "
                "Missing explicit `alg: none` rejection and `WWW-Authenticate: Bearer` header on 401."
            ),
            started_at=(now - timedelta(hours=1, minutes=45)).isoformat(),
            finished_at=(now - timedelta(hours=1, minutes=38)).isoformat(),
        )
    )


def _seed_demo_refinement_history(
    refinement_store: RefinementStore,
    github: InMemoryGitHubControlPlane,
) -> None:
    now = datetime.now(UTC)
    created_ts = (now - timedelta(hours=4, minutes=10)).isoformat()
    updated_ts = (now - timedelta(hours=3, minutes=55)).isoformat()
    session = RefinementSession(
        id="refine-demo-auth-foundation",
        repo_full_name=github.repo,
        base_branch="main",
        base_sha="8f3a1c2",
        title="Cryptographic Token Signer & JWT Auth Middleware",
        mode="security",
        raw_input="Design cryptographic token signing with key rotation and JWT bearer middleware.",
        stage="published",
        provider="antigravity",
        model="gemini-4-neon",
        effort="high",
        publish_result=PublishResult(
            dry_run=False,
            queue_label="status:ready",
            story_issues=[
                CreatedIssueRef(
                    key="S1",
                    number=2,
                    title="Implement cryptographic token signer and key rotation helper",
                    html_url=f"https://github.com/{github.repo}/issues/2",
                ),
                CreatedIssueRef(
                    key="S2",
                    number=3,
                    title="Add JWT bearer authentication middleware for API routes",
                    html_url=f"https://github.com/{github.repo}/issues/3",
                ),
            ],
        ),
        created_at=created_ts,
        updated_at=updated_ts,
    )
    refinement_store.save_session(session)


def create_demo_runtime(step_delay_seconds: float = 0.75) -> FactoryRuntimeManager:
    """Create a fully interactive, self-contained demo runtime manager (no API key required)."""
    temp_dir = Path(tempfile.mkdtemp(prefix="vibefab-demo-"))
    config = FactoryConfig(
        target_repo="acme/payment-gateway",
        default_branch="main",
        state_dir=temp_dir / ".vibefab-state",
        poll_interval_seconds=12,
        active_profile="local",
        guardrails=GuardrailsConfig(
            max_rework_cycles=3,
            max_tokens_per_issue=120_000,
            max_cost_usd_per_issue=1.50,
            command_timeout_seconds=120,
        ),
    )
    github = InMemoryGitHubControlPlane(repo=config.target_repo)
    audit = AuditStore(db_path=config.audit_db_path, artifacts_dir=config.audit_artifacts_dir)
    refinement_store = RefinementStore(db_path=audit.db_path)
    _seed_demo_issues(github)
    _seed_demo_audit_history(audit, github)
    _seed_demo_refinement_history(refinement_store, github)

    def _sleep(mult: float = 1.0) -> None:
        if step_delay_seconds > 0:
            time.sleep(step_delay_seconds * mult)

    def _run_simulated(
        issue_number: int | None,
        force_rework: bool,
        profile_name: str,
        emit: Callable[[dict[str, Any]], None],
    ) -> RunSummary | None:
        if issue_number is None:
            work_item = select_next_work_item(
                github.list_issues(state="all"), open_prs=github.list_open_prs()
            )
            if work_item is None:
                return None
            issue = github.get_issue(work_item.issue.number)
            is_rework = work_item.is_rework
        else:
            issue = github.get_issue(issue_number)
            is_rework = force_rework or issue.has_label(StatusLabel.CHANGES_REQUESTED.value)

        meta = parse_issue_metadata(issue)
        existing_pr = github.find_open_pr_for_issue(issue.number)
        branch_name = (
            existing_pr.head_branch
            if existing_pr is not None
            else branch_name_for_issue(issue.number, issue.title)
        )
        run_id = (
            f"issue-{issue.number}-"
            f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-"
            f"{uuid.uuid4().hex[:6]}"
        )
        started_at = datetime.now(UTC).isoformat()
        model_name = config.profiles[profile_name].default.model

        audit.start_run(
            run_id=run_id,
            issue_number=issue.number,
            issue_title=issue.title,
            is_rework=is_rework,
            branch_name=branch_name,
            target_repo=github.repo,
        )
        github.set_status_label(issue.number, StatusLabel.IN_PROGRESS)
        from vibefab.graph import _extract_rework_context_with_source
        from vibefab.rescope.executor import is_parent_acceptance_followup, parse_split_from

        split_from = parse_split_from(issue)
        parent_followup = is_parent_acceptance_followup(issue)
        rw_summary, rw_detail, rw_source = (
            _extract_rework_context_with_source(issue, existing_pr)
            if is_rework
            else ("", "", "")
        )
        emit(
            {
                "type": "workspace_prep",
                "timestamp": started_at,
                "run_id": run_id,
                "issue_number": issue.number,
                "issue_title": issue.title,
                "is_rework": is_rework,
                "existing_pr_number": existing_pr.number if existing_pr is not None else None,
                "split_from": split_from,
                "is_parent_acceptance_followup": parent_followup,
                "branch_name": branch_name,
                "profile": profile_name,
                "max_rework_cycles": config.guardrails.max_rework_cycles,
                "max_tokens": config.guardrails.max_tokens_per_issue,
                "max_cost_usd": config.guardrails.max_cost_usd_per_issue,
                "phase": "preparing_worktree",
                "message": f"Preparing isolated git worktree ({branch_name})...",
            }
        )
        _sleep(0.35)
        emit(
            {
                "type": "run_started",
                "timestamp": datetime.now(UTC).isoformat(),
                "run_id": run_id,
                "issue_number": issue.number,
                "issue_title": issue.title,
                "is_rework": is_rework,
                "existing_pr_number": existing_pr.number if existing_pr is not None else None,
                "split_from": split_from,
                "is_parent_acceptance_followup": parent_followup,
                "rework_source": rw_source,
                "rework_reason_summary": rw_summary,
                "rework_reason_detail": rw_detail,
                "branch_name": branch_name,
                "profile": profile_name,
                "max_rework_cycles": config.guardrails.max_rework_cycles,
                "max_tokens": config.guardrails.max_tokens_per_issue,
                "max_cost_usd": config.guardrails.max_cost_usd_per_issue,
            }
        )

        total_usage = TokenUsage()
        sim_gen_seconds = 0.0
        sim_comp_tokens = 0
        sim_max_tps = 0.0
        sim_samples = 0
        step = 0
        rework_cycles = 0

        def _current_sim_throughput() -> ThroughputStats:
            avg_tps = (
                round(sim_comp_tokens / sim_gen_seconds, 2)
                if sim_gen_seconds > 0 and sim_comp_tokens > 0
                else 0.0
            )
            return ThroughputStats(
                avg_tokens_per_second=avg_tps,
                max_tokens_per_second=round(sim_max_tps, 2),
                generation_seconds=round(sim_gen_seconds, 3),
                timed_completion_tokens=sim_comp_tokens,
                samples=sim_samples,
            )

        def _do_stage(
            role: RoleName,
            stage_key: str,
            decision: str,
            prompt_t: int,
            cached_t: int,
            comp_t: int,
            cost: float,
            summary_txt: str,
            structured: dict[str, Any],
            transcript: list[dict[str, Any]],
            stage_model: str | None = None,
        ) -> None:
            nonlocal total_usage, step, sim_gen_seconds, sim_comp_tokens, sim_max_tps, sim_samples
            from vibefab.coordination import check_pause_or_cancel

            check_pause_or_cancel(
                stage=stage_key,
                detail=f"Paused before {stage_key.replace('_', ' ')} stage",
                run_id=run_id,
                issue_number=issue.number,
                on_event=emit,
            )
            step += 1
            used_model = stage_model or model_name
            max_role_steps = config.profiles[profile_name].resolve_role(role).max_tool_steps
            logger.info("=== Stage %d: %s (issue #%d) ===", step, role.value, issue.number)
            emit(
                {
                    "type": "stage_started",
                    "timestamp": datetime.now(UTC).isoformat(),
                    "run_id": run_id,
                    "issue_number": issue.number,
                    "stage": stage_key,
                    "rework_cycles": rework_cycles,
                    "usage": total_usage.model_dump(),
                }
            )
            # Emit realistic sub-phase progress for QA commands or model/tool steps.
            cmd_evidence = structured.get("command_evidence")
            if role == RoleName.QA_TESTER and isinstance(cmd_evidence, list) and cmd_evidence:
                total_cmds = len(cmd_evidence)
                for idx, cmd_ev in enumerate(cmd_evidence, start=1):
                    emit(
                        {
                            "type": "qa_command_started",
                            "timestamp": datetime.now(UTC).isoformat(),
                            "run_id": run_id,
                            "issue_number": issue.number,
                            "role": role.value,
                            "name": cmd_ev.get("name", "check"),
                            "command": cmd_ev.get("command", ""),
                            "index": idx,
                            "total": total_cmds,
                        }
                    )
                    _sleep(0.3)
                    emit(
                        {
                            "type": "qa_command_completed",
                            "timestamp": datetime.now(UTC).isoformat(),
                            "run_id": run_id,
                            "issue_number": issue.number,
                            "role": role.value,
                            "name": cmd_ev.get("name", "check"),
                            "command": cmd_ev.get("command", ""),
                            "index": idx,
                            "total": total_cmds,
                            "exit_code": cmd_ev.get("exit_code", 0),
                            "passed": cmd_ev.get("exit_code", 0) == 0,
                            "duration_seconds": cmd_ev.get("duration_seconds", 0.3),
                        }
                    )
            u = TokenUsage(
                prompt_tokens=prompt_t,
                cached_tokens=cached_t,
                completion_tokens=comp_t,
                estimated_cost_usd=cost,
            )
            if used_model != "deterministic-gate":
                emit(
                    {
                        "type": "step_started",
                        "timestamp": datetime.now(UTC).isoformat(),
                        "run_id": run_id,
                        "issue_number": issue.number,
                        "role": role.value,
                        "step": 1,
                        "max_steps": max_role_steps,
                        "model": used_model,
                        "is_final_turn": False,
                    }
                )
                # Realistic simulated local decode speed (varies smoothly by stage)
                base_tps = 52.0 + ((step * 11 + issue.number * 3) % 24)
                sim_step_gen = round(max(0.4, comp_t / base_tps), 3) if comp_t > 0 else 0.45
                if comp_t > 0:
                    for tick_idx, mult in enumerate((0.92, 1.14, 1.03), start=1):
                        _sleep(0.15)
                        tick_tps = round(base_tps * mult, 1)
                        if tick_tps > sim_max_tps:
                            sim_max_tps = tick_tps
                        emit(
                            {
                                "type": "token_rate",
                                "timestamp": datetime.now(UTC).isoformat(),
                                "run_id": run_id,
                                "issue_number": issue.number,
                                "role": role.value,
                                "step": 1,
                                "max_steps": max_role_steps,
                                "model": used_model,
                                "tokens_per_second": tick_tps,
                                "streamed_tokens": max(10, int(comp_t * tick_idx / 3)),
                                "generation_seconds": round(sim_step_gen * tick_idx / 3, 2),
                                "throughput": _current_sim_throughput().model_dump(),
                            }
                        )
                    sim_comp_tokens += comp_t
                    sim_gen_seconds += sim_step_gen
                    sim_samples += 1
                    step_tps = round(comp_t / sim_step_gen, 2)
                    if step_tps > sim_max_tps:
                        sim_max_tps = step_tps
                else:
                    _sleep(0.45)
                    step_tps = 0.0
                total_usage = total_usage.add(u)
                emit(
                    {
                        "type": "step_completed",
                        "timestamp": datetime.now(UTC).isoformat(),
                        "run_id": run_id,
                        "issue_number": issue.number,
                        "role": role.value,
                        "step": 1,
                        "max_steps": max_role_steps,
                        "model": used_model,
                        "elapsed_seconds": round(sim_step_gen, 2),
                        "generation_seconds": sim_step_gen,
                        "tokens_per_second": step_tps,
                        "throughput": _current_sim_throughput().model_dump(),
                        "usage": u.model_dump(),
                        "total_usage": total_usage.model_dump(),
                        "tool_call_count": 1 if role in {RoleName.ARCHITECT, RoleName.DEVELOPER} else 0,
                        "is_final_turn": False,
                    }
                )
                if role in {RoleName.ARCHITECT, RoleName.DEVELOPER}:
                    tool_name = "list_files" if role == RoleName.ARCHITECT else "write_file"
                    args_prev = "src/" if role == RoleName.ARCHITECT else str(
                        (structured.get("files_changed") or ["src/module.py"])[0]
                    )
                    emit(
                        {
                            "type": "tool_started",
                            "timestamp": datetime.now(UTC).isoformat(),
                            "run_id": run_id,
                            "issue_number": issue.number,
                            "role": role.value,
                            "step": 1,
                            "max_steps": max_role_steps,
                            "tool": tool_name,
                            "args_preview": args_prev,
                            "index": 1,
                            "total_in_step": 1,
                        }
                    )
                    _sleep(0.35)
                    emit(
                        {
                            "type": "tool_completed",
                            "timestamp": datetime.now(UTC).isoformat(),
                            "run_id": run_id,
                            "issue_number": issue.number,
                            "role": role.value,
                            "step": 1,
                            "max_steps": max_role_steps,
                            "tool": tool_name,
                            "args_preview": args_prev,
                            "elapsed_seconds": 0.35,
                            "ok": True,
                            "output_preview": summary_txt[:90],
                        }
                    )
            else:
                total_usage = total_usage.add(u)
            audit.record_role_event(
                run_id=run_id,
                role=role,
                model=used_model,
                iteration=step,
                decision=decision,
                usage=u,
                transcript=transcript,
                structured_output=structured,
            )
            emit(
                {
                    "type": "stage_completed",
                    "timestamp": datetime.now(UTC).isoformat(),
                    "run_id": run_id,
                    "issue_number": issue.number,
                    "role": role.value,
                    "stage": stage_key,
                    "model": used_model,
                    "iteration": step,
                    "decision": decision,
                    "rework_cycles": rework_cycles,
                    "usage": u.model_dump(),
                    "total_usage": total_usage.model_dump(),
                    "summary": summary_txt,
                }
            )

        # Phase 1: Spec (skipped on rework, matching real LangGraph routing)
        if not is_rework:
            _do_stage(
                RoleName.SPEC,
                "spec",
                "proceed",
                1480,
                520,
                310,
                0.0012,
                f"Normalized {len(meta.acceptance_criteria)} acceptance criteria for #{issue.number}.",
                {
                    "decision": "proceed",
                    "summary": f"Validated scope and {len(meta.acceptance_criteria)} acceptance criteria.",
                    "acceptance_criteria": meta.acceptance_criteria or [f"Implement {issue.title}"],
                    "out_of_scope": [],
                },
                [
                    {"role": "user", "content": f"Validate Issue #{issue.number}: {issue.title}"},
                    {"role": "assistant", "content": "Scope validated; all upstream dependencies are closed."},
                ],
            )
        else:
            logger.info("Rework mode: synced origin/main cleanly and re-entering at Plan.")

        # Phase 2: Plan
        touches_security = any(
            kw in issue.title.lower() for kw in ("jwt", "auth", "hmac", "signed", "webhook")
        )
        risk_surfaces = ["security"] if touches_security else []
        target_file = (
            f"src/auth/issue_{issue.number}.py"
            if touches_security
            else f"src/gateway/issue_{issue.number}.py"
        )
        test_file = f"tests/test_issue_{issue.number}.py"

        _do_stage(
            RoleName.PLAN,
            "plan",
            "proceed",
            2740,
            1150,
            510,
            0.0021,
            f"Planned edits to {target_file} and {test_file}.",
            {
                "decision": "proceed",
                "plan_summary": f"Implement {issue.title} in `{target_file}` with unit tests in `{test_file}`.",
                "files_to_modify": [target_file, test_file],
                "test_plan": ["ruff check .", "mypy src", "pytest -q"],
                "risk_surfaces": risk_surfaces,
                "conflict_resolution_strategy": "Clean merge with main; preserve existing auth helpers." if is_rework else "",
            },
            [
                {"role": "assistant", "content": "Tool call: list_files(path='src')"},
                {"role": "assistant", "content": f"Planned edits for `{target_file}` and `{test_file}`."},
            ],
        )

        # Phase 3: Build (Pass 1)
        _do_stage(
            RoleName.BUILD,
            "build",
            "completed",
            5240,
            2410,
            1520,
            0.0044,
            f"Implemented `{target_file}` and added test coverage in `{test_file}`.",
            {
                "summary": f"Implemented {issue.title} and added unit tests.",
                "files_changed": [target_file, test_file],
                "conflicts_resolved": is_rework,
                "local_checks_passed": True,
            },
            [
                {"role": "assistant", "content": f"Tool call: write_file(path='{target_file}')"},
                {"role": "assistant", "content": f"Tool call: write_file(path='{test_file}')"},
                {"role": "assistant", "content": "Tool call: run_command(cmd='pytest -q') -> passed"},
            ],
        )

        # Phase 4: Test — simulate 1 realistic deterministic lint failure + rework on issue #3 or #4!
        if issue.number in {3, 4}:
            _do_stage(
                RoleName.TEST,
                "test",
                "fail",
                0,
                0,
                0,
                0.0,
                "Deterministic Test gate failed on mypy strict check (0 LLM tokens spent).",
                {
                    "decision": "fail",
                    "summary": "Deterministic Test gate short-circuited on typecheck failure.",
                    "failures": [f"{target_file}:27: error: Missing return type annotation"],
                    "command_evidence": [
                        {"name": "lint", "command": "ruff check .", "exit_code": 0, "stdout": "All checks passed!", "stderr": "", "duration_seconds": 0.14},
                        {"name": "typecheck", "command": "mypy src", "exit_code": 1, "stdout": f"{target_file}:27: error: Function is missing a return type annotation [no-untyped-def]", "stderr": "", "duration_seconds": 1.18},
                    ],
                },
                [],
                stage_model="deterministic-gate",
            )
            rework_cycles = 1
            emit(
                {
                    "type": "rework_triggered",
                    "timestamp": datetime.now(UTC).isoformat(),
                    "run_id": run_id,
                    "issue_number": issue.number,
                    "rework_cycles": rework_cycles,
                    "max_rework_cycles": config.guardrails.max_rework_cycles,
                    "rejecting_gate": "test",
                    "feedback": f"mypy failed on {target_file}:27 (missing return type annotation).",
                }
            )
            logger.info("Rework cycle 1/3 triggered from test -> routing back to Build.")
            _sleep(0.5)
            _do_stage(
                RoleName.BUILD,
                "build",
                "completed",
                3180,
                1940,
                460,
                0.0020,
                f"Added strict return type annotation in `{target_file}` and re-verified.",
                {
                    "summary": "Resolved mypy annotation error flagged by Test gate.",
                    "files_changed": [target_file],
                    "local_checks_passed": True,
                },
                [
                    {"role": "assistant", "content": f"Tool call: edit_file(path='{target_file}')"},
                    {"role": "assistant", "content": "Tool call: run_command(cmd='mypy src && pytest -q') -> green"},
                ],
            )

        # Phase 4 (Pass): Test passes
        _do_stage(
            RoleName.TEST,
            "test",
            "pass",
            1920,
            890,
            270,
            0.0014,
            "All verification commands (lint, typecheck, test) passed.",
            {
                "decision": "pass",
                "summary": "Deterministic verification suite passed with zero errors.",
                "failures": [],
                "command_evidence": [
                    {"name": "lint", "command": "ruff check .", "exit_code": 0, "stdout": "All checks passed!", "stderr": "", "duration_seconds": 0.15},
                    {"name": "typecheck", "command": "mypy src", "exit_code": 0, "stdout": "Success: no issues found", "stderr": "", "duration_seconds": 1.24},
                    {"name": "test", "command": "pytest -q", "exit_code": 0, "stdout": "22 passed in 0.44s", "stderr": "", "duration_seconds": 0.49},
                ],
            },
            [{"role": "assistant", "content": "Verified lint, typecheck, and pytest outputs against acceptance criteria."}],
        )

        # Phase 5: Review
        _do_stage(
            RoleName.CODE_REVIEW,
            "code_review",
            "approve",
            2580,
            1120,
            340,
            0.0018,
            "Cold-context code quality review approved.",
            {
                "decision": "approve",
                "summary": "Implementation is concise, well-typed, and adheres to repository conventions.",
                "findings": [],
            },
            [{"role": "assistant", "content": f"Inspected diff for `{target_file}` and `{test_file}` — approved."}],
        )

        if touches_security:
            _do_stage(
                RoleName.SECURITY_REVIEW,
                "security_review",
                "approve",
                2390,
                980,
                310,
                0.0017,
                "Security review approved (protected auth/webhook surface).",
                {
                    "decision": "approve",
                    "summary": "Checked signature validation, header handling, and constant-time comparisons — no vulnerabilities found.",
                    "findings": [],
                },
                [{"role": "assistant", "content": "Security audit complete — approved."}],
            )

        # Phase 6: Accept
        criteria = meta.acceptance_criteria or [f"Implements {issue.title}"]
        _do_stage(
            RoleName.ACCEPT,
            "accept",
            "accept",
            2620,
            1180,
            370,
            0.0018,
            f"All {len(criteria)} acceptance criteria verified.",
            {
                "decision": "accept",
                "summary": "All acceptance criteria satisfied with Test and Review evidence.",
                "criteria_results": [
                    {"criterion": c, "passed": True, "evidence": f"Verified in `{target_file}` and `{test_file}`"}
                    for c in criteria
                ],
                "feedback": "",
            },
            [{"role": "assistant", "content": "Every acceptance criterion verified against diff & tests — ACCEPT."}],
        )

        # Phase 7: Publish PR & label status:ready-for-merge
        diff_text = (
            f"diff --git a/{target_file} b/{target_file}\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            f"+++ b/{target_file}\n"
            "@@ -0,0 +1,18 @@\n"
            f'+\"\"\"Implementation for issue #{issue.number}: {issue.title}.\"\"\"\n'
            "+\n"
            "+from __future__ import annotations\n"
            "+\n"
            "+def handle_request(payload: dict[str, str]) -> dict[str, str]:\n"
            '+    return {"status": "ok", "issue": str(' + str(issue.number) + ")}\n"
        )
        audit.save_diff_artifact(run_id, diff_text)
        pr = github.open_or_update_pr(
            head_branch=branch_name,
            base_branch=config.default_branch,
            title=f"[Factory #{issue.number}] {issue.title}",
            body=(
                f"Closes #{issue.number}\n\n"
                + (
                    f"> [!WARNING]\n> **Protected Path Modified:** `{target_file}`.\n\n"
                    if touches_security
                    else ""
                )
                + f"## Summary\nImplemented {issue.title} and passed Test, Review, and Accept phases.\n"
            ),
        )
        github.set_status_label(issue.number, StatusLabel.READY_FOR_MERGE)
        github.upsert_status_comment(
            issue.number,
            (
                f"{STATUS_COMMENT_MARKER}\n"
                "### VibeFab Status\n"
                "- **State:** `status:ready-for-merge`\n"
                "- **Phase:** `publish`\n"
                f"- **Run ID:** `{run_id}`\n"
                f"- **Pull Request:** {pr.html_url}\n\n"
                "Test, Review, and Accept phases all passed."
            ),
        )

        summary = RunSummary(
            run_id=run_id,
            target_repo=github.repo,
            issue_number=issue.number,
            issue_title=issue.title,
            is_rework=is_rework,
            final_status=StatusLabel.READY_FOR_MERGE,
            branch_name=branch_name,
            pr_number=pr.number,
            pr_url=pr.html_url,
            rework_cycles=rework_cycles,
            usage=total_usage,
            throughput=_current_sim_throughput(),
            reason="Ready for Merge",
            started_at=started_at,
            finished_at=datetime.now(UTC).isoformat(),
        )
        audit.finish_run(summary)
        emit(
            {
                "type": "run_finished",
                "timestamp": summary.finished_at,
                "run_id": run_id,
                "summary": summary.model_dump(),
            }
        )
        logger.info("Run %s completed -> PR #%d (%s)", run_id, pr.number, summary.final_status.value)
        return summary

    def _demo_merge_pr(issue_number: int) -> dict[str, Any]:
        issue = github.get_issue(issue_number)
        pr = github.find_open_pr_for_issue(issue_number)
        if pr is not None:
            github._prs[pr.number].state = "merged"
        github.close_issue(issue_number)
        # Find issues newly unblocked
        all_issues = github.list_issues(state="all")
        unblocked: list[int] = []
        for candidate in all_issues:
            if candidate.state != "open":
                continue
            c_meta = parse_issue_metadata(candidate)
            if issue_number in c_meta.depends_on:
                unblocked.append(candidate.number)
        return {
            "merged": True,
            "issue_number": issue.number,
            "pr_number": pr.number if pr else None,
            "affected_dependents": unblocked,
        }

    def _run_simulated_uat(
        issue_number: int,
        provider: str | None,
        model: str | None,
        effort: str | None,
        skill: str | None,
        auto_merge: bool | None,
        emit: Callable[[dict[str, Any]], None],
    ) -> RunSummary:
        started_at = datetime.now(UTC).isoformat()
        issue = github.get_issue(issue_number)
        meta = parse_issue_metadata(issue)
        pr = github.find_open_pr_for_issue(issue_number)
        if pr is None:
            raise RuntimeError(f"No open Pull Request found for issue #{issue_number}.")

        resolved_provider = provider or meta.uat.provider or config.external_uat.provider
        resolved_model = model or meta.uat.model or config.external_uat.model
        resolved_effort = effort or meta.uat.effort or config.external_uat.effort
        resolved_skill = skill or meta.uat.skill or "vibefab-merge"
        should_merge = config.external_uat.auto_merge if auto_merge is None else auto_merge
        run_id = f"uat-{issue.number}-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:4]}"

        audit.start_run(
            run_id=run_id,
            issue_number=issue.number,
            issue_title=issue.title,
            is_rework=False,
            branch_name=pr.head_branch,
            target_repo=github.repo,
        )
        emit(
            {
                "type": "run_started",
                "timestamp": started_at,
                "run_id": run_id,
                "issue_number": issue.number,
                "issue_title": issue.title,
                "branch_name": pr.head_branch,
                "is_rework": False,
                "profile": config.active_profile,
            }
        )
        emit(
            {
                "type": "stage_started",
                "timestamp": datetime.now(UTC).isoformat(),
                "run_id": run_id,
                "issue_number": issue.number,
                "stage": "merge",
                "rework_cycles": 0,
            }
        )
        emit(
            {
                "type": "uat_cli_started",
                "timestamp": datetime.now(UTC).isoformat(),
                "run_id": run_id,
                "issue_number": issue.number,
                "provider": resolved_provider,
                "model": resolved_model,
                "effort": resolved_effort,
                "skill": resolved_skill,
                "binary": "agy",
            }
        )
        time.sleep(0.25)

        model_label = f"{resolved_provider}/{resolved_model} ({resolved_effort})"
        verdict_data = {
            "decision": "approve",
            "summary": f"Demo Merge gate via `{resolved_skill}` verified all acceptance criteria.",
            "feedback": "",
            "criteria_results": [
                {"criterion": ac, "passed": True, "evidence": "Verified in demo sandbox."}
                for ac in meta.acceptance_criteria
            ],
            "findings": [],
            "checks_run": ["pytest -q", "ruff check ."],
            "confidence": "high",
        }
        audit.record_role_event(
            run_id=run_id,
            role=RoleName.MERGE,
            model=model_label,
            iteration=1,
            decision="approve",
            usage=TokenUsage(),
            transcript=[{"role": "assistant", "content": verdict_data["summary"]}],
            structured_output={
                "verdict": verdict_data,
                "provider": resolved_provider,
                "model": resolved_model,
                "effort": resolved_effort,
                "skill_name": resolved_skill,
            },
        )
        github.add_pr_comment(
            pr.number,
            f"<!-- vibefab-uat -->\n### Merge Gate Verdict — **APPROVED**\n"
            f"- **Provider / Model:** `{resolved_provider}` / `{resolved_model}` (effort: `{resolved_effort}`)\n"
            f"- **Skill:** `{resolved_skill}`\n\n{verdict_data['summary']}",
            author="vibefab-merge",
        )
        if should_merge:
            github.merge_pr(pr.number)
            github.set_status_label(issue.number, StatusLabel.DONE)
            final_status = StatusLabel.DONE
            reason = f"Merge gate approved ({model_label}) and merged PR #{pr.number}."
        else:
            final_status = StatusLabel.READY_FOR_MERGE
            reason = f"Merge gate approved PR #{pr.number} ({model_label}); auto_merge disabled."

        emit(
            {
                "type": "stage_completed",
                "timestamp": datetime.now(UTC).isoformat(),
                "run_id": run_id,
                "issue_number": issue.number,
                "role": RoleName.MERGE.value,
                "stage": RoleName.MERGE.value,
                "model": model_label,
                "iteration": 1,
                "decision": "approve",
                "rework_cycles": 0,
                "usage": TokenUsage().model_dump(),
                "total_usage": TokenUsage().model_dump(),
                "summary": reason,
            }
        )
        summary = RunSummary(
            run_id=run_id,
            target_repo=github.repo,
            issue_number=issue.number,
            issue_title=issue.title,
            is_rework=False,
            final_status=final_status,
            branch_name=pr.head_branch,
            pr_number=pr.number,
            pr_url=pr.html_url,
            rework_cycles=0,
            usage=TokenUsage(),
            reason=reason,
            started_at=started_at,
            finished_at=datetime.now(UTC).isoformat(),
        )
        audit.finish_run(summary)
        emit(
            {
                "type": "run_finished",
                "timestamp": summary.finished_at,
                "run_id": run_id,
                "summary": summary.model_dump(),
            }
        )
        return summary

    from vibefab.system_audit import build_demo_system_audit_report

    seeded_audit = build_demo_system_audit_report(
        target_repo=github.repo,
        commit_sha="8c4e91f",
        merged_prs_since_last_audit=12,
        trigger="periodic",
        audit_id="audit-demo-holistic-001",
        created_at=(datetime.now(UTC) - timedelta(hours=2)).isoformat(),
    )
    audit.save_system_audit(seeded_audit)

    return FactoryRuntimeManager(
        config=config,
        github=github,
        audit=audit,
        custom_runner=_run_simulated,
        custom_uat_runner=_run_simulated_uat,
        demo_mode=True,
        demo_merge_fn=_demo_merge_pr,
        board_cache_ttl_seconds=0.0,
    )
