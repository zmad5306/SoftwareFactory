"""GitHub control plane protocol, REST API client, and in-memory test/sandbox backend."""

from __future__ import annotations

import logging
import re
import threading
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal, Protocol

import httpx
from pydantic import BaseModel, Field

from vibefab.config import GitHubConfig
from vibefab.github_auth import (
    GitHubAuthProvider,
    create_github_auth_provider,
    resolve_github_token,
)
from vibefab.models import (
    GitHubIssue,
    IssueComment,
    Priority,
    PullRequestInfo,
    StatusLabel,
)

logger = logging.getLogger(__name__)

__all__ = [
    "FACTORY_LABEL_SPECS",
    "LEGACY_STATUS_COMMENT_MARKER",
    "STATUS_COMMENT_MARKER",
    "STATUS_COMMENT_MARKERS",
    "GitHubControlPlane",
    "InMemoryGitHubControlPlane",
    "PRCIStatus",
    "PRCheckItem",
    "RestGitHubClient",
    "default_vibefab_label_specs",
    "ensure_default_labels_best_effort",
    "resolve_github_token",
]

STATUS_COMMENT_MARKER = "<!-- vibefab-status -->"
LEGACY_STATUS_COMMENT_MARKER = "<!-- software-factory-status -->"
STATUS_COMMENT_MARKERS = (STATUS_COMMENT_MARKER, LEGACY_STATUS_COMMENT_MARKER)


class PRCheckItem(BaseModel):
    """Normalized GitHub check-run or commit status entry for a PR head commit."""

    name: str
    state: Literal["passed", "pending", "failed", "neutral"]
    conclusion: str = ""
    details_url: str = ""


class PRCIStatus(BaseModel):
    """Aggregated GitHub CI checks & mergeability snapshot for a Pull Request."""

    head_sha: str = ""
    mergeable: bool | None = None
    mergeable_state: str = ""
    state: Literal["passed", "pending", "failed", "none"] = "none"
    checks: list[PRCheckItem] = Field(default_factory=list)
    pending_checks: list[PRCheckItem] = Field(default_factory=list)
    failing_checks: list[PRCheckItem] = Field(default_factory=list)


def default_vibefab_label_specs() -> dict[str, tuple[str, str]]:
    """Return the canonical VibeFab GitHub label specs (`name -> (hex_color, description)`)."""
    return {
        StatusLabel.READY.value: ("0e8a16", "Queued and ready for VibeFab pickup"),
        StatusLabel.BACKLOG.value: ("6e7781", "Refined draft parked in backlog"),
        StatusLabel.IN_PROGRESS.value: ("1d76db", "Actively worked by VibeFab"),
        StatusLabel.CHANGES_REQUESTED.value: (
            "d93f0b",
            "Merge gate, CI, or human review requested rework",
        ),
        StatusLabel.READY_FOR_MERGE.value: (
            "5319e7",
            "PR open and ready for final review & merge",
        ),
        StatusLabel.BLOCKED.value: ("fbca04", "Missing prerequisite or out-of-order issue"),
        StatusLabel.NEEDS_HUMAN.value: ("b60205", "Escalated for human triage"),
        StatusLabel.NEEDS_RESCOPE.value: (
            "e07a5f",
            "Oversized or poorly scoped issue; needs decomposition into stories",
        ),
        StatusLabel.TRACKING.value: (
            "0075ca",
            "Parent issue decomposed into sub-issues; auto-closes when all sub-issues complete",
        ),
        StatusLabel.DONE.value: ("1f883d", "Accepted and merged"),
        Priority.P0.label: ("b60205", "Critical priority"),
        Priority.P1.label: ("d93f0b", "High priority"),
        Priority.P2.label: ("fbca04", "Normal priority"),
        Priority.P3.label: ("c5def5", "Low priority"),
        "story": ("0075ca", "Human-recognizable delivery story managed by VibeFab"),
        "epic": ("5319e7", "Parent epic grouping related VibeFab stories"),
        "chore": ("bfd4f2", "Infrastructure or maintenance chore"),
        "sandbox": ("0e8a16", "Sandbox container Dockerfile or toolchain update"),
        "human-review-required": ("b60205", "Requires explicit human review and merge (never auto-merged)"),
    }


FACTORY_LABEL_SPECS: dict[str, tuple[str, str]] = default_vibefab_label_specs()


def ensure_default_labels_best_effort(
    github: Any,
    *,
    repo_name: str = "",
) -> list[str]:
    """Idempotently create missing VibeFab labels on a repository without failing on read-only errors."""
    if github is None:
        return []
    target = repo_name or str(getattr(github, "repo", "") or "target repository")
    try:
        ensure_labels_fn = getattr(github, "ensure_labels", None)
        if callable(ensure_labels_fn):
            created = ensure_labels_fn(default_vibefab_label_specs())
            return list(created) if isinstance(created, list) else []
        ensure_factory_fn = getattr(github, "ensure_factory_labels", None)
        if callable(ensure_factory_fn):
            created = ensure_factory_fn()
            return list(created) if isinstance(created, list) else []
        return []
    except Exception as exc:  # noqa: BLE001
        logger.debug("Best-effort VibeFab label bootstrap skipped for %s: %s", target, exc)
        return []


