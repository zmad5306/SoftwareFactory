"""Human-in-the-loop notification service (persistent inbox + mobile push channels)."""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable
from typing import Any
from urllib.parse import quote, urlencode

import httpx

from vibefab.audit import AuditStore
from vibefab.config import (
    NotificationsConfig,
    WebhookNotificationConfig,
)
from vibefab.models import RunSummary, StatusLabel

logger = logging.getLogger(__name__)


def _clean_reason(reason: str, *, max_len: int = 420) -> str:
    text = " ".join(reason.strip().split())
    if len(text) <= max_len:
        return text
    return text[: max_len - 1].rstrip() + "…"


def _resolve_secret(direct: str | None, env_name: str | None) -> str | None:
    if direct and direct.strip():
        return direct.strip()
    if env_name and env_name.strip():
        val = os.getenv(env_name.strip(), "").strip()
        if val:
            return val
    return None


def build_click_url(
    notification: dict[str, Any],
    *,
    dashboard_url: str | None = None,
) -> str:
    """Resolve the best deep-link URL for a notification (dashboard > PR > GitHub issue)."""
    issue_number = notification.get("issue_number")
    target_repo = str(notification.get("target_repo") or "").strip()
    if dashboard_url and dashboard_url.strip():
        base = dashboard_url.strip().rstrip("/")
        params: dict[str, str] = {}
        if issue_number is not None:
            params["issue"] = str(issue_number)
        if target_repo:
            params["repo"] = target_repo
        return f"{base}/?{urlencode(params)}" if params else base
    pr_url = str(notification.get("pr_url") or "").strip()
    if pr_url:
        return pr_url
    issue_url = str(notification.get("issue_url") or "").strip()
    if issue_url:
        return issue_url
    if target_repo and issue_number is not None:
        return f"https://github.com/{target_repo}/issues/{issue_number}"
    return ""


def _send_ntfy(
    client: httpx.Client,
    config: NotificationsConfig,
    notification: dict[str, Any],
    click_url: str,
) -> dict[str, Any]:
    ntfy = config.ntfy
    topic = ntfy.topic.strip().strip("/")
    if not topic:
        return {
            "channel": "ntfy",
            "ok": False,
            "error": "ntfy topic is empty",
        }
    server = (ntfy.server_url or "https://ntfy.sh").strip().rstrip("/")
    url = f"{server}/{quote(topic, safe='/')}"
    headers: dict[str, str] = {
        "Title": str(notification.get("title") or "VibeFab needs a human"),
        "Priority": ntfy.priority,
    }
    if ntfy.tags:
        headers["Tags"] = ",".join(t.strip() for t in ntfy.tags if t.strip())
    if click_url:
        headers["Click"] = click_url
    token = _resolve_secret(ntfy.token, ntfy.token_env)
    if token:
        headers["Authorization"] = f"Bearer {token}"

    body = str(notification.get("message") or "").encode("utf-8")
    try:
        resp = client.post(url, content=body, headers=headers)
        ok = 200 <= resp.status_code < 300
        return {
            "channel": "ntfy",
            "target": f"{server}/{topic}",
            "ok": ok,
            "status_code": resp.status_code,
            "error": None if ok else resp.text[:240],
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "channel": "ntfy",
            "target": f"{server}/{topic}",
            "ok": False,
            "error": str(exc),
        }


def _send_pushover(
    client: httpx.Client,
    config: NotificationsConfig,
    notification: dict[str, Any],
    click_url: str,
) -> dict[str, Any]:
    po = config.pushover
    user_key = _resolve_secret(po.user_key, po.user_key_env)
    api_token = _resolve_secret(po.api_token, po.api_token_env)
    if not user_key or not api_token:
        return {
            "channel": "pushover",
            "ok": False,
            "error": "Pushover user_key or api_token is not configured",
        }
    payload: dict[str, Any] = {
        "token": api_token,
        "user": user_key,
        "title": str(notification.get("title") or "VibeFab needs a human"),
        "message": str(notification.get("message") or ""),
        "priority": po.priority,
    }
    if po.priority == 2:
        payload["retry"] = 60
        payload["expire"] = 3600
    if po.sound:
        payload["sound"] = po.sound
    if click_url:
        payload["url"] = click_url
        issue_num = notification.get("issue_number")
        payload["url_title"] = f"Open Issue #{issue_num}" if issue_num else "Open VibeFab"

    try:
        resp = client.post("https://api.pushover.net/1/messages.json", data=payload)
        ok = 200 <= resp.status_code < 300
        return {
            "channel": "pushover",
            "ok": ok,
            "status_code": resp.status_code,
            "error": None if ok else resp.text[:240],
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "channel": "pushover",
            "ok": False,
            "error": str(exc),
        }


