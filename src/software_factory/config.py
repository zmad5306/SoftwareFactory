"""Configuration schemas and target-repository stack auto-detection."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator

from software_factory.models import RoleName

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


class GuardrailsConfig(BaseModel):
    """Execution, cost, wall-clock, and progress/stagnation safety limits."""

    max_stagnant_cycles: int = 3
    max_consecutive_same_local_failures: int = 2
    # Optional hard safety ceiling on total rework cycles (0 = unbounded; rely on
    # progress/stagnation detection + wall-clock + token/cost caps).
    max_rework_cycles: int = 0
    # Wall-clock cap per issue run in seconds (default 45 minutes; 0 = unlimited).
    max_wall_time_seconds: int = 2700
    # Uncached token cap across all phases + rework cycles (0 = unlimited).
    max_tokens_per_issue: int = 1_000_000
    max_cost_usd_per_issue: float = 2.50
    command_timeout_seconds: int = 120
    # When escalating to status:needs-human, save the worktree diff artifact and
    # checkpoint uncommitted edits on the local branch before removing the worktree dir.
    preserve_wip_on_escalation: bool = True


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


def _default_grooming_providers() -> dict[str, dict[str, Any]]:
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


class GroomingConfig(BaseModel):
    """Configuration for the frontier-model Grooming Studio workflow."""

    enabled: bool = True
    provider: str = DEFAULT_UAT_PROVIDER
    model: str = DEFAULT_UAT_MODEL
    effort: str = DEFAULT_UAT_EFFORT
    auditor_model: str | None = None
    auditor_effort: str | None = None
    skill: str | None = None
    timeout_seconds: int = 600
    default_queue_label: Literal["status:ready", "status:backlog"] = "status:ready"
    adr_default_mode: Literal["adr_pr_first", "inline_with_stories"] = "adr_pr_first"
    link_github_sub_issues: bool = True
    max_stories_per_epic: int = 12
    providers: dict[str, dict[str, Any]] = Field(default_factory=_default_grooming_providers)

    @model_validator(mode="before")
    @classmethod
    def _default_model_for_provider(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        return _apply_provider_default_model(dict(value))

    def provider_options(self, provider_name: str) -> dict[str, Any]:
        """Return provider-specific config merged with built-in defaults if applicable."""
        return _merge_provider_options(_default_grooming_providers(), self.providers, provider_name)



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


class FactoryConfig(BaseModel):
    """Top-level configuration loaded from `factory.yml`."""

    target_repo: str
    default_branch: str = "main"
    state_dir: Path = Path(".factory-state")
    repos_dir: Path | None = None
    poll_interval_seconds: int = 45
    active_profile: str = "local"
    profiles: dict[str, ModelProfile] = Field(default_factory=_default_profiles)
    guardrails: GuardrailsConfig = Field(default_factory=GuardrailsConfig)
    external_uat: ExternalUATConfig = Field(default_factory=ExternalUATConfig)
    rescope: RescopeConfig = Field(default_factory=RescopeConfig)
    fallback: FallbackConfig = Field(default_factory=FallbackConfig)
    grooming: GroomingConfig = Field(default_factory=GroomingConfig)
    github: GitHubConfig = Field(default_factory=GitHubConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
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
        return data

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
    def workspaces_dir(self) -> Path:
        return self.state_dir / "workspaces"

    @property
    def grooming_worktrees_dir(self) -> Path:
        return self.state_dir / "grooming-worktrees"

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
    """High-contention file/pattern tracked in the Grooming Studio Collision Radar."""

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
    """Conditions that trigger the Design-Only ADR Gate in Grooming Studio."""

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
    """Repository-specific GitHub label taxonomy applied when publishing groomed Epics & Stories."""

    types: list[str] = Field(default_factory=lambda: ["epic", "story"])
    areas: list[str] = Field(default_factory=list)
    platforms: list[str] = Field(default_factory=list)
    phases: list[str] = Field(default_factory=list)


class SanitizationConfig(BaseModel):
    """Optional clean-room regex checks preventing leaked repo/PR references."""

    enabled: bool = False
    forbidden_patterns: list[str] = Field(default_factory=list)


class TargetRepoGroomingConfig(BaseModel):
    """Optional `.factory.yml` `grooming:` policy block for repository-specific grooming rules."""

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


class TargetRepoConfig(BaseModel):
    """Contract loaded from `.factory.yml` or auto-detected from repository files."""

    stack: str = "generic"
    commands: TargetRepoCommands = Field(default_factory=TargetRepoCommands)
    timeouts: TargetRepoTimeouts = Field(default_factory=TargetRepoTimeouts)
    protected_paths: list[str] = Field(default_factory=_default_protected_paths)
    uat: TargetRepoUATConfig = Field(default_factory=TargetRepoUATConfig)
    grooming: TargetRepoGroomingConfig = Field(default_factory=TargetRepoGroomingConfig)
    source: str = "auto-detected"

    @model_validator(mode="before")
    @classmethod
    def _accept_merge_section(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        data = dict(value)
        if "merge" in data and "uat" not in data:
            data["uat"] = data.pop("merge")
        return data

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
        """Load `.factory.yml` from override path or target repo, else auto-detect stack."""
        candidate_paths: list[tuple[Path, str]] = []
        if override_path is not None:
            candidate_paths.append((override_path, f"override:{override_path}"))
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