class GitHubControlPlane(Protocol):
    """Abstract GitHub control plane used by scheduler, graph, and orchestrator."""

    def list_issues(self, state: str = "all") -> list[GitHubIssue]: ...

    def get_issue(self, issue_number: int) -> GitHubIssue: ...

    def list_open_prs(self) -> list[PullRequestInfo]: ...

    def find_open_pr_for_issue(self, issue_number: int) -> PullRequestInfo | None: ...

    def set_status_label(self, issue_number: int, new_status: StatusLabel) -> None: ...

    def upsert_status_comment(self, issue_number: int, body: str) -> int: ...

    def add_issue_comment(self, issue_number: int, body: str) -> IssueComment: ...

    def create_issue(
        self,
        title: str,
        body: str = "",
        labels: list[str] | None = None,
    ) -> GitHubIssue: ...

    def update_issue(
        self,
        issue_number: int,
        *,
        title: str | None = None,
        body: str | None = None,
        state: str | None = None,
        labels: list[str] | None = None,
    ) -> GitHubIssue: ...

    def add_pr_comment(self, pr_number: int, body: str) -> IssueComment: ...

    def open_or_update_pr(
        self,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str,
    ) -> PullRequestInfo: ...

    def merge_pr(
        self,
        pr_number: int,
        *,
        merge_method: str = "squash",
        commit_title: str = "",
        delete_branch: bool = True,
    ) -> bool: ...

    def get_pr_mergeability(self, pr_number: int) -> tuple[bool | None, str]: ...

    def ensure_factory_labels(self) -> list[str]: ...


def _parse_pr_mergeability(raw: dict[str, Any]) -> tuple[bool | None, str]:
    mergeable_raw = raw.get("mergeable")
    mergeable = bool(mergeable_raw) if isinstance(mergeable_raw, bool) else None
    mergeable_state = str(raw.get("mergeable_state") or "").strip().lower()
    return mergeable, mergeable_state


def _pr_matches_issue(pr: PullRequestInfo, issue_number: int) -> bool:
    for prefix in ("vibefab", "factory"):
        if pr.head_branch.startswith(f"{prefix}/issue-{issue_number}-"):
            return True
        if pr.head_branch == f"{prefix}/issue-{issue_number}":
            return True
    pattern = re.compile(rf"(?i)(?:closes|fixes|resolves)\s+#{issue_number}\b")
    return bool(pattern.search(pr.body))


