"""Domain models and JSON contract schema for external UAT / acceptance review."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from vibefab.config import TargetRepoConfig
from vibefab.models import (
    GitHubIssue,
    ParsedIssueMetadata,
    PullRequestInfo,
    TokenUsage,
)

UAT_CONTRACT_VERSION = "1.0"
UAT_COMMENT_MARKER = "<!-- vibefab-uat -->"
LEGACY_UAT_COMMENT_MARKER = "<!-- software-factory-uat -->"
UAT_REJECTION_MARKER = "<!-- vibefab-uat:request_changes -->"
LEGACY_UAT_REJECTION_MARKER = "<!-- software-factory-uat:request_changes -->"
UAT_REJECTION_MARKERS = (UAT_REJECTION_MARKER, LEGACY_UAT_REJECTION_MARKER)
UAT_APPROVAL_MARKER = "<!-- vibefab-uat:approve -->"
LEGACY_UAT_APPROVAL_MARKER = "<!-- software-factory-uat:approve -->"


class UATProviderError(RuntimeError):
    """Raised when an external UAT CLI provider fails to execute or return a valid verdict."""


class UATCriterionCheck(BaseModel):
    """Per-acceptance-criterion verification result from the external UAT agent."""

    criterion: str
    passed: bool
    evidence: str = ""


class UATFinding(BaseModel):
    """Concrete defect or concern identified during external UAT."""

    severity: Literal["critical", "major", "minor"] = "major"
    file: str = ""
    line: int | None = None
    message: str = ""
    suggestion: str = ""


class ExternalUATVerdict(BaseModel):
    """Strict machine-readable UAT acceptance contract returned by any UAT skill/provider."""

    decision: Literal["approve", "request_changes"]
    summary: str = ""
    feedback: str = ""
    criteria_results: list[UATCriterionCheck] = Field(default_factory=list)
    findings: list[UATFinding] = Field(default_factory=list)
    checks_run: list[str] = Field(default_factory=list)
    confidence: Literal["high", "medium", "low"] | None = None


def uat_verdict_json_schema() -> dict[str, Any]:
    """Return a clean JSON Schema matching `ExternalUATVerdict` for CLI `--json-schema`."""
    return {
        "type": "object",
        "additionalProperties": False,
        "required": ["decision", "summary", "feedback", "criteria_results", "findings"],
        "properties": {
            "decision": {
                "type": "string",
                "enum": ["approve", "request_changes"],
                "description": (
                    "Use 'approve' ONLY when every acceptance criterion passes, verification "
                    "checks succeed, and the PR is safe to merge. Otherwise use 'request_changes'."
                ),
            },
            "summary": {
                "type": "string",
                "description": "Concise executive summary of the UAT review verdict.",
            },
            "feedback": {
                "type": "string",
                "description": (
                    "Actionable Markdown feedback for VibeFab when decision is "
                    "'request_changes' (empty string when approved)."
                ),
            },
            "criteria_results": {
                "type": "array",
                "description": "Criterion-by-criterion evaluation against the issue Acceptance Criteria.",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["criterion", "passed", "evidence"],
                    "properties": {
                        "criterion": {"type": "string"},
                        "passed": {"type": "boolean"},
                        "evidence": {"type": "string"},
                    },
                },
            },
            "findings": {
                "type": "array",
                "description": "Concrete defects or risks found in the PR.",
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["severity", "file", "message", "suggestion"],
                    "properties": {
                        "severity": {"type": "string", "enum": ["critical", "major", "minor"]},
                        "file": {"type": "string"},
                        "line": {"type": ["integer", "null"]},
                        "message": {"type": "string"},
                        "suggestion": {"type": "string"},
                    },
                },
            },
            "checks_run": {
                "type": "array",
                "items": {"type": "string"},
                "description": "Commands or verification checks executed during UAT.",
            },
            "confidence": {
                "type": ["string", "null"],
                "enum": ["high", "medium", "low", None],
            },
        },
    }


class ResolvedUATSkill(BaseModel):
    """A UAT skill discovered via configuration or repository convention."""

    name: str
    path: str | None = None
    source: Literal["cli", "issue", "repo_config", "factory_config", "convention", "global"]
    description: str = ""
    instructions: str = ""
    bundled_files: list[str] = Field(default_factory=list)


class ResolvedUATSettings(BaseModel):
    """Effective external UAT settings resolved from CLI, issue, repo, factory, and defaults."""

    enabled: bool = False
    provider: str = "antigravity"
    model: str = "gemini-4-neon"
    effort: str = "high"
    skill: ResolvedUATSkill | None = None
    auto_merge: bool = True
    merge_method: Literal["squash", "merge", "rebase"] = "squash"
    delete_branch_on_merge: bool = True
    require_skill: bool = False
    timeout_seconds: int = 900
    max_uat_rounds: int = 3
    convergence_bonus_rounds: int = 3
    on_provider_error: Literal[
        "leave_ready_for_merge", "leave_ready_for_uat", "needs_human"
    ] = "leave_ready_for_merge"
    sources: dict[str, str] = Field(default_factory=dict)


class ExternalUATRequest(BaseModel):
    """Full context passed to an `ExternalUATProvider` implementation."""

    repo_name: str
    worktree_path: Path
    issue: GitHubIssue
    metadata: ParsedIssueMetadata
    pr: PullRequestInfo
    diff_text: str = ""
    changed_files: list[str] = Field(default_factory=list)
    target_config: TargetRepoConfig = Field(default_factory=TargetRepoConfig)
    settings: ResolvedUATSettings
    prompt: str = ""
    json_schema: dict[str, Any] = Field(default_factory=uat_verdict_json_schema)


class ExternalUATRunResult(BaseModel):
    """Captured execution result from an external UAT CLI provider."""

    verdict: ExternalUATVerdict
    provider: str
    model: str
    effort: str
    skill_name: str = ""
    skill_path: str | None = None
    command: list[str] = Field(default_factory=list)
    exit_code: int = 0
    duration_seconds: float = 0.0
    conversation_id: str = ""
    raw_stdout: str = ""
    raw_stderr: str = ""
    usage: TokenUsage = Field(default_factory=TokenUsage)
    metadata: dict[str, Any] = Field(default_factory=dict)