def _send_webhook(
    client: httpx.Client,
    webhook: WebhookNotificationConfig,
    notification: dict[str, Any],
    click_url: str,
) -> dict[str, Any]:
    url = _resolve_secret(webhook.url, webhook.url_env)
    channel_label = f"webhook:{webhook.name}"
    if not url:
        return {
            "channel": channel_label,
            "ok": False,
            "error": "Webhook URL is not configured",
        }

    title = str(notification.get("title") or "VibeFab needs a human")
    message = str(notification.get("message") or "")
    repo = str(notification.get("target_repo") or "")
    issue_num = notification.get("issue_number")

    body: dict[str, Any]
    if webhook.format == "slack":
        link_suffix = f"\n<{click_url}|Open in VibeFab>" if click_url else ""
        body = {
            "text": f"*{title}*\n{message}{link_suffix}",
        }
    elif webhook.format == "discord":
        color = (
            0xDC2626
            if notification.get("severity") == "urgent"
            else (0xD97706 if notification.get("severity") == "warning" else 0x2563EB)
        )
        embed: dict[str, Any] = {
            "title": title,
            "description": message,
            "color": color,
        }
        if click_url:
            embed["url"] = click_url
        if repo:
            embed["footer"] = {"text": f"{repo}" + (f" · #{issue_num}" if issue_num else "")}
        body = {
            "content": title,
            "embeds": [embed],
        }
    else:
        body = {
            "event": "human_needed",
            "notification": notification,
            "click_url": click_url or None,
        }

    try:
        resp = client.post(url, json=body, headers=dict(webhook.headers))
        ok = 200 <= resp.status_code < 300
        return {
            "channel": channel_label,
            "ok": ok,
            "status_code": resp.status_code,
            "error": None if ok else resp.text[:240],
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "channel": channel_label,
            "ok": False,
            "error": str(exc),
        }


