"""Configuration schemas and target-repository stack auto-detection."""

from __future__ import annotations

import copy
import json
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from vibefab.models import RoleName

if TYPE_CHECKING:
    from vibefab.models import ParsedIssueMetadata

logger = logging.getLogger(__name__)

DEFAULT_UAT_PROVIDER = "antigravity"
DEFAULT_UAT_MODEL = "gemini-4-neon"
DEFAULT_UAT_EFFORT = "high"
DEFAULT_CLAUDE_MODEL = "opus"
DEFAULT_CODEX_MODEL = "default"

_PROVIDER_ALIAS_TO_CANONICAL: dict[str, str] = {
    "antigravity": "antigravity",
    "agy": "antigravity",
    "gemini-agy": "antigravity",
    "antigravity-cli": "antigravity",
    "gemini-antigravity": "antigravity",
    "claude": "claude",
    "claude-code": "claude",
    "claude-cli": "claude",
    "codex": "codex",
    "codex-cli": "codex",
    "openai-codex": "codex",
    "command": "command",
    "custom": "command",
    "cli": "command",
    "shell": "command",
    "gemini-cli": "command",
    "mock": "mock",
    "demo": "mock",
    "fake": "mock",
    "dry-run": "mock",
}


def canonical_provider_name(provider: str) -> str:
    """Resolve known frontier CLI provider aliases to their canonical config key."""
    key = (provider or "").strip().lower()
    return _PROVIDER_ALIAS_TO_CANONICAL.get(key, key)


def default_model_for_provider(provider: str) -> str:
    """Return the built-in default model string for a given CLI provider name or alias."""
    canonical = canonical_provider_name(provider)
    if canonical == "claude":
        return DEFAULT_CLAUDE_MODEL
    if canonical == "codex":
        return DEFAULT_CODEX_MODEL
    if canonical == "command":
        return "default"
    return DEFAULT_UAT_MODEL


def _apply_provider_default_model(data: dict[str, Any]) -> dict[str, Any]:
    """Default `model` to the chosen provider's built-in default when omitted."""
    provider = data.get("provider")
    raw_model = data.get("model")
    if provider and (raw_model is None or not str(raw_model).strip()):
        data["model"] = default_model_for_provider(str(provider))
    return data


class RoleModelConfig(BaseModel):
    """Per-phase LiteLLM model settings for a local AI server (or any OpenAI-compatible host)."""

    model: str = "openai/local-model"
    api_base: str | None = "http://localhost:11434/v1"
    api_key_env: str | None = "LOCAL_AI_API_KEY"
    temperature: float | None = 0.1
    max_tokens: int = 4096
    max_tool_steps: int = 12
    request_timeout_seconds: int = 300
    reasoning_effort: str | None = None
    # Optional reasoning_effort override used by Build phase on fresh-context retries / rework
    # cycles. Leave unset (None) to keep `reasoning_effort` unchanged across retries.
    retry_reasoning_effort: str | None = None
    # Optional per-role prompt-token threshold at which older tool outputs are compacted.
    context_compaction_tokens: int | None = Field(default=None, ge=1000)
    extra_body: dict[str, Any] = Field(default_factory=dict)