class RestGitHubClient:
    """GitHub REST API client using httpx (GitHub App or token auth; never merges PRs into main)."""

    def __init__(
        self,
        repo: str,
        token: str | None = None,
        api_base: str = "https://api.github.com",
        timeout_seconds: float = 30.0,
        auth: GitHubAuthProvider | None = None,
        github_config: GitHubConfig | None = None,
        state_dir: Path | None = None,
        http_client: httpx.Client | None = None,
    ) -> None:
        if "/" not in repo:
            raise ValueError(f"Expected 'owner/repo' format, got: {repo}")
        self.repo = repo
        self._auth: GitHubAuthProvider = auth or create_github_auth_provider(
            github_config=github_config,
            state_dir=state_dir,
            token=token,
        )
        effective_api_base = (
            self._auth.api_base
            if api_base == "https://api.github.com" and self._auth.api_base
            else api_base
        )
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            base_url=effective_api_base.rstrip("/"),
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=timeout_seconds,
        )

    @property
    def auth_mode(self) -> str:
        return self._auth.mode

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        headers = dict(kwargs.pop("headers", None) or {})
        headers.setdefault("Accept", "application/vnd.github+json")
        headers.setdefault("X-GitHub-Api-Version", "2022-11-28")
        headers["Authorization"] = f"Bearer {self._auth.get_token(repo=self.repo)}"

        response = self._client.request(method, path, headers=headers, **kwargs)
        if response.status_code == 401 and self._auth.mode == "app":
            # Installation token may have expired or been revoked; refresh once and retry.
            headers["Authorization"] = (
                f"Bearer {self._auth.get_token(repo=self.repo, force_refresh=True)}"
            )
            response = self._client.request(method, path, headers=headers, **kwargs)

        response.raise_for_status()
        if response.status_code == 204 or not response.content:
            return None
        return response.json()

    def _fetch_issue_comments(self, issue_number: int) -> list[IssueComment]:
        raw_comments = self._request(
            "GET",
            f"/repos/{self.repo}/issues/{issue_number}/comments",
            params={"per_page": 100},
        )
        return [
            IssueComment(
                id=c["id"],
                author=(c.get("user") or {}).get("login", ""),
                body=c.get("body") or "",
                created_at=c.get("created_at") or "",
            )
            for c in raw_comments
        ]

    def _fetch_pr_review_comments(self, pr_number: int) -> list[IssueComment]:
        comments = self._fetch_issue_comments(pr_number)
        reviews = self._request(
            "GET",
            f"/repos/{self.repo}/pulls/{pr_number}/reviews",
            params={"per_page": 100},
        )
        for rev in reviews:
            body = (rev.get("body") or "").strip()
            if body:
                comments.append(
                    IssueComment(
                        id=rev["id"],
                        author=(rev.get("user") or {}).get("login", ""),
                        body=f"[PR Review: {rev.get('state', '')}]\n{body}",
                        created_at=rev.get("submitted_at") or "",
                    )
                )
        line_comments = self._request(
            "GET",
            f"/repos/{self.repo}/pulls/{pr_number}/comments",
            params={"per_page": 100},
        )
        for lc in line_comments:
            body = (lc.get("body") or "").strip()
            if body:
                loc = f"{lc.get('path', '')}:{lc.get('line') or lc.get('original_line') or ''}"
                comments.append(
                    IssueComment(
                        id=lc["id"],
                        author=(lc.get("user") or {}).get("login", ""),
                        body=f"[Line comment on `{loc}`]\n{body}",
                        created_at=lc.get("created_at") or "",
                    )
                )
        comments.sort(key=lambda c: c.created_at)
        return comments

    @staticmethod
    def _to_issue(raw: dict[str, Any], comments: list[IssueComment] | None = None) -> GitHubIssue:
        return GitHubIssue(
            number=raw["number"],
            title=raw.get("title") or "",
            body=raw.get("body") or "",
            state="closed" if raw.get("state") == "closed" else "open",
            state_reason=raw.get("state_reason"),
            labels=[lbl["name"] for lbl in raw.get("labels", []) if isinstance(lbl, dict)],
            html_url=raw.get("html_url") or "",
            comments=comments or [],
            is_pull_request="pull_request" in raw,
        )

    def list_issues(self, state: str = "all") -> list[GitHubIssue]:
        issues: list[GitHubIssue] = []
        page = 1
        while True:
            batch = self._request(
                "GET",
                f"/repos/{self.repo}/issues",
                params={"state": state, "per_page": 100, "page": page},
            )
            if not batch:
                break
            for item in batch:
                if "pull_request" in item:
                    continue
                issues.append(self._to_issue(item))
            if len(batch) < 100:
                break
            page += 1
        return issues

    def get_issue(self, issue_number: int) -> GitHubIssue:
        raw = self._request("GET", f"/repos/{self.repo}/issues/{issue_number}")
        comments = self._fetch_issue_comments(issue_number)
        return self._to_issue(raw, comments=comments)

    def list_open_prs(self) -> list[PullRequestInfo]:
        raw_prs = self._request(
            "GET",
            f"/repos/{self.repo}/pulls",
            params={"state": "open", "per_page": 100},
        )
        prs: list[PullRequestInfo] = []
        for pr in raw_prs:
            mergeable, mergeable_state = _parse_pr_mergeability(pr)
            prs.append(
                PullRequestInfo(
                    number=pr["number"],
                    title=pr.get("title") or "",
                    body=pr.get("body") or "",
                    head_branch=pr["head"]["ref"],
                    base_branch=pr["base"]["ref"],
                    html_url=pr.get("html_url") or "",
                    state="open",
                    mergeable=mergeable,
                    mergeable_state=mergeable_state,
                )
            )
        return prs

    def list_pr_files(self, pr_number: int) -> list[str]:
        files: list[str] = []
        page = 1
        while True:
            batch = self._request(
                "GET",
                f"/repos/{self.repo}/pulls/{pr_number}/files",
                params={"per_page": 100, "page": page},
            )
            if not batch:
                break
            for item in batch:
                fname = str(item.get("filename") or "").strip()
                if fname:
                    files.append(fname)
            if len(batch) < 100:
                break
            page += 1
        return files

    def find_open_pr_for_issue(self, issue_number: int) -> PullRequestInfo | None:
        for pr in self.list_open_prs():
            if _pr_matches_issue(pr, issue_number):
                pr.comments = self._fetch_pr_review_comments(pr.number)
                return pr
        return None

    def set_status_label(self, issue_number: int, new_status: StatusLabel) -> None:
        raw = self._request("GET", f"/repos/{self.repo}/issues/{issue_number}")
        existing_labels = [lbl["name"] for lbl in raw.get("labels", []) if isinstance(lbl, dict)]
        status_values = StatusLabel.all_managed_values()
        updated = [lbl for lbl in existing_labels if lbl.lower() not in status_values]
        updated.append(new_status.value)
        self._request(
            "PATCH",
            f"/repos/{self.repo}/issues/{issue_number}",
            json={"labels": updated},
        )

    def upsert_status_comment(self, issue_number: int, body: str) -> int:
        marked_body = (
            body
            if any(marker in body for marker in STATUS_COMMENT_MARKERS)
            else f"{STATUS_COMMENT_MARKER}\n{body}"
        )
        comments = self._fetch_issue_comments(issue_number)
        for comment in reversed(comments):
            if any(marker in comment.body for marker in STATUS_COMMENT_MARKERS):
                self._request(
                    "PATCH",
                    f"/repos/{self.repo}/issues/comments/{comment.id}",
                    json={"body": marked_body},
                )
                return comment.id

        created = self._request(
            "POST",
            f"/repos/{self.repo}/issues/{issue_number}/comments",
            json={"body": marked_body},
        )
        return int(created["id"])

    def add_issue_comment(self, issue_number: int, body: str) -> IssueComment:
        created = self._request(
            "POST",
            f"/repos/{self.repo}/issues/{issue_number}/comments",
            json={"body": body},
        )
        return IssueComment(
            id=int(created["id"]),
            author=(created.get("user") or {}).get("login", ""),
            body=created.get("body") or body,
            created_at=created.get("created_at") or "",
        )

    def create_issue(
        self,
        title: str,
        body: str = "",
        labels: list[str] | None = None,
        milestone: int | None = None,
    ) -> GitHubIssue:
        payload: dict[str, Any] = {"title": title, "body": body}
        if labels:
            payload["labels"] = list(labels)
        if milestone is not None:
            payload["milestone"] = milestone
        created = self._request(
            "POST",
            f"/repos/{self.repo}/issues",
            json=payload,
        )
        return GitHubIssue(
            number=int(created["number"]),
            title=created.get("title") or title,
            body=created.get("body") or body,
            state="closed" if created.get("state") == "closed" else "open",
            labels=[
                lbl["name"]
                for lbl in created.get("labels", [])
                if isinstance(lbl, dict) and lbl.get("name")
            ],
            html_url=created.get("html_url") or "",
            database_id=int(created["id"]) if created.get("id") is not None else None,
        )

    def update_issue(
        self,
        issue_number: int,
        *,
        title: str | None = None,
        body: str | None = None,
        state: str | None = None,
        labels: list[str] | None = None,
    ) -> GitHubIssue:
        payload: dict[str, Any] = {}
        if title is not None:
            payload["title"] = title
        if body is not None:
            payload["body"] = body
        if state is not None:
            payload["state"] = state
        if labels is not None:
            payload["labels"] = list(labels)
        updated = self._request(
            "PATCH",
            f"/repos/{self.repo}/issues/{issue_number}",
            json=payload,
        )
        return GitHubIssue(
            number=int(updated["number"]),
            title=updated.get("title") or "",
            body=updated.get("body") or "",
            state="closed" if updated.get("state") == "closed" else "open",
            labels=[
                lbl["name"]
                for lbl in updated.get("labels", [])
                if isinstance(lbl, dict) and lbl.get("name")
            ],
            html_url=updated.get("html_url") or "",
        )

    def open_or_update_pr(
        self,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str,
    ) -> PullRequestInfo:
        for pr in self.list_open_prs():
            if pr.head_branch == head_branch:
                updated = self._request(
                    "PATCH",
                    f"/repos/{self.repo}/pulls/{pr.number}",
                    json={"title": title, "body": body},
                )
                mergeable, mergeable_state = _parse_pr_mergeability(updated)
                return PullRequestInfo(
                    number=updated["number"],
                    title=updated.get("title") or title,
                    body=updated.get("body") or body,
                    head_branch=head_branch,
                    base_branch=base_branch,
                    html_url=updated.get("html_url") or pr.html_url,
                    state="open",
                    mergeable=mergeable,
                    mergeable_state=mergeable_state,
                )

        created = self._request(
            "POST",
            f"/repos/{self.repo}/pulls",
            json={
                "title": title,
                "body": body,
                "head": head_branch,
                "base": base_branch,
            },
        )
        mergeable, mergeable_state = _parse_pr_mergeability(created)
        return PullRequestInfo(
            number=created["number"],
            title=created.get("title") or title,
            body=created.get("body") or body,
            head_branch=head_branch,
            base_branch=base_branch,
            html_url=created.get("html_url") or "",
            state="open",
            mergeable=mergeable,
            mergeable_state=mergeable_state,
        )

    def add_pr_comment(self, pr_number: int, body: str) -> IssueComment:
        created = self._request(
            "POST",
            f"/repos/{self.repo}/issues/{pr_number}/comments",
            json={"body": body},
        )
        return IssueComment(
            id=int(created["id"]),
            author=(created.get("user") or {}).get("login", ""),
            body=created.get("body") or body,
            created_at=created.get("created_at") or "",
        )

    def add_pr_labels(self, pr_number: int, labels: list[str]) -> list[str]:
        cleaned = [lbl.strip() for lbl in labels if lbl and lbl.strip()]
        if not cleaned:
            return []
        resp = self._request(
            "POST",
            f"/repos/{self.repo}/issues/{pr_number}/labels",
            json={"labels": cleaned},
        )
        return [
            str(lbl["name"])
            for lbl in (resp or [])
            if isinstance(lbl, dict) and lbl.get("name")
        ]

    def merge_pr(
        self,
        pr_number: int,
        *,
        merge_method: str = "squash",
        commit_title: str = "",
        delete_branch: bool = True,
    ) -> bool:
        head_branch = ""
        if delete_branch:
            pr_raw = self._request("GET", f"/repos/{self.repo}/pulls/{pr_number}")
            head_branch = str((pr_raw.get("head") or {}).get("ref") or "")

        payload: dict[str, Any] = {"merge_method": merge_method}
        if commit_title:
            payload["commit_title"] = commit_title
        merged_resp = self._request(
            "PUT",
            f"/repos/{self.repo}/pulls/{pr_number}/merge",
            json=payload,
        )
        merged = bool((merged_resp or {}).get("merged", True))
        if merged and delete_branch and head_branch.startswith(("vibefab/", "factory/")):
            try:
                self._request("DELETE", f"/repos/{self.repo}/git/refs/heads/{head_branch}")
            except httpx.HTTPStatusError as exc:
                # Ignore 404/422 if GitHub auto-deleted the branch on merge.
                if exc.response.status_code not in {404, 422}:
                    raise
        return merged

    def get_pr_mergeability(self, pr_number: int) -> tuple[bool | None, str]:
        """Fetch current GitHub PR mergeability (`(mergeable, mergeable_state)`)."""
        pr_raw = self._request("GET", f"/repos/{self.repo}/pulls/{pr_number}")
        return _parse_pr_mergeability(pr_raw if isinstance(pr_raw, dict) else {})

    def get_pr_ci_status(self, pr_number: int) -> PRCIStatus:
        """Fetch PR mergeability state plus check-runs and commit statuses for the head commit."""
        pr_raw = self._request("GET", f"/repos/{self.repo}/pulls/{pr_number}")
        head_sha = str((pr_raw.get("head") or {}).get("sha") or "")
        mergeable, mergeable_state = _parse_pr_mergeability(pr_raw)

        checks: list[PRCheckItem] = []
        if head_sha:
            try:
                runs_raw = self._request(
                    "GET",
                    f"/repos/{self.repo}/commits/{head_sha}/check-runs",
                    params={"per_page": 100},
                )
                for run in (runs_raw or {}).get("check_runs") or []:
                    name = str(run.get("name") or "check-run").strip()
                    status = str(run.get("status") or "").strip().lower()
                    conclusion = str(run.get("conclusion") or "").strip().lower()
                    details_url = str(run.get("html_url") or run.get("details_url") or "").strip()
                    if status != "completed":
                        norm_state: Literal["passed", "pending", "failed", "neutral"] = "pending"
                    elif conclusion in {
                        "failure",
                        "timed_out",
                        "cancelled",
                        "action_required",
                        "startup_failure",
                        "stale",
                    }:
                        norm_state = "failed"
                    elif conclusion in {"neutral", "skipped"}:
                        norm_state = "neutral"
                    elif conclusion == "success":
                        norm_state = "passed"
                    else:
                        norm_state = "pending"
                    checks.append(
                        PRCheckItem(
                            name=name,
                            state=norm_state,
                            conclusion=conclusion or status,
                            details_url=details_url,
                        )
                    )
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in {403, 404}:
                    raise

            try:
                status_raw = self._request(
                    "GET",
                    f"/repos/{self.repo}/commits/{head_sha}/status",
                )
                for st in (status_raw or {}).get("statuses") or []:
                    name = str(st.get("context") or "status").strip()
                    raw_st = str(st.get("state") or "").strip().lower()
                    details_url = str(st.get("target_url") or "").strip()
                    if raw_st == "success":
                        st_state: Literal["passed", "pending", "failed", "neutral"] = "passed"
                    elif raw_st in {"failure", "error"}:
                        st_state = "failed"
                    else:
                        st_state = "pending"
                    checks.append(
                        PRCheckItem(
                            name=name,
                            state=st_state,
                            conclusion=raw_st,
                            details_url=details_url,
                        )
                    )
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code not in {403, 404}:
                    raise

        failing_checks = [c for c in checks if c.state == "failed"]
        pending_checks = [c for c in checks if c.state == "pending"]
        if failing_checks:
            overall: Literal["passed", "pending", "failed", "none"] = "failed"
        elif pending_checks:
            overall = "pending"
        elif checks:
            overall = "passed"
        else:
            overall = "none"

        return PRCIStatus(
            head_sha=head_sha,
            mergeable=mergeable,
            mergeable_state=mergeable_state,
            state=overall,
            checks=checks,
            pending_checks=pending_checks,
            failing_checks=failing_checks,
        )

    def ensure_factory_labels(self) -> list[str]:
        return self.ensure_labels(default_vibefab_label_specs())

    def ensure_labels(self, specs: dict[str, tuple[str, str]]) -> list[str]:
        existing_raw = self._request(
            "GET",
            f"/repos/{self.repo}/labels",
            params={"per_page": 100},
        )
        existing_names = {item["name"].lower() for item in existing_raw}
        created: list[str] = []
        for name, (color, description) in specs.items():
            if name.lower() in existing_names:
                continue
            try:
                self._request(
                    "POST",
                    f"/repos/{self.repo}/labels",
                    json={"name": name, "color": color, "description": description},
                )
                created.append(name)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 422:
                    raise
        return created

    def ensure_milestone(self, title: str, description: str = "") -> int:
        cleaned = title.strip()
        if not cleaned:
            raise ValueError("Milestone title cannot be empty.")
        existing = self._request(
            "GET",
            f"/repos/{self.repo}/milestones",
            params={"state": "all", "per_page": 100},
        )
        for item in existing:
            if str(item.get("title") or "").strip().lower() == cleaned.lower():
                return int(item["number"])
        created = self._request(
            "POST",
            f"/repos/{self.repo}/milestones",
            json={"title": cleaned, "description": description},
        )
        return int(created["number"])

    def link_sub_issue(self, parent_issue_number: int, child_issue_id: int) -> bool:
        """Link a child issue to a parent Epic via GitHub's native Sub-issues REST API."""
        try:
            self._request(
                "POST",
                f"/repos/{self.repo}/issues/{parent_issue_number}/sub_issues",
                json={"sub_issue_id": int(child_issue_id)},
            )
            return True
        except httpx.HTTPStatusError as exc:
            # Graceful fallback on older GitHub Enterprise or duplicate link (404/422/410)
            if exc.response.status_code in {404, 410, 422}:
                return False
            raise

    def create_file_pr(
        self,
        *,
        branch_name: str,
        base_branch: str,
        file_path: str,
        content: str,
        commit_message: str,
        pr_title: str,
        pr_body: str,
    ) -> PullRequestInfo:
        """Create a branch off base_branch, commit a single file via Contents API, and open a PR."""
        import base64

        ref_data = self._request("GET", f"/repos/{self.repo}/git/ref/heads/{base_branch}")
        base_sha = str((ref_data.get("object") or {}).get("sha") or "")
        if not base_sha:
            raise RuntimeError(f"Unable to resolve SHA for base branch '{base_branch}'.")

        try:
            self._request(
                "POST",
                f"/repos/{self.repo}/git/refs",
                json={"ref": f"refs/heads/{branch_name}", "sha": base_sha},
            )
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 422:
                raise

        existing_sha: str | None = None
        try:
            existing_file = self._request(
                "GET",
                f"/repos/{self.repo}/contents/{file_path.lstrip('/')}",
                params={"ref": branch_name},
            )
            if isinstance(existing_file, dict) and existing_file.get("sha"):
                existing_sha = str(existing_file["sha"])
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise

        put_payload: dict[str, Any] = {
            "message": commit_message,
            "content": base64.b64encode(content.encode("utf-8")).decode("ascii"),
            "branch": branch_name,
        }
        if existing_sha:
            put_payload["sha"] = existing_sha

        self._request(
            "PUT",
            f"/repos/{self.repo}/contents/{file_path.lstrip('/')}",
            json=put_payload,
        )
        return self.open_or_update_pr(
            head_branch=branch_name,
            base_branch=base_branch,
            title=pr_title,
            body=pr_body,
        )