class NotificationService:
    """Persists human-needed notifications, emits real-time callbacks, and pushes to external channels."""

    def __init__(
        self,
        *,
        audit: AuditStore,
        config_provider: Callable[[], NotificationsConfig],
        on_notification: Callable[[dict[str, Any]], None] | None = None,
        http_client_factory: Callable[[float], httpx.Client] | None = None,
    ) -> None:
        self._audit = audit
        self._config_provider = config_provider
        self._on_notification = on_notification
        self._http_client_factory = http_client_factory or (
            lambda timeout: httpx.Client(timeout=timeout, follow_redirects=True)
        )

    @property
    def config(self) -> NotificationsConfig:
        return self._config_provider()

    def should_notify(self, kind: str) -> bool:
        cfg = self.config
        if not cfg.enabled:
            return False
        if kind == "needs_human":
            return cfg.events.needs_human
        if kind == "blocked":
            return cfg.events.blocked
        if kind == "run_error":
            return cfg.events.run_error
        if kind == "system_audit":
            return cfg.events.system_audit_findings
        if kind == "sandbox_fix_pr":
            return cfg.events.needs_human or cfg.events.blocked
        return kind == "test"

    def has_external_channels(self) -> bool:
        cfg = self.config
        if cfg.ntfy.enabled and cfg.ntfy.topic.strip():
            return True
        if cfg.pushover.enabled:
            return True
        return any(w.enabled and _resolve_secret(w.url, w.url_env) for w in cfg.webhooks)

    def dispatch_external(self, notification: dict[str, Any]) -> list[dict[str, Any]]:
        """Deliver notification synchronously to all enabled external push channels."""
        cfg = self.config
        if not cfg.enabled:
            return []
        click_url = build_click_url(notification, dashboard_url=cfg.dashboard_url)
        results: list[dict[str, Any]] = []

        needs_http = (
            cfg.ntfy.enabled
            or cfg.pushover.enabled
            or any(w.enabled for w in cfg.webhooks)
        )
        if not needs_http:
            return results

        with self._http_client_factory(cfg.timeout_seconds) as client:
            if cfg.ntfy.enabled:
                results.append(_send_ntfy(client, cfg, notification, click_url))
            if cfg.pushover.enabled:
                results.append(_send_pushover(client, cfg, notification, click_url))
            for webhook in cfg.webhooks:
                if webhook.enabled:
                    results.append(_send_webhook(client, webhook, notification, click_url))

        notif_id = notification.get("id")
        if isinstance(notif_id, int) and results:
            try:
                self._audit.update_notification_delivery(notif_id, results)
            except Exception:  # noqa: BLE001
                logger.debug("Failed to persist notification delivery results", exc_info=True)
        for res in results:
            if not res.get("ok"):
                logger.warning(
                    "External notification delivery failed (%s): %s",
                    res.get("channel"),
                    res.get("error"),
                )
        return results

    def _emit_and_dispatch(
        self,
        notification: dict[str, Any],
        *,
        async_external: bool = True,
    ) -> dict[str, Any]:
        if self._on_notification is not None:
            try:
                self._on_notification(notification)
            except Exception:  # noqa: BLE001
                logger.debug("Notification listener raised an error", exc_info=True)

        if async_external:
            if self.has_external_channels() or self.config.ntfy.enabled or self.config.pushover.enabled or any(
                w.enabled for w in self.config.webhooks
            ):
                thread = threading.Thread(
                    target=self.dispatch_external,
                    args=(dict(notification),),
                    name=f"sf-notify-{notification.get('id', 'ext')}",
                    daemon=True,
                )
                thread.start()
        else:
            results = self.dispatch_external(notification)
            notification = {**notification, "delivery_results": results}
        return notification

    def notify_from_summary(
        self,
        summary: RunSummary,
        *,
        issue_url: str = "",
        async_external: bool = True,
    ) -> dict[str, Any] | None:
        """Record and deliver a notification if a completed RunSummary requires human attention."""
        if summary.final_status == StatusLabel.NEEDS_HUMAN:
            kind = "needs_human"
            severity = "urgent"
            prefix = "Human needed"
        elif summary.final_status == StatusLabel.BLOCKED:
            kind = "blocked"
            severity = "warning"
            prefix = "Issue blocked"
        else:
            return None

        if not self.should_notify(kind):
            return None

        if summary.run_id and self._audit.has_notification_for_run(summary.run_id, kind=kind):
            return None

        repo = summary.target_repo or ""
        issue_ref = f"#{summary.issue_number}"
        title = f"{prefix}: {issue_ref} {summary.issue_title}".strip()
        if len(title) > 120:
            title = title[:119].rstrip() + "…"

        reason = _clean_reason(summary.reason) if summary.reason else "Escalated for human triage."
        repo_prefix = f"[{repo}] " if repo else ""
        message = f"{repo_prefix}{reason}"
        resolved_issue_url = issue_url or (
            f"https://github.com/{repo}/issues/{summary.issue_number}" if repo else ""
        )

        record = self._audit.record_notification(
            kind=kind,
            severity=severity,
            target_repo=repo,
            issue_number=summary.issue_number,
            issue_title=summary.issue_title,
            run_id=summary.run_id,
            title=title,
            message=message,
            issue_url=resolved_issue_url,
            pr_url=summary.pr_url or "",
        )
        return self._emit_and_dispatch(record, async_external=async_external)

    def notify_run_error(
        self,
        error: str,
        *,
        target_repo: str = "",
        issue_number: int | None = None,
        issue_title: str = "",
        run_id: str = "",
        async_external: bool = True,
    ) -> dict[str, Any] | None:
        """Record and deliver a notification when a pipeline/daemon worker crashes."""
        if not self.should_notify("run_error"):
            return None
        if run_id and self._audit.has_notification_for_run(run_id, kind="run_error"):
            return None

        if issue_number is not None:
            title = f"Human needed: #{issue_number} failed"
            if issue_title:
                title = f"{title} ({issue_title})"
        else:
            title = "Human needed: Factory worker error"
        if len(title) > 120:
            title = title[:119].rstrip() + "…"

        repo_prefix = f"[{target_repo}] " if target_repo else ""
        message = f"{repo_prefix}{_clean_reason(error or 'Unexpected pipeline error.')}"
        issue_url = (
            f"https://github.com/{target_repo}/issues/{issue_number}"
            if target_repo and issue_number is not None
            else ""
        )
        record = self._audit.record_notification(
            kind="run_error",
            severity="urgent",
            target_repo=target_repo,
            issue_number=issue_number,
            issue_title=issue_title,
            run_id=run_id,
            title=title,
            message=message,
            issue_url=issue_url,
            pr_url="",
        )
        return self._emit_and_dispatch(record, async_external=async_external)

    def send_test_notification(
        self,
        *,
        target_repo: str = "",
        issue_number: int | None = None,
        issue_title: str = "",
    ) -> dict[str, Any]:
        """Record a test human-needed alert and synchronously deliver to all configured channels."""
        ref = f"#{issue_number} " if issue_number is not None else ""
        title = f"Test Alert: Human needed {ref}in VibeFab".strip()
        repo_part = f"[{target_repo}] " if target_repo else ""
        message = (
            f"{repo_part}This is a test human-needed alert from VibeFab. "
            "Tap to verify mobile, browser, and push delivery."
        )
        issue_url = (
            f"https://github.com/{target_repo}/issues/{issue_number}"
            if target_repo and issue_number is not None
            else ""
        )
        record = self._audit.record_notification(
            kind="test",
            severity="urgent",
            target_repo=target_repo,
            issue_number=issue_number,
            issue_title=issue_title or "Test Notification",
            run_id="",
            title=title,
            message=message,
            issue_url=issue_url,
            pr_url="",
        )
        return self._emit_and_dispatch(record, async_external=False)

    def notify_system_audit_findings(
        self,
        report: Any,
        *,
        async_external: bool = True,
    ) -> dict[str, Any] | None:
        """Record and push a notification when a holistic system audit discovers Critical or High findings."""
        if not self.should_notify("system_audit"):
            return None
        audit_id = str(getattr(report, "audit_id", "") or "")
        if audit_id and self._audit.has_notification_for_run(audit_id, kind="system_audit"):
            return None

        counts = (
            report.severity_counts()
            if hasattr(report, "severity_counts")
            else {"critical": 0, "high": 0, "medium": 0, "low": 0}
        )
        crit = int(counts.get("critical") or 0)
        high = int(counts.get("high") or 0)
        if crit == 0 and high == 0:
            return None

        severity = "urgent" if crit > 0 else "warning"
        grade = str(getattr(report, "overall_grade", "N/A") or "N/A")
        repo = str(getattr(report, "target_repo", "") or "")
        parts: list[str] = []
        if crit > 0:
            parts.append(f"{crit} critical")
        if high > 0:
            parts.append(f"{high} high")
        count_label = ", ".join(parts)
        title = f"System Audit (Grade {grade}): {count_label} finding{'s' if (crit + high) != 1 else ''}"
        if len(title) > 120:
            title = title[:119].rstrip() + "…"

        findings = list(getattr(report, "findings", []) or [])
        top_titles = [
            f"[{str(getattr(f, 'severity', '')).upper()}] {getattr(f, 'title', '')}"
            for f in findings
            if str(getattr(f, "severity", "")).lower() in {"critical", "high"}
        ][:3]
        repo_prefix = f"[{repo}] " if repo else ""
        detail = "; ".join(top_titles) if top_titles else str(getattr(report, "executive_summary", ""))
        message = f"{repo_prefix}{_clean_reason(detail, max_len=360)}"

        record = self._audit.record_notification(
            kind="system_audit",
            severity=severity,
            target_repo=repo,
            issue_number=None,
            issue_title=f"System Audit {audit_id}",
            run_id=audit_id,
            title=title,
            message=message,
            issue_url="",
            pr_url="",
        )
        return self._emit_and_dispatch(record, async_external=async_external)

    def notify_sandbox_fix_pr(
        self,
        *,
        target_repo: str,
        affected_issue_number: int,
        prereq_issue_number: int,
        pr_number: int,
        pr_url: str,
        dockerfile_path: str,
        missing_item: str = "",
        root_cause: str = "",
        run_id: str = "",
        async_external: bool = True,
    ) -> dict[str, Any] | None:
        """Record and push a structured notification when a human-gated sandbox Dockerfile fix PR is opened."""
        if not self.should_notify("sandbox_fix_pr"):
            return None
        if run_id and self._audit.has_notification_for_run(run_id, kind="sandbox_fix_pr"):
            return None

        repo = (target_repo or "").strip()
        item_part = f" ({missing_item})" if missing_item.strip() else ""
        title = (
            f"Human Review Required: Sandbox Dockerfile PR #{pr_number}{item_part} "
            f"(prereq #{prereq_issue_number})"
        )
        if len(title) > 120:
            title = title[:119].rstrip() + "…"

        repo_prefix = f"[{repo}] " if repo else ""
        detail = _clean_reason(
            root_cause
            or f"Updated `{dockerfile_path}` to unblock #{affected_issue_number}.",
            max_len=280,
        )
        message = (
            f"{repo_prefix}Opened human-gated sandbox fix PR #{pr_number} ({pr_url}) "
            f"for prerequisite #{prereq_issue_number} to unblock #{affected_issue_number}. "
            f"Review and merge to resume waiting stories. {detail}"
        )
        issue_url = (
            f"https://github.com/{repo}/issues/{prereq_issue_number}" if repo else ""
        )
        record = self._audit.record_notification(
            kind="sandbox_fix_pr",
            severity="warning",
            target_repo=repo,
            issue_number=prereq_issue_number,
            issue_title=f"Sandbox Dockerfile Fix PR #{pr_number} (unblocks #{affected_issue_number})",
            run_id=run_id,
            title=title,
            message=message,
            issue_url=issue_url,
            pr_url=pr_url,
        )
        return self._emit_and_dispatch(record, async_external=async_external)


