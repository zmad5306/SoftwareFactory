"""Extensible external UAT / acceptance review subsystem."""

from software_factory.uat.antigravity import (
    ANTIGRAVITY_EFFORT_ALIASES,
    ANTIGRAVITY_MODEL_ALIASES,
    AntigravityCLIProvider,
)
from software_factory.uat.base import (
    ExternalUATProvider,
    UATProviderRegistry,
    extract_verdict_from_payload,
    extract_verdict_from_text,
)
from software_factory.uat.claude import ClaudeCLIProvider
from software_factory.uat.codex import CodexCLIProvider
from software_factory.uat.custom_command import CustomCommandUATProvider, MockExternalUATProvider
from software_factory.uat.executor import (
    ExternalUATExecutionOutcome,
    build_default_uat_registry,
    count_prior_uat_rejections,
    default_uat_registry,
    execute_external_uat,
    render_uat_pr_comment,
)
from software_factory.uat.models import (
    UAT_APPROVAL_MARKER,
    UAT_COMMENT_MARKER,
    UAT_CONTRACT_VERSION,
    UAT_REJECTION_MARKER,
    ExternalUATRequest,
    ExternalUATRunResult,
    ExternalUATVerdict,
    ResolvedUATSettings,
    ResolvedUATSkill,
    UATCriterionCheck,
    UATFinding,
    UATProviderError,
    uat_verdict_json_schema,
)
from software_factory.uat.skill import (
    CONVENTION_SKILL_PATHS,
    build_uat_prompt,
    discover_uat_skill,
    resolve_uat_settings,
)

__all__ = [
    "ANTIGRAVITY_EFFORT_ALIASES",
    "ANTIGRAVITY_MODEL_ALIASES",
    "CONVENTION_SKILL_PATHS",
    "UAT_APPROVAL_MARKER",
    "UAT_COMMENT_MARKER",
    "UAT_CONTRACT_VERSION",
    "UAT_REJECTION_MARKER",
    "AntigravityCLIProvider",
    "ClaudeCLIProvider",
    "CodexCLIProvider",
    "CustomCommandUATProvider",
    "ExternalUATExecutionOutcome",
    "ExternalUATProvider",
    "ExternalUATRequest",
    "ExternalUATRunResult",
    "ExternalUATVerdict",
    "MockExternalUATProvider",
    "ResolvedUATSettings",
    "ResolvedUATSkill",
    "UATCriterionCheck",
    "UATFinding",
    "UATProviderError",
    "UATProviderRegistry",
    "build_default_uat_registry",
    "build_uat_prompt",
    "count_prior_uat_rejections",
    "default_uat_registry",
    "discover_uat_skill",
    "execute_external_uat",
    "extract_verdict_from_payload",
    "extract_verdict_from_text",
    "render_uat_pr_comment",
    "resolve_uat_settings",
    "uat_verdict_json_schema",
]
