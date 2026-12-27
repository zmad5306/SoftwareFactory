"""Hybrid parser for GitHub issue priority labels, dependencies, and acceptance criteria."""

from __future__ import annotations

import re
from typing import Any

import yaml

from software_factory.models import GitHubIssue, ParsedIssueMetadata, Priority

_FACTORY_META_RE = re.compile(
    r"<!--\s*factory-meta\s*\n(.*?)\n?\s*-->",
    re.DOTALL | re.IGNORECASE,
)
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
_DEPENDS_LINE_RE = re.compile(
    r"(?im)^[\t >*-]*(?:depends[ _-]?on|blocked[ _-]?by|dependencies)\s*:\s*(.+)$"
)
_ISSUE_REF_RE = re.compile(r"#(\d+)")
_AC_HEADING_RE = re.compile(r"(?im)^#{2,4}\s+acceptance\s+criteria\s*$")
_NEXT_HEADING_RE = re.compile(r"(?m)^#{1,4}\s+")
_BULLET_PREFIX_RE = re.compile(r"^\s*(?:[-*+]|\d+\.)\s+(?:\[[ xX]\]\s+)?")


def _extract_meta_block(body: str) -> dict[str, Any]:
    """Extract YAML dictionary from <!-- factory-meta ... --> or YAML frontmatter."""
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


def parse_issue_metadata(issue: GitHubIssue) -> ParsedIssueMetadata:
    """Parse priority, depends_on, and acceptance criteria from a GitHubIssue."""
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
    extra = {k: v for k, v in meta.items() if k not in {"priority", "depends_on", "blocked_by"}}

    return ParsedIssueMetadata(
        priority=priority,
        depends_on=sorted(dep_set),
        acceptance_criteria=acceptance_criteria,
        extra=extra,
    )


def slugify_branch_title(title: str, max_length: int = 36) -> str:
    """Turn an issue title into a clean git branch slug."""
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    slug = slug[:max_length].rstrip("-")
    return slug or "task"


def branch_name_for_issue(issue_number: int, title: str) -> str:
    """Return canonical SoftwareFactory branch name for an issue."""
    return f"factory/issue-{issue_number}-{slugify_branch_title(title)}"
