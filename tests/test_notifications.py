"""Tests for human-in-the-loop notifications, mobile push channels, persistence, and REST API."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx
from fastapi.testclient import TestClient

from software_factory.audit import AuditStore
from software_factory.config import (
    FactoryConfig,
    NotificationEventsConfig,
    NotificationsConfig,
    NtfyNotificationConfig,
    PushoverNotificationConfig,
    WebhookNotificationConfig,
)
from software_factory.models import RunSummary, StatusLabel, TokenUsage
from software_factory.notifications import (
    NotificationService,
    build_click_url,
    merge_notifications_update,
    sanitize_notifications_config,
)
from software_factory.ui.demo import create_demo_runtime
from software_factory.ui.runtime import FactoryRuntimeManager
from software_factory.ui.server import create_app


def _make_summary(
    *,
    run_id: str = "issue-42-run-1",
    issue_number: int = 42,
    status: StatusLabel = StatusLabel.NEEDS_HUMAN,
    reason: str = "Exceeded stagnation threshold during Test phase.",
    target_repo: str = "acme/payments",
    pr_url: str = "",
) -> RunSummary:
    return RunSummary(
        run_id=run_id,
        target_repo=target_repo,
        issue_number=issue_number,
        issue_title="Stabilize webhook retry backoff",
        is_rework=False,
        final_status=status,
        branch_name="factory/issue-42-stabilize-webhook",
        pr_number=108 if pr_url else None,
        pr_url=pr_url,
        rework_cycles=3,
        usage=TokenUsage(prompt_tokens=1000, completion_tokens=200),
        reason=reason,
        started_at="2026-12-29T08:00:00+00:00",
        finished_at="2026-12-29T08:05:00+00:00",
    )


def test_audit_store_notification_crud_and_incremental_polling(tmp_path: Path) -> None:
    audit = AuditStore(db_path=tmp_path / "audit.sqlite", artifacts_dir=tmp_path / "runs")

    n1 = audit.record_notification(
        kind="needs_human",
        severity="urgent",
        target_repo="acme/api",
        issue_number=7,
        issue_title="Fix OAuth callback",
        run_id="run-7",
        title="Human needed: #7 Fix OAuth callback",
        message="[acme/api] Stuck on missing client secret.",
    )
    n2 = audit.record_notification(
        kind="run_error",
        severity="urgent",
        target_repo="acme/web",
        issue_number=12,
        issue_title="Build Vite bundle",
        run_id="run-12",
        title="Human needed: #12 failed",
        message="[acme/web] Subprocess timed out.",
    )

    assert n1["id"] < n2["id"]
    assert audit.count_unread_notifications() == 2
    assert audit.count_unread_notifications(target_repo="acme/api") == 1
    assert audit.latest_notification_id() == n2["id"]
    assert audit.has_notification_for_run("run-7", kind="needs_human") is True
    assert audit.has_notification_for_run("run-7", kind="blocked") is False

    # Incremental polling via since_id (used by Android WorkManager poller)
    since_first = audit.list_notifications(unread_only=True, since_id=n1["id"])
    assert [item["id"] for item in since_first] == [n2["id"]]

    # Acknowledge single notification
    acked = audit.acknowledge_notification(n1["id"])
    assert acked is not None
    assert acked["acknowledged"] is True
    assert acked["acknowledged_at"] is not None
    assert audit.count_unread_notifications() == 1

    # Acknowledge remaining
    cleared = audit.acknowledge_all_notifications()
    assert cleared == 1
    assert audit.count_unread_notifications() == 0


def test_notification_service_triggers_dedup_and_external_channels(tmp_path: Path) -> None:
    audit = AuditStore(db_path=tmp_path / "audit.sqlite", artifacts_dir=tmp_path / "runs")
    captured_requests: list[tuple[str, dict[str, str], bytes]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured_requests.append(
            (str(request.url), dict(request.headers), request.read()),
        )
        return httpx.Response(200, json={"ok": True})

    cfg = NotificationsConfig(
        enabled=True,
        dashboard_url="http://192.168.1.50:8420",
        events=NotificationEventsConfig(needs_human=True, blocked=False, run_error=True),
        ntfy=NtfyNotificationConfig(
            enabled=True,
            server_url="https://ntfy.example.com",
            topic="sf-mobile-alerts",
            token="tk_secret_123",
            priority="urgent",
        ),
        pushover=PushoverNotificationConfig(
            enabled=True,
            user_key="po_user_abc",
            api_token="po_token_xyz",
            priority=2,
            sound="siren",
        ),
        webhooks=[
            WebhookNotificationConfig(
                name="discord-ops",
                enabled=True,
                url="https://discord.example.com/api/webhooks/1/abc",
                format="discord",
            ),
            WebhookNotificationConfig(
                name="slack-ops",
                enabled=True,
                url="https://hooks.slack.example.com/services/T/B/X",
                format="slack",
            ),
            WebhookNotificationConfig(
                name="custom-json",
                enabled=True,
                url="https://hooks.example.com/factory",
                format="generic",
            ),
        ],
    )

    emitted: list[dict[str, Any]] = []
    service = NotificationService(
        audit=audit,
        config_provider=lambda: cfg,
        on_notification=emitted.append,
        http_client_factory=lambda timeout: httpx.Client(
            transport=httpx.MockTransport(_handler),
            timeout=timeout,
        ),
    )

    # Non-human status should not trigger
    ready_summary = _make_summary(run_id="run-ready", status=StatusLabel.READY_FOR_MERGE)
    assert service.notify_from_summary(ready_summary, async_external=False) is None

    # Blocked is off by default
    blocked_summary = _make_summary(run_id="run-blocked", status=StatusLabel.BLOCKED)
    assert service.notify_from_summary(blocked_summary, async_external=False) is None

    # Needs-human triggers and dispatches to all 5 configured external channels
    human_summary = _make_summary(run_id="run-human-1", status=StatusLabel.NEEDS_HUMAN)
    notif = service.notify_from_summary(human_summary, async_external=False)
    assert notif is not None
    assert notif["kind"] == "needs_human"
    assert len(emitted) == 1
    assert len(notif["delivery_results"]) == 5
    assert all(r["ok"] for r in notif["delivery_results"])

    # Deduplicated if called again for the same run_id
    assert service.notify_from_summary(human_summary, async_external=False) is None

    urls = [u for u, _, _ in captured_requests]
    assert "https://ntfy.example.com/sf-mobile-alerts" in urls
    assert "https://api.pushover.net/1/messages.json" in urls
    assert "https://discord.example.com/api/webhooks/1/abc" in urls
    assert "https://hooks.slack.example.com/services/T/B/X" in urls
    assert "https://hooks.example.com/factory" in urls

    # Verify ntfy headers include Title, Priority, Authorization, and Click deep-link
    ntfy_req = next(req for req in captured_requests if "ntfy.example.com" in req[0])
    ntfy_headers = {k.lower(): v for k, v in ntfy_req[1].items()}
    assert ntfy_headers["authorization"] == "Bearer tk_secret_123"
    assert ntfy_headers["priority"] == "urgent"
    assert "issue=42" in ntfy_headers["click"]
    assert ntfy_headers["click"].startswith("http://192.168.1.50:8420/?")

    # Verify Discord embed payload
    discord_req = next(req for req in captured_requests if "discord.example.com" in req[0])
    discord_json = json.loads(discord_req[2].decode("utf-8"))
    assert discord_json["embeds"][0]["url"].startswith("http://192.168.1.50:8420/?")

    # Verify click URL fallback when dashboard_url is not set
    assert (
        build_click_url(
            {"target_repo": "acme/payments", "issue_number": 42, "pr_url": "https://github.com/acme/payments/pull/108"},
            dashboard_url=None,
        )
        == "https://github.com/acme/payments/pull/108"
    )


def test_sanitize_and_merge_preserves_secrets() -> None:
    initial = NotificationsConfig(
        ntfy=NtfyNotificationConfig(
            enabled=True,
            topic="my-topic",
            token="super-secret-ntfy-token",
        ),
        pushover=PushoverNotificationConfig(
            enabled=True,
            user_key="secret-user",
            api_token="secret-app-token",
        ),
        webhooks=[
            WebhookNotificationConfig(
                name="discord",
                enabled=True,
                url="https://discord.com/api/webhooks/999/secret-part",
                format="discord",
            )
        ],
    )

    sanitized = sanitize_notifications_config(initial)
    dumped = json.dumps(sanitized)
    assert "super-secret-ntfy-token" not in dumped
    assert "secret-user" not in dumped
    assert "secret-app-token" not in dumped
    assert sanitized["ntfy"]["has_token"] is True
    assert sanitized["pushover"]["has_user_key"] is True
    assert sanitized["pushover"]["has_api_token"] is True
    assert sanitized["webhooks"][0]["has_url"] is True

    # Updating topic without resending token must preserve existing secrets
    merged = merge_notifications_update(
        initial,
        {
            "ntfy": {"topic": "new-topic"},
            "pushover": {"priority": 0},
            "webhooks": [{"name": "discord", "enabled": True, "format": "discord"}],
        },
    )
    assert merged.ntfy.topic == "new-topic"
    assert merged.ntfy.token == "super-secret-ntfy-token"
    assert merged.pushover.user_key == "secret-user"
    assert merged.pushover.api_token == "secret-app-token"
    assert merged.pushover.priority == 0
    assert merged.webhooks[0].url == "https://discord.com/api/webhooks/999/secret-part"

    # Explicit clear removes secret
    cleared = merge_notifications_update(initial, {"ntfy": {"clear_token": True}})
    assert cleared.ntfy.token is None


def test_notifications_rest_api_and_demo_seed() -> None:
    runtime = create_demo_runtime(step_delay_seconds=0.0)
    app = create_app(runtime)
    client = TestClient(app)

    try:
        # Demo seeds an unread needs-human alert for Issue #9
        overview = client.get("/api/overview").json()
        assert overview["runtime"]["unread_notifications"] >= 1
        assert "notifications" in overview

        listing = client.get("/api/notifications").json()
        assert listing["unread_count"] >= 1
        assert any(n["issue_number"] == 9 and n["kind"] == "needs_human" for n in listing["notifications"])

        # Update settings via API
        updated = client.post(
            "/api/notifications/settings",
            json={
                "enabled": True,
                "dashboard_url": "http://10.0.0.5:8420",
                "events": {"needs_human": True, "blocked": True, "run_error": True},
                "ntfy": {"enabled": False, "topic": "my-alerts", "priority": "urgent"},
            },
        )
        assert updated.status_code == 200
        body = updated.json()
        assert body["dashboard_url"] == "http://10.0.0.5:8420"
        assert body["events"]["blocked"] is True
        assert body["ntfy"]["topic"] == "my-alerts"
        assert body["ntfy"]["priority"] == "urgent"

        # Send a test notification (no external channels enabled -> recorded cleanly)
        test_res = client.post("/api/notifications/test", json={"issue_number": 9})
        assert test_res.status_code == 200
        test_data = test_res.json()
        assert test_data["notification"]["kind"] == "test"
        assert test_data["notification"]["issue_number"] == 9
        test_id = test_data["notification"]["id"]

        # Acknowledge single alert
        ack_res = client.post(f"/api/notifications/{test_id}/ack")
        assert ack_res.status_code == 200
        assert ack_res.json()["notification"]["acknowledged"] is True

        # Acknowledge all remaining
        ack_all = client.post("/api/notifications/ack-all", json={"scope": "all"})
        assert ack_all.status_code == 200
        assert ack_all.json()["unread_count"] == 0
    finally:
        runtime.close()


def test_runtime_emits_notification_on_needs_human_run_and_crash(tmp_path: Path) -> None:
    cfg = FactoryConfig(target_repo="acme/demo", state_dir=tmp_path / "state")
    audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)

    def _escalating_runner(
        issue_number: int | None,
        force_rework: bool,
        profile: str,
        on_event: Any,
    ) -> RunSummary:
        summary = _make_summary(
            run_id="run-escalate-55",
            issue_number=issue_number or 55,
            status=StatusLabel.NEEDS_HUMAN,
            target_repo="acme/demo",
            reason="Stuck in review loop after 3 attempts.",
        )
        audit.start_run(
            run_id=summary.run_id,
            issue_number=summary.issue_number,
            issue_title=summary.issue_title,
            is_rework=False,
            branch_name=summary.branch_name,
            target_repo="acme/demo",
        )
        audit.finish_run(summary)
        on_event({"type": "run_finished", "run_id": summary.run_id, "summary": summary.model_dump()})
        return summary

    runtime = FactoryRuntimeManager(
        config=cfg,
        audit=audit,
        custom_runner=_escalating_runner,
    )
    try:
        runtime.start_run_issue(55)
        # Wait briefly for worker thread to complete
        for _ in range(50):
            if runtime.get_runtime_state()["worker_state"] == "idle":
                break
            time.sleep(0.02)

        listed = runtime.list_notifications()
        assert listed["unread_count"] == 1
        assert listed["notifications"][0]["issue_number"] == 55
        assert listed["notifications"][0]["kind"] == "needs_human"
    finally:
        runtime.close()