def sanitize_notifications_config(cfg: NotificationsConfig) -> dict[str, Any]:
    """Return a UI-safe representation of notification settings (never exposing raw secrets)."""
    ntfy_env_set = bool(cfg.ntfy.token_env and os.getenv(cfg.ntfy.token_env, "").strip())
    po_user_env_set = bool(
        cfg.pushover.user_key_env and os.getenv(cfg.pushover.user_key_env, "").strip()
    )
    po_token_env_set = bool(
        cfg.pushover.api_token_env and os.getenv(cfg.pushover.api_token_env, "").strip()
    )

    webhooks_out: list[dict[str, Any]] = []
    for wh in cfg.webhooks:
        url_env_set = bool(wh.url_env and os.getenv(wh.url_env, "").strip())
        webhooks_out.append(
            {
                "name": wh.name,
                "enabled": wh.enabled,
                "format": wh.format,
                "has_url": bool((wh.url and wh.url.strip()) or url_env_set),
                "url_preview": _mask_url(wh.url) if wh.url else "",
                "url_env": wh.url_env,
                "url_env_set": url_env_set,
            }
        )

    return {
        "enabled": cfg.enabled,
        "dashboard_url": cfg.dashboard_url or "",
        "events": cfg.events.model_dump(),
        "ntfy": {
            "enabled": cfg.ntfy.enabled,
            "server_url": cfg.ntfy.server_url,
            "topic": cfg.ntfy.topic,
            "priority": cfg.ntfy.priority,
            "tags": list(cfg.ntfy.tags),
            "token_env": cfg.ntfy.token_env,
            "has_token": bool((cfg.ntfy.token and cfg.ntfy.token.strip()) or ntfy_env_set),
            "token_from_env": ntfy_env_set and not (cfg.ntfy.token and cfg.ntfy.token.strip()),
        },
        "pushover": {
            "enabled": cfg.pushover.enabled,
            "priority": cfg.pushover.priority,
            "sound": cfg.pushover.sound or "",
            "user_key_env": cfg.pushover.user_key_env,
            "api_token_env": cfg.pushover.api_token_env,
            "has_user_key": bool(
                (cfg.pushover.user_key and cfg.pushover.user_key.strip()) or po_user_env_set
            ),
            "has_api_token": bool(
                (cfg.pushover.api_token and cfg.pushover.api_token.strip()) or po_token_env_set
            ),
        },
        "webhooks": webhooks_out,
    }


