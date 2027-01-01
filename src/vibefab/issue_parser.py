"""Hybrid parser for GitHub issue priority labels, dependencies, and acceptance criteria."""

from __future__ import annotations

import re
from typing import Any, Literal

import yaml

from vibefab.models import (
    GitHubIssue,
    IssueUATConfig,
    ParsedIssueMetadata,
    Priority,
)

_FACTORY_META_RE = re.compile(
    r"<!--\s*(?:vibefab|factory)-meta\s*\n(.*?)\n?\s*-->",
    re.DOTALL | re.IGNORECASE,
)
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
_DEPENDS_LINE_RE = re.compile(
    r"(?im)^[\t >*-]*(?:depends[ _-]?on|blocked[ _-]?by|dependencies)\s*:\s*(.+)$"
)
_UAT_LINE_RE = re.compile(
    r"(?im)^[\t >*-]*(?:merge|uat|review)[ _-]?(provider|agent|tier|model|effort|skill)\s*:\s*(.+)$"
)
_UAT_LABEL_RE = re.compile(
    r"^(?:merge|uat|review)[-:](provider|agent|tier|model|effort|skill)\s*:\s*(.+)$",
    re.IGNORECASE,
)
_VALID_TIERS = {"fast", "standard", "deep"}


def _clean_optional_tier(value: Any) -> Literal["fast", "standard", "deep"] | None:
    cleaned = _clean_optional_str(value)
    if not cleaned:
        return None
    low = cleaned.lower()
    if low == "fast":
        return "fast"
    if low == "standard":
        return "standard"
    if low == "deep":
        return "deep"
    return None
_ISSUE_REF_RE = re.compile(r"#(\d+)")
_AC_HEADING_RE = re.compile(r"(?im)^#{2,4}\s+acceptance\s+criteria\s*$")
_NEXT_HEADING_RE = re.compile(r"(?m)^#{1,4}\s+")
_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+(?:\[[ xX]\]\s+)?")


def _clean_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip().strip("`\"'")
    return text or None


def _extract_meta_block(body: str) -> dict[str, Any]:
    """Extract YAML dictionary from <!-- vibefab-meta ... -->, <!-- factory-meta ... -->, or YAML frontmatter."""
    for pattern in (_FACTORY_META_RE, _FRONTMATTER_RE):
        match = pattern.search(body)
        if not match:
            continue
        raw_yaml = match.group(1)
        # Quote unquoted `#12` items inside inline lists so YAML does not treat `#` as comment.
        sanitized = re.sub(r"(?<=[\s,\[])#(\d+)", r'"#\1"', raw_yaml)
        try:
            loaded = yaml.safe_load(sanitized)
        except yaml.YAMLError:
            continue
        if isinstance(loaded, dict):
            return loaded
    return {}


def _parse_depends_value(raw_value: Any) -> list[int]:
    deps: list[int] = []
    if isinstance(raw_value, int):
        deps.append(raw_value)
    elif isinstance(raw_value, str):
        for match in _ISSUE_REF_RE.findall(raw_value):
            deps.append(int(match))
        if not deps:
            for token in re.split(r"[\s,]+", raw_value.strip()):
                if token.isdigit():
                    deps.append(int(token))
    elif isinstance(raw_value, list):
        for item in raw_value:
            deps.extend(_parse_depends_value(item))
    return deps


def _extract_acceptance_criteria(body: str) -> list[str]:
    """Extract bulleted or checklist acceptance criteria under an Acceptance Criteria heading."""
    heading_match = _AC_HEADING_RE.search(body)
    if not heading_match:
        return []

    remainder = body[heading_match.end() :]
    next_heading = _NEXT_HEADING_RE.search(remainder)
    section = remainder[: next_heading.start()] if next_heading else remainder

    criteria: list[str] = []
    for raw_line in section.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if _BULLET_PREFIX_RE.match(stripped):
            cleaned = _BULLET_PREFIX_RE.sub("", stripped).strip()
            if cleaned:
                criteria.append(cleaned)
    return criteria