class ModelProfile(BaseModel):
    """A named model profile (e.g., `local` or `local-split`)."""

    default: RoleModelConfig = Field(default_factory=RoleModelConfig)
    roles: dict[RoleName, dict[str, Any]] = Field(default_factory=dict)

    @field_validator("roles", mode="before")
    @classmethod
    def _normalize_role_keys(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        normalized: dict[RoleName, dict[str, Any]] = {}
        for raw_key, cfg in value.items():
            key = RoleName.normalize(raw_key)
            normalized[key] = cfg
        return normalized

    def resolve_role(self, role: RoleName | str) -> RoleModelConfig:
        """Merge profile defaults with any per-phase overrides."""
        canonical = RoleName.normalize(role)
        base_data = self.default.model_dump()
        override = self.roles.get(canonical, {})
        merged_extra = dict(base_data.get("extra_body") or {})
        if isinstance(override.get("extra_body"), dict):
            merged_extra.update(override["extra_body"])
        base_data.update({k: v for k, v in override.items() if v is not None})
        base_data["extra_body"] = merged_extra
        return RoleModelConfig(**base_data)


def _default_fail_on_silent_skip_patterns() -> list[str]:
    return [
        r"valgrind not found",
        r"skipping.*missing",
        r"command not found.*skip",
        r"SKIPPED \(missing tool\)",
        r"not found[,;:\s-]+skipping",
        r"not installed[,;:\s-]+skipping",
        r"skipping\b.*\bnot (?:found|installed|available)",
    ]


def _validate_regex_patterns(patterns: list[str]) -> list[str]:
    cleaned: list[str] = []
    for raw in patterns:
        pattern = raw.strip()
        if not pattern:
            continue
        try:
            re.compile(pattern, re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"Invalid silent-skip regex pattern '{pattern}': {exc}") from exc
        cleaned.append(pattern)
    return cleaned


class GuardrailsConfig(BaseModel):
    """Execution, cost, wall-clock, progress/stagnation, and verification hygiene limits."""

    max_stagnant_cycles: int = 3
    max_consecutive_same_local_failures: int = 2
    # Hard safety ceiling on fresh-context Build retries for a single build step (0 = unlimited).
    max_build_retries_per_step: int = Field(default=4, ge=0)
    # Stop burning remaining local retries on a step once N consecutive retries yield the exact
    # same verification score with zero progress (0 = disabled).
    max_plateau_retries_per_step: int = Field(default=3, ge=0)
    # Run the repo's formatter (explicit `commands.format` or inferred from check-only `lint`)
    # automatically during Build right before `lint` so local models never burn retries on formatting.
    auto_format_before_lint: bool = True
    # Optional hard safety ceiling on total rework cycles (0 = unbounded; rely on
    # progress/stagnation detection + wall-clock + token/cost caps).
    max_rework_cycles: int = 0
    # Wall-clock cap per issue run in seconds (default 45 minutes; 0 = unlimited).
    max_wall_time_seconds: int = 2700
    # Uncached token cap across all phases + rework cycles (0 = unlimited).
    max_tokens_per_issue: int = 1_000_000
    # Additional uncached token budget per extra BuildStep on multi-step human stories (0 disables scaling).
    tokens_per_additional_build_step: int = Field(default=600_000, ge=0)
    # Hard safety ceiling for step-scaled uncached token budget (0 = no extra ceiling).
    max_scaled_tokens_per_issue: int = Field(default=5_000_000, ge=0)
    max_cost_usd_per_issue: float = 2.50
    command_timeout_seconds: int = 120
    # When escalating to status:needs-human, save the worktree diff artifact and
    # checkpoint uncommitted edits on the local branch before removing the worktree dir.
    preserve_wip_on_escalation: bool = True
    # Push passing multi-step Build checkpoints, Frontier unblock checkpoints, and escalation WIP
    # commits to the issue's remote feature branch (`origin/vibefab/issue-N-...`) so work survives
    # reboots/host wipes and is visible on GitHub. Publish squashes and force-with-lease pushes cleanly.
    push_checkpoints_to_remote: bool = True
    # Enforce Plan's files_to_modify (+ same-crate tests) as a hard write allowlist during Build.
    enforce_plan_file_allowlist: bool = True
    # Default prompt-token threshold at which older tool results are compacted in local loops.
    default_context_compaction_tokens: int = Field(default=48_000, ge=1000)
    # Fail-closed verification hygiene & slow-test guardrails.
    max_single_test_seconds: float = Field(default=15.0, ge=0.0)
    fail_on_silent_skip_patterns: list[str] = Field(
        default_factory=_default_fail_on_silent_skip_patterns
    )
    strict_verification_hygiene: bool = False
    # Skip redundant QA LLM pass when deterministic test/lint/integrity checks all pass cleanly
    # with zero hygiene warnings (coverage & ACs are still verified in Review and Accept).
    skip_qa_llm_when_deterministic_passes: bool = True
    # Stop running remaining specialist reviewers (e.g., security_review) in the same cycle
    # once an earlier reviewer (e.g., code_review) has already rejected the diff.
    short_circuit_reviewers_on_reject: bool = True
    # Maximum seconds to wait for in-flight turns/commands to park and checkpoint on SIGTERM
    # before suspending/stopping (keep below systemd TimeoutStopSec, typically 90s).
    graceful_shutdown_timeout_seconds: int = Field(default=60, ge=1, le=600)

    @field_validator("fail_on_silent_skip_patterns")
    @classmethod
    def _check_silent_skip_patterns(cls, value: list[str]) -> list[str]:
        return _validate_regex_patterns(value)

    def effective_max_tokens_for_steps(self, build_step_count: int) -> int:
        """Compute effective uncached token cap for an issue with `build_step_count` Build steps."""
        base = self.max_tokens_per_issue
        if base <= 0:
            return 0
        if build_step_count < 2 or self.tokens_per_additional_build_step <= 0:
            return base
        scaled = base + (build_step_count - 1) * self.tokens_per_additional_build_step
        if self.max_scaled_tokens_per_issue > 0:
            return min(self.max_scaled_tokens_per_issue, scaled)
        return scaled


def _default_uat_providers(*, read_only: bool = False) -> dict[str, dict[str, Any]]:
    return {
        "antigravity": {
            "binary": "agy",
            "mode": "auto",
            "dangerously_skip_permissions": False,
            "sandbox": False,
            "extra_args": [],
        },
        "claude": {
            "binary": "claude",
            "permission_mode": "",
            "allowed_tools": [],
            "disallowed_tools": [],
            "dangerously_skip_permissions": False,
            "max_turns": 0,
            "max_budget_usd": None,
            "bare": False,
            "extra_args": [],
        },
        "codex": {
            "binary": "codex",
            "sandbox": "read-only" if read_only else "workspace-write",
            "approval_policy": "",
            "dangerously_bypass_approvals_and_sandbox": False,
            "skip_git_repo_check": False,
            "ephemeral": False,
            "extra_args": [],
        },
    }


def _default_rescope_providers() -> dict[str, dict[str, Any]]:
    return _default_uat_providers(read_only=True)


def _merge_provider_options(
    defaults_map: dict[str, dict[str, Any]],
    configured_map: dict[str, dict[str, Any]],
    provider_name: str,
) -> dict[str, Any]:
    key = provider_name.strip().lower()
    canonical = canonical_provider_name(key)
    defaults = defaults_map.get(canonical, defaults_map.get(key, {}))
    configured = (
        configured_map.get(provider_name)
        or configured_map.get(key)
        or configured_map.get(canonical)
        or {}
    )
    return {**defaults, **configured}


class RescopeConfig(BaseModel):
    """Configuration for automated rescoping/decomposition of oversized issues via a CLI agent."""

    enabled: bool = False
    provider: str = DEFAULT_UAT_PROVIDER
    model: str = DEFAULT_UAT_MODEL
    effort: str = DEFAULT_UAT_EFFORT
    skill: str | None = None
    auto_apply: bool = True
    run_inline: bool = True
    run_in_daemon: bool = True
    timeout_seconds: int = 600
    max_child_issues: int = 8
    # Automatic Plan-phase scope tripwire: if an initial (non-rework) Plan requires modifying
    # more than this many files, route straight to Rescope before burning Build tokens (0 = off).
    plan_max_files: int = 8
    on_provider_error: Literal["leave_needs_rescope", "needs_human"] = "leave_needs_rescope"
    # Mandatory Frontier parent-level acceptance & integration verification before auto-closing
    # an open `status:tracking` parent issue once all linked sub-issues complete.
    verify_parent_on_complete: bool = True
    parent_verify_tier: Literal["fast", "standard", "deep"] = "standard"
    parent_verify_max_rounds: int = Field(default=2, ge=1, le=5)
    parent_verify_max_followup_issues: int = Field(default=2, ge=1, le=4)
    parent_verify_timeout_seconds: int = Field(default=600, ge=30, le=3600)
    providers: dict[str, dict[str, Any]] = Field(default_factory=_default_rescope_providers)

    @model_validator(mode="before")
    @classmethod
    def _default_model_for_provider(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        return _apply_provider_default_model(dict(value))

    def provider_options(self, provider_name: str) -> dict[str, Any]:
        """Return provider-specific config merged with built-in defaults if applicable."""
        return _merge_provider_options(_default_rescope_providers(), self.providers, provider_name)


class FallbackConfig(BaseModel):
    """Optional stronger-model/CLI fallback unblock pass before escalating to `status:needs-human`."""

    enabled: bool = False
    provider: str = DEFAULT_UAT_PROVIDER
    model: str = DEFAULT_UAT_MODEL
    effort: str = DEFAULT_UAT_EFFORT
    # Trigger fallback unblock after this many consecutive failed local Build retries (0 = only on
    # stagnation/rework escalation).
    trigger_after_build_retries: int = 3
    max_attempts_per_issue: int = 1
    timeout_seconds: int = 900
    providers: dict[str, dict[str, Any]] = Field(default_factory=_default_uat_providers)

    @model_validator(mode="before")
    @classmethod
    def _default_model_for_provider(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        return _apply_provider_default_model(dict(value))

    def provider_options(self, provider_name: str) -> dict[str, Any]:
        """Return provider-specific config merged with built-in defaults if applicable."""
        return _merge_provider_options(_default_uat_providers(), self.providers, provider_name)


class SelfHealConfig(BaseModel):
    """Bounded self-assessment & self-healing policy before escalating to `status:needs-human`."""

    enabled: bool = True
    # Hard per-issue cap on autonomous self-heal attempts (guarantees zero infinite stagnation).
    max_heals_per_issue: int = Field(default=1, ge=0, le=3)
    # Allow 1 bounded Frontier assist recovery pass (respects router.max_frontier_builds_per_day).
    allow_frontier_assist_recovery: bool = True
    # Grant +1 final recovery Merge round when Frontier assist recovers a max_uat_rounds failure.
    allow_extra_merge_recovery_round: bool = True
    # Clear cached plan and re-plan cleanly once when Build stalls on a plan/allowlist mismatch.
    auto_invalidate_plan_cache: bool = True


class BlockResolverConfig(BaseModel):
    """Configuration for Frontier-powered diagnosis and automated resolution of blocked / needs-human issues."""

    enabled: bool = True
    provider: str = DEFAULT_UAT_PROVIDER
    model: str = DEFAULT_UAT_MODEL
    effort: str = DEFAULT_UAT_EFFORT
    # Optional daemon auto-resolution for `status:blocked` / `status:needs-human` issues (off by default).
    run_in_daemon: bool = False
    # Hard per-issue cap for daemon auto-resolution attempts (tracked via durable marker comment).
    max_attempts_per_issue: int = Field(default=1, ge=1, le=5)
    # Bounded 24-hour cap on daemon auto-resolutions (0 = unlimited).
    max_daily_resolutions: int = Field(default=5, ge=0, le=100)
    timeout_seconds: int = Field(default=900, ge=60, le=3600)
    max_prerequisite_issues: int = Field(default=3, ge=0, le=8)
    allow_code_fix: bool = True
    allow_protected_paths: bool = False
    allow_issue_updates: bool = True
    allow_create_prerequisites: bool = True
    allow_close_already_done: bool = True
    providers: dict[str, dict[str, Any]] = Field(default_factory=_default_uat_providers)

    @model_validator(mode="before")
    @classmethod
    def _default_model_for_provider(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        return _apply_provider_default_model(dict(value))

    def provider_options(self, provider_name: str) -> dict[str, Any]:
        """Return provider-specific config merged with built-in defaults if applicable."""
        return _merge_provider_options(_default_uat_providers(), self.providers, provider_name)



def _default_adversarial_risk_surfaces() -> list[str]:
    return ["crypto", "auth", "keystore", "protocol", "session", "concurrency"]


class AdversarialSecurityConfig(BaseModel):
    """Configuration for risk-tiered Frontier Adversarial Security Review."""

    enabled: bool = True
    provider: str = DEFAULT_UAT_PROVIDER
    model: str = DEFAULT_UAT_MODEL
    effort: str = DEFAULT_UAT_EFFORT
    timeout_seconds: int = 600
    providers: dict[str, dict[str, Any]] = Field(default_factory=_default_rescope_providers)
    trigger_on_protected_paths: bool = True
    trigger_on_risk_surfaces: list[str] = Field(
        default_factory=_default_adversarial_risk_surfaces
    )
    on_provider_error: Literal["fallback_local", "needs_human"] = "fallback_local"

    @model_validator(mode="before")
    @classmethod
    def _default_model_for_provider(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        return _apply_provider_default_model(dict(value))

    def provider_options(self, provider_name: str) -> dict[str, Any]:
        """Return provider-specific config merged with built-in read-only defaults."""
        return _merge_provider_options(_default_rescope_providers(), self.providers, provider_name)


class ExternalUATConfig(BaseModel):
    """Configuration for the automated Merge gate (external acceptance review via a CLI agent)."""

    enabled: bool = False
    provider: str = DEFAULT_UAT_PROVIDER
    model: str = DEFAULT_UAT_MODEL
    effort: str = DEFAULT_UAT_EFFORT
    skill: str | None = None
    run_inline: bool = True
    run_in_daemon: bool = True
    auto_merge: bool = True
    merge_method: Literal["squash", "merge", "rebase"] = "squash"
    delete_branch_on_merge: bool = True
    require_skill: bool = False
    timeout_seconds: int = 900
    max_uat_rounds: int = 3
    # Extra Merge rework rounds automatically granted when findings strictly shrink
    # round-over-round (e.g. 7 -> 5 -> 1), capped strictly by this safety ceiling.
    convergence_bonus_rounds: int = Field(default=3, ge=0, le=10)
    on_provider_error: Literal[
        "leave_ready_for_merge", "leave_ready_for_uat", "needs_human"
    ] = "leave_ready_for_merge"
    providers: dict[str, dict[str, Any]] = Field(default_factory=_default_uat_providers)

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        data = dict(value)
        if "max_merge_rounds" in data and "max_uat_rounds" not in data:
            data["max_uat_rounds"] = data.pop("max_merge_rounds")
        return _apply_provider_default_model(data)

    def provider_options(self, provider_name: str) -> dict[str, Any]:
        """Return provider-specific config merged with built-in defaults if applicable."""
        return _merge_provider_options(_default_uat_providers(), self.providers, provider_name)


class SkillsConfig(BaseModel):
    """Configuration for the Phase Skill Interface gate and Frontier-powered repo onboarding."""

    gate_mode: Literal["auto_onboard", "warn", "strict"] = "warn"
    onboard_provider: str = DEFAULT_UAT_PROVIDER
    onboard_tier: Literal["fast", "standard", "deep"] = "standard"
    onboard_model: str = ""
    onboard_effort: str = ""
    onboard_timeout_seconds: int = 600
    auto_onboard_open_pr: bool = True
    providers: dict[str, dict[str, Any]] = Field(default_factory=_default_rescope_providers)

    def provider_options(self, provider_name: str) -> dict[str, Any]:
        """Return provider-specific config merged with built-in read-only defaults."""
        return _merge_provider_options(_default_rescope_providers(), self.providers, provider_name)



def _default_refinement_providers() -> dict[str, dict[str, Any]]:
    return {
        "antigravity": {
            "binary": "agy",
            "mode": "auto",
            "stream_json": True,
            "resume_sessions": True,
            "dangerously_skip_permissions": False,
            "sandbox": False,
            "extra_args": [],
        },
        "claude": {
            "binary": "claude",
            "permission_mode": "",
            "stream_json": True,
            "resume_sessions": True,
            "allowed_tools": [],
            "disallowed_tools": [],
            "dangerously_skip_permissions": False,
            "max_turns": 0,
            "max_budget_usd": None,
            "bare": False,
            "extra_args": [],
        },
        "codex": {
            "binary": "codex",
            "sandbox": "read-only",
            "approval_policy": "",
            "stream_json": True,
            "resume_sessions": True,
            "dangerously_bypass_approvals_and_sandbox": False,
            "skip_git_repo_check": False,
            "ephemeral": False,
            "extra_args": [],
        },
    }


RefinementGroundingMode = Literal["deterministic", "local", "frontier"]
RefinementDepth = Literal["auto", "fast", "guided", "full"]
FrontierTier = Literal["fast", "standard", "deep"]
AuditSeverityLevel = Literal["critical", "high", "medium", "low"]

_FRONTIER_TIER_DEFAULTS: dict[str, dict[str, tuple[str, str]]] = {
    "antigravity": {
        "fast": ("gemini-4-hydrogen", "medium"),
        "standard": ("gemini-4-neon", "medium"),
    },
    "claude": {
        "fast": ("sonnet", "low"),
        "standard": ("sonnet", "medium"),
    },
    "codex": {
        "fast": ("default", "low"),
        "standard": ("default", "medium"),
    },
    "mock": {
        "fast": ("mock-frontier", "low"),
        "standard": ("mock-frontier", "medium"),
    },
}


class RefinementConfig(BaseModel):
    """Configuration for Backlog Intake (Quick Draft & Guided Spec / Grill Me)."""

    enabled: bool = True
    provider: str = DEFAULT_UAT_PROVIDER
    model: str = DEFAULT_UAT_MODEL
    effort: str = DEFAULT_UAT_EFFORT
    grounding_mode: RefinementGroundingMode = "deterministic"
    refinement_depth: RefinementDepth = "fast"
    require_cold_dor_audit: bool = False
    enable_legacy_dor_audit: bool = False
    fast_model: str | None = None
    fast_effort: str | None = None
    standard_model: str | None = None
    standard_effort: str | None = None
    auditor_model: str | None = None
    auditor_effort: str | None = None
    skill: str | None = None
    timeout_seconds: int = 600
    default_queue_label: Literal["status:ready", "status:backlog"] = "status:ready"
    adr_default_mode: Literal["adr_pr_first", "inline_with_stories"] = "adr_pr_first"
    link_github_sub_issues: bool = True
    max_stories_per_epic: int = 12
    providers: dict[str, dict[str, Any]] = Field(default_factory=_default_refinement_providers)

    @model_validator(mode="before")
    @classmethod
    def _default_model_for_provider(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        return _apply_provider_default_model(dict(value))

    def provider_options(self, provider_name: str) -> dict[str, Any]:
        """Return provider-specific config merged with built-in defaults if applicable."""
        return _merge_provider_options(_default_refinement_providers(), self.providers, provider_name)

    def resolve_frontier_tier(
        self,
        provider_name: str,
        tier: FrontierTier,
    ) -> tuple[str, str]:
        """Resolve `(model, effort)` for a Frontier tier (`fast`, `standard`, `deep`)."""
        canonical = canonical_provider_name(provider_name or self.provider)
        if tier == "deep":
            base_model = (
                self.model.strip()
                if canonical == canonical_provider_name(self.provider) and self.model.strip()
                else default_model_for_provider(canonical)
            )
            return base_model, (self.effort or DEFAULT_UAT_EFFORT).strip().lower()

        provider_tiers = _FRONTIER_TIER_DEFAULTS.get(canonical, {})
        fallback_model = (
            self.model.strip()
            if canonical == canonical_provider_name(self.provider) and self.model.strip()
            else default_model_for_provider(canonical)
        )
        default_model, default_effort = provider_tiers.get(
            tier,
            (fallback_model, "low" if tier == "fast" else "medium"),
        )
        if tier == "fast":
            eff_model = (self.fast_model or "").strip() or default_model
            eff_effort = (self.fast_effort or "").strip().lower() or default_effort
            return eff_model, eff_effort
        eff_model = (self.standard_model or "").strip() or default_model
        eff_effort = (self.standard_effort or "").strip().lower() or default_effort
        return eff_model, eff_effort


def _default_auto_remediate_severities() -> list[AuditSeverityLevel]:
    return ["critical", "high"]


class SystemAuditConfig(BaseModel):
    """Configuration for holistic whole-repository Frontier system audits."""

    enabled: bool = True
    provider: str = DEFAULT_UAT_PROVIDER
    model: str = DEFAULT_UAT_MODEL
    effort: str = DEFAULT_UAT_EFFORT
    skill: str | None = None
    timeout_seconds: int = 900
    auto_trigger_every_n_merges: int = 0
    auto_trigger_on_epic_complete: bool = False
    notify_on_critical_or_high: bool = True
    auto_remediate_enabled: bool = False
    auto_remediate_severities: list[AuditSeverityLevel] = Field(
        default_factory=_default_auto_remediate_severities
    )
    auto_remediate_max_issues_per_audit: int = Field(default=6, ge=1, le=50)
    auto_remediate_queue_label: str = "status:ready"
    auto_remediate_priority_label: str = "priority:P0"
    providers: dict[str, dict[str, Any]] = Field(default_factory=_default_refinement_providers)

    @model_validator(mode="before")
    @classmethod
    def _default_model_for_provider(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        return _apply_provider_default_model(dict(value))

    def provider_options(self, provider_name: str) -> dict[str, Any]:
        """Return provider-specific config merged with built-in read-only streaming defaults."""
        return _merge_provider_options(_default_refinement_providers(), self.providers, provider_name)


FrontierTierName = Literal["fast", "standard", "deep"]

DEFAULT_FRONTIER_TIERS_BY_PROVIDER: dict[str, dict[FrontierTierName, tuple[str, str]]] = {
    "antigravity": {
        "fast": ("gemini-helium", "low"),
        "standard": ("gemini-helium", "medium"),
        "deep": ("gemini-4-neon", "high"),
    },
    "claude": {
        "fast": ("haiku", "low"),
        "standard": ("sonnet", "medium"),
        "deep": ("opus", "high"),
    },
    "codex": {
        "fast": ("default", "low"),
        "standard": ("default", "medium"),
        "deep": ("default", "high"),
    },
    "command": {
        "fast": ("default", "low"),
        "standard": ("default", "medium"),
        "deep": ("default", "high"),
    },
    "mock": {
        "fast": ("mock-fast", "low"),
        "standard": ("mock-standard", "medium"),
        "deep": ("mock-deep", "high"),
    },
}


class FrontierTierSpec(BaseModel):
    """Model and effort specification for a single Frontier tier (`fast` / `standard` / `deep`)."""

    provider: str | None = None
    model: str
    effort: str = "medium"


class FrontierTiersConfig(BaseModel):
    """3-tier Frontier model/effort profiles (`fast` / `standard` / `deep`) with per-provider defaults."""

    fast: FrontierTierSpec | None = None
    standard: FrontierTierSpec | None = None
    deep: FrontierTierSpec | None = None
    providers: dict[str, dict[str, FrontierTierSpec]] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _normalize_provider_sections(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        data = dict(value)
        known_tiers = {"fast", "standard", "deep"}
        providers_map: dict[str, dict[str, Any]] = {}
        raw_providers = data.get("providers")
        if isinstance(raw_providers, dict):
            for prov_key, tiers_obj in raw_providers.items():
                if isinstance(tiers_obj, dict):
                    canon = canonical_provider_name(str(prov_key))
                    providers_map[canon] = {
                        str(k).strip().lower(): v for k, v in tiers_obj.items() if str(k).strip().lower() in known_tiers
                    }
        for key in list(data.keys()):
            if key in known_tiers or key == "providers":
                continue
            canon = canonical_provider_name(str(key))
            if canon in DEFAULT_FRONTIER_TIERS_BY_PROVIDER and isinstance(data[key], dict):
                tiers_obj = data.pop(key)
                providers_map[canon] = {
                    str(k).strip().lower(): v for k, v in tiers_obj.items() if str(k).strip().lower() in known_tiers
                }
        data["providers"] = providers_map
        return data

    def resolve_frontier_tier(
        self,
        tier_name: FrontierTierName,
        provider: str,
        *,
        issue_metadata: ParsedIssueMetadata | None = None,
        model_override: str | None = None,
        effort_override: str | None = None,
    ) -> tuple[str, str]:
        """Resolve `(model, effort)` for a Frontier tier & provider, honoring issue/CLI overrides."""
        canonical = canonical_provider_name(provider) or DEFAULT_UAT_PROVIDER
        defaults_for_provider = DEFAULT_FRONTIER_TIERS_BY_PROVIDER.get(
            canonical,
            DEFAULT_FRONTIER_TIERS_BY_PROVIDER[DEFAULT_UAT_PROVIDER],
        )
        model, effort = defaults_for_provider[tier_name]

        # 1. Per-provider explicit tier spec override in config
        prov_specs = (
            self.providers.get(provider)
            or self.providers.get(canonical)
            or {}
        )
        prov_spec = prov_specs.get(tier_name)
        if prov_spec is not None:
            model = prov_spec.model.strip() or model
            effort = prov_spec.effort.strip() or effort
        else:
            # 2. Top-level tier spec (`fast`/`standard`/`deep`) when unscoped or matching provider
            tier_spec: FrontierTierSpec | None = getattr(self, tier_name, None)
            if tier_spec is not None and (
                tier_spec.provider is None
                or canonical_provider_name(tier_spec.provider) == canonical
            ):
                model = tier_spec.model.strip() or model
                effort = tier_spec.effort.strip() or effort

        # 3. Per-issue `<!-- vibefab-meta -->` or `merge-model:*` / `merge-effort:*` label overrides
        if issue_metadata is not None:
            if issue_metadata.uat.model and issue_metadata.uat.model.strip():
                model = issue_metadata.uat.model.strip()
            if issue_metadata.uat.effort and issue_metadata.uat.effort.strip():
                effort = issue_metadata.uat.effort.strip()

        # 4. Explicit caller / CLI overrides
        if model_override and model_override.strip():
            model = model_override.strip()
        if effort_override and effort_override.strip():
            effort = effort_override.strip()

        return model, effort


def resolve_frontier_tier(
    tier_name: FrontierTierName,
    provider: str,
    *,
    tiers: FrontierTiersConfig | None = None,
    issue_metadata: ParsedIssueMetadata | None = None,
    model_override: str | None = None,
    effort_override: str | None = None,
) -> tuple[str, str]:
    """Resolve `(model, effort)` for a Frontier tier & provider with per-issue override support."""
    cfg = tiers if tiers is not None else FrontierTiersConfig()
    return cfg.resolve_frontier_tier(
        tier_name,
        provider,
        issue_metadata=issue_metadata,
        model_override=model_override,
        effort_override=effort_override,
    )


def _default_frontier_plan_risk_levels() -> list[Literal["low", "medium", "high"]]:
    return ["high"]


class RouterConfig(BaseModel):
    """Autonomous Local-First Complexity & Risk Router configuration."""

    enabled: bool = True

    # Planner vs. Worker Split (Frontier Plan -> Local Build on high-risk / rework / prior-failure stories)
    frontier_plan_enabled: bool = True
    cache_plans: bool = True
    frontier_plan_on_risk_levels: list[Literal["low", "medium", "high"]] = Field(
        default_factory=_default_frontier_plan_risk_levels
    )
    frontier_plan_tier: FrontierTierName = "fast"
    frontier_plan_on_prior_failure: bool = True
    frontier_plan_on_merge_rework: bool = False
    frontier_plan_min_estimated_loc: int = Field(default=500, ge=1)
    frontier_plan_provider: str | None = None
    frontier_plan_timeout_seconds: int = Field(default=300, ge=30)

    # Multi-Step Fresh-Context Local Build & Single-PR Human Story Ceilings
    multi_step_build_enabled: bool = True
    max_build_steps: int = Field(default=6, ge=1)
    max_single_pr_loc: int = Field(default=2500, ge=1)
    max_single_pr_subsystems: int = Field(default=3, ge=1)

    # Pre-Build Local Fit Limits
    local_max_files: int = Field(default=6, ge=1)
    local_max_subsystems: int = Field(default=2, ge=1)
    local_max_estimated_loc: int = Field(default=600, ge=1)
    auto_split_oversized: bool = True
    max_split_depth: int = Field(default=2, ge=0)
    allow_frontier_build_escape: bool = True
    max_frontier_builds_per_day: int = Field(default=3, ge=0)
    escalate_to_frontier_after_merge_rejections: int = Field(default=2, ge=0)

    # Tiered Local-First Merge-Conflict Resolution Thresholds
    conflict_local_max_files: int = Field(default=3, ge=0)
    conflict_local_max_hunks: int = Field(default=20, ge=0)
    conflict_local_max_retries: int = Field(default=2, ge=0)
    conflict_frontier_assist_enabled: bool = True

    # Pre-Merge Local Auto-Merge & Risk Thresholds
    local_auto_merge_enabled: bool = True
    local_auto_merge_max_loc: int = Field(default=1000, ge=0)
    local_auto_merge_max_files: int = Field(default=12, ge=0)
    local_auto_merge_max_rework_cycles: int = Field(default=1, ge=0)
    local_auto_merge_ci_wait_seconds: int = Field(default=120, ge=0, le=900)
    local_auto_merge_poll_interval_seconds: int = Field(default=10, ge=2, le=60)
    consolidate_adversarial_and_merge: bool = True
    skip_frontier_test_rerun_when_verified: bool = True
    skip_local_reviews_on_merge_rework: bool = True
    skip_local_reviews_after_frontier_build: bool = True
    escalate_tier_on_retry: bool = True
    # Maximum Frontier tier for per-issue PR Merge reviews (`fast` / `standard` / `deep`).
    # Set `merge_max_tier: standard` (or `child_pr_max_merge_tier: standard`) to use Helium
    # on per-issue PR reviews while reserving `deep` (e.g. Neon) for final User Story
    # Parent Acceptance reviews. Per-issue overrides (`merge-tier:deep`, `merge-model:*`,
    # `merge-effort:high`) always take precedence.
    merge_max_tier: FrontierTierName = "deep"
    child_pr_max_merge_tier: FrontierTierName = "deep"

    # 3-Tier Frontier Model/Effort Profiles
    frontier_tiers: FrontierTiersConfig = Field(default_factory=FrontierTiersConfig)

    def resolve_frontier_tier(
        self,
        tier_name: FrontierTierName,
        provider: str,
        *,
        issue_metadata: ParsedIssueMetadata | None = None,
        model_override: str | None = None,
        effort_override: str | None = None,
    ) -> tuple[str, str]:
        return self.frontier_tiers.resolve_frontier_tier(
            tier_name,
            provider,
            issue_metadata=issue_metadata,
            model_override=model_override,
            effort_override=effort_override,
        )



def _default_profiles() -> dict[str, ModelProfile]:
    return {
        "local": ModelProfile(
            default=RoleModelConfig(
                model="openai/local-model",
                api_base="http://localhost:11434/v1",
                api_key_env="LOCAL_AI_API_KEY",
                temperature=0.1,
                max_tokens=4096,
                max_tool_steps=12,
            ),
            roles={
                RoleName.SPEC: {"max_tool_steps": 10},
                RoleName.PLAN: {"max_tokens": 6144, "max_tool_steps": 12},
                RoleName.BUILD: {
                    "temperature": 0.0,
                    "max_tokens": 8192,
                    "max_tool_steps": 25,
                },
                RoleName.CODE_REVIEW: {"max_tool_steps": 10},
                RoleName.SECURITY_REVIEW: {"max_tool_steps": 10},
                RoleName.UX_UI_REVIEW: {"max_tool_steps": 10},
                RoleName.TEST: {
                    "temperature": 0.0,
                    "max_tokens": 6144,
                    "max_tool_steps": 15,
                },
                RoleName.ACCEPT: {"max_tool_steps": 10},
            },
        ),
        "local-split": ModelProfile(
            default=RoleModelConfig(
                model="openai/local-coder",
                api_base="http://localhost:11434/v1",
                api_key_env="LOCAL_AI_API_KEY",
                temperature=0.1,
                max_tokens=4096,
                max_tool_steps=12,
            ),
            roles={
                RoleName.SPEC: {
                    "model": "openai/local-reasoner",
                    "max_tool_steps": 10,
                },
                RoleName.PLAN: {
                    "model": "openai/local-reasoner",
                    "max_tokens": 6144,
                    "max_tool_steps": 12,
                },
                RoleName.BUILD: {
                    "model": "openai/local-coder",
                    "temperature": 0.0,
                    "max_tokens": 8192,
                    "max_tool_steps": 25,
                },
                RoleName.CODE_REVIEW: {
                    "model": "openai/local-reasoner",
                    "max_tool_steps": 10,
                },
                RoleName.SECURITY_REVIEW: {
                    "model": "openai/local-reasoner",
                    "max_tool_steps": 10,
                },
                RoleName.UX_UI_REVIEW: {
                    "model": "openai/local-reasoner",
                    "max_tool_steps": 10,
                },
                RoleName.TEST: {
                    "model": "openai/local-coder",
                    "temperature": 0.0,
                    "max_tokens": 6144,
                    "max_tool_steps": 15,
                },
                RoleName.ACCEPT: {
                    "model": "openai/local-reasoner",
                    "max_tool_steps": 10,
                },
            },
        ),
    }


class NotificationEventsConfig(BaseModel):
    """Controls which lifecycle events trigger human-attention notifications."""

    needs_human: bool = True
    blocked: bool = False
    run_error: bool = True
    system_audit_findings: bool = True


class NtfyNotificationConfig(BaseModel):
    """Mobile/desktop push notifications via ntfy (https://ntfy.sh or self-hosted)."""

    enabled: bool = False
    server_url: str = "https://ntfy.sh"
    topic: str = ""
    token: str | None = None
    token_env: str = "NTFY_TOKEN"
    priority: Literal["min", "low", "default", "high", "urgent"] = "high"
    tags: list[str] = Field(default_factory=lambda: ["rotating_light", "robot"])


class PushoverNotificationConfig(BaseModel):
    """Mobile push notifications via Pushover (iOS & Android)."""

    enabled: bool = False
    user_key: str | None = None
    user_key_env: str = "PUSHOVER_USER_KEY"
    api_token: str | None = None
    api_token_env: str = "PUSHOVER_API_TOKEN"
    priority: int = Field(default=1, ge=-2, le=2)
    sound: str | None = None


class WebhookNotificationConfig(BaseModel):
    """Outgoing webhook notification target (generic JSON, Slack, or Discord)."""

    name: str = "webhook"
    enabled: bool = True
    url: str | None = None
    url_env: str | None = None
    format: Literal["generic", "slack", "discord"] = "generic"
    headers: dict[str, str] = Field(default_factory=dict)


class NotificationsConfig(BaseModel):
    """Human-in-the-loop notification settings for in-app, mobile Android, and external push channels."""

    enabled: bool = True
    dashboard_url: str | None = None
    events: NotificationEventsConfig = Field(default_factory=NotificationEventsConfig)
    ntfy: NtfyNotificationConfig = Field(default_factory=NtfyNotificationConfig)
    pushover: PushoverNotificationConfig = Field(default_factory=PushoverNotificationConfig)
    webhooks: list[WebhookNotificationConfig] = Field(default_factory=list)
    timeout_seconds: float = Field(default=10.0, gt=0.0, le=60.0)


class SummarizerConfig(BaseModel):
    """Settings for local-model plain-English summarization of verbose AI UI text."""

    enabled: bool = True
    # Defer automatic summarization while a local build run is active to avoid GPU contention.
    defer_when_worker_busy: bool = True
    # Optional dedicated local model override (otherwise uses active profile's `roles.summarizer` or `default`).
    model: str | None = None
    api_base: str | None = None
    api_key_env: str | None = None
    temperature: float | None = Field(default=0.2, ge=0.0, le=1.5)
    max_input_chars: int = Field(default=6000, ge=500, le=32000)
    max_output_tokens: int = Field(default=320, ge=64, le=1024)
    timeout_seconds: int = Field(default=45, ge=5, le=300)


HudViewName = Literal["cockpit", "pipeline", "queue", "thermals", "compact"]


def _default_jumbotron_views() -> list[HudViewName]:
    return ["cockpit", "pipeline", "queue", "thermals"]


class HudConfig(BaseModel):
    """Settings for the headless Thermalright Trofeo Vision 9.16" USB LCD HUD."""

    enabled: bool = False
    device_vid: int = 0x0416
    device_pid: int | None = None  # Auto-detects 0x5408 (LY) and 0x5409 (LY1) when None
    serial: str | None = None
    width: int = Field(default=1920, ge=320, le=3840)
    height: int = Field(default=462, ge=240, le=2160)
    rotate: Literal[0, 90, 180, 270] = 0
    fps: float = Field(default=1.5, ge=0.2, le=10.0)
    keepalive_seconds: float = Field(default=1.0, ge=0.25, le=2.0)
    jpeg_quality: int = Field(default=85, ge=30, le=95)
    brightness: float = Field(default=1.0, ge=0.05, le=1.0)
    layout: Literal["jumbotron", "cockpit", "pipeline", "queue", "thermals", "compact"] = (
        "jumbotron"
    )
    jumbotron_views: list[HudViewName] = Field(default_factory=_default_jumbotron_views)
    jumbotron_interval_seconds: float = Field(default=12.0, ge=2.0, le=300.0)
    api_url: str | None = None
    preview_out: Path | None = None
    dry_run: bool = False


class GitHubConfig(BaseModel):
    """GitHub authentication & integration settings (GitHub App preferred, token fallback)."""

    auth_mode: Literal["auto", "app", "token"] = "auto"
    app_id: int | str | None = None
    client_id: str | None = None
    app_slug: str | None = None
    installation_id: int | None = None
    private_key_path: Path | None = None
    private_key_env: str = "GITHUB_APP_PRIVATE_KEY"
    webhook_secret: str | None = None
    webhook_secret_env: str = "GITHUB_WEBHOOK_SECRET"
    webhook_auto_run: bool = False
    api_base: str = "https://api.github.com"
    web_base: str = "https://github.com"
    bot_user_id: int | None = None


SandboxBackend = Literal["worktree", "docker", "podman"]
SandboxNetwork = Literal["bridge", "none"]
SandboxCacheKind = Literal["cargo", "npm", "pip"]

SANDBOX_IMAGE_PRESETS: dict[str, str] = {
    "playwright": "mcr.microsoft.com/playwright:v1.49.0-noble",
    "rust-desktop": "rust:1.85-bookworm",
    "node": "node:22-bookworm",
    "python": "python:3.12-slim",
}

_STACK_DEFAULT_SANDBOX_IMAGES: dict[str, str] = {
    "python": SANDBOX_IMAGE_PRESETS["python"],
    "node": SANDBOX_IMAGE_PRESETS["node"],
    "rust": SANDBOX_IMAGE_PRESETS["rust-desktop"],
    "go": "golang:1.23-bookworm",
}

_MEMORY_SPEC_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kmgt]i?b?|b)?\s*$", re.IGNORECASE)
_VIEWPORT_STR_RE = re.compile(r"^\s*(\d+)\s*[xX]\s*(\d+)\s*$")

_BLOCKED_SANDBOX_ENV_EXACT: frozenset[str] = frozenset(
    {
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "LOCAL_AI_API_KEY",
        "LLM_API_KEY",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "SSH_AUTH_SOCK",
        "SSH_AGENT_PID",
        "SSH_CONNECTION",
        "GITHUB_APP_PRIVATE_KEY",
        "GITHUB_APP_PRIVATE_KEY_PATH",
        "GITHUB_WEBHOOK_SECRET",
        "NTFY_TOKEN",
        "PUSHOVER_API_TOKEN",
        "PUSHOVER_USER_KEY",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "NPM_TOKEN",
        "CARGO_REGISTRY_TOKEN",
        "PYPI_API_TOKEN",
        "DOCKER_AUTH_CONFIG",
    }
)
_BLOCKED_SANDBOX_ENV_RE = re.compile(
    r"(?:^SSH_|^GIT_CONFIG_|^AWS_SECRET|TOKEN|SECRET|PASSWORD|PASSWD|PRIVATE_KEY|API_KEY|ACCESS_KEY|AUTH_SOCK|CREDENTIAL)",
    re.IGNORECASE,
)


def is_secret_env_var(name: str) -> bool:
    """Return True if an environment variable name looks like a credential or secret."""
    cleaned = name.strip()
    if not cleaned:
        return True
    upper = cleaned.upper()
    if upper in _BLOCKED_SANDBOX_ENV_EXACT:
        return True
    return bool(_BLOCKED_SANDBOX_ENV_RE.search(cleaned))


def parse_memory_to_bytes(spec: str) -> int:
    """Parse a Docker/Podman memory limit string (e.g. '4g', '512m', '2Gi') into bytes."""
    match = _MEMORY_SPEC_RE.match(spec or "")
    if not match:
        raise ValueError(f"Invalid memory limit '{spec}' (expected e.g. '512m', '4g', '8g')")
    amount = float(match.group(1))
    unit = (match.group(2) or "b").lower().rstrip("b").rstrip("i")
    multipliers = {
        "": 1,
        "k": 1024,
        "m": 1024**2,
        "g": 1024**3,
        "t": 1024**4,
    }
    if unit not in multipliers:
        raise ValueError(f"Unsupported memory unit in '{spec}'")
    total = int(amount * multipliers[unit])
    if total <= 0:
        raise ValueError(f"Memory limit must be positive: '{spec}'")
    return total


def resolve_sandbox_image(image: str, *, stack: str = "") -> str:
    """Resolve a sandbox preset alias or explicit image reference."""
    cleaned = (image or "").strip()
    if not cleaned:
        return _STACK_DEFAULT_SANDBOX_IMAGES.get(stack.strip().lower(), "ubuntu:24.04")
    return SANDBOX_IMAGE_PRESETS.get(cleaned.lower(), cleaned)


def validate_relative_dockerfile(dockerfile: str) -> str:
    """Validate that a configured Dockerfile path is strictly repo-relative with no traversal."""
    cleaned = dockerfile.strip().replace("\\", "/")
    if not cleaned:
        return ""
    if "\x00" in cleaned or cleaned.startswith("/") or cleaned.startswith("~"):
        raise ValueError(f"Sandbox dockerfile must be a repo-relative path: '{dockerfile}'")
    parts = [p for p in cleaned.split("/") if p]
    if any(p == ".." for p in parts):
        raise ValueError(f"Sandbox dockerfile must not traverse outside repository: '{dockerfile}'")
    return "/".join(parts)


class UIViewport(BaseModel):
    """Viewport dimensions for headless browser verification."""

    name: str = ""
    width: int = Field(ge=100, le=7680)
    height: int = Field(ge=100, le=4320)

    @model_validator(mode="before")
    @classmethod
    def _parse_viewport(cls, value: Any) -> Any:
        if isinstance(value, str):
            match = _VIEWPORT_STR_RE.match(value)
            if not match:
                raise ValueError(
                    f"Invalid viewport '{value}' (expected 'WIDTHxHEIGHT', e.g. '1280x800')"
                )
            w, h = int(match.group(1)), int(match.group(2))
            return {"name": f"{w}x{h}", "width": w, "height": h}
        if isinstance(value, dict):
            data = dict(value)
            if not data.get("name") and data.get("width") and data.get("height"):
                data["name"] = f"{data['width']}x{data['height']}"
            return data
        return value

    @property
    def label(self) -> str:
        return self.name or f"{self.width}x{self.height}"


def _default_ui_viewports() -> list[UIViewport]:
    return [
        UIViewport(name="desktop", width=1280, height=800),
        UIViewport(name="mobile", width=390, height=844),
    ]


class UIVerificationConfig(BaseModel):
    """Headless UI verification settings for web (Playwright) or desktop (Xvfb) apps."""

    enabled: bool = False
    mode: Literal["web", "desktop"] = "web"
    trigger: Literal["ui_changes", "always"] = "ui_changes"
    start_command: str = ""
    url: str = ""
    ready_timeout_seconds: int = Field(default=45, ge=1, le=600)
    routes: list[str] = Field(default_factory=lambda: ["/"])
    viewports: list[UIViewport] = Field(default_factory=_default_ui_viewports)
    test_command: str = ""
    fail_on_console_error: bool = True
    fail_on_page_error: bool = True
    capture_screenshots: bool = True
    artifacts_dir: str = ".factory-ui-artifacts"

    @model_validator(mode="before")
    @classmethod
    def _normalize_aliases(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        data = dict(value)
        if data.pop("always", False) is True and "trigger" not in data:
            data["trigger"] = "always"
        return data

    @field_validator("routes")
    @classmethod
    def _validate_routes(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for route in value:
            r = route.strip()
            if not r:
                continue
            if not r.startswith("/"):
                r = "/" + r
            cleaned.append(r)
        return cleaned or ["/"]

    @field_validator("artifacts_dir")
    @classmethod
    def _validate_artifacts_dir(cls, value: str) -> str:
        cleaned = value.strip().replace("\\", "/").strip("/")
        if not cleaned or cleaned.startswith("/") or ".." in cleaned.split("/"):
            raise ValueError(f"ui_verification.artifacts_dir must be a safe relative path: '{value}'")
        return cleaned


_SERVICE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_ENV_VAR_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _validate_env_mapping(value: dict[str, str], field_label: str) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for raw_key, raw_val in value.items():
        key = str(raw_key).strip()
        if not _ENV_VAR_NAME_RE.match(key):
            raise ValueError(f"Invalid environment variable name '{raw_key}' in {field_label}")
        val = str(raw_val)
        if "\x00" in val or "\n" in val or "\r" in val:
            raise ValueError(
                f"Environment variable '{key}' in {field_label} must not contain control characters"
            )
        cleaned[key] = val
    return cleaned


class SandboxServiceConfig(BaseModel):
    """Ephemeral sidecar container attached to an isolated per-run internal bridge network."""

    image: str
    env: dict[str, str] = Field(default_factory=dict)
    ports: list[int] = Field(default_factory=list)
    cmd: list[str] = Field(default_factory=list)
    healthcheck_cmd: list[str] = Field(default_factory=list)
    startup_timeout_seconds: int = Field(default=30, ge=1, le=600)
    expose_env: dict[str, str] = Field(default_factory=dict)

    @field_validator("image")
    @classmethod
    def _check_image(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or any(ch.isspace() or ord(ch) < 32 for ch in cleaned):
            raise ValueError(f"Invalid sandbox service image '{value}'")
        return cleaned

    @field_validator("ports")
    @classmethod
    def _check_ports(cls, value: list[int]) -> list[int]:
        deduped: list[int] = []
        for port in value:
            if not isinstance(port, int) or isinstance(port, bool) or not (1 <= port <= 65535):
                raise ValueError(
                    f"Invalid sandbox service port '{port}' (expected integer 1..65535)"
                )
            if port not in deduped:
                deduped.append(port)
        return deduped

    @field_validator("env")
    @classmethod
    def _check_env(cls, value: dict[str, str]) -> dict[str, str]:
        return _validate_env_mapping(value, "sandbox.services.*.env")

    @field_validator("expose_env")
    @classmethod
    def _check_expose_env(cls, value: dict[str, str]) -> dict[str, str]:
        return _validate_env_mapping(value, "sandbox.services.*.expose_env")


def _validate_sandbox_services(
    services: dict[str, SandboxServiceConfig] | None,
) -> dict[str, SandboxServiceConfig] | None:
    if services is None:
        return None
    normalized: dict[str, SandboxServiceConfig] = {}
    for raw_name, cfg in services.items():
        name = str(raw_name).strip().lower()
        if not _SERVICE_NAME_RE.match(name):
            raise ValueError(
                f"Invalid sandbox service name '{raw_name}' "
                "(must match ^[a-z0-9][a-z0-9_-]{0,62}$ for DNS alias compatibility)"
            )
        if name in normalized:
            raise ValueError(f"Duplicate sandbox service name '{name}'")
        normalized[name] = cfg
    return normalized


def _default_allowed_backends() -> list[SandboxBackend]:
    return ["worktree", "docker", "podman"]


class SandboxConfig(BaseModel):
    """Server-level sandbox defaults and security ceilings in `factory.yml`."""

    backend: SandboxBackend = "worktree"
    allowed_backends: list[SandboxBackend] = Field(default_factory=_default_allowed_backends)
    allow_custom_dockerfile: bool = False
    max_cpus: float = Field(default=4.0, gt=0.0)
    max_memory: str = "8g"
    max_pids_limit: int = Field(default=1024, ge=32)

    image: str = ""
    dockerfile: str = ""
    network: SandboxNetwork = "bridge"
    xvfb: bool = False
    cpus: float = Field(default=2.0, gt=0.0)
    memory: str = "4g"
    pids_limit: int = Field(default=512, ge=32)
    mount_caches: list[SandboxCacheKind] = Field(default_factory=list)
    env_passthrough: list[str] = Field(default_factory=list)
    services: dict[str, SandboxServiceConfig] = Field(default_factory=dict)
    ui_verification: UIVerificationConfig = Field(default_factory=UIVerificationConfig)
    runtime_binary: str | None = None
    pull_policy: Literal["missing", "always", "never"] = "missing"

    @field_validator("memory", "max_memory")
    @classmethod
    def _check_memory(cls, value: str) -> str:
        parse_memory_to_bytes(value)
        return value.strip()

    @field_validator("dockerfile")
    @classmethod
    def _check_dockerfile(cls, value: str) -> str:
        return validate_relative_dockerfile(value)

    @field_validator("services")
    @classmethod
    def _check_services(
        cls, value: dict[str, SandboxServiceConfig]
    ) -> dict[str, SandboxServiceConfig]:
        return _validate_sandbox_services(value) or {}


class TargetRepoSandboxConfig(BaseModel):
    """Per-repository sandbox overrides loaded from `.factory.yml`."""

    backend: SandboxBackend | None = None
    image: str | None = None
    dockerfile: str | None = None
    network: SandboxNetwork | None = None
    xvfb: bool | None = None
    cpus: float | None = Field(default=None, gt=0.0)
    memory: str | None = None
    pids_limit: int | None = Field(default=None, ge=32)
    mount_caches: list[SandboxCacheKind] | None = None
    env_passthrough: list[str] | None = None
    services: dict[str, SandboxServiceConfig] | None = None
    ui_verification: UIVerificationConfig | None = None

    @field_validator("memory")
    @classmethod
    def _check_memory(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parse_memory_to_bytes(value)
        return value.strip()

    @field_validator("dockerfile")
    @classmethod
    def _check_dockerfile(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_relative_dockerfile(value)

    @field_validator("services")
    @classmethod
    def _check_services(
        cls, value: dict[str, SandboxServiceConfig] | None
    ) -> dict[str, SandboxServiceConfig] | None:
        return _validate_sandbox_services(value)


class ResolvedSandboxConfig(BaseModel):
    """Effective sandbox configuration after merging repo overrides under server ceilings."""

    backend: SandboxBackend = "worktree"
    runtime_binary: str = "docker"
    image: str = ""
    dockerfile: str = ""
    network: SandboxNetwork = "bridge"
    xvfb: bool = False
    cpus: float = 2.0
    memory: str = "4g"
    pids_limit: int = 512
    mount_caches: list[SandboxCacheKind] = Field(default_factory=list)
    env_passthrough: list[str] = Field(default_factory=list)
    services: dict[str, SandboxServiceConfig] = Field(default_factory=dict)
    ui_verification: UIVerificationConfig = Field(default_factory=UIVerificationConfig)
    pull_policy: Literal["missing", "always", "never"] = "missing"
    clamped_fields: list[str] = Field(default_factory=list)
    blocked_env_vars: list[str] = Field(default_factory=list)

    @field_validator("services")
    @classmethod
    def _check_services(
        cls, value: dict[str, SandboxServiceConfig]
    ) -> dict[str, SandboxServiceConfig]:
        return _validate_sandbox_services(value) or {}

    @property
    def is_containerized(self) -> bool:
        return self.backend in {"docker", "podman"}

    @property
    def active_service_names(self) -> list[str]:
        """Ordered sidecar service names active when running in a containerized sandbox."""
        return list(self.services.keys()) if self.is_containerized else []


def resolve_sandbox_config(
    server: SandboxConfig,
    repo: TargetRepoSandboxConfig | None = None,
    *,
    stack: str = "",
) -> ResolvedSandboxConfig:
    """Merge per-repo sandbox overrides onto server defaults while enforcing security ceilings."""
    backend: SandboxBackend = (
        repo.backend if (repo is not None and repo.backend is not None) else server.backend
    )
    if backend not in server.allowed_backends:
        allowed = ", ".join(server.allowed_backends) or "(none)"
        raise ValueError(
            f"Sandbox backend '{backend}' is not permitted by server policy "
            f"(sandbox.allowed_backends: [{allowed}])"
        )

    dockerfile_from_repo = repo is not None and bool((repo.dockerfile or "").strip())
    raw_dockerfile = (
        repo.dockerfile
        if (repo is not None and repo.dockerfile is not None)
        else server.dockerfile
    )
    dockerfile = validate_relative_dockerfile(raw_dockerfile or "")
    if dockerfile and not server.allow_custom_dockerfile:
        source_note = "target repository `.factory.yml`" if dockerfile_from_repo else "config"
        raise ValueError(
            f"Custom sandbox Dockerfile '{dockerfile}' (from {source_note}) is disallowed by "
            "server policy (set `sandbox.allow_custom_dockerfile: true` in factory.yml to permit it)"
        )

    raw_image = (
        repo.image if (repo is not None and repo.image is not None) else server.image
    )
    resolved_image = resolve_sandbox_image(raw_image, stack=stack) if not dockerfile else ""

    network: SandboxNetwork = (
        repo.network if (repo is not None and repo.network is not None) else server.network
    )
    xvfb = repo.xvfb if (repo is not None and repo.xvfb is not None) else server.xvfb

    clamped: list[str] = []
    req_cpus = repo.cpus if (repo is not None and repo.cpus is not None) else server.cpus
    eff_cpus = min(req_cpus, server.max_cpus)
    if eff_cpus < req_cpus:
        clamped.append(f"cpus ({req_cpus} -> {eff_cpus})")
        logger.warning(
            "Clamping sandbox cpus from %s to server ceiling %s", req_cpus, server.max_cpus
        )

    req_mem = repo.memory if (repo is not None and repo.memory is not None) else server.memory
    if parse_memory_to_bytes(req_mem) > parse_memory_to_bytes(server.max_memory):
        eff_mem = server.max_memory
        clamped.append(f"memory ({req_mem} -> {eff_mem})")
        logger.warning(
            "Clamping sandbox memory from %s to server ceiling %s", req_mem, server.max_memory
        )
    else:
        eff_mem = req_mem

    req_pids = (
        repo.pids_limit
        if (repo is not None and repo.pids_limit is not None)
        else server.pids_limit
    )
    eff_pids = min(req_pids, server.max_pids_limit)
    if eff_pids < req_pids:
        clamped.append(f"pids_limit ({req_pids} -> {eff_pids})")
        logger.warning(
            "Clamping sandbox pids_limit from %s to server ceiling %s",
            req_pids,
            server.max_pids_limit,
        )

    mount_caches = list(
        dict.fromkeys(
            repo.mount_caches
            if (repo is not None and repo.mount_caches is not None)
            else server.mount_caches
        )
    )

    raw_env_list = (
        repo.env_passthrough
        if (repo is not None and repo.env_passthrough is not None)
        else server.env_passthrough
    )
    safe_env: list[str] = []
    blocked_env: list[str] = []
    for var in raw_env_list:
        cleaned = var.strip()
        if not cleaned:
            continue
        if is_secret_env_var(cleaned):
            blocked_env.append(cleaned)
            logger.warning(
                "Refusing to pass secret/sensitive env var '%s' into sandbox container", cleaned
            )
            continue
        if cleaned not in safe_env:
            safe_env.append(cleaned)

    raw_services = (
        repo.services
        if (repo is not None and repo.services is not None)
        else server.services
    )
    resolved_services = {
        name: svc.model_copy(deep=True) for name, svc in raw_services.items()
    }

    ui_cfg = (
        repo.ui_verification
        if (repo is not None and repo.ui_verification is not None)
        else server.ui_verification
    )

    runtime_binary = (
        server.runtime_binary.strip()
        if server.runtime_binary and server.runtime_binary.strip()
        else ("podman" if backend == "podman" else "docker")
    )

    return ResolvedSandboxConfig(
        backend=backend,
        runtime_binary=runtime_binary,
        image=resolved_image,
        dockerfile=dockerfile,
        network=network,
        xvfb=xvfb,
        cpus=eff_cpus,
        memory=eff_mem,
        pids_limit=eff_pids,
        mount_caches=mount_caches,
        env_passthrough=safe_env,
        services=resolved_services,
        ui_verification=ui_cfg,
        pull_policy=server.pull_policy,
        clamped_fields=clamped,
        blocked_env_vars=blocked_env,
    )


def resolve_default_config_path(config_path: Path | None = None) -> Path:
    """Resolve config file path, preferring `vibefab.yml` with `factory.yml` fallback."""
    if config_path is not None:
        return config_path
    vibefab_cfg = Path("vibefab.yml")
    if vibefab_cfg.is_file():
        return vibefab_cfg
    legacy_cfg = Path("factory.yml")
    if legacy_cfg.is_file():
        return legacy_cfg
    return vibefab_cfg


def _default_state_dir() -> Path:
    """Default to `.vibefab-state`, preserving `.factory-state` if an existing install uses it."""
    vibefab_state = Path(".vibefab-state")
    legacy_state = Path(".factory-state")
    if legacy_state.exists() and not vibefab_state.exists():
        return legacy_state
    return vibefab_state


class ParallelExecutionConfig(BaseModel):
    """Settings for concurrent hardware-aware & story-affinity issue execution."""

    enabled: bool = True
    max_parallel_issues: int = Field(default=4, ge=1, le=16)
    max_local_llm_workers: int = Field(default=2, ge=1, le=16)
    gpu_util_high_watermark_pct: float = Field(default=80.0, ge=10.0, le=100.0)
    gpu_util_low_watermark_pct: float = Field(default=55.0, ge=0.0, le=100.0)
    gpu_vram_high_watermark_pct: float = Field(default=85.0, ge=10.0, le=100.0)
    cpu_high_watermark_pct: float = Field(default=85.0, ge=10.0, le=100.0)
    ram_high_watermark_pct: float = Field(default=85.0, ge=10.0, le=100.0)
    telemetry_window_seconds: float = Field(default=30.0, ge=5.0, le=300.0)
    telemetry_sample_interval_seconds: float = Field(default=2.5, ge=0.5, le=30.0)
    spawn_cooldown_seconds: float = Field(default=20.0, ge=0.0, le=300.0)
    story_affinity_enabled: bool = True
    serialize_merges: bool = True
    reverify_on_main_drift: bool = True
    avoid_file_overlap: bool = True
    enforce_parent_child_exclusion: bool = True
    overlap_strict_mode: bool = False

    @property
    def effective_max_parallel(self) -> int:
        """Return effective concurrency ceiling (1 when parallel execution is disabled)."""
        return self.max_parallel_issues if self.enabled else 1


ParallelConfig = ParallelExecutionConfig
class LessonsConfig(BaseModel):
    """Configuration for deterministic closed-loop lesson harvesting and prompt injection."""

    enabled: bool = True
    # Automatically refresh harvested repo lessons after every N completed Merge Gates (0 disables).
    refresh_every_n_merge_gates: int = Field(default=3, ge=0, le=100)
    # Automatically refresh harvested repo lessons after every N completed System Audits (0 disables).
    refresh_every_n_system_audits: int = Field(default=1, ge=0, le=50)
    max_items: int = Field(default=12, ge=1, le=50)
    max_chars: int = Field(default=1800, ge=200, le=8000)
    max_runs_to_scan: int = Field(default=200, ge=10, le=2000)
    max_audits_to_scan: int = Field(default=20, ge=1, le=100)


class FactoryConfig(BaseModel):
    """Top-level configuration loaded from `vibefab.yml` (or legacy `factory.yml`)."""

    target_repo: str
    default_branch: str = "main"
    state_dir: Path = Field(default_factory=_default_state_dir)
    repos_dir: Path | None = None
    poll_interval_seconds: int = 45
    active_profile: str = "local"
    profiles: dict[str, ModelProfile] = Field(default_factory=_default_profiles)
    guardrails: GuardrailsConfig = Field(default_factory=GuardrailsConfig)
    parallel: ParallelExecutionConfig = Field(default_factory=ParallelExecutionConfig)
    sandbox: SandboxConfig = Field(default_factory=SandboxConfig)
    external_uat: ExternalUATConfig = Field(default_factory=ExternalUATConfig)
    rescope: RescopeConfig = Field(default_factory=RescopeConfig)
    fallback: FallbackConfig = Field(default_factory=FallbackConfig)
    self_heal: SelfHealConfig = Field(default_factory=SelfHealConfig)
    block_resolver: BlockResolverConfig = Field(default_factory=BlockResolverConfig)
    adversarial_security: AdversarialSecurityConfig = Field(
        default_factory=AdversarialSecurityConfig
    )
    router: RouterConfig = Field(default_factory=RouterConfig)
    refinement: RefinementConfig = Field(default_factory=RefinementConfig)
    system_audit: SystemAuditConfig = Field(default_factory=SystemAuditConfig)
    lessons: LessonsConfig = Field(default_factory=LessonsConfig)
    skills: SkillsConfig = Field(default_factory=SkillsConfig)
    github: GitHubConfig = Field(default_factory=GitHubConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    summarizer: SummarizerConfig = Field(default_factory=SummarizerConfig)
    hud: HudConfig = Field(default_factory=HudConfig)
    target_repo_config_override: Path | None = None
    repo_clone_url: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _accept_merge_section(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        data = dict(value)
        if "merge" in data and "external_uat" not in data:
            data["external_uat"] = data.pop("merge")
        if "frontier_tiers" in data:
            top_tiers = data.pop("frontier_tiers")
            if isinstance(top_tiers, dict):
                router_raw = data.get("router")
                if router_raw is None:
                    data["router"] = {"frontier_tiers": top_tiers}
                elif isinstance(router_raw, dict) and "frontier_tiers" not in router_raw:
                    data["router"] = {**router_raw, "frontier_tiers": top_tiers}

        # Inherit configured Frontier CLI provider overrides (e.g. headless `env` / `SSH_CONNECTION`,
        # `dangerously_skip_permissions`, custom `binary`) into sections that omit `providers` so
        # newly added Frontier features like `block_resolver` work out-of-the-box on existing servers.
        frontier_sections = (
            "fallback",
            "external_uat",
            "rescope",
            "system_audit",
            "refinement",
            "adversarial_security",
            "skills",
            "block_resolver",
        )
        shared_providers: dict[str, dict[str, Any]] = {}
        for sec_name in frontier_sections:
            sec_raw = data.get(sec_name)
            if not isinstance(sec_raw, dict):
                continue
            prov_raw = sec_raw.get("providers")
            if not isinstance(prov_raw, dict):
                continue
            for pname, popts in prov_raw.items():
                if not isinstance(popts, dict):
                    continue
                key = str(pname).strip().lower()
                if key and key not in shared_providers:
                    shared_providers[key] = copy.deepcopy(popts)

        if shared_providers:
            for sec_name in ("block_resolver", "adversarial_security", "skills", "system_audit"):
                sec_raw = data.get(sec_name)
                if sec_raw is None:
                    data[sec_name] = {"providers": copy.deepcopy(shared_providers)}
                elif isinstance(sec_raw, dict) and "providers" not in sec_raw:
                    data[sec_name] = {**sec_raw, "providers": copy.deepcopy(shared_providers)}

        return data

    @property
    def frontier_tiers(self) -> FrontierTiersConfig:
        """Convenience alias for `router.frontier_tiers`."""
        return self.router.frontier_tiers

    @property
    def merge(self) -> ExternalUATConfig:
        """Canonical alias for the Merge phase configuration."""
        return self.external_uat

    def get_active_profile(self) -> ModelProfile:
        if self.active_profile not in self.profiles:
            available = ", ".join(sorted(self.profiles))
            raise ValueError(
                f"Active profile '{self.active_profile}' not found. Available: {available}"
            )
        return self.profiles[self.active_profile]

    def role_config(self, role: RoleName) -> RoleModelConfig:
        return self.get_active_profile().resolve_role(role)

    def resolve_summarizer_model_config(self) -> RoleModelConfig:
        """Resolve local model settings for UI plain-English summarization.

        Precedence:
        1. Explicit top-level `summarizer.model` (and optional `api_base`/`api_key_env`)
        2. Active profile's `roles.summarizer` override
        3. Active profile's `default` local model (with compact token/timeout caps and reasoning off)
        """
        profile = self.get_active_profile()
        has_role_override = RoleName.SUMMARIZER in profile.roles
        resolved = profile.resolve_role(RoleName.SUMMARIZER)
        data = resolved.model_dump()
        if not has_role_override:
            # Avoid burning reasoning tokens on 2-sentence UI summaries unless explicitly opted in.
            data["reasoning_effort"] = None
            data["max_tokens"] = min(data.get("max_tokens", 320), self.summarizer.max_output_tokens)
            data["request_timeout_seconds"] = min(
                data.get("request_timeout_seconds", 45),
                self.summarizer.timeout_seconds,
            )
            if self.summarizer.temperature is not None:
                data["temperature"] = self.summarizer.temperature
        else:
            role_raw = profile.roles.get(RoleName.SUMMARIZER, {})
            if "reasoning_effort" not in role_raw:
                data["reasoning_effort"] = None
            if "max_tokens" not in role_raw:
                data["max_tokens"] = self.summarizer.max_output_tokens
            if "request_timeout_seconds" not in role_raw:
                data["request_timeout_seconds"] = self.summarizer.timeout_seconds

        if self.summarizer.model:
            data["model"] = self.summarizer.model
            if self.summarizer.api_base is not None:
                data["api_base"] = self.summarizer.api_base
            if self.summarizer.api_key_env is not None:
                data["api_key_env"] = self.summarizer.api_key_env
            if self.summarizer.temperature is not None:
                data["temperature"] = self.summarizer.temperature
            data["max_tokens"] = self.summarizer.max_output_tokens
            data["request_timeout_seconds"] = self.summarizer.timeout_seconds

        data["max_tool_steps"] = 1
        return RoleModelConfig(**data)

    @property
    def checkpoint_db_path(self) -> Path:
        return self.state_dir / "langgraph_checkpoints.sqlite"

    @property
    def audit_db_path(self) -> Path:
        return self.state_dir / "audit.sqlite"

    @property
    def audit_artifacts_dir(self) -> Path:
        return self.state_dir / "runs"

    @property
    def plan_cache_dir(self) -> Path:
        return self.state_dir / "plan-cache"

    @property
    def system_audits_dir(self) -> Path:
        return self.state_dir / "system-audits"

    @property
    def lessons_dir(self) -> Path:
        return self.state_dir / "lessons"

    @property
    def workspaces_dir(self) -> Path:
        return self.state_dir / "workspaces"

    @property
    def refinement_worktrees_dir(self) -> Path:
        return self.state_dir / "refinement-worktrees"

    @property
    def audit_worktrees_dir(self) -> Path:
        return self.state_dir / "audit-worktrees"

    @property
    def ui_settings_path(self) -> Path:
        return self.state_dir / "ui_settings.json"

    @property
    def github_app_credentials_path(self) -> Path:
        return self.state_dir / "github_app.json"

    @property
    def github_app_pem_path(self) -> Path:
        return self.state_dir / "github-app.pem"

    @classmethod
    def from_yaml(cls, path: Path) -> FactoryConfig:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"Expected YAML mapping in {path}")
        return cls.model_validate(raw)


class TargetRepoCommands(BaseModel):
    """Deterministic verification commands for a target repository."""

    install: str = ""
    format: str = ""
    lint: str = ""
    typecheck: str = ""
    test: str = ""
    build: str = ""

    def ordered_verification_steps(self) -> list[tuple[str, str]]:
        """Return non-empty verification commands in execution order."""
        steps = [
            ("lint", self.lint),
            ("typecheck", self.typecheck),
            ("test", self.test),
            ("build", self.build),
        ]
        return [(name, cmd.strip()) for name, cmd in steps if cmd and cmd.strip()]

    def resolve_format_command(self) -> str:
        """Return the explicit `format` command or infer a safe in-place formatter from `lint`."""
        explicit = (self.format or "").strip()
        if explicit:
            return explicit
        lint_cmd = (self.lint or "").strip()
        if not lint_cmd:
            return ""
        # Language-generic inference from standard check-only formatter flags in `lint`.
        inferred_rules: tuple[tuple[str, str], ...] = (
            (r"\bcargo\s+fmt\b[^\n;&|]*--check\b", "cargo fmt --all"),
            (r"\bruff\s+format\b[^\n;&|]*--check\b", "ruff format ."),
            (r"\bblack\b[^\n;&|]*--check\b", "black ."),
            (r"\bnpx\s+prettier\b[^\n;&|]*--check\b", "npx prettier --write ."),
            (r"\bpnpm\s+(?:exec\s+)?prettier\b[^\n;&|]*--check\b", "pnpm exec prettier --write ."),
            (r"\bprettier\b[^\n;&|]*--check\b", "prettier --write ."),
            (r"\bnpx\s+(?:@biomejs/)?biome\s+(?:format|check)\b", "npx biome format --write ."),
            (r"\bbiome\s+(?:format|check)\b", "biome format --write ."),
            (r"\bgofmt\s+-[a-zA-Z]*l\b", "gofmt -w ."),
            (r"\bdotnet\s+format\b[^\n;&|]*--verify-no-changes\b", "dotnet format"),
        )
        for pattern, write_cmd in inferred_rules:
            if re.search(pattern, lint_cmd):
                return write_cmd
        return ""


def _default_protected_paths() -> list[str]:
    return [
        ".github/workflows/**",
        "**/auth/**",
        "**/security/**",
        "**/migrations/**",
        "**/billing/**",
        "**/payments/**",
        "**/deploy/**",
        "Dockerfile*",
        "docker-compose*.yml",
    ]


def _default_adversarial_security_paths() -> list[str]:
    return [
        "**/crypto/**",
        "**/*crypto*/**",
        "**/auth/**",
        "**/*auth*.rs",
        "**/*auth*.py",
        "**/*auth*.ts",
        "**/*auth*.go",
        "**/keystore*",
        "**/totp*",
        "**/session*",
        "**/security/**",
    ]


def _default_conformance_suites() -> list[str]:
    return [
        "**/conformance*.rs",
        "**/tests/conformance/**",
        "**/conformance/**",
        "**/conformance*.py",
    ]


class TargetRepoTimeouts(BaseModel):
    command_seconds: int = 120


class TargetRepoUATConfig(BaseModel):
    """Optional `.factory.yml` configuration for external UAT / acceptance review."""

    enabled: bool | None = None
    skill: str | None = None
    skill_path: str | None = None
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    auto_merge: bool | None = None
    merge_method: Literal["squash", "merge", "rebase"] | None = None
    timeout_seconds: int | None = None

    @property
    def configured_skill(self) -> str | None:
        return self.skill_path or self.skill


class CollisionHotspotConfig(BaseModel):
    """High-contention file/pattern tracked in the Refinement Studio Collision Radar."""

    path: str
    kind: Literal[
        "sequential_migration",
        "central_router",
        "schema_contract",
        "shared_state",
        "other",
    ] = "other"
    pattern: str = ""
    note: str = ""


class ADRTriggersConfig(BaseModel):
    """Conditions that trigger the Design-Only ADR Gate in Refinement Studio."""

    min_subsystems: int = 3
    keywords: list[str] = Field(
        default_factory=lambda: [
            "crypto",
            "wire protocol",
            "schema migration",
            "trust boundary",
            "authentication",
        ]
    )


class LabelTaxonomyConfig(BaseModel):
    """Repository-specific GitHub label taxonomy applied when publishing refined Epics & Stories."""

    types: list[str] = Field(default_factory=lambda: ["epic", "story"])
    areas: list[str] = Field(default_factory=list)
    platforms: list[str] = Field(default_factory=list)
    phases: list[str] = Field(default_factory=list)


class SanitizationConfig(BaseModel):
    """Optional clean-room regex checks preventing leaked repo/PR references."""

    enabled: bool = False
    forbidden_patterns: list[str] = Field(default_factory=list)


class TargetRepoRefinementConfig(BaseModel):
    """Optional `.factory.yml` `refinement:` policy block for repository-specific refinement rules."""

    skill: str | None = None
    skill_path: str | None = None
    adr_dir: str = "docs/adr"
    adr_triggers: ADRTriggersConfig = Field(default_factory=ADRTriggersConfig)
    layer_order: list[str] = Field(default_factory=list)
    collision_hotspots: list[CollisionHotspotConfig] = Field(default_factory=list)
    frozen_boundaries: list[str] = Field(default_factory=list)
    label_taxonomy: LabelTaxonomyConfig = Field(default_factory=LabelTaxonomyConfig)
    sanitization: SanitizationConfig = Field(default_factory=SanitizationConfig)
    standing_invariants: list[str] = Field(default_factory=list)

    @property
    def configured_skill(self) -> str | None:
        return self.skill_path or self.skill


class TargetRepoSkillsConfig(BaseModel):
    """Optional `.vibefab.yml` / `.factory.yml` overrides for repository phase skills."""

    # Map of canonical phase key -> skill name/relative path, or "disabled" for conditional phases.
    phases: dict[str, str] = Field(default_factory=dict)


class ResolvedVerificationHygieneConfig(BaseModel):
    """Effective verification hygiene & slow-test guardrail settings for a run."""

    max_single_test_seconds: float = 15.0
    fail_on_silent_skip_patterns: list[str] = Field(
        default_factory=_default_fail_on_silent_skip_patterns
    )
    strict_verification_hygiene: bool = False


class TargetRepoSystemAuditConfig(BaseModel):
    """Optional `.vibefab.yml` / `.factory.yml` overrides for holistic system audits."""

    skill: str | None = None
    skill_path: str | None = None

    @property
    def configured_skill(self) -> str | None:
        return self.skill_path or self.skill


class TargetRepoConfig(BaseModel):
    """Contract loaded from `.factory.yml` or auto-detected from repository files."""

    stack: str = "generic"
    commands: TargetRepoCommands = Field(default_factory=TargetRepoCommands)
    timeouts: TargetRepoTimeouts = Field(default_factory=TargetRepoTimeouts)
    protected_paths: list[str] = Field(default_factory=_default_protected_paths)
    adversarial_security_paths: list[str] = Field(
        default_factory=_default_adversarial_security_paths
    )
    conformance_suites: list[str] = Field(default_factory=_default_conformance_suites)
    ban_production_stubs: bool = True
    uat: TargetRepoUATConfig = Field(default_factory=TargetRepoUATConfig)
    refinement: TargetRepoRefinementConfig = Field(default_factory=TargetRepoRefinementConfig)
    system_audit: TargetRepoSystemAuditConfig = Field(default_factory=TargetRepoSystemAuditConfig)
    skills: TargetRepoSkillsConfig = Field(default_factory=TargetRepoSkillsConfig)
    sandbox: TargetRepoSandboxConfig | None = None
    max_single_test_seconds: float | None = Field(default=None, ge=0.0)
    fail_on_silent_skip_patterns: list[str] | None = None
    strict_verification_hygiene: bool | None = None
    source: str = "auto-detected"

    @model_validator(mode="before")
    @classmethod
    def _accept_merge_section(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        data = dict(value)
        if "merge" in data and "uat" not in data:
            data["uat"] = data.pop("merge")
        vh = data.get("verification_hygiene")
        if isinstance(vh, dict):
            for key in (
                "max_single_test_seconds",
                "fail_on_silent_skip_patterns",
                "strict_verification_hygiene",
            ):
                if key in vh and key not in data:
                    data[key] = vh[key]
        return data

    @field_validator("fail_on_silent_skip_patterns")
    @classmethod
    def _check_silent_skip_patterns(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        return _validate_regex_patterns(value)

    @property
    def merge(self) -> TargetRepoUATConfig:
        """Canonical alias for the Merge gate configuration in `.factory.yml`."""
        return self.uat

    @classmethod
    def load_or_detect(
        cls,
        repo_path: Path,
        override_path: Path | None = None,
    ) -> TargetRepoConfig:
        """Load `.vibefab.yml` (or legacy `.factory.yml`) from override path or target repo, else auto-detect stack."""
        candidate_paths: list[tuple[Path, str]] = []
        if override_path is not None:
            candidate_paths.append((override_path, f"override:{override_path}"))
        candidate_paths.append((repo_path / ".vibefab.yml", ".vibefab.yml"))
        candidate_paths.append((repo_path / ".vibefab.yaml", ".vibefab.yaml"))
        candidate_paths.append((repo_path / ".factory.yml", ".factory.yml"))
        candidate_paths.append((repo_path / ".factory.yaml", ".factory.yaml"))

        for path, source_label in candidate_paths:
            if path.is_file():
                raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                if not isinstance(raw, dict):
                    raise ValueError(f"Expected YAML mapping in {path}")
                raw["source"] = source_label
                return cls.model_validate(raw)

        return cls.auto_detect(repo_path)

    @classmethod
    def auto_detect(cls, repo_path: Path) -> TargetRepoConfig:
        """Infer standard verification commands for Python, Node/TS, Rust, or Go repos."""
        if (repo_path / "pyproject.toml").is_file() or (repo_path / "pytest.ini").is_file():
            pyproject_text = ""
            if (repo_path / "pyproject.toml").is_file():
                pyproject_text = (repo_path / "pyproject.toml").read_text(encoding="utf-8")
            lint_cmd = "ruff check ." if "ruff" in pyproject_text else ""
            typecheck_cmd = "mypy ." if "mypy" in pyproject_text else ""
            return cls(
                stack="python",
                commands=TargetRepoCommands(
                    lint=lint_cmd,
                    typecheck=typecheck_cmd,
                    test="pytest -q",
                ),
                source="auto-detected:python",
            )

        package_json = repo_path / "package.json"
        if package_json.is_file():
            scripts: dict[str, str] = {}
            try:
                data = json.loads(package_json.read_text(encoding="utf-8"))
                scripts = data.get("scripts", {}) if isinstance(data, dict) else {}
            except json.JSONDecodeError:
                scripts = {}
            return cls(
                stack="node",
                commands=TargetRepoCommands(
                    lint="npm run lint" if "lint" in scripts else "",
                    typecheck="npm run typecheck" if "typecheck" in scripts else "",
                    test="npm test" if "test" in scripts else "",
                    build="npm run build" if "build" in scripts else "",
                ),
                source="auto-detected:node",
            )

        if (repo_path / "Cargo.toml").is_file():
            return cls(
                stack="rust",
                commands=TargetRepoCommands(
                    lint="cargo fmt --all -- --check && cargo clippy --all-targets",
                    test="cargo test",
                    build="cargo build",
                ),
                source="auto-detected:rust",
            )

        if (repo_path / "go.mod").is_file():
            return cls(
                stack="go",
                commands=TargetRepoCommands(
                    lint="go vet ./...",
                    test="go test ./...",
                    build="go build ./...",
                ),
                source="auto-detected:go",
            )

        return cls(stack="generic", commands=TargetRepoCommands(), source="auto-detected:generic")


def resolve_verification_hygiene(
    guardrails: GuardrailsConfig | None = None,
    target_config: TargetRepoConfig | None = None,
) -> ResolvedVerificationHygieneConfig:
    """Resolve effective verification hygiene settings from `GuardrailsConfig` + `TargetRepoConfig`."""
    base = guardrails or GuardrailsConfig()
    max_single = (
        target_config.max_single_test_seconds
        if (target_config is not None and target_config.max_single_test_seconds is not None)
        else base.max_single_test_seconds
    )
    patterns = (
        list(target_config.fail_on_silent_skip_patterns)
        if (target_config is not None and target_config.fail_on_silent_skip_patterns is not None)
        else list(base.fail_on_silent_skip_patterns)
    )
    strict = (
        target_config.strict_verification_hygiene
        if (target_config is not None and target_config.strict_verification_hygiene is not None)
        else base.strict_verification_hygiene
    )
    return ResolvedVerificationHygieneConfig(
        max_single_test_seconds=max_single,
        fail_on_silent_skip_patterns=patterns,
        strict_verification_hygiene=strict,
    )


def load_repo_agent_instructions(repo_path: Path, max_chars: int = 6000) -> tuple[str, str]:
    """Load target repository AGENTS.md (or CLAUDE.md fallback) if present."""
    for filename in ("AGENTS.md", "CLAUDE.md"):
        candidate = repo_path / filename
        if candidate.is_file():
            content = candidate.read_text(encoding="utf-8", errors="replace").strip()
            if content:
                if len(content) > max_chars:
                    content = content[:max_chars] + "\n... [truncated]"
                return filename, content
    return "", ""