def _mask_url(url: str | None) -> str:
    if not url:
        return ""
    cleaned = url.strip()
    if len(cleaned) <= 28:
        return cleaned
    return f"{cleaned[:22]}…{cleaned[-6:]}"


def merge_notifications_update(
    current: NotificationsConfig,
    payload: dict[str, Any],
) -> NotificationsConfig:
    """Merge a partial settings update from the UI into NotificationsConfig without losing secrets."""
    updated = current.model_copy(deep=True)

    if "enabled" in payload and payload["enabled"] is not None:
        updated.enabled = bool(payload["enabled"])

    if "dashboard_url" in payload:
        raw_dash = str(payload["dashboard_url"] or "").strip()
        updated.dashboard_url = raw_dash or None

    events_in = payload.get("events")
    if isinstance(events_in, dict):
        if "needs_human" in events_in:
            updated.events.needs_human = bool(events_in["needs_human"])
        if "blocked" in events_in:
            updated.events.blocked = bool(events_in["blocked"])
        if "run_error" in events_in:
            updated.events.run_error = bool(events_in["run_error"])
        if "system_audit_findings" in events_in:
            updated.events.system_audit_findings = bool(events_in["system_audit_findings"])

    ntfy_in = payload.get("ntfy")
    if isinstance(ntfy_in, dict):
        if "enabled" in ntfy_in:
            updated.ntfy.enabled = bool(ntfy_in["enabled"])
        if "server_url" in ntfy_in and str(ntfy_in["server_url"] or "").strip():
            updated.ntfy.server_url = str(ntfy_in["server_url"]).strip().rstrip("/")
        if "topic" in ntfy_in:
            updated.ntfy.topic = str(ntfy_in["topic"] or "").strip().strip("/")
        if "priority" in ntfy_in and ntfy_in["priority"] in {
            "min",
            "low",
            "default",
            "high",
            "urgent",
        }:
            updated.ntfy.priority = ntfy_in["priority"]
        if ntfy_in.get("clear_token"):
            updated.ntfy.token = None
        elif isinstance(ntfy_in.get("token"), str) and ntfy_in["token"].strip():
            updated.ntfy.token = ntfy_in["token"].strip()

    po_in = payload.get("pushover")
    if isinstance(po_in, dict):
        if "enabled" in po_in:
            updated.pushover.enabled = bool(po_in["enabled"])
        if "priority" in po_in and po_in["priority"] is not None:
            prio = int(po_in["priority"])
            updated.pushover.priority = max(-2, min(2, prio))
        if "sound" in po_in:
            raw_sound = str(po_in["sound"] or "").strip()
            updated.pushover.sound = raw_sound or None
        if po_in.get("clear_user_key"):
            updated.pushover.user_key = None
        elif isinstance(po_in.get("user_key"), str) and po_in["user_key"].strip():
            updated.pushover.user_key = po_in["user_key"].strip()
        if po_in.get("clear_api_token"):
            updated.pushover.api_token = None
        elif isinstance(po_in.get("api_token"), str) and po_in["api_token"].strip():
            updated.pushover.api_token = po_in["api_token"].strip()

    webhooks_in = payload.get("webhooks")
    if isinstance(webhooks_in, list):
        existing_by_name = {w.name: w for w in current.webhooks}
        next_webhooks: list[WebhookNotificationConfig] = []
        for idx, item in enumerate(webhooks_in):
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or f"webhook-{idx + 1}").strip() or f"webhook-{idx + 1}"
            prev = existing_by_name.get(name)
            fmt = item.get("format")
            resolved_fmt = fmt if fmt in {"generic", "slack", "discord"} else (
                prev.format if prev else "generic"
            )
            raw_url = item.get("url")
            if item.get("clear_url"):
                resolved_url = None
            elif isinstance(raw_url, str) and raw_url.strip():
                resolved_url = raw_url.strip()
            else:
                resolved_url = prev.url if prev else None
            next_webhooks.append(
                WebhookNotificationConfig(
                    name=name,
                    enabled=bool(item.get("enabled", True)),
                    url=resolved_url,
                    url_env=item.get("url_env") if "url_env" in item else (prev.url_env if prev else None),
                    format=resolved_fmt,
                    headers=dict(prev.headers) if prev else {},
                )
            )
        updated.webhooks = next_webhooks

    return updated
