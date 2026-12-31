"""Structured contracts, settings, and execution results for extensible automated issue rescoping."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from vibefab.models import (
    GitHubIssue,
    ParsedIssueMetadata,
    StatusLabel,
    TokenUsage,
)

RESCOPE_COMMENT_MARKER = "<!-- vibefab-rescope -->"
LEGACY_RESCOPE_COMMENT_MARKER = "<!-- software-factory-rescope -->"
PARENT_ACCEPT_COMMENT_MARKER = "<!-- vibefab-parent-acceptance -->"


class RescopeProviderError(RuntimeError):
    """Raised when an external rescoping provider fails or returns invalid output."""


class RescopedChildIssue(BaseModel):
    """A single right-sized, atomic child issue emitted by a rescoping provider."""

    key: str = Field(
        description="Short local identifier (e.g. '10a', 'secret-buffer') for intra-split depends_on_keys."
    )
    title: str
    summary: str = ""
    acceptance_criteria: list[str] = Field(default_factory=list)
    technical_notes: list[str] = Field(default_factory=list)
    out_of_scope: list[str] = Field(default_factory=list)
    depends_on_keys: list[str] = Field(default_factory=list)
    depends_on_issues: list[int] = Field(default_factory=list)
    priority: Literal["P0", "P1", "P2", "P3"] | None = None
    extra_labels: list[str] = Field(default_factory=list)


class RescopePlan(BaseModel):
    """Structured decomposition contract (v1.0) returned by any RescopeProvider."""

    decision: Literal["split", "keep_as_is"] = "split"
    rationale: str = ""
    children: list[RescopedChildIssue] = Field(default_factory=list)
    terminal_keys: list[str] = Field(
        default_factory=list,
        description="Child keys that downstream issues (previously depending on the parent) should now depend on. "
        "When omitted, defaults to all leaf/sink children in the split DAG.",
    )
    confidence: Literal["low", "medium", "high"] = "high"


@dataclass
class ResolvedRescopeSkill:
    """Resolved issue-planner / rescoper skill instructions discovered for a repo."""

    name: str
    source: str
    path: str | None = None
    instructions: str = ""


@dataclass
class ResolvedRescopeSettings:
    """Effective provider, model, effort, and skill settings for a rescope invocation."""

    provider: str
    model: str
    effort: str
    skill: ResolvedRescopeSkill | None = None
    auto_apply: bool = True
    timeout_seconds: int = 600
    max_child_issues: int = 8
    on_provider_error: Literal["leave_needs_rescope", "needs_human"] = "leave_needs_rescope"
    provider_options: dict[str, Any] = field(default_factory=dict)


@dataclass
class RescopeRequest:
    """All context passed to a `RescopeProvider.run_rescope()` implementation."""

    repo_name: str
    worktree_path: Path
    issue: GitHubIssue
    metadata: ParsedIssueMetadata
    scope_issues: list[str]
    suggested_splits: list[str]
    prompt: str
    settings: ResolvedRescopeSettings
    json_schema: dict[str, Any] = field(default_factory=RescopePlan.model_json_schema)


@dataclass
class RescopeRunResult:
    """Raw output + validated plan returned by a `RescopeProvider`."""

    provider: str
    model: str
    effort: str
    plan: RescopePlan
    usage: TokenUsage = field(default_factory=TokenUsage)
    duration_seconds: float = 0.0
    command: list[str] = field(default_factory=list)
    raw_stdout: str = ""
    raw_stderr: str = ""
    skill_used: str = ""


@dataclass
class RescopeExecutionOutcome:
    """Outcome of running `execute_rescope` including created child issues and rewired dependents."""

    executed: bool
    decision: str  # "split_applied" | "split_proposed" | "keep_as_is" | "error" | "skipped"
    final_status: StatusLabel
    reason: str
    created_issues: list[GitHubIssue] = field(default_factory=list)
    linked_sub_issues: list[int] = field(default_factory=list)
    rewired_dependents: list[int] = field(default_factory=list)
    result: RescopeRunResult | None = None
    settings: ResolvedRescopeSettings | None = None


class ParentAcceptanceGap(BaseModel):
    """Concrete missing parent acceptance criterion or cross-sub-issue integration gap."""

    title: str = Field(..., min_length=1)
    severity: Literal["critical", "high", "medium"] = "high"
    summary: str = Field(..., min_length=1)
    acceptance_criteria: list[str] = Field(default_factory=list)
    files: list[str] = Field(default_factory=list)


class ParentAcceptanceVerdict(BaseModel):
    """Structured read-only Frontier verdict verifying a `status:tracking` parent before closing."""

    decision: Literal["approve", "needs_followup"]
    summary: str = Field(..., min_length=1)
    verified_criteria: list[str] = Field(default_factory=list)
    gaps: list[ParentAcceptanceGap] = Field(default_factory=list)
    confidence: Literal["low", "medium", "high"] = "high"


@dataclass
class ParentAcceptanceOutcome:
    """Outcome of running parent-level acceptance & integration verification."""

    parent_number: int
    status: Literal[
        "approved_and_closed",
        "followup_created",
        "escalated_needs_human",
        "skipped",
    ]
    summary: str = ""
    followup_issues: list[GitHubIssue] = field(default_factory=list)
    verdict: ParentAcceptanceVerdict | None = None
    usage: TokenUsage = field(default_factory=TokenUsage)
    model_label: str = ""