class InMemoryGitHubControlPlane:
    """In-memory GitHub simulator for unit tests and local end-to-end sandbox runs."""

    def __init__(self, repo: str = "sandbox/demo") -> None:
        self.repo = repo
        self._lock = threading.RLock()
        self._issues: dict[int, GitHubIssue] = {}
        self._prs: dict[int, PullRequestInfo] = {}
        self._pr_files: dict[int, list[str]] = {}
        self._pr_ci_statuses: dict[int, list[PRCIStatus]] = {}
        self._pr_mergeability: dict[int, list[tuple[bool | None, str]]] = {}
        self._milestones: dict[str, int] = {}
        self._sub_issues: dict[int, list[int]] = {}
        self._next_issue_number = 1
        self._next_pr_number = 100
        self._next_comment_id = 1
        self._next_milestone_number = 1
        self.labels: dict[str, tuple[str, str]] = {}

    def create_issue(
        self,
        title: str,
        body: str = "",
        labels: list[str] | None = None,
        state: str = "open",
        number: int | None = None,
        milestone: int | None = None,
    ) -> GitHubIssue:
        del milestone
        with self._lock:
            issue_num = number if number is not None else self._next_issue_number
            self._next_issue_number = max(self._next_issue_number, issue_num + 1)
            issue = GitHubIssue(
                number=issue_num,
                title=title,
                body=body,
                state="closed" if state == "closed" else "open",
                labels=list(labels or []),
                html_url=f"https://github.com/{self.repo}/issues/{issue_num}",
                database_id=100_000 + issue_num,
            )
            self._issues[issue_num] = issue
            return issue.model_copy(deep=True)

    def close_issue(self, issue_number: int, *, state_reason: str | None = None) -> None:
        with self._lock:
            self._issues[issue_number].state = "closed"
            if state_reason is not None:
                self._issues[issue_number].state_reason = state_reason

    def update_issue(
        self,
        issue_number: int,
        *,
        title: str | None = None,
        body: str | None = None,
        state: str | None = None,
        labels: list[str] | None = None,
    ) -> GitHubIssue:
        with self._lock:
            issue = self._issues[issue_number]
            if title is not None:
                issue.title = title
            if body is not None:
                issue.body = body
            if state is not None:
                issue.state = "closed" if state == "closed" else "open"
            if labels is not None:
                issue.labels = list(labels)
            return issue.model_copy(deep=True)

    def add_issue_comment(
        self,
        issue_number: int,
        body: str,
        author: str = "upstream-reviewer",
    ) -> IssueComment:
        with self._lock:
            comment = IssueComment(
                id=self._next_comment_id,
                author=author,
                body=body,
                created_at=datetime.now(UTC).isoformat(),
            )
            self._next_comment_id += 1
            self._issues[issue_number].comments.append(comment)
            return comment

    def add_pr_comment(
        self,
        pr_number: int,
        body: str,
        author: str = "upstream-reviewer",
    ) -> IssueComment:
        with self._lock:
            comment = IssueComment(
                id=self._next_comment_id,
                author=author,
                body=body,
                created_at=datetime.now(UTC).isoformat(),
            )
            self._next_comment_id += 1
            self._prs[pr_number].comments.append(comment)
            return comment

    def list_issues(self, state: str = "all") -> list[GitHubIssue]:
        with self._lock:
            results: list[GitHubIssue] = []
            for issue in sorted(self._issues.values(), key=lambda i: i.number):
                if state != "all" and issue.state != state:
                    continue
                results.append(issue.model_copy(deep=True))
            return results

    def get_issue(self, issue_number: int) -> GitHubIssue:
        with self._lock:
            if issue_number not in self._issues:
                raise KeyError(f"Issue #{issue_number} not found")
            return self._issues[issue_number].model_copy(deep=True)

    def list_open_prs(self) -> list[PullRequestInfo]:
        with self._lock:
            return [
                pr.model_copy(deep=True)
                for pr in sorted(self._prs.values(), key=lambda p: p.number)
                if pr.state == "open"
            ]

    def find_open_pr_for_issue(self, issue_number: int) -> PullRequestInfo | None:
        with self._lock:
            for pr in self.list_open_prs():
                if _pr_matches_issue(pr, issue_number):
                    return pr
            return None

    def set_status_label(self, issue_number: int, new_status: StatusLabel) -> None:
        with self._lock:
            issue = self._issues[issue_number]
            status_values = StatusLabel.all_managed_values()
            issue.labels = [lbl for lbl in issue.labels if lbl.lower() not in status_values]
            issue.labels.append(new_status.value)

    def upsert_status_comment(self, issue_number: int, body: str) -> int:
        with self._lock:
            marked_body = (
                body
                if any(marker in body for marker in STATUS_COMMENT_MARKERS)
                else f"{STATUS_COMMENT_MARKER}\n{body}"
            )
            issue = self._issues[issue_number]
            for comment in reversed(issue.comments):
                if any(marker in comment.body for marker in STATUS_COMMENT_MARKERS):
                    comment.body = marked_body
                    return comment.id
            new_comment = self.add_issue_comment(issue_number, marked_body, author="vibefab")
            return new_comment.id

    def open_or_update_pr(
        self,
        head_branch: str,
        base_branch: str,
        title: str,
        body: str,
    ) -> PullRequestInfo:
        with self._lock:
            for pr in self._prs.values():
                if pr.state == "open" and pr.head_branch == head_branch:
                    pr.title = title
                    pr.body = body
                    return pr.model_copy(deep=True)

            pr_num = self._next_pr_number
            self._next_pr_number += 1
            pr = PullRequestInfo(
                number=pr_num,
                title=title,
                body=body,
                head_branch=head_branch,
                base_branch=base_branch,
                html_url=f"https://github.com/{self.repo}/pull/{pr_num}",
                state="open",
            )
            self._prs[pr_num] = pr
            return pr.model_copy(deep=True)

    def add_pr_labels(self, pr_number: int, labels: list[str]) -> list[str]:
        with self._lock:
            if not hasattr(self, "_pr_labels"):
                self._pr_labels: dict[int, list[str]] = {}
            existing = self._pr_labels.setdefault(pr_number, [])
            for lbl in labels:
                cleaned = lbl.strip()
                if cleaned and cleaned not in existing:
                    existing.append(cleaned)
            return list(existing)

    def merge_pr(
        self,
        pr_number: int,
        *,
        merge_method: str = "squash",
        commit_title: str = "",
        delete_branch: bool = True,
    ) -> bool:
        del merge_method, commit_title, delete_branch
        with self._lock:
            if pr_number not in self._prs:
                raise KeyError(f"Pull Request #{pr_number} not found")
            pr = self._prs[pr_number]
            pr.state = "merged"
            for issue_num, issue in self._issues.items():
                if _pr_matches_issue(pr, issue_num):
                    issue.state = "closed"
            return True

    def get_pr_mergeability(self, pr_number: int) -> tuple[bool | None, str]:
        with self._lock:
            queue = self._pr_mergeability.get(pr_number)
            if queue:
                mergeable, state = queue.pop(0) if len(queue) > 1 else queue[0]
                return mergeable, state.strip().lower()
            pr = self._prs.get(pr_number)
            if pr is not None and (pr.mergeable is not None or pr.mergeable_state):
                return pr.mergeable, pr.mergeable_state.strip().lower()
            ci_queue = self._pr_ci_statuses.get(pr_number)
            if ci_queue:
                head_ci = ci_queue[0]
                return head_ci.mergeable, head_ci.mergeable_state.strip().lower()
            return True, "clean"

    def set_pr_mergeability(
        self,
        pr_number: int,
        state: tuple[bool | None, str] | Sequence[tuple[bool | None, str]],
    ) -> None:
        with self._lock:
            if (
                isinstance(state, tuple)
                and len(state) == 2
                and (state[0] is None or isinstance(state[0], bool))
                and isinstance(state[1], str)
            ):
                entries: list[tuple[bool | None, str]] = [(state[0], state[1].strip().lower())]
            else:
                entries = []
                for item in state:
                    if not isinstance(item, tuple) or len(item) != 2:
                        raise ValueError(
                            f"Expected (mergeable, mergeable_state) tuple, got: {item!r}"
                        )
                    m_val, m_state = item
                    entries.append((m_val, str(m_state or "").strip().lower()))
            self._pr_mergeability[pr_number] = entries

    def get_pr_ci_status(self, pr_number: int) -> PRCIStatus:
        with self._lock:
            queue = self._pr_ci_statuses.get(pr_number)
            if not queue:
                return PRCIStatus(mergeable=True, mergeable_state="clean", state="none")
            if len(queue) > 1:
                return queue.pop(0).model_copy(deep=True)
            return queue[0].model_copy(deep=True)

    def set_pr_ci_status(
        self,
        pr_number: int,
        status: PRCIStatus | Sequence[PRCIStatus],
    ) -> None:
        with self._lock:
            if isinstance(status, PRCIStatus):
                self._pr_ci_statuses[pr_number] = [status.model_copy(deep=True)]
            else:
                self._pr_ci_statuses[pr_number] = [item.model_copy(deep=True) for item in status]

    def ensure_factory_labels(self) -> list[str]:
        return self.ensure_labels(default_vibefab_label_specs())

    def ensure_labels(self, specs: dict[str, tuple[str, str]]) -> list[str]:
        with self._lock:
            created: list[str] = []
            existing = {k.lower() for k in self.labels}
            for name, spec in specs.items():
                if name.lower() not in existing:
                    self.labels[name] = spec
                    existing.add(name.lower())
                    created.append(name)
            return created

    def list_pr_files(self, pr_number: int) -> list[str]:
        with self._lock:
            return list(self._pr_files.get(pr_number, []))

    def set_pr_files(self, pr_number: int, files: list[str]) -> None:
        with self._lock:
            self._pr_files[pr_number] = list(files)

    def ensure_milestone(self, title: str, description: str = "") -> int:
        del description
        with self._lock:
            key = title.strip().lower()
            if key not in self._milestones:
                self._milestones[key] = self._next_milestone_number
                self._next_milestone_number += 1
            return self._milestones[key]

    def link_sub_issue(self, parent_issue_number: int, child_issue_id: int) -> bool:
        with self._lock:
            bucket = self._sub_issues.setdefault(parent_issue_number, [])
            if child_issue_id not in bucket:
                bucket.append(child_issue_id)
            return True

    def create_file_pr(
        self,
        *,
        branch_name: str,
        base_branch: str,
        file_path: str,
        content: str,
        commit_message: str,
        pr_title: str,
        pr_body: str,
    ) -> PullRequestInfo:
        del content, commit_message
        with self._lock:
            pr = self.open_or_update_pr(
                head_branch=branch_name,
                base_branch=base_branch,
                title=pr_title,
                body=pr_body,
            )
            self._pr_files[pr.number] = [file_path]
            return pr