def _extract_uat_config(issue: GitHubIssue, meta: dict[str, Any]) -> IssueUATConfig:
    """Extract per-issue Merge gate overrides from markdown lines, meta block, and labels.

    Precedence (highest wins): GitHub labels > structured meta block > plain markdown lines.
    """
    provider: str | None = None
    tier: Literal["fast", "standard", "deep"] | None = None
    model: str | None = None
    effort: str | None = None
    skill: str | None = None

    # 1. Lowest precedence: plain markdown lines (`Merge Tier: deep`, `Merge Model: neon`, ...)
    for match in _UAT_LINE_RE.finditer(issue.body):
        field = match.group(1).lower()
        val = _clean_optional_str(match.group(2))
        if not val:
            continue
        if field in {"provider", "agent"}:
            provider = val
        elif field == "tier":
            tier = _clean_optional_tier(val) or tier
        elif field == "model":
            model = val
        elif field == "effort":
            effort = val
        elif field == "skill":
            skill = val

    # 2. Structured metadata block (`<!-- factory-meta ... -->` or YAML frontmatter)
    nested = meta.get("merge") or meta.get("merge_gate") or meta.get("uat") or meta.get("uat_agent") or meta.get("review")
    if isinstance(nested, dict):
        provider = _clean_optional_str(nested.get("provider") or nested.get("agent")) or provider
        tier = _clean_optional_tier(nested.get("tier")) or tier
        model = _clean_optional_str(nested.get("model")) or model
        effort = _clean_optional_str(nested.get("effort")) or effort
        skill = _clean_optional_str(nested.get("skill") or nested.get("skill_path")) or skill

    for key in (
        "merge_provider",
        "merge_agent",
        "uat_provider",
        "uat_agent",
        "review_provider",
        "review_agent",
    ):
        val = _clean_optional_str(meta.get(key))
        if val:
            provider = val
    for key in ("merge_tier", "uat_tier", "review_tier"):
        parsed_tier = _clean_optional_tier(meta.get(key))
        if parsed_tier:
            tier = parsed_tier
    for key in ("merge_model", "uat_model", "review_model"):
        val = _clean_optional_str(meta.get(key))
        if val:
            model = val
    for key in ("merge_effort", "uat_effort", "review_effort"):
        val = _clean_optional_str(meta.get(key))
        if val:
            effort = val
    for key in ("merge_skill", "merge_skill_path", "uat_skill", "uat_skill_path", "review_skill"):
        val = _clean_optional_str(meta.get(key))
        if val:
            skill = val

    # 3. Highest precedence: explicit GitHub labels (`merge-tier:deep`, `merge-model:neon`, ...)
    for label in issue.labels:
        m = _UAT_LABEL_RE.match(label.strip())
        if not m:
            continue
        field = m.group(1).lower()
        val = _clean_optional_str(m.group(2))
        if not val:
            continue
        if field in {"provider", "agent"}:
            provider = val
        elif field == "tier":
            tier = _clean_optional_tier(val) or tier
        elif field == "model":
            model = val
        elif field == "effort":
            effort = val
        elif field == "skill":
            skill = val

    return IssueUATConfig(
        provider=provider,
        tier=tier,
        model=model,
        effort=effort,
        skill=skill,
    )


_CONSUMED_META_KEYS = {
    "priority",
    "depends_on",
    "blocked_by",
    "merge",
    "merge_gate",
    "merge_provider",
    "merge_agent",
    "merge_tier",
    "merge_model",
    "merge_effort",
    "merge_skill",
    "merge_skill_path",
    "uat",
    "uat_agent",
    "review",
    "uat_provider",
    "review_provider",
    "review_agent",
    "uat_tier",
    "review_tier",
    "uat_model",
    "review_model",
    "uat_effort",
    "review_effort",
    "uat_skill",
    "uat_skill_path",
    "review_skill",
}


def parse_issue_metadata(issue: GitHubIssue) -> ParsedIssueMetadata:
    """Parse priority, depends_on, UAT overrides, and acceptance criteria from a GitHubIssue."""
    meta = _extract_meta_block(issue.body)

    # Priority: explicit GitHub label takes precedence, then metadata block, else P2.
    priority: Priority | None = None
    for label in issue.labels:
        parsed = Priority.from_label(label)
        if parsed is not None:
            priority = parsed if priority is None else min(priority, parsed)
    if priority is None and "priority" in meta:
        parsed = Priority.from_label(str(meta["priority"]))
        if parsed is not None:
            priority = parsed
    if priority is None:
        priority = Priority.P2

    # Dependencies: combine structured meta + plain markdown Depends on / Blocked by lines.
    dep_set: set[int] = set()
    if "depends_on" in meta:
        dep_set.update(_parse_depends_value(meta["depends_on"]))
    if "blocked_by" in meta:
        dep_set.update(_parse_depends_value(meta["blocked_by"]))

    for match in _DEPENDS_LINE_RE.finditer(issue.body):
        dep_set.update(_parse_depends_value(match.group(1)))

    dep_set.discard(issue.number)

    acceptance_criteria = _extract_acceptance_criteria(issue.body)
    uat_config = _extract_uat_config(issue, meta)
    extra = {k: v for k, v in meta.items() if k not in _CONSUMED_META_KEYS}

    return ParsedIssueMetadata(
        priority=priority,
        depends_on=sorted(dep_set),
        acceptance_criteria=acceptance_criteria,
        uat=uat_config,
        extra=extra,
    )


def slugify_branch_title(title: str, max_length: int = 36) -> str:
    """Turn an issue title into a clean git branch slug."""
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    slug = slug[:max_length].rstrip("-")
    return slug or "task"


def branch_name_for_issue(issue_number: int, title: str) -> str:
    """Return canonical VibeFab branch name for an issue."""
    return f"vibefab/issue-{issue_number}-{slugify_branch_title(title)}"
