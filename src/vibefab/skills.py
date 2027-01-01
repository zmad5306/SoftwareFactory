"""Phase Skill Interface contracts, repo validation gate, prompt composition, and Frontier onboarding."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import yaml
from pydantic import BaseModel, Field

from vibefab.config import (
    FactoryConfig,
    FrontierTierName,
    TargetRepoConfig,
    canonical_provider_name,
    load_repo_agent_instructions,
    resolve_frontier_tier,
)
from vibefab.frontier import (
    FrontierProvider,
    FrontierProviderError,
    FrontierProviderRegistry,
    FrontierTurnRequest,
    FrontierTurnResult,
    MockFrontierProvider,
    default_frontier_registry,
)
from vibefab.models import RoleName, TokenUsage
from vibefab.roles.prompts import ROLE_SYSTEM_PROMPTS
from vibefab.uat.skill import CONVENTION_SKILL_PATHS as MERGE_CONVENTION_PATHS
from vibefab.uat.skill import discover_uat_skill

if TYPE_CHECKING:
    from vibefab.github_client import GitHubControlPlane
    from vibefab.workspace.base import WorkspaceRunner

logger = logging.getLogger(__name__)

SKILL_CONTRACT_VERSION = "1.0"
SUPPORTED_CONTRACT_VERSIONS: frozenset[str] = frozenset({"1.0", "1"})
ONBOARD_BRANCH_NAME = "vibefab/onboard-phase-skills"

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)
_IGNORED_SCAN_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".venv",
        "venv",
        "node_modules",
        "target",
        "dist",
        "build",
        "__pycache__",
        ".vibefab-state",
        ".factory-state",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)
_UI_EXTENSIONS: frozenset[str] = frozenset({".tsx", ".jsx", ".vue", ".svelte", ".css", ".scss"})
_UI_DIR_NAMES: frozenset[str] = frozenset(
    {"ui", "frontend", "web", "components", "pages", "views", "desktop"}
)
_SYSTEM_AUDIT_CONVENTION_PATHS: tuple[str, ...] = (
    ".agents/skills/vibefab-system-audit/SKILL.md",
    ".vibefab/skills/system-audit/SKILL.md",
    ".agents/skills/factory-system-audit/SKILL.md",
    ".agents/skills/system-audit/SKILL.md",
    ".factory/skills/system-audit/SKILL.md",
)
_PARENT_ACCEPT_CONVENTION_PATHS: tuple[str, ...] = (
    ".agents/skills/vibefab-parent-accept/SKILL.md",
    ".vibefab/skills/parent-accept/SKILL.md",
    ".agents/skills/factory-parent-accept/SKILL.md",
    ".agents/skills/parent-accept/SKILL.md",
    ".factory/skills/parent-accept/SKILL.md",
)
_PHASE_ALIASES: dict[str, str] = {
    "spec": "spec",
    "product_owner": "spec",
    "plan": "plan",
    "architect": "plan",
    "build": "build",
    "developer": "build",
    "test": "test",
    "qa": "test",
    "qa_tester": "test",
    "code_review": "code_review",
    "code-review": "code_review",
    "code_reviewer": "code_review",
    "security_review": "security_review",
    "security-review": "security_review",
    "security_reviewer": "security_review",
    "ux_ui_review": "ux_ui_review",
    "ux-ui-review": "ux_ui_review",
    "ux_ui_reviewer": "ux_ui_review",
    "ui_review": "ux_ui_review",
    "accept": "accept",
    "internal_uat": "accept",
    "merge": "merge",
    "merge_gate": "merge",
    "uat": "merge",
    "external_uat": "merge",
    "system_audit": "system_audit",
    "system-audit": "system_audit",
    "holistic_audit": "system_audit",
    "system_auditor": "system_audit",
    "parent_accept": "parent_accept",
    "parent-accept": "parent_accept",
    "parent_acceptance": "parent_accept",
    "user_story_accept": "parent_accept",
    "user-story-accept": "parent_accept",
}


def normalize_phase_key(raw: str) -> str:
    """Normalize a phase name or legacy alias to its canonical phase skill key."""
    cleaned = raw.strip().lower().replace(" ", "_")
    if cleaned in _PHASE_ALIASES:
        return _PHASE_ALIASES[cleaned]
    underscored = cleaned.replace("-", "_")
    return _PHASE_ALIASES.get(underscored, underscored)


@dataclass(frozen=True)
class PhaseSkillContract:
    """VibeFab Phase Skill Interface specification for a single pipeline phase."""

    phase: str
    role: RoleName | None
    canonical_skill_name: str
    slug: str
    requirement: Literal["core", "conditional", "optional"]
    read_only: bool
    max_chars: int
    summary: str
    expected_sections: tuple[str, ...]
    convention_paths: tuple[str, ...]

    @property
    def default_rel_path(self) -> str:
        return self.convention_paths[0]


def _default_conventions(slug: str) -> tuple[str, ...]:
    return (
        f".agents/skills/vibefab-{slug}/SKILL.md",
        f".vibefab/skills/{slug}/SKILL.md",
        f".agents/skills/factory-{slug}/SKILL.md",
    )


PHASE_SKILL_CONTRACTS: dict[str, PhaseSkillContract] = {
    "spec": PhaseSkillContract(
        phase="spec",
        role=RoleName.SPEC,
        canonical_skill_name="vibefab-spec",
        slug="spec",
        requirement="core",
        read_only=True,
        max_chars=4000,
        summary=(
            "Defines Human-Story granularity rules (accept cohesive end-to-end features ~300-1,800 LOC; "
            "rescope only multi-feature epics or parity-breaking/unwired work) and Acceptance Criteria standards."
        ),
        expected_sections=("Scope Boundaries", "Acceptance Criteria Standards", "Blockers"),
        convention_paths=_default_conventions("spec"),
    ),
    "plan": PhaseSkillContract(
        phase="plan",
        role=RoleName.PLAN,
        canonical_skill_name="vibefab-plan",
        slug="plan",
        requirement="core",
        read_only=True,
        max_chars=5000,
        summary=(
            "Defines architecture rules, frozen boundaries, risk triggers, strict `files_to_modify` "
            "(enforced as Build's write allowlist), issue-specific `build_brief`, fast `targeted_test_command`, "
            "and seam-aligned `build_steps` (~150-400 LOC each on one branch for stories >400 LOC)."
        ),
        expected_sections=(
            "Architecture & Boundaries",
            "Risk Surface Tagging",
            "Compiling the Build Brief",
            "Multi-Step Decomposition & Targeted Tests",
        ),
        convention_paths=_default_conventions("plan"),
    ),
    "build": PhaseSkillContract(
        phase="build",
        role=RoleName.BUILD,
        canonical_skill_name="vibefab-build",
        slug="build",
        requirement="core",
        read_only=False,
        max_chars=2500,
        summary=(
            "Compact micro-skill for local Build harness mechanics: follow Symbol Compass & Plan's "
            "`build_brief`, honor Multi-Step Build Progress scope and `files_to_modify` write allowlist, "
            "iterate with `targeted_test_command`, and ship zero production stubs."
        ),
        expected_sections=(
            "Fast Iteration Loop",
            "Pre-Handoff Verification",
            "Implementation Guardrails",
        ),
        convention_paths=_default_conventions("build"),
    ),
    "test": PhaseSkillContract(
        phase="test",
        role=RoleName.TEST,
        canonical_skill_name="vibefab-test",
        slug="test",
        requirement="core",
        read_only=False,
        max_chars=4000,
        summary=(
            "Defines verification commands, negative/edge-case coverage, conformance anti-carve-out rules, "
            "fail-closed verification hygiene, per-test latency (>15s) awareness, and sandbox sidecar usage."
        ),
        expected_sections=("Verification Commands", "Coverage & Edge-Case Bar"),
        convention_paths=_default_conventions("test"),
    ),
    "code_review": PhaseSkillContract(
        phase="code_review",
        role=RoleName.CODE_REVIEW,
        canonical_skill_name="vibefab-code-review",
        slug="code-review",
        requirement="core",
        read_only=True,
        max_chars=4000,
        summary=(
            "Defines repo-specific engineering quality, maintainability, lint/style, end-to-end wiring, "
            "and diff-minimality review criteria."
        ),
        expected_sections=("Code Quality Checklist", "Automatic Rejection Criteria"),
        convention_paths=_default_conventions("code-review"),
    ),
    "security_review": PhaseSkillContract(
        phase="security_review",
        role=RoleName.SECURITY_REVIEW,
        canonical_skill_name="vibefab-security-review",
        slug="security-review",
        requirement="conditional",
        read_only=True,
        max_chars=4500,
        summary=(
            "Defines adversarial threat-model checks (input binding/malleability, pre-auth DoS ceilings, "
            "concurrency/TOCTOU races, secret zeroization/lifetimes) and protected-path audit checklists."
        ),
        expected_sections=("Security Invariants", "Protected Path Checks"),
        convention_paths=_default_conventions("security-review"),
    ),
    "ux_ui_review": PhaseSkillContract(
        phase="ux_ui_review",
        role=RoleName.UX_UI_REVIEW,
        canonical_skill_name="vibefab-ux-ui-review",
        slug="ux-ui-review",
        requirement="conditional",
        read_only=True,
        max_chars=4000,
        summary=(
            "Defines repo-specific UI/UX copy, accessibility, layout/overflow, and headless "
            "screenshot review criteria."
        ),
        expected_sections=("UX & Copy Rules", "Layout & Accessibility Checks"),
        convention_paths=_default_conventions("ux-ui-review"),
    ),
    "accept": PhaseSkillContract(
        phase="accept",
        role=RoleName.ACCEPT,
        canonical_skill_name="vibefab-accept",
        slug="accept",
        requirement="core",
        read_only=True,
        max_chars=4500,
        summary=(
            "Defines local AI pre-PR acceptance, issue-to-User-Story alignment, repository "
            "architecture/layer fit, and surgical file-anchored rejection feedback before opening a PR."
        ),
        expected_sections=("Acceptance Checklist", "Repo & Story Fit", "Evidence Standards"),
        convention_paths=_default_conventions("accept"),
    ),
    "merge": PhaseSkillContract(
        phase="merge",
        role=RoleName.MERGE,
        canonical_skill_name="vibefab-merge",
        slug="merge",
        requirement="conditional",
        read_only=True,
        max_chars=12000,
        summary=(
            "Defines final Merge gate review: trust verified `CommandEvidence` on PR HEAD SHA, "
            "audit Mock-Echo protocol fidelity, enforce Conformance Anti-Carve-Out & end-to-end wiring, "
            "and execute consolidated Adversarial Security checks on high-risk paths."
        ),
        expected_sections=("Verification Gates", "Final Audit Checklist", "Verdict Rules"),
        convention_paths=MERGE_CONVENTION_PATHS,
    ),
    "system_audit": PhaseSkillContract(
        phase="system_audit",
        role=None,
        canonical_skill_name="vibefab-system-audit",
        slug="system-audit",
        requirement="optional",
        read_only=True,
        max_chars=8000,
        summary=(
            "Optional repo-specific holistic whole-repo audit overlay inspected across architecture, "
            "backend parity, end-to-end wiring, security, protocol fidelity, and test hygiene."
        ),
        expected_sections=(
            "Architectural & Wiring Lenses",
            "Parity & Protocol Checks",
            "Security & Verification Hygiene",
        ),
        convention_paths=_SYSTEM_AUDIT_CONVENTION_PATHS,
    ),
    "parent_accept": PhaseSkillContract(
        phase="parent_accept",
        role=None,
        canonical_skill_name="vibefab-parent-accept",
        slug="parent-accept",
        requirement="optional",
        read_only=True,
        max_chars=8000,
        summary=(
            "Optional repo-specific final User Story (Parent Acceptance) review overlay defining "
            "end-to-end integration checks, architectural invariants, and follow-up scope discipline "
            "when all child stories of a parent User Story have merged."
        ),
        expected_sections=(
            "User Story Acceptance Bar",
            "End-to-End Integration Checks",
            "Scope & Follow-Up Discipline",
        ),
        convention_paths=_PARENT_ACCEPT_CONVENTION_PATHS,
    ),
}

ORDERED_PHASE_KEYS: tuple[str, ...] = tuple(PHASE_SKILL_CONTRACTS.keys())


class ResolvedPhaseSkill(BaseModel):
    """A validated repository skill resolved for a specific VibeFab phase."""

    phase: str
    name: str
    path: str | None = None
    source: Literal["repo_config", "convention", "frontmatter", "frontier_onboard", "scaffold"] = (
        "convention"
    )
    description: str = ""
    contract_version: str = SKILL_CONTRACT_VERSION
    instructions: str = ""
    char_count: int = 0
    max_chars: int = 4000
    warnings: list[str] = Field(default_factory=list)


class PhaseSkillStatus(BaseModel):
    """Validation status for a single phase in a repository's skill readiness report."""

    phase: str
    canonical_skill_name: str
    expected_path: str
    requirement: Literal["core", "conditional", "optional"]
    required: bool
    status: Literal["ok", "missing", "invalid", "disabled", "optional_missing"]
    reason: str = ""
    skill_name: str | None = None
    skill_path: str | None = None
    source: str | None = None
    contract_version: str | None = None
    char_count: int = 0
    max_chars: int = 4000
    errors: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class RepoSkillValidationReport(BaseModel):
    """Aggregated readiness report for all VibeFab Phase Skill contracts in a target repo."""

    ready: bool
    contract_version: str = SKILL_CONTRACT_VERSION
    repo_path: str = ""
    detected_stack: str = "generic"
    has_agents_md: bool = False
    agents_md_path: str | None = None
    is_greenfield: bool = False
    has_ui_surfaces: bool = False
    has_security_surfaces: bool = True
    merge_enabled: bool = False
    phases: list[PhaseSkillStatus] = Field(default_factory=list)
    missing_required: list[str] = Field(default_factory=list)
    invalid_required: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    resolved_skills: dict[str, ResolvedPhaseSkill] = Field(default_factory=dict)

    def summary_line(self) -> str:
        ok_count = sum(1 for p in self.phases if p.status == "ok")
        req_count = sum(1 for p in self.phases if p.required)
        req_ok = sum(1 for p in self.phases if p.required and p.status == "ok")
        agents_note = "" if self.has_agents_md else ", missing AGENTS.md"
        if self.ready:
            return f"Ready ({req_ok}/{req_count} required skills valid, {ok_count} total{agents_note})"
        missing = len(self.missing_required)
        invalid = len(self.invalid_required)
        parts = []
        if missing:
            parts.append(f"{missing} missing")
        if invalid:
            parts.append(f"{invalid} invalid")
        if not self.has_agents_md:
            parts.append("no AGENTS.md")
        return f"Onboarding needed ({', '.join(parts)}; {req_ok}/{req_count} required valid)"


class SkillGateError(RuntimeError):
    """Raised when strict skill validation fails before running a pipeline."""

    def __init__(self, message: str, report: RepoSkillValidationReport) -> None:
        super().__init__(message)
        self.report = report


class GeneratedPhaseSkillPayload(BaseModel):
    """Single generated phase skill returned by Frontier onboarding or template scaffolding."""

    phase: str
    name: str = ""
    description: str = ""
    markdown: str


class SkillOnboardingResult(BaseModel):
    """Result of onboarding a repository's phase skills (via Frontier or deterministic templates)."""

    provider: str
    model: str = ""
    effort: str = ""
    used_frontier: bool = True
    summary: str = ""
    target_phases: list[str] = Field(default_factory=list)
    written_paths: list[str] = Field(default_factory=list)
    generated_skills: dict[str, ResolvedPhaseSkill] = Field(default_factory=dict)
    generated_agents_md: str = ""
    validation_before: RepoSkillValidationReport
    validation_after: RepoSkillValidationReport
    branch_name: str = ""
    pr_number: int | None = None
    pr_url: str = ""
    usage: TokenUsage = Field(default_factory=TokenUsage)
    warnings: list[str] = Field(default_factory=list)


class OnboardingInterviewOption(BaseModel):
    """Selectable option for a Grill Me onboarding interview question."""

    id: str
    label: str
    description: str = ""
    recommended: bool = False


class OnboardingInterviewExchange(BaseModel):
    """One answered Q&A turn in the Grill Me repository onboarding interview."""

    question: str
    topic: str = ""
    why_it_matters: str = ""
    answer: str = ""
    selected_option_id: str | None = None
    options: list[OnboardingInterviewOption] = Field(default_factory=list)


class OnboardingInterviewTurn(BaseModel):
    """Structured result of a single Grill Me onboarding interview turn."""

    done: bool = False
    provider: str = "frontier"
    model: str = ""
    effort: str = ""
    summary: str = ""
    question: str = ""
    topic: str = ""
    why_it_matters: str = ""
    options: list[OnboardingInterviewOption] = Field(default_factory=list)
    recommended_option_id: str | None = None
    decisions_locked: list[str] = Field(default_factory=list)
    turn_number: int = 1
    max_turns: int = 5
    usage: TokenUsage = Field(default_factory=TokenUsage)


def detect_repo_ui_surfaces(repo_path: Path, target_config: TargetRepoConfig) -> bool:
    """Heuristically determine whether a repository has user-facing web or desktop UI surfaces."""
    if (
        target_config.sandbox is not None
        and target_config.sandbox.ui_verification is not None
        and target_config.sandbox.ui_verification.enabled
    ):
        return True

    if not repo_path.is_dir():
        return False

    # Inspect package.json dependencies for common frontend/desktop frameworks.
    pkg_json = repo_path / "package.json"
    if pkg_json.is_file():
        try:
            raw_pkg = pkg_json.read_text(encoding="utf-8", errors="replace").lower()
            if any(
                marker in raw_pkg
                for marker in (
                    '"react"',
                    '"vue"',
                    '"svelte"',
                    '"next"',
                    '"vite"',
                    '"@tauri-apps/',
                    '"electron"',
                )
            ):
                return True
        except OSError:
            pass

    # Bounded shallow scan for UI directories/extensions or Tauri desktop configs.
    scanned = 0
    max_entries = 400
    stack: list[tuple[Path, int]] = [(repo_path, 0)]
    while stack and scanned < max_entries:
        current, depth = stack.pop()
        if depth > 4:
            continue
        try:
            entries = sorted(current.iterdir(), key=lambda p: p.name)
        except OSError:
            continue
        for entry in entries:
            scanned += 1
            if scanned > max_entries:
                break
            name = entry.name
            if name in _IGNORED_SCAN_DIRS:
                continue
            lower = name.lower()
            if entry.is_dir():
                if lower in _UI_DIR_NAMES or "desktop" in lower or "frontend" in lower:
                    # Confirm directory contains source files rather than being empty.
                    try:
                        if any(entry.iterdir()):
                            return True
                    except OSError:
                        pass
                if not name.startswith("."):
                    stack.append((entry, depth + 1))
            elif entry.is_file() and (
                entry.suffix.lower() in _UI_EXTENSIONS or lower == "tauri.conf.json"
            ):
                return True
    return False


def _parse_frontmatter(raw: str) -> tuple[dict[str, Any], str, list[str]]:
    """Parse YAML frontmatter and markdown body from a SKILL.md string."""
    warnings: list[str] = []
    match = _FRONTMATTER_RE.match(raw)
    if not match:
        return {}, raw.strip(), ["Missing YAML frontmatter block (`--- ... ---`)."]
    try:
        loaded = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        return {}, raw[match.end() :].strip(), [f"Invalid YAML frontmatter: {exc}"]
    if not isinstance(loaded, dict):
        return {}, raw[match.end() :].strip(), ["YAML frontmatter must be a key-value mapping."]
    body = raw[match.end() :].strip()
    return loaded, body, warnings


def _extract_declared_phase(frontmatter: dict[str, Any]) -> str | None:
    for key in ("vibefab_phase", "phase", "vibefab_role", "factory_role", "software_factory_role"):
        val = frontmatter.get(key)
        if val is not None and str(val).strip():
            return normalize_phase_key(str(val))
    return None


def _scan_frontmatter_for_phase(repo_path: Path, phase: str) -> Path | None:
    skills_root = repo_path / ".agents" / "skills"
    if not skills_root.is_dir():
        return None
    for skill_md in sorted(skills_root.glob("*/SKILL.md")):
        try:
            raw = skill_md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        fm, _body, _errs = _parse_frontmatter(raw)
        declared = _extract_declared_phase(fm)
        if declared == phase:
            return skill_md
    return None


def _resolve_explicit_phase_path(repo_path: Path, spec: str) -> Path | None:
    cleaned = spec.strip()
    stripped = cleaned.lstrip("/")
    direct = repo_path / cleaned
    if direct.is_file():
        return direct
    if direct.is_dir() and (direct / "SKILL.md").is_file():
        return direct / "SKILL.md"
    if "/" not in stripped and "\\" not in stripped:
        for base in (
            repo_path / ".agents" / "skills",
            repo_path / ".vibefab" / "skills",
            repo_path / ".factory" / "skills",
        ):
            candidate = base / stripped / "SKILL.md"
            if candidate.is_file():
                return candidate
    return None


def _validate_skill_file(
    *,
    skill_file: Path,
    repo_path: Path,
    contract: PhaseSkillContract,
    source: Literal["repo_config", "convention", "frontmatter"],
) -> tuple[ResolvedPhaseSkill | None, list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    try:
        raw = skill_file.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        return None, [f"Failed to read skill file {skill_file}: {exc}"], []

    fm, body, fm_errors = _parse_frontmatter(raw)
    if fm_errors:
        errors.extend(fm_errors)

    declared_phase = _extract_declared_phase(fm)
    if declared_phase is None:
        if contract.phase in {"merge", "system_audit", "parent_accept"}:
            warnings.append(
                f"Missing `vibefab_phase: {contract.phase}` in frontmatter (accepted for legacy {contract.phase} skill)."
            )
        else:
            errors.append(
                f"Frontmatter must declare `vibefab_phase: {contract.phase}`."
            )
    elif declared_phase != contract.phase:
        errors.append(
            f"Frontmatter declares phase `{declared_phase}` but expected `{contract.phase}`."
        )

    raw_version = fm.get("contract_version")
    version_str = str(raw_version).strip() if raw_version is not None else ""
    if not version_str:
        if contract.phase in {"merge", "system_audit", "parent_accept"}:
            version_str = SKILL_CONTRACT_VERSION
            warnings.append(
                f"Missing `contract_version: \"{SKILL_CONTRACT_VERSION}\"` (defaulted for legacy {contract.phase} skill)."
            )
        else:
            errors.append(
                f"Frontmatter must declare `contract_version: \"{SKILL_CONTRACT_VERSION}\"`."
            )
    elif version_str not in SUPPORTED_CONTRACT_VERSIONS:
        errors.append(
            f"Unsupported `contract_version: \"{version_str}\"` "
            f"(supported: {', '.join(sorted(SUPPORTED_CONTRACT_VERSIONS))})."
        )

    if not body:
        errors.append("Skill body is empty; provide concrete repository instructions.")

    char_count = len(body)
    if char_count > contract.max_chars:
        errors.append(
            f"Skill body is {char_count} chars, exceeding the {contract.phase} phase budget of "
            f"{contract.max_chars} chars (keep phase skills concise for local-model context)."
        )

    try:
        rel_path = str(skill_file.resolve().relative_to(repo_path.resolve())).replace("\\", "/")
    except ValueError:
        rel_path = str(skill_file)

    name = str(fm.get("name") or skill_file.parent.name or contract.canonical_skill_name).strip()
    description = str(fm.get("description") or "").strip()

    if errors:
        return None, errors, warnings

    resolved = ResolvedPhaseSkill(
        phase=contract.phase,
        name=name,
        path=rel_path,
        source=source,
        description=description,
        contract_version=version_str or SKILL_CONTRACT_VERSION,
        instructions=body,
        char_count=char_count,
        max_chars=contract.max_chars,
        warnings=list(warnings),
    )
    return resolved, [], warnings


def validate_repo_skills(
    repo_path: Path,
    target_config: TargetRepoConfig | None = None,
    *,
    factory_config: FactoryConfig | None = None,
) -> RepoSkillValidationReport:
    """Inspect a repository and validate all Phase Skill contracts with smart conditional rules."""
    resolved_repo_path = repo_path.resolve()
    cfg = target_config or TargetRepoConfig.load_or_detect(resolved_repo_path)

    has_ui = detect_repo_ui_surfaces(resolved_repo_path, cfg)
    has_security = bool(cfg.protected_paths)
    merge_enabled = bool(
        (cfg.uat.enabled if cfg.uat.enabled is not None else False)
        or (factory_config.external_uat.enabled if factory_config is not None else False)
    )
    agents_source, _agents_text = load_repo_agent_instructions(resolved_repo_path)
    has_agents_md = bool(agents_source)
    is_greenfield = cfg.stack == "generic" and not has_agents_md

    configured_phases: dict[str, str] = {}
    for raw_k, raw_v in cfg.skills.phases.items():
        configured_phases[normalize_phase_key(raw_k)] = raw_v.strip()

    phase_statuses: list[PhaseSkillStatus] = []
    missing_required: list[str] = []
    invalid_required: list[str] = []
    all_warnings: list[str] = []
    resolved_skills: dict[str, ResolvedPhaseSkill] = {}

    for phase_key in ORDERED_PHASE_KEYS:
        contract = PHASE_SKILL_CONTRACTS[phase_key]
        override_spec = configured_phases.get(phase_key, "")
        explicitly_disabled = override_spec.lower() in {"disabled", "off", "none", "false"}

        # Determine whether this phase is required for this repository.
        required = False
        reason = ""
        if contract.requirement == "core":
            required = True
            reason = "Core pipeline phase"
        elif contract.requirement == "optional":
            required = False
            if phase_key == "system_audit":
                reason = "Optional holistic whole-repo audit overlay (system_audit)"
            elif phase_key == "parent_accept":
                reason = "Optional final User Story (Parent Acceptance) review overlay (parent_accept)"
            else:
                reason = "Optional phase overlay"
        elif phase_key == "security_review":
            required = has_security and not explicitly_disabled
            reason = (
                "Disabled via .vibefab.yml/.factory.yml"
                if explicitly_disabled
                else ("Protected paths configured" if has_security else "No protected paths configured")
            )
        elif phase_key == "ux_ui_review":
            required = has_ui and not explicitly_disabled
            reason = (
                "Disabled via .vibefab.yml/.factory.yml"
                if explicitly_disabled
                else (
                    "UI/desktop surfaces detected"
                    if has_ui
                    else "No UI/desktop surfaces detected"
                )
            )
        elif phase_key == "merge":
            required = merge_enabled and not explicitly_disabled
            reason = (
                "Disabled via .vibefab.yml/.factory.yml"
                if explicitly_disabled
                else (
                    "Merge gate enabled"
                    if merge_enabled
                    else "Merge gate not enabled"
                )
            )

        if explicitly_disabled and contract.requirement != "core":
            phase_statuses.append(
                PhaseSkillStatus(
                    phase=phase_key,
                    canonical_skill_name=contract.canonical_skill_name,
                    expected_path=contract.default_rel_path,
                    requirement=contract.requirement,
                    required=False,
                    status="disabled",
                    reason=reason,
                    max_chars=contract.max_chars,
                )
            )
            continue

        # Locate the skill file.
        found_path: Path | None = None
        found_source: Literal["repo_config", "convention", "frontmatter"] = "convention"

        if override_spec and not explicitly_disabled:
            found_path = _resolve_explicit_phase_path(resolved_repo_path, override_spec)
            found_source = "repo_config"
            if found_path is None:
                err_msg = f"Configured skill override `{override_spec}` not found in repository."
                if required:
                    invalid_required.append(phase_key)
                phase_statuses.append(
                    PhaseSkillStatus(
                        phase=phase_key,
                        canonical_skill_name=contract.canonical_skill_name,
                        expected_path=contract.default_rel_path,
                        requirement=contract.requirement,
                        required=required,
                        status="invalid",
                        reason=reason,
                        max_chars=contract.max_chars,
                        errors=[err_msg],
                    )
                )
                continue

        if found_path is None and phase_key == "merge":
            discovered_merge = discover_uat_skill(
                resolved_repo_path,
                repo_skill=cfg.uat.configured_skill,
                factory_skill=(
                    factory_config.external_uat.skill if factory_config is not None else None
                ),
            )
            if discovered_merge is not None and discovered_merge.path:
                candidate = resolved_repo_path / discovered_merge.path
                if candidate.is_file():
                    found_path = candidate
                    found_source = (
                        "repo_config" if discovered_merge.source == "repo_config" else "convention"
                    )

        if found_path is None and phase_key == "system_audit":
            audit_spec = cfg.system_audit.configured_skill or (
                factory_config.system_audit.skill if factory_config is not None else None
            )
            if audit_spec:
                audit_candidate = _resolve_explicit_phase_path(resolved_repo_path, audit_spec)
                if audit_candidate is not None and audit_candidate.is_file():
                    found_path = audit_candidate
                    found_source = "repo_config"

        if found_path is None:
            for rel_candidate in contract.convention_paths:
                candidate = resolved_repo_path / rel_candidate
                if candidate.is_file():
                    found_path = candidate
                    found_source = "convention"
                    break

        if found_path is None:
            scanned = _scan_frontmatter_for_phase(resolved_repo_path, phase_key)
            if scanned is not None:
                found_path = scanned
                found_source = "frontmatter"

        if found_path is None:
            status_val: Literal["missing", "optional_missing"] = (
                "missing" if required else "optional_missing"
            )
            if required:
                missing_required.append(phase_key)
            phase_statuses.append(
                PhaseSkillStatus(
                    phase=phase_key,
                    canonical_skill_name=contract.canonical_skill_name,
                    expected_path=contract.default_rel_path,
                    requirement=contract.requirement,
                    required=required,
                    status=status_val,
                    reason=reason,
                    max_chars=contract.max_chars,
                )
            )
            continue

        resolved, errors, warnings = _validate_skill_file(
            skill_file=found_path,
            repo_path=resolved_repo_path,
            contract=contract,
            source=found_source,
        )
        for w in warnings:
            all_warnings.append(f"[{phase_key}] {w}")

        if errors or resolved is None:
            if required:
                invalid_required.append(phase_key)
            try:
                rel_display = str(found_path.resolve().relative_to(resolved_repo_path)).replace(
                    "\\", "/"
                )
            except ValueError:
                rel_display = str(found_path)
            phase_statuses.append(
                PhaseSkillStatus(
                    phase=phase_key,
                    canonical_skill_name=contract.canonical_skill_name,
                    expected_path=contract.default_rel_path,
                    requirement=contract.requirement,
                    required=required,
                    status="invalid",
                    reason=reason,
                    skill_path=rel_display,
                    source=found_source,
                    max_chars=contract.max_chars,
                    errors=errors,
                    warnings=warnings,
                )
            )
            continue

        resolved_skills[phase_key] = resolved
        phase_statuses.append(
            PhaseSkillStatus(
                phase=phase_key,
                canonical_skill_name=contract.canonical_skill_name,
                expected_path=contract.default_rel_path,
                requirement=contract.requirement,
                required=required,
                status="ok",
                reason=reason,
                skill_name=resolved.name,
                skill_path=resolved.path,
                source=resolved.source,
                contract_version=resolved.contract_version,
                char_count=resolved.char_count,
                max_chars=contract.max_chars,
                warnings=warnings,
            )
        )

    ready = (not missing_required) and (not invalid_required)
    return RepoSkillValidationReport(
        ready=ready,
        contract_version=SKILL_CONTRACT_VERSION,
        repo_path=str(resolved_repo_path),
        detected_stack=cfg.stack,
        has_agents_md=has_agents_md,
        agents_md_path=agents_source or None,
        is_greenfield=is_greenfield,
        has_ui_surfaces=has_ui,
        has_security_surfaces=has_security,
        merge_enabled=merge_enabled,
        phases=phase_statuses,
        missing_required=missing_required,
        invalid_required=invalid_required,
        warnings=all_warnings,
        resolved_skills=resolved_skills,
    )


def compose_phase_system_prompt(
    role: RoleName,
    phase_skill: ResolvedPhaseSkill | None = None,
) -> str:
    """Compose VibeFab's immutable core protocol envelope with a repository phase skill.

    The combined system prompt is deterministic static text per run so local AI servers
    retain KV-cache prefix hits across tool-loop turns.
    """
    canonical_role = RoleName.normalize(role)
    core_prompt = ROLE_SYSTEM_PROMPTS[canonical_role]
    if phase_skill is None or not phase_skill.instructions.strip():
        return core_prompt

    body = phase_skill.instructions.strip()
    if len(body) > phase_skill.max_chars:
        body = body[: phase_skill.max_chars].rstrip() + "\n... [truncated to phase budget]"

    location = f" (`{phase_skill.path}`)" if phase_skill.path else ""
    return (
        f"{core_prompt}\n\n"
        f"## Repository Phase Skill: `{phase_skill.name}`{location}\n"
        "Apply the repository-specific checklist and rules below in addition to the core "
        "VibeFab protocol above. Never violate VibeFab's tool permissions, safety rails, "
        "or required JSON output schema.\n\n"
        f"{body}"
    )


def _format_skill_markdown(
    *,
    contract: PhaseSkillContract,
    description: str,
    body: str,
    extra_frontmatter: dict[str, Any] | None = None,
) -> str:
    fm: dict[str, Any] = {
        "name": contract.canonical_skill_name,
        "description": description.strip() or contract.summary,
        "vibefab_phase": contract.phase,
        "contract_version": SKILL_CONTRACT_VERSION,
    }
    if contract.phase == "merge":
        fm["vibefab_role"] = "merge"
    if extra_frontmatter:
        fm.update(extra_frontmatter)
    yaml_block = yaml.safe_dump(fm, sort_keys=False, width=100).strip()
    return f"---\n{yaml_block}\n---\n\n{body.strip()}\n"


def _normalize_generated_markdown(
    contract: PhaseSkillContract,
    raw_markdown: str,
    fallback_description: str = "",
) -> str:
    """Ensure generated skill markdown has valid required frontmatter and fits within budget."""
    fm, body, _errs = _parse_frontmatter(raw_markdown)
    if not body:
        body = raw_markdown.strip()
    body = body.strip()
    if len(body) > contract.max_chars:
        # Leave small margin so validation always passes cleanly.
        limit = max(200, contract.max_chars - 40)
        body = body[:limit].rstrip() + "\n"
    desc = str(fm.get("description") or fallback_description or contract.summary).strip()
    extra: dict[str, Any] = {}
    if contract.phase == "merge" and fm.get("factory_role"):
        extra["factory_role"] = fm["factory_role"]
    return _format_skill_markdown(
        contract=contract,
        description=desc,
        body=body,
        extra_frontmatter=extra,
    )


def _build_scaffold_body(
    contract: PhaseSkillContract,
    target_config: TargetRepoConfig,
    instructions_source: str,
) -> str:
    """Generate a concise, repo-grounded deterministic starter skill body for offline scaffolding."""
    stack = target_config.stack
    cmds = target_config.commands.ordered_verification_steps()
    cmds_md = (
        "\n".join(f"- `{name}`: `{cmd}`" for name, cmd in cmds)
        if cmds
        else "- Run the repository's standard lint, test, and build checks."
    )
    protected_md = (
        "\n".join(f"- `{p}`" for p in target_config.protected_paths[:10])
        if target_config.protected_paths
        else "- `.github/workflows/**` and authentication/security/migration modules."
    )
    adversarial_md = (
        "\n".join(f"- `{p}`" for p in target_config.adversarial_security_paths[:8])
        if target_config.adversarial_security_paths
        else protected_md
    )
    conformance_md = (
        ", ".join(f"`{p}`" for p in target_config.conformance_suites[:6])
        if target_config.conformance_suites
        else "shared backend conformance test suites"
    )
    sidecars = (
        list(target_config.sandbox.services.keys())
        if target_config.sandbox is not None and target_config.sandbox.services
        else []
    )
    sidecars_note = (
        f"- **Sandbox Sidecars:** Exercise configured sidecar services ({', '.join(f'`{s}`' for s in sidecars)}; e.g. `DATABASE_URL`) rather than skipping integration tests.\n"
        if sidecars
        else "- **Sandbox Sidecars:** When `sandbox.services` (e.g. `postgres`, `minio`) or `DATABASE_URL` are configured, run real sidecar integration tests instead of skipping them.\n"
    )
    invariants = target_config.refinement.standing_invariants
    invariants_md = (
        "\n".join(f"- {inv}" for inv in invariants[:8])
        if invariants
        else "- Keep diffs minimal, issue-scoped, end-to-end wired, and fail-closed."
    )
    agent_note = (
        f"Respect all repository rules documented in `{instructions_source}`."
        if instructions_source
        else "Inspect repository docs and configuration before making assumptions."
    )

    if contract.phase == "spec":
        return (
            f"# {stack.title()} Repository — Spec Phase Skill\n\n"
            f"{agent_note}\n\n"
            "## Scope Boundaries\n"
            "- **Human-Story Granularity:** Accept cohesive, human-recognizable end-to-end features (~300-1,800 LOC) "
            "that leave the default branch fully wired and green. Do NOT demand splitting a single feature into "
            'synthetic `"Part 1"` / `"Part 2"` micro-tickets — VibeFab decomposes larger stories internally via multi-step `Build`.\n'
            "- Rescope ONLY when an issue bundles multiple unrelated features/epics (>2,500 LOC or >3 unrelated subsystems) "
            "or leaves `main` half-wired / parity-broken across sibling backends.\n"
            "- Flag `blocked` if required internal modules, schemas, or contracts do not exist yet.\n\n"
            "## Acceptance Criteria Standards\n"
            "- Normalize every Acceptance Criterion into an objective, testable statement.\n"
            "- Explicitly call out out-of-scope modules and frozen boundaries.\n"
        )
    if contract.phase == "plan":
        return (
            f"# {stack.title()} Repository — Plan Phase Skill\n\n"
            f"{agent_note}\n\n"
            "## Architecture & Boundaries\n"
            f"{invariants_md}\n"
            "- **Strict `files_to_modify` Write Allowlist:** Enumerate the exact files `Build` needs to create or edit; "
            "`Build` enforces `files_to_modify` as a strict write allowlist.\n\n"
            "## Risk Surface Tagging\n"
            "- Tag `security` whenever touching protected or adversarial paths:\n"
            f"{adversarial_md}\n"
            "- Tag `ui` whenever modifying frontend/desktop views, styles, or user-facing copy.\n\n"
            "## Compiling the Build Brief\n"
            "- Always populate `build_brief` with 3-6 concise, issue-specific directives for Build:\n"
            "  - Exact existing helpers/patterns to reuse in this subsystem.\n"
            "  - Concrete pitfalls, lock/error invariants, or wiring points for the files being modified.\n\n"
            "## Multi-Step Decomposition & Targeted Tests\n"
            "- Always set `targeted_test_command` to a fast, safe module/crate-scoped test command for Build's inner loop.\n"
            "- For small stories (~<=400 LOC), leave `build_steps` empty so Build completes in one pass.\n"
            "- For larger cohesive human stories (>400 LOC), decompose into 2-6 ordered, seam-aligned `build_steps` "
            "(~150-400 LOC each on one branch: types/helpers -> core logic -> wiring & conformance tests), each compiling and passing its `targeted_test_command`.\n"
        )
    if contract.phase == "build":
        return (
            f"# {stack.title()} Repository — Build Micro-Skill\n\n"
            "Follow `## Symbol Compass` and `## Issue-Specific Build Brief` before grepping files.\n\n"
            "## Fast Iteration Loop\n"
            "- Iterate with Plan's fast `targeted_test_command` before running full workspace verification.\n"
            "- When executing `## Multi-Step Build Progress`, implement ONLY the active step's scope and preserve prior checkpointed steps.\n\n"
            "## Pre-Handoff Verification\n"
            "Before finishing Build, confirm every mandatory check exits 0:\n"
            f"{cmds_md}\n\n"
            "## Implementation Guardrails\n"
            "- Strictly respect the `files_to_modify` write allowlist; never edit unrelated files or weaken shared conformance suites.\n"
            "- Zero production stubs (`todo!()`, `unimplemented!()`, `NotImplementedError`, placeholder `Unsupported` returns).\n"
            f"{invariants_md}\n"
        )
    if contract.phase == "test":
        return (
            f"# {stack.title()} Repository — Test Phase Skill\n\n"
            "## Verification Commands\n"
            f"{cmds_md}\n"
            f"{sidecars_note}\n"
            "## Coverage & Edge-Case Bar\n"
            "- Verify tests cover both happy paths and negative/error paths for each Acceptance Criterion.\n"
            f"- **Conformance Anti-Carve-Out:** Reject skipped, deleted, or split backend assertions in {conformance_md}.\n"
            "- **Fail-Closed Verification Hygiene:** Flag verification scripts or tests that exit `0` when required tools (e.g. `valgrind`, linters, sidecars) are missing.\n"
            "- **Per-Test Latency Awareness:** Flag slow unit tests (>15s single test) as potential DoS, algorithmic complexity, or timeout smells.\n"
            "- Fail if tests are tautological, skip assertions, or leave regressions untested.\n"
        )
    if contract.phase == "code_review":
        return (
            f"# {stack.title()} Repository — Code Review Skill\n\n"
            "## Code Quality Checklist\n"
            f"{invariants_md}\n"
            "- Confirm changes stay tightly scoped to the issue, are wired end-to-end, and avoid drive-by refactors.\n"
            "- Verify error handling is explicit and tests meaningfully validate behavior.\n\n"
            "## Automatic Rejection Criteria\n"
            "- Unjustified lint suppressions, production stubs (`todo!()`, `NotImplementedError`), unwired orphan modules, dead code, or unmet criteria.\n"
        )
    if contract.phase == "security_review":
        return (
            f"# {stack.title()} Repository — Security Review Skill\n\n"
            "## Security Invariants\n"
            f"{invariants_md}\n"
            "- **Input Binding & Malleability:** Verify attacker-controlled inputs/headers/metadata are authenticated and domain-separated (AAD, HKDF info/salt, canonical envelopes) before trusting or parsing.\n"
            "- **Pre-Auth DoS Ceilings:** Enforce strict size, rate, allocation, and CPU bounds on all unauthenticated or untrusted inputs.\n"
            "- **Concurrency & TOCTOU Races:** Audit state transitions across `.await` points, locks, caches, and rate-limiters for spray-eviction, lock-order deadlocks, and check-then-act races.\n"
            "- **Secret Zeroization & Lifetimes:** Ensure keys, tokens, and credentials are zeroized on drop, redacted in `Debug`/logs, and never held live across `.await` or error paths.\n\n"
            "## Protected Path Checks\n"
            "Apply strict adversarial scrutiny whenever modifying:\n"
            f"{adversarial_md}\n"
        )
    if contract.phase == "ux_ui_review":
        return (
            f"# {stack.title()} Repository — UX/UI Review Skill\n\n"
            "## UX & Copy Rules\n"
            "- Keep user-facing copy clear, actionable, and free of internal implementation jargon.\n"
            "- Verify loading, empty, and error states are handled cleanly.\n\n"
            "## Layout & Accessibility Checks\n"
            "- Check keyboard focus, semantic controls/ARIA labels, and responsive layout without clipping or horizontal overflow.\n"
            "- Inspect any headless UI verification screenshots and console/page error reports.\n"
        )
    if contract.phase == "accept":
        return (
            f"# {stack.title()} Repository — Accept Phase Skill\n\n"
            "## Acceptance Checklist\n"
            "- Map every Acceptance Criterion to concrete diff hunks and passing verification commands.\n"
            f"{invariants_md}\n\n"
            "## Repo & Story Fit\n"
            "- Verify the diff aligns with the full issue hierarchy up to the root User Story without "
            "contradicting upstream contracts (do not reject for upcoming sibling-owned criteria).\n"
            "- Verify the work fits naturally into repository architecture, layer boundaries, "
            f"`{instructions_source or 'AGENTS.md'}`, and surrounding callers/wiring.\n\n"
            "## Evidence Standards\n"
            "- Reject if any required verification step was skipped, any criterion lacks concrete "
            "evidence, or a concrete repo/architecture misalignment exists.\n"
            "- Every rejection MUST cite exact `file_path` and a minimal `required_fix` so Build "
            "fixes it directly without wandering.\n"
        )
    if contract.phase == "parent_accept":
        return (
            f"# {stack.title()} Repository — Final User Story (Parent Acceptance) Skill\n\n"
            f"{agent_note}\n\n"
            "## User Story Acceptance Bar\n"
            "- Verify every Acceptance Criterion in the parent User Story is genuinely satisfied across "
            "the merged child PRs with real automated tests (zero production stubs or silently skipped checks).\n"
            f"{invariants_md}\n\n"
            "## End-to-End Integration Checks\n"
            "- Verify cross-story wiring end-to-end (no orphaned interfaces, unwired endpoints/commands, "
            "dead modules, or broken parity across configured backends/suites):\n"
            f"- Shared conformance suites: {conformance_md}\n"
            f"- High-risk security boundaries: {adversarial_md}\n\n"
            "## Scope & Follow-Up Discipline\n"
            "- Stay strictly within the parent User Story's Acceptance Criteria and this repository's documented invariants.\n"
            "- Do NOT file follow-up issues for stylistic preferences, future enhancements, or out-of-scope features.\n"
            "- When real gaps remain, file 1-2 cohesive, actionable remediation gaps pointing to exact files and tests.\n"
        )
    if contract.phase == "system_audit":
        return (
            f"# {stack.title()} Repository — Holistic System Audit Overlay\n\n"
            f"{agent_note}\n\n"
            "## Architectural & Wiring Lenses\n"
            "- Detect unwired orphan modules, `InMemory`-only production islands, or dead integration seams across `main`.\n"
            f"{invariants_md}\n\n"
            "## Parity & Protocol Checks\n"
            f"- Verify full cross-backend parity across {conformance_md} with zero stubbed implementations.\n"
            "- Audit external protocol drivers and mock servers for Mock-Echo divergence against real vendor/RFC wire specs.\n\n"
            "## Security & Verification Hygiene\n"
            f"- Audit high-risk paths ({adversarial_md}) for malleability, pre-auth DoS, TOCTOU races, and secret lifetime leaks.\n"
            "- Flag verification scripts that silently skip missing tools or unit tests exceeding 15s.\n"
        )
    # merge
    return (
        f"# {stack.title()} Repository — Merge Gate Skill\n\n"
        "## Verification Gates\n"
        "- **Trust Verified Deterministic `CommandEvidence`:** Do NOT waste tokens re-running the full test suite when "
        "`Test` already passed all required commands on the exact PR HEAD SHA unless a concrete verification gap or stale SHA is suspected:\n"
        f"{cmds_md}\n\n"
        "## Final Audit Checklist\n"
        f"{invariants_md}\n"
        "- **Mock-Echo Protocol Audit:** Whenever a PR adds or modifies both an external protocol client and a mock server, "
        "audit the mock's routes, HTTP status codes, headers, redirect behavior, and error semantics against real vendor/RFC wire specs.\n"
        f"- **Conformance Anti-Carve-Out & End-to-End Wiring:** Reject PRs that carve tests out of {conformance_md}, "
        "leave sibling backends stubbed, or introduce unwired orphan modules.\n"
        "- **Consolidated Adversarial Security:** When the Router flags high-risk paths, execute the full adversarial security "
        "checklist (input binding/malleability, pre-auth DoS ceilings, concurrency/TOCTOU races, secret zeroization/lifetimes).\n"
        "- Verify every Acceptance Criterion is satisfied with automated test coverage.\n\n"
        "## Verdict Rules\n"
        "- Return `approve` only when all gates pass and no critical/major findings remain.\n"
        "- Return `request_changes` with file/line-referenced findings and an actionable fix checklist otherwise.\n"
    )


def _format_interview_decisions(
    exchanges: list[OnboardingInterviewExchange] | None,
) -> str:
    if not exchanges:
        return ""
    lines: list[str] = []
    for idx, ex in enumerate(exchanges, start=1):
        ans = ex.answer.strip()
        if not ans:
            continue
        topic_prefix = f"[{ex.topic}] " if ex.topic else ""
        lines.append(f"{idx}. {topic_prefix}{ex.question}\n   - **Answer:** {ans}")
    return "\n".join(lines)


def _build_scaffold_agents_md(
    *,
    repo_name: str,
    target_config: TargetRepoConfig,
    exchanges: list[OnboardingInterviewExchange] | None = None,
) -> str:
    """Generate a concise starter AGENTS.md grounded in repo config and Grill Me answers."""
    stack = target_config.stack
    cmds = target_config.commands.ordered_verification_steps()
    cmds_md = (
        "\n".join(f"- **{name.title()}:** `{cmd}`" for name, cmd in cmds)
        if cmds
        else "- Define lint, test, and build verification commands in `.vibefab.yml`."
    )
    protected_md = (
        "\n".join(f"- `{p}`" for p in target_config.protected_paths[:10])
        if target_config.protected_paths
        else "- `.github/workflows/**`, authentication/security, and database migrations."
    )
    invariants = list(target_config.refinement.standing_invariants[:8])
    decisions_lines: list[str] = []
    for ex in exchanges or []:
        if ex.answer.strip():
            label = ex.topic or ex.question
            decisions_lines.append(f"- **{label}:** {ex.answer.strip()}")

    invariants_md = (
        "\n".join(f"- {inv}" for inv in invariants)
        if invariants
        else "- Keep changes issue-scoped, wired end-to-end, well-tested, and fail-closed."
    )
    decisions_section = (
        "\n## Repository Conventions (from Onboarding Interview)\n"
        + "\n".join(decisions_lines)
        + "\n"
        if decisions_lines
        else ""
    )

    return (
        f"# {repo_name} — Agent Guidelines\n\n"
        f"- **Stack:** `{stack}`\n"
        "- **Human-Story Wiring:** Deliver complete, wired end-to-end capabilities per PR; avoid drive-by refactors and never leave orphan modules.\n"
        "- **Zero Production Stubs:** Never ship `todo!()`, `unimplemented!()`, `NotImplementedError`, or placeholder `Unsupported` stubs across sibling backends.\n"
        "- **Fast Targeted Tests:** Iterate with module/package-scoped `targeted_test_command` runs during Build, then pass all mandatory verification commands before hand-off.\n"
        "- **Safety:** Never commit secrets, weaken lint/conformance/security gates, or push directly to the default branch.\n"
        f"{decisions_section}\n"
        "## Standing Invariants\n"
        f"{invariants_md}\n\n"
        "## Protected & High-Scrutiny Paths\n"
        f"{protected_md}\n\n"
        "## Mandatory Verification Commands\n"
        f"{cmds_md}\n"
    )


def _should_generate_agents_md(
    report: RepoSkillValidationReport,
    *,
    include_agents_md: bool | None = None,
    force: bool = False,
) -> bool:
    if include_agents_md is False:
        return False
    if include_agents_md is True:
        return (not report.has_agents_md) or force
    # Auto default: generate AGENTS.md whenever the repository does not have one yet.
    return not report.has_agents_md


def scaffold_phase_skills(
    repo_path: Path,
    *,
    target_config: TargetRepoConfig | None = None,
    factory_config: FactoryConfig | None = None,
    phases: list[str] | None = None,
    force: bool = False,
    write_files: bool = True,
    include_agents_md: bool | None = None,
    interview_exchanges: list[OnboardingInterviewExchange] | None = None,
) -> SkillOnboardingResult:
    """Deterministically generate starter phase skills (and AGENTS.md if missing) without a frontier LLM."""
    resolved_repo_path = repo_path.resolve()
    cfg = target_config or TargetRepoConfig.load_or_detect(resolved_repo_path)
    before = validate_repo_skills(
        resolved_repo_path,
        cfg,
        factory_config=factory_config,
    )
    instructions_source, _instructions_text = load_repo_agent_instructions(resolved_repo_path)
    want_agents_md = _should_generate_agents_md(
        before, include_agents_md=include_agents_md, force=force
    )

    target_phase_list = _select_target_phases(before, phases=phases, force=force)
    generated: dict[str, ResolvedPhaseSkill] = {}
    written: list[str] = []
    generated_agents_md = ""

    if want_agents_md:
        repo_name = (
            factory_config.target_repo if factory_config is not None else resolved_repo_path.name
        )
        generated_agents_md = _build_scaffold_agents_md(
            repo_name=repo_name,
            target_config=cfg,
            exchanges=interview_exchanges,
        )
        if write_files:
            (resolved_repo_path / "AGENTS.md").write_text(generated_agents_md, encoding="utf-8")
            written.append("AGENTS.md")
        instructions_source = instructions_source or "AGENTS.md"

    decisions_block = _format_interview_decisions(interview_exchanges)
    decisions_tail = (
        f"\n## Onboarding Decisions\n{decisions_block}\n" if decisions_block else ""
    )

    for phase_key in target_phase_list:
        contract = PHASE_SKILL_CONTRACTS[phase_key]
        body = _build_scaffold_body(contract, cfg, instructions_source)
        if decisions_tail and phase_key in {"spec", "plan", "code_review", "security_review"}:
            candidate_body = f"{body}\n{decisions_tail}".strip()
            if len(candidate_body) <= contract.max_chars:
                body = candidate_body
        markdown = _format_skill_markdown(
            contract=contract,
            description=contract.summary,
            body=body,
        )
        rel_path = contract.default_rel_path
        if write_files:
            dest = resolved_repo_path / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(markdown, encoding="utf-8")
            written.append(rel_path)

        fm, parsed_body, _ = _parse_frontmatter(markdown)
        generated[phase_key] = ResolvedPhaseSkill(
            phase=phase_key,
            name=str(fm.get("name") or contract.canonical_skill_name),
            path=rel_path,
            source="scaffold",
            description=str(fm.get("description") or contract.summary),
            contract_version=SKILL_CONTRACT_VERSION,
            instructions=parsed_body,
            char_count=len(parsed_body),
            max_chars=contract.max_chars,
        )

    after = (
        validate_repo_skills(resolved_repo_path, cfg, factory_config=factory_config)
        if write_files
        else _merge_in_memory_validation(
            before,
            generated,
            generated_agents_md=bool(generated_agents_md),
        )
    )
    parts: list[str] = []
    if generated:
        parts.append(f"{len(generated)} phase skill(s)")
    if generated_agents_md:
        parts.append("AGENTS.md")
    summary = (
        f"Scaffolded {' and '.join(parts)} for `{cfg.stack}` repository."
        if parts
        else "All required phase skills and AGENTS.md are already valid."
    )
    return SkillOnboardingResult(
        provider="scaffold",
        model="deterministic-template",
        effort="none",
        used_frontier=False,
        summary=summary,
        target_phases=target_phase_list,
        written_paths=written,
        generated_skills=generated,
        generated_agents_md=generated_agents_md,
        validation_before=before,
        validation_after=after,
    )


def _select_target_phases(
    report: RepoSkillValidationReport,
    *,
    phases: list[str] | None = None,
    force: bool = False,
) -> list[str]:
    if phases:
        selected: list[str] = []
        for raw in phases:
            key = normalize_phase_key(raw)
            if key not in PHASE_SKILL_CONTRACTS:
                valid = ", ".join(ORDERED_PHASE_KEYS)
                raise ValueError(f"Unknown phase '{raw}'. Valid phases: {valid}")
            if key not in selected:
                selected.append(key)
        return selected

    if force:
        return [
            p.phase
            for p in report.phases
            if p.required
            or p.phase == "build"
            or (p.phase == "parent_accept" and p.status != "disabled")
        ]

    # Default: onboard all missing or invalid required phases, plus the
    # optional-but-recommended `parent_accept` skill when not disabled.
    return [
        p.phase
        for p in report.phases
        if (p.required and p.status in {"missing", "invalid"})
        or (
            p.phase == "parent_accept"
            and p.status in {"optional_missing", "missing", "invalid"}
        )
    ]


def _merge_in_memory_validation(
    before: RepoSkillValidationReport,
    generated: dict[str, ResolvedPhaseSkill],
    *,
    generated_agents_md: bool = False,
) -> RepoSkillValidationReport:
    """Compute post-onboarding readiness when skills are applied in-memory without writing to disk."""
    merged_resolved = dict(before.resolved_skills)
    merged_resolved.update(generated)
    new_phases: list[PhaseSkillStatus] = []
    missing_req: list[str] = []
    invalid_req: list[str] = []

    for status in before.phases:
        gen = generated.get(status.phase)
        if gen is not None:
            new_phases.append(
                status.model_copy(
                    update={
                        "status": "ok",
                        "skill_name": gen.name,
                        "skill_path": gen.path,
                        "source": gen.source,
                        "contract_version": gen.contract_version,
                        "char_count": gen.char_count,
                        "errors": [],
                        "warnings": list(gen.warnings),
                    }
                )
            )
        else:
            new_phases.append(status)
            if status.required and status.status == "missing":
                missing_req.append(status.phase)
            elif status.required and status.status == "invalid":
                invalid_req.append(status.phase)

    has_agents = before.has_agents_md or generated_agents_md
    agents_path = before.agents_md_path or ("AGENTS.md" if generated_agents_md else None)
    return before.model_copy(
        update={
            "ready": (not missing_req) and (not invalid_req),
            "has_agents_md": has_agents,
            "agents_md_path": agents_path,
            "is_greenfield": before.detected_stack == "generic" and not has_agents,
            "phases": new_phases,
            "missing_required": missing_req,
            "invalid_required": invalid_req,
            "resolved_skills": merged_resolved,
        }
    )


def onboarding_interview_json_schema() -> dict[str, Any]:
    """JSON Schema for a single Grill Me repository onboarding interview turn."""
    return {
        "type": "object",
        "required": ["done", "summary"],
        "properties": {
            "done": {"type": "boolean"},
            "summary": {"type": "string"},
            "question": {"type": "string"},
            "topic": {"type": "string"},
            "why_it_matters": {"type": "string"},
            "recommended_option_id": {"type": "string"},
            "decisions_locked": {
                "type": "array",
                "items": {"type": "string"},
            },
            "options": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["id", "label"],
                    "properties": {
                        "id": {"type": "string"},
                        "label": {"type": "string"},
                        "description": {"type": "string"},
                        "recommended": {"type": "boolean"},
                    },
                },
            },
        },
    }


def _offline_interview_bank(
    report: RepoSkillValidationReport,
    target_config: TargetRepoConfig,
) -> list[dict[str, Any]]:
    """Build a concise, repo-aware Grill Me question sequence for offline/mock/demo onboarding."""
    questions: list[dict[str, Any]] = []
    if report.is_greenfield or report.detected_stack == "generic":
        questions.append(
            {
                "topic": "Stack & Language",
                "question": "This looks like a brand-new repository. What primary language, runtime, and framework will this repo use?",
                "why_it_matters": "Sets the baseline in AGENTS.md and shapes Build, Test, and Code Review skills.",
                "recommended_option_id": "ts_node",
                "options": [
                    {
                        "id": "ts_node",
                        "label": "TypeScript / Node.js",
                        "description": "Strict TypeScript with npm/pnpm lint, typecheck, and Vitest/Jest.",
                        "recommended": True,
                    },
                    {
                        "id": "python",
                        "label": "Python 3.12+",
                        "description": "Ruff + mypy + pytest with src/ layout.",
                    },
                    {
                        "id": "rust",
                        "label": "Rust Workspace",
                        "description": "cargo fmt, clippy -D warnings, and cargo test.",
                    },
                    {
                        "id": "go",
                        "label": "Go Module",
                        "description": "go vet, go test ./..., and go build ./....",
                    },
                ],
            }
        )

    if not report.has_agents_md:
        questions.append(
            {
                "topic": "AGENTS.md & Architecture",
                "question": "What core architectural rule or directory convention must every agent follow in AGENTS.md?",
                "why_it_matters": "AGENTS.md is injected globally into Plan and Build across every issue.",
                "recommended_option_id": "small_modular",
                "options": [
                    {
                        "id": "small_modular",
                        "label": "Small issue-scoped diffs + strict lints",
                        "description": "Minimal PRs, zero broad lint suppressions, tests required for every change.",
                        "recommended": True,
                    },
                    {
                        "id": "layered_boundaries",
                        "label": "Strict module/layer boundaries",
                        "description": "Enforce unidirectional dependencies between core, API/server, and UI layers.",
                    },
                    {
                        "id": "fail_closed",
                        "label": "Fail-closed security & explicit errors",
                        "description": "No silent fallbacks, no panics/unwraps in production paths, explicit error types.",
                    },
                ],
            }
        )

    questions.append(
        {
            "topic": "Conformance Suites & Sandbox Sidecars",
            "question": (
                "Does this repo have shared backend conformance suites (`conformance_suites`) or "
                "need sandbox sidecars (`postgres`, `minio`, `webdav`) for real integration tests?"
            ),
            "why_it_matters": (
                "Populates vibefab-test and vibefab-merge anti-carve-out rules and sidecar verification expectations."
            ),
            "recommended_option_id": "unit_only",
            "options": [
                {
                    "id": "unit_only",
                    "label": "In-process tests only (no sidecars)",
                    "description": "Fast local tests with strict anti-carve-out on shared test suites.",
                    "recommended": True,
                },
                {
                    "id": "postgres_sidecar",
                    "label": "PostgreSQL sidecar + shared backend conformance",
                    "description": "Run real DATABASE_URL integration & shared backend parity tests with zero stubs.",
                },
                {
                    "id": "storage_sidecars",
                    "label": "Object/WebDAV sidecars (MinIO / WebDAV) + protocol parity",
                    "description": "Exercise real wire protocols and enforce Mock-Echo audits on any test mocks.",
                },
            ],
        }
    )

    if report.has_security_surfaces:
        adv_preview = (
            ", ".join(target_config.adversarial_security_paths[:3])
            or ", ".join(target_config.protected_paths[:3])
            or "auth/crypto/protocols"
        )
        questions.append(
            {
                "topic": "High-Risk Security & Protocol Paths",
                "question": (
                    f"Which paths require adversarial threat-model scrutiny (`adversarial_security_paths`; "
                    f"current: {adv_preview}) and what must trigger rejection?"
                ),
                "why_it_matters": (
                    "Populates vibefab-security-review and consolidated Merge adversarial checks (malleability, DoS, TOCTOU, secret lifetimes)."
                ),
                "recommended_option_id": "fail_closed_sec",
                "options": [
                    {
                        "id": "fail_closed_sec",
                        "label": "Fail-closed + pre-auth DoS & secret hygiene",
                        "description": "Reject unvalidated inputs, secret leaks in logs, TOCTOU races, and permissive defaults.",
                        "recommended": True,
                    },
                    {
                        "id": "crypto_strict",
                        "label": "Strict crypto, AAD/envelope binding & zeroization",
                        "description": "Enforce AAD/HKDF binding, zeroization on drop, bounded HTTP/IO, and strict signature verification.",
                    },
                    {
                        "id": "standard_web",
                        "label": "Standard web/API security (OWASP + SSRF/authz)",
                        "description": "Focus on authz/authn checks, injection defenses, SSRF, and CSRF/CORS.",
                    },
                ],
            }
        )

    if report.has_ui_surfaces:
        questions.append(
            {
                "topic": "UX/UI Review Standards",
                "question": "What UX/UI regressions should block PRs in the UX/UI Review phase?",
                "why_it_matters": "Populates vibefab-ux-ui-review so visual, copy, and accessibility checks match your product bar.",
                "recommended_option_id": "a11y_states",
                "options": [
                    {
                        "id": "a11y_states",
                        "label": "States, accessibility & zero layout overflow",
                        "description": "Require loading/empty/error states, keyboard/ARIA basics, and clean desktop/mobile layout.",
                        "recommended": True,
                    },
                    {
                        "id": "plain_copy",
                        "label": "Plain user-facing copy + visual polish",
                        "description": "No internal/crypto jargon in UI copy, strict clipping/scrollbar hygiene, screenshot check.",
                    },
                ],
            }
        )

    return questions[:5]


def resolve_onboarding_model_effort(
    *,
    factory_config: FactoryConfig | None,
    provider_name: str | None = None,
    model: str | None = None,
    effort: str | None = None,
) -> tuple[str, str, str]:
    """Resolve `(provider, model, effort)` for repo onboarding using Frontier tier `standard` by default.

    Respects `router.frontier_tiers.<skills.onboard_tier>` (default `standard`) whenever an explicit
    `onboard_model` / `onboard_effort` override is not pinned.
    """
    skills_cfg = factory_config.skills if factory_config is not None else None
    eff_provider = canonical_provider_name(
        provider_name or (skills_cfg.onboard_provider if skills_cfg else "antigravity")
    )
    tier_name: FrontierTierName = (
        skills_cfg.onboard_tier if skills_cfg is not None else "standard"
    )
    tiers = factory_config.router.frontier_tiers if factory_config is not None else None

    cfg_model = (
        skills_cfg.onboard_model.strip()
        if (skills_cfg is not None and not provider_name and skills_cfg.onboard_model.strip())
        else None
    )
    cfg_effort = (
        skills_cfg.onboard_effort.strip()
        if (skills_cfg is not None and not provider_name and skills_cfg.onboard_effort.strip())
        else None
    )
    eff_model, eff_effort = resolve_frontier_tier(
        tier_name,
        eff_provider,
        tiers=tiers,
        model_override=(model or "").strip() or cfg_model,
        effort_override=(effort or "").strip() or cfg_effort,
    )
    return eff_provider, eff_model, eff_effort


def _build_frontier_interview_prompt(
    *,
    repo_path: Path,
    target_config: TargetRepoConfig,
    report: RepoSkillValidationReport,
    instructions_source: str,
    instructions_text: str,
    exchanges: list[OnboardingInterviewExchange],
    max_turns: int,
) -> str:
    turn_num = len(exchanges) + 1
    history_lines: list[str] = []
    for idx, ex in enumerate(exchanges, start=1):
        history_lines.append(
            f"### Turn {idx} ({ex.topic or 'General'})\n"
            f"- **Asked:** {ex.question}\n"
            f"- **User Answer:** {ex.answer}"
        )
    history_block = "\n\n".join(history_lines) if history_lines else "(no questions asked yet)"

    missing_str = ", ".join(report.missing_required + report.invalid_required) or "(none)"
    sidecars = (
        list(target_config.sandbox.services.keys())
        if target_config.sandbox is not None and target_config.sandbox.services
        else []
    )
    return (
        "# VibeFab Repo Onboarding — Grill Me Interview\n\n"
        "You are conducting a focused, high-signal **Grill Me** onboarding interview to gather the "
        "repository-specific decisions needed to generate:\n"
        + (
            "- `AGENTS.md` (currently MISSING — this repo needs global agent guidelines"
            + (" and appears to be a brand-new greenfield repo!)" if report.is_greenfield else ")")
            + "\n"
            if not report.has_agents_md
            else "- Existing `AGENTS.md` is already present (do not re-ask what it already specifies)\n"
        )
        + f"- Missing/invalid VibeFab Phase Skills: `{missing_str}`\n\n"
        "## Grill Me Rules (Strict)\n"
        "1. **Explore First, Ask Second:** Use read-only tools to inspect the repository before asking. "
        "NEVER ask a question the codebase or `AGENTS.md` already clearly answers (unless this is a "
        "brand-new greenfield repo where language/stack/layout does not exist yet!).\n"
        "2. **One Branch at a Time:** Ask ONE crisp, high-leverage question per turn with 2-4 concrete "
        "options (marking your recommended option with `recommended: true`).\n"
        f"3. **Budget:** This is turn **{turn_num} of {max_turns}**. Stay concise (no bloat turns). As soon as you have enough clarity "
        "to author sharp `AGENTS.md` (if missing) and tailored phase skills—or when turn_num > max_turns—"
        "return `done: true` with `decisions_locked` summarizing all resolved choices.\n"
        "4. **Greenfield Priority:** If `is_greenfield` is true (`detected_stack == generic` and no "
        "`AGENTS.md`), start by resolving target language/framework, repo layout, and verification commands.\n"
        "5. **Modern Surfaces (Concisely):** If not already clear from `.vibefab.yml` or the repo, briefly confirm "
        "high-risk security/protocol paths (`adversarial_security_paths`), shared backend conformance suites (`conformance_suites`), "
        "and any sandbox sidecars (`postgres`, `minio`, `webdav`) needed for real integration tests.\n\n"
        "## Repository Snapshot\n"
        f"- **Repo Root:** `{repo_path}`\n"
        f"- **Detected Stack:** `{target_config.stack}` (source: `{target_config.source}`)\n"
        f"- **Is Greenfield:** `{report.is_greenfield}`\n"
        f"- **Has AGENTS.md:** `{report.has_agents_md}` ({report.agents_md_path or 'none'})\n"
        f"- **UI Surfaces Detected:** `{report.has_ui_surfaces}`\n"
        f"- **Security/Protected Paths:** `{json.dumps(target_config.protected_paths)}`\n"
        f"- **Adversarial Security Paths:** `{json.dumps(target_config.adversarial_security_paths)}`\n"
        f"- **Conformance Suites:** `{json.dumps(target_config.conformance_suites)}`\n"
        f"- **Sandbox Services:** `{json.dumps(sidecars)}`\n"
        f"- **Verification Commands:** `{json.dumps(target_config.commands.model_dump())}`\n\n"
        + (
            f"## Existing `{instructions_source}`\n{instructions_text[:3000]}\n\n"
            if instructions_text
            else ""
        )
        + f"## Interview History So Far\n{history_block}\n\n"
        "## Required Output Format\n"
        "Respond ONLY with a single JSON object:\n"
        "```json\n"
        "{\n"
        '  "done": false,\n'
        '  "summary": "What we know so far and what this question resolves",\n'
        '  "topic": "Short topic label (e.g. Stack & Language, High-Risk Security & Protocol Paths)",\n'
        '  "question": "Single focused question to ask the user (empty if done=true)",\n'
        '  "why_it_matters": "1-sentence impact on AGENTS.md or phase skills",\n'
        '  "recommended_option_id": "opt_1",\n'
        '  "options": [\n'
        '    {"id": "opt_1", "label": "Recommended option", "description": "Why/details", "recommended": true},\n'
        '    {"id": "opt_2", "label": "Alternative option", "description": "Trade-off", "recommended": false}\n'
        "  ],\n"
        '  "decisions_locked": ["Concise locked decision 1", "..."]\n'
        "}\n"
        "```\n"
    )


def run_onboarding_interview_turn(
    repo_path: Path,
    *,
    exchanges: list[OnboardingInterviewExchange] | None = None,
    target_config: TargetRepoConfig | None = None,
    factory_config: FactoryConfig | None = None,
    use_frontier: bool = True,
    provider_name: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    max_turns: int = 5,
    frontier_registry: FrontierProviderRegistry | None = None,
    frontier_provider: FrontierProvider | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> OnboardingInterviewTurn:
    """Execute one Grill Me onboarding interview turn (Frontier-backed with smart offline fallback)."""
    resolved_repo_path = repo_path.resolve()
    cfg = target_config or TargetRepoConfig.load_or_detect(resolved_repo_path)
    report = validate_repo_skills(
        resolved_repo_path,
        cfg,
        factory_config=factory_config,
    )
    history = list(exchanges or [])
    turn_num = len(history) + 1
    locked_from_history = [
        f"{(ex.topic + ': ') if ex.topic else ''}{ex.answer.strip()}"
        for ex in history
        if ex.answer.strip()
    ]

    if len(history) >= max_turns:
        return OnboardingInterviewTurn(
            done=True,
            provider="none",
            summary="Interview complete — ready to generate AGENTS.md and tailored phase skills.",
            decisions_locked=locked_from_history,
            turn_number=turn_num,
            max_turns=max_turns,
        )

    def _run_offline() -> OnboardingInterviewTurn:
        bank = _offline_interview_bank(report, cfg)
        if len(history) >= len(bank):
            return OnboardingInterviewTurn(
                done=True,
                provider="guided",
                model="deterministic-grill",
                effort="none",
                summary="All key repository onboarding decisions are locked. Ready to generate skills.",
                decisions_locked=locked_from_history,
                turn_number=turn_num,
                max_turns=min(max_turns, len(bank)),
            )
        q = bank[len(history)]
        opts = [OnboardingInterviewOption.model_validate(o) for o in q.get("options", [])]
        return OnboardingInterviewTurn(
            done=False,
            provider="guided",
            model="deterministic-grill",
            effort="none",
            summary=(
                f"Question {turn_num} of {min(max_turns, len(bank))}: "
                f"resolving {q['topic']} for {resolved_repo_path.name}."
            ),
            topic=str(q.get("topic") or ""),
            question=str(q.get("question") or ""),
            why_it_matters=str(q.get("why_it_matters") or ""),
            options=opts,
            recommended_option_id=str(q.get("recommended_option_id") or "") or None,
            decisions_locked=locked_from_history,
            turn_number=turn_num,
            max_turns=min(max_turns, len(bank)),
        )

    if not use_frontier:
        return _run_offline()

    skills_cfg = factory_config.skills if factory_config is not None else None
    eff_provider, eff_model, eff_effort = resolve_onboarding_model_effort(
        factory_config=factory_config,
        provider_name=provider_name,
        model=model,
        effort=effort,
    )
    if eff_provider == "mock" and frontier_provider is None:
        turn = _run_offline()
        turn.provider = "mock"
        return turn

    eff_timeout = skills_cfg.onboard_timeout_seconds if skills_cfg else 600

    registry = frontier_registry or default_frontier_registry
    provider_inst = frontier_provider
    if provider_inst is None:
        opts = skills_cfg.provider_options(eff_provider) if skills_cfg else {}
        provider_inst = registry.create(eff_provider, options=opts)

    available, detail = provider_inst.is_available()
    if not available:
        logger.warning(
            "Frontier provider '%s' unavailable for Grill Me interview (%s); using guided fallback.",
            eff_provider,
            detail,
        )
        return _run_offline()

    instructions_source, instructions_text = load_repo_agent_instructions(resolved_repo_path)
    prompt = _build_frontier_interview_prompt(
        repo_path=resolved_repo_path,
        target_config=cfg,
        report=report,
        instructions_source=instructions_source,
        instructions_text=instructions_text,
        exchanges=history,
        max_turns=max_turns,
    )
    request = FrontierTurnRequest(
        prompt=prompt,
        worktree_path=resolved_repo_path,
        model=eff_model,
        effort=eff_effort,
        json_schema=onboarding_interview_json_schema(),
        required_keys=("done",),
        timeout_seconds=eff_timeout,
        read_only=True,
        repo_name=factory_config.target_repo if factory_config is not None else resolved_repo_path.name,
        stage="skills_interview",
    )
    turn_result = provider_inst.run_turn(request, on_event=on_event)
    payload = turn_result.payload

    done = bool(payload.get("done", False))
    question = str(payload.get("question") or "").strip()
    if not done and not question:
        done = True

    parsed_opts: list[OnboardingInterviewOption] = []
    raw_opts = payload.get("options")
    if isinstance(raw_opts, list):
        for idx, raw_opt in enumerate(raw_opts, start=1):
            if isinstance(raw_opt, dict) and str(raw_opt.get("label") or "").strip():
                parsed_opts.append(
                    OnboardingInterviewOption(
                        id=str(raw_opt.get("id") or f"opt_{idx}"),
                        label=str(raw_opt["label"]).strip(),
                        description=str(raw_opt.get("description") or "").strip(),
                        recommended=bool(raw_opt.get("recommended", False)),
                    )
                )

    raw_locked = payload.get("decisions_locked")
    locked = (
        [str(x).strip() for x in raw_locked if str(x).strip()]
        if isinstance(raw_locked, list)
        else locked_from_history
    )
    rec_id = str(payload.get("recommended_option_id") or "").strip() or None
    if rec_id is None:
        for opt in parsed_opts:
            if opt.recommended:
                rec_id = opt.id
                break

    return OnboardingInterviewTurn(
        done=done,
        provider=turn_result.provider,
        model=turn_result.model,
        effort=turn_result.effort,
        summary=str(payload.get("summary") or "").strip(),
        question=question,
        topic=str(payload.get("topic") or "").strip(),
        why_it_matters=str(payload.get("why_it_matters") or "").strip(),
        options=parsed_opts,
        recommended_option_id=rec_id,
        decisions_locked=locked,
        turn_number=turn_num,
        max_turns=max_turns,
        usage=turn_result.usage,
    )


def onboarding_output_json_schema() -> dict[str, Any]:
    """JSON Schema for structured Frontier skill + AGENTS.md onboarding output."""
    return {
        "type": "object",
        "required": ["summary", "skills"],
        "properties": {
            "summary": {"type": "string"},
            "agents_md": {
                "type": "string",
                "description": "Optional full AGENTS.md markdown content when AGENTS.md is requested.",
            },
            "skills": {
                "type": "array",
                "items": {
                    "type": "object",
                    "required": ["phase", "description", "markdown"],
                    "properties": {
                        "phase": {"type": "string", "enum": list(ORDERED_PHASE_KEYS)},
                        "name": {"type": "string"},
                        "description": {"type": "string"},
                        "markdown": {"type": "string"},
                    },
                },
            },
        },
    }


def _build_frontier_onboarding_prompt(
    *,
    repo_path: Path,
    target_config: TargetRepoConfig,
    target_phases: list[str],
    instructions_source: str,
    instructions_text: str,
    report: RepoSkillValidationReport,
    include_agents_md: bool = False,
    interview_exchanges: list[OnboardingInterviewExchange] | None = None,
) -> str:
    phase_specs = []
    for phase_key in target_phases:
        c = PHASE_SKILL_CONTRACTS[phase_key]
        sections = ", ".join(c.expected_sections)
        phase_specs.append(
            f"- **`{c.phase}`** -> skill `{c.canonical_skill_name}` at `{c.default_rel_path}` "
            f"(max body: **{c.max_chars} chars**, {'read-only' if c.read_only else 'write/exec'}): "
            f"{c.summary} Expected sections: {sections}."
        )
    specs_block = "\n".join(phase_specs) if phase_specs else "(no phase skills requested)"

    existing_ok = [
        f"- `{p.phase}`: `{p.skill_path}` ({p.char_count}/{p.max_chars} chars)"
        for p in report.phases
        if p.status == "ok" and p.skill_path
    ]
    existing_block = "\n".join(existing_ok) if existing_ok else "(none yet)"

    cmds_json = json.dumps(target_config.commands.model_dump(), indent=2)
    protected_json = json.dumps(target_config.protected_paths, indent=2)
    adversarial_json = json.dumps(target_config.adversarial_security_paths, indent=2)
    conformance_json = json.dumps(target_config.conformance_suites, indent=2)
    sidecars = (
        list(target_config.sandbox.services.keys())
        if target_config.sandbox is not None and target_config.sandbox.services
        else []
    )
    invariants_block = (
        "\n".join(f"- {inv}" for inv in target_config.refinement.standing_invariants)
        if target_config.refinement.standing_invariants
        else "(none explicitly listed in .vibefab.yml/.factory.yml)"
    )
    interview_block = _format_interview_decisions(interview_exchanges)
    agents_instruction = (
        "6. **Author Crisp `AGENTS.md`:** Also populate the top-level `agents_md` field with a crisp, "
        "well-structured `AGENTS.md` for this repository capturing its stack/language, repo map, "
        "human-story end-to-end wiring expectations, zero production stubs (`todo!()`, `unimplemented!()`, "
        "`NotImplementedError`), fast targeted test commands, universal invariants, protected boundaries, "
        "and mandatory verification commands.\n"
        if include_agents_md
        else "6. **Keep Existing `AGENTS.md`:** Leave `agents_md` as an empty string.\n"
    )

    return (
        "# VibeFab Repository Onboarding — Generate Phase Skills\n\n"
        "You are onboarding a repository into **VibeFab** by authoring concise, high-signal, "
        "repository-specific phase skills conforming to the **VibeFab Phase Skill Interface "
        f"(contract_version: \"{SKILL_CONTRACT_VERSION}\")**.\n\n"
        "## Strict Rules\n"
        "1. **Read-Only Inspection:** Inspect the repository files (build configs, `AGENTS.md`, "
        "`.vibefab.yml`/`.factory.yml`, CI workflows, scripts, directory layout) to ground every "
        "rule in real paths, real commands, and real invariants of THIS repository. Do NOT invent "
        "commands or file paths that do not exist (for greenfield repos, follow the user's interview answers).\n"
        "2. **Do NOT edit files directly** — return all generated skills inside the structured JSON "
        "response so VibeFab can validate and write them deterministically.\n"
        "3. **Composition Contract & Modern Harness Guidance:** VibeFab wraps every phase skill inside its own immutable core "
        "protocol envelope (tool permissions, safety rails, JSON output schema). Therefore:\n"
        "   - Do NOT repeat VibeFab's JSON output schema in your skill markdown.\n"
        "   - Focus 100% on **this repository's** concrete checklists, invariants, paths, "
        "verification commands, and domain pitfalls.\n"
        "   - For `spec`, enforce Human-Story granularity (~300-1,800 LOC cohesive features; no synthetic `Part 1`/`Part 2` micro-splitting).\n"
        "   - For `plan`, explicitly cover: strict `files_to_modify` (enforced as Build's write allowlist), "
        "tight issue-specific `build_brief` (3-6 directives), fast `targeted_test_command`, and seam-aligned "
        "`build_steps` (2-6 steps of ~150-400 LOC on one branch for stories >400 LOC; empty for small stories).\n"
        "   - For `build`, cover Symbol Compass + `build_brief` first, active-step scope under Multi-Step Build Progress, "
        "strict `files_to_modify` write allowlist, fast `targeted_test_command` iteration, and zero production stubs.\n"
        "   - For `test`, cover Conformance Anti-Carve-Out, fail-closed verification hygiene (flag scripts exiting 0 when tools are missing), "
        "per-test latency (>15s) awareness, and sandbox sidecars (`sandbox.services` / `DATABASE_URL`).\n"
        "   - For `security_review`, include adversarial threat-model checks: input binding/malleability (AAD/HKDF/envelopes), "
        "pre-auth CPU/memory DoS ceilings, concurrency/spray-eviction/TOCTOU races across `.await`/locks, and secret zeroization/lifetimes.\n"
        "   - For `accept`, cover local-AI checking of both issue ACs AND fit against the full issue-to-User-Story hierarchy, "
        "target repo architecture/layer boundaries, `AGENTS.md`, and standing invariants — requiring exact `file_path` + minimal "
        "`required_fix` on every rejection so Build fixes it directly without wandering.\n"
        "   - For `merge`, include: trusting verified deterministic `CommandEvidence` on PR HEAD SHA (skip redundant full reruns), "
        "Mock-Echo protocol audits against real vendor/RFC wire specs, Conformance Anti-Carve-Out & end-to-end wiring, "
        "and consolidated Adversarial Security checks on high-risk paths.\n"
        "   - For `parent_accept`, define holistic final User Story sign-off rules evaluated on `main` after all child stories merge: "
        "cross-child end-to-end wiring, architecture/parity invariants specific to THIS repo, verification expectations, and strict scope "
        "discipline (only file follow-up issues for genuine unsatisfied Parent Story ACs or violated repo invariants — never invent "
        "out-of-scope refactors or future-story work).\n"
        "4. **Strict Budget:** Keep each skill body well under its `max_chars` limit so local "
        "models retain plenty of context window and KV-cache headroom.\n"
        "5. **Required Frontmatter:** Every skill's `markdown` MUST start with YAML frontmatter "
        "containing `name`, `description`, `vibefab_phase`, and `contract_version: \"1.0\"`.\n"
        f"{agents_instruction}\n"
        "## Repository Snapshot\n"
        f"- **Repository Root:** `{repo_path}`\n"
        f"- **Detected Stack:** `{target_config.stack}` (source: `{target_config.source}`)\n"
        f"- **Greenfield Repo:** `{report.is_greenfield}`\n"
        f"- **Has AGENTS.md:** `{report.has_agents_md}`\n"
        f"- **UI Surfaces Detected:** `{report.has_ui_surfaces}`\n"
        f"- **Security/Protected Paths Detected:** `{report.has_security_surfaces}`\n"
        f"- **Configured Verification Commands:**\n```json\n{cmds_json}\n```\n"
        f"- **Protected Paths:**\n```json\n{protected_json}\n```\n"
        f"- **Adversarial Security Paths:**\n```json\n{adversarial_json}\n```\n"
        f"- **Conformance Suites:**\n```json\n{conformance_json}\n```\n"
        f"- **Sandbox Services:** `{json.dumps(sidecars)}`\n"
        f"- **Standing Invariants:**\n{invariants_block}\n\n"
        f"## Existing Valid Phase Skills\n{existing_block}\n\n"
        + (
            f"## Grill Me Onboarding Interview Decisions (Authoritative)\n{interview_block}\n\n"
            if interview_block
            else ""
        )
        + (
            f"## Repository Agent Instructions (`{instructions_source}`)\n{instructions_text}\n\n"
            if instructions_text
            else ""
        )
        + f"## Phase Skills to Generate ({len(target_phases)})\n{specs_block}\n\n"
        "## Required Output Format\n"
        "Respond ONLY with a single JSON object matching this exact schema:\n"
        "```json\n"
        "{\n"
        '  "summary": "Brief summary of generated repo-tailored phase skills",\n'
        '  "agents_md": "",\n'
        '  "skills": [\n'
        "    {\n"
        '      "phase": "spec",\n'
        '      "name": "vibefab-spec",\n'
        '      "description": "Concise one-line description",\n'
        '      "markdown": "---\\nname: vibefab-spec\\ndescription: ...\\nvibefab_phase: spec\\ncontract_version: \\"1.0\\"\\n---\\n\\n# ..."\n'
        "    }\n"
        "  ]\n"
        "}\n"
        "```\n"
    )


def _mock_frontier_skills_payload(
    *,
    repo_path: Path,
    target_config: TargetRepoConfig,
    target_phases: list[str],
    include_agents_md: bool = False,
    interview_exchanges: list[OnboardingInterviewExchange] | None = None,
) -> dict[str, Any]:
    instructions_source, _ = load_repo_agent_instructions(repo_path)
    items: list[dict[str, Any]] = []
    for phase_key in target_phases:
        contract = PHASE_SKILL_CONTRACTS[phase_key]
        body = _build_scaffold_body(contract, target_config, instructions_source or "AGENTS.md")
        md = _format_skill_markdown(
            contract=contract,
            description=contract.summary,
            body=body,
        )
        items.append(
            {
                "phase": phase_key,
                "name": contract.canonical_skill_name,
                "description": contract.summary,
                "markdown": md,
            }
        )
    agents_md = (
        _build_scaffold_agents_md(
            repo_name=repo_path.name,
            target_config=target_config,
            exchanges=interview_exchanges,
        )
        if include_agents_md
        else ""
    )
    return {
        "summary": f"Generated {len(items)} phase skill(s) via mock frontier onboarding.",
        "agents_md": agents_md,
        "skills": items,
    }


def onboard_repo_skills(
    repo_path: Path,
    *,
    target_config: TargetRepoConfig | None = None,
    factory_config: FactoryConfig | None = None,
    phases: list[str] | None = None,
    force: bool = False,
    use_frontier: bool = True,
    write_files: bool = True,
    include_agents_md: bool | None = None,
    interview_exchanges: list[OnboardingInterviewExchange] | None = None,
    provider_name: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    timeout_seconds: int | None = None,
    frontier_registry: FrontierProviderRegistry | None = None,
    frontier_provider: FrontierProvider | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
) -> SkillOnboardingResult:
    """Onboard a repository by generating missing/invalid phase skills (and AGENTS.md if missing) via Frontier.

    Falls back to deterministic template scaffolding when `use_frontier=False`.
    """
    resolved_repo_path = repo_path.resolve()
    cfg = target_config or TargetRepoConfig.load_or_detect(resolved_repo_path)
    before = validate_repo_skills(
        resolved_repo_path,
        cfg,
        factory_config=factory_config,
    )
    want_agents_md = _should_generate_agents_md(
        before, include_agents_md=include_agents_md, force=force
    )
    target_phase_list = _select_target_phases(before, phases=phases, force=force)
    if not target_phase_list and not want_agents_md:
        return SkillOnboardingResult(
            provider="none",
            used_frontier=False,
            summary="All required phase skills and AGENTS.md already conform to the VibeFab interface.",
            target_phases=[],
            written_paths=[],
            generated_skills={},
            validation_before=before,
            validation_after=before,
        )

    if not use_frontier:
        return scaffold_phase_skills(
            resolved_repo_path,
            target_config=cfg,
            factory_config=factory_config,
            phases=target_phase_list if target_phase_list else None,
            force=True if target_phase_list else force,
            write_files=write_files,
            include_agents_md=want_agents_md,
            interview_exchanges=interview_exchanges,
        )

    skills_cfg = factory_config.skills if factory_config is not None else None
    eff_provider, eff_model, eff_effort = resolve_onboarding_model_effort(
        factory_config=factory_config,
        provider_name=provider_name,
        model=model,
        effort=effort,
    )
    eff_timeout = (
        timeout_seconds
        if timeout_seconds is not None
        else (skills_cfg.onboard_timeout_seconds if skills_cfg else 600)
    )

    instructions_source, instructions_text = load_repo_agent_instructions(resolved_repo_path)
    prompt = _build_frontier_onboarding_prompt(
        repo_path=resolved_repo_path,
        target_config=cfg,
        target_phases=target_phase_list,
        instructions_source=instructions_source,
        instructions_text=instructions_text,
        report=before,
        include_agents_md=want_agents_md,
        interview_exchanges=interview_exchanges,
    )

    registry = frontier_registry or default_frontier_registry
    provider_inst = frontier_provider
    if provider_inst is None:
        opts = skills_cfg.provider_options(eff_provider) if skills_cfg else {}
        if eff_provider == "mock":
            mock_payload = _mock_frontier_skills_payload(
                repo_path=resolved_repo_path,
                target_config=cfg,
                target_phases=target_phase_list,
                include_agents_md=want_agents_md,
                interview_exchanges=interview_exchanges,
            )
            provider_inst = MockFrontierProvider(
                options=opts,
                handler=lambda req: FrontierTurnResult(
                    provider="mock",
                    model=req.model or "mock-frontier",
                    effort=req.effort or "high",
                    payload=mock_payload,
                ),
            )
        else:
            provider_inst = registry.create(eff_provider, options=opts)

    available, detail = provider_inst.is_available()
    if not available:
        raise FrontierProviderError(
            f"Frontier onboarding provider '{eff_provider}' is unavailable: {detail}. "
            "Install/authenticate the provider CLI or rerun with `--no-frontier` for offline templates."
        )

    request = FrontierTurnRequest(
        prompt=prompt,
        worktree_path=resolved_repo_path,
        model=eff_model,
        effort=eff_effort,
        json_schema=onboarding_output_json_schema(),
        required_keys=("skills",),
        timeout_seconds=eff_timeout,
        read_only=True,
        repo_name=factory_config.target_repo if factory_config is not None else resolved_repo_path.name,
        stage="skills_onboard",
    )
    turn_result = provider_inst.run_turn(request, on_event=on_event)

    raw_skills = turn_result.payload.get("skills")
    if not isinstance(raw_skills, list):
        raise FrontierProviderError(
            "Frontier onboarding response missing `skills` array."
        )

    by_phase: dict[str, GeneratedPhaseSkillPayload] = {}
    warnings: list[str] = []
    for item in raw_skills:
        if not isinstance(item, dict):
            continue
        raw_phase = str(item.get("phase") or "").strip()
        phase_key = normalize_phase_key(raw_phase)
        if phase_key not in PHASE_SKILL_CONTRACTS:
            warnings.append(f"Ignored unknown phase '{raw_phase}' returned by frontier provider.")
            continue
        md = str(item.get("markdown") or "").strip()
        if not md:
            warnings.append(f"Frontier provider returned empty markdown for phase '{phase_key}'.")
            continue
        by_phase[phase_key] = GeneratedPhaseSkillPayload(
            phase=phase_key,
            name=str(item.get("name") or PHASE_SKILL_CONTRACTS[phase_key].canonical_skill_name),
            description=str(item.get("description") or PHASE_SKILL_CONTRACTS[phase_key].summary),
            markdown=md,
        )

    # Deterministically fill any requested phase omitted by the frontier agent using repo scaffold.
    for phase_key in target_phase_list:
        if phase_key not in by_phase:
            contract = PHASE_SKILL_CONTRACTS[phase_key]
            warnings.append(
                f"Frontier response omitted '{phase_key}'; populated deterministic template fallback."
            )
            fallback_body = _build_scaffold_body(
                contract, cfg, instructions_source or ("AGENTS.md" if want_agents_md else "")
            )
            by_phase[phase_key] = GeneratedPhaseSkillPayload(
                phase=phase_key,
                name=contract.canonical_skill_name,
                description=contract.summary,
                markdown=_format_skill_markdown(
                    contract=contract,
                    description=contract.summary,
                    body=fallback_body,
                ),
            )

    written: list[str] = []
    generated_agents_md = ""
    if want_agents_md:
        raw_agents = str(turn_result.payload.get("agents_md") or "").strip()
        if raw_agents:
            generated_agents_md = raw_agents + "\n"
        else:
            warnings.append(
                "Frontier response omitted `agents_md`; populated deterministic AGENTS.md starter."
            )
            repo_name = (
                factory_config.target_repo if factory_config is not None else resolved_repo_path.name
            )
            generated_agents_md = _build_scaffold_agents_md(
                repo_name=repo_name,
                target_config=cfg,
                exchanges=interview_exchanges,
            )
        if write_files:
            (resolved_repo_path / "AGENTS.md").write_text(generated_agents_md, encoding="utf-8")
            written.append("AGENTS.md")

    generated: dict[str, ResolvedPhaseSkill] = {}
    for phase_key in target_phase_list:
        contract = PHASE_SKILL_CONTRACTS[phase_key]
        item = by_phase[phase_key]
        normalized_md = _normalize_generated_markdown(
            contract,
            item.markdown,
            fallback_description=item.description,
        )
        rel_path = contract.default_rel_path
        if write_files:
            dest = resolved_repo_path / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(normalized_md, encoding="utf-8")
            written.append(rel_path)

        fm, parsed_body, _ = _parse_frontmatter(normalized_md)
        generated[phase_key] = ResolvedPhaseSkill(
            phase=phase_key,
            name=str(fm.get("name") or contract.canonical_skill_name),
            path=rel_path,
            source="frontier_onboard",
            description=str(fm.get("description") or contract.summary),
            contract_version=SKILL_CONTRACT_VERSION,
            instructions=parsed_body,
            char_count=len(parsed_body),
            max_chars=contract.max_chars,
        )

    after = (
        validate_repo_skills(resolved_repo_path, cfg, factory_config=factory_config)
        if write_files
        else _merge_in_memory_validation(
            before,
            generated,
            generated_agents_md=bool(generated_agents_md),
        )
    )
    summary = str(turn_result.payload.get("summary") or "").strip() or (
        f"Onboarded {len(generated)} phase skill(s)"
        + (" and AGENTS.md" if generated_agents_md else "")
        + f" using {turn_result.provider} ({turn_result.model})."
    )
    return SkillOnboardingResult(
        provider=turn_result.provider,
        model=turn_result.model,
        effort=turn_result.effort,
        used_frontier=True,
        summary=summary,
        target_phases=target_phase_list,
        written_paths=written,
        generated_skills=generated,
        generated_agents_md=generated_agents_md,
        validation_before=before,
        validation_after=after,
        usage=turn_result.usage,
        warnings=warnings,
    )


def render_onboarding_pr_body(result: SkillOnboardingResult) -> str:
    """Build a concise, informative Pull Request body for Frontier-generated phase skills."""
    lines = [
        "## VibeFab Repository Onboarding (Phase Skills & Agent Guidelines)",
        "",
        result.summary,
        "",
        f"- **Generator:** `{result.provider}` (`{result.model or 'default'}`, effort=`{result.effort or 'default'}`)",
        f"- **Contract Version:** `{SKILL_CONTRACT_VERSION}`",
        f"- **Post-Onboarding Status:** {result.validation_after.summary_line()}",
        "",
        "### Generated Artifacts",
        "",
        "| Target | Name | Path | Size / Budget |",
        "|---|---|---|---|",
    ]
    if result.generated_agents_md:
        lines.append(
            f"| `global` | `AGENTS.md` | `AGENTS.md` | {len(result.generated_agents_md)} chars |"
        )
    for phase_key in result.target_phases:
        skill = result.generated_skills.get(phase_key)
        if skill is None:
            continue
        lines.append(
            f"| `{phase_key}` | `{skill.name}` | `{skill.path}` | "
            f"{skill.char_count} / {skill.max_chars} chars |"
        )
    if result.warnings:
        lines.extend(["", "### Warnings"])
        for w in result.warnings:
            lines.append(f"- {w}")
    lines.extend(
        [
            "",
            "---",
            "_Generated by `vibefab skills onboard`. Review and merge to activate repository-tailored phase skills on `main`._",
        ]
    )
    return "\n".join(lines)


def onboard_repo_and_open_pr(
    *,
    config: FactoryConfig,
    workspace: WorkspaceRunner,
    github: GitHubControlPlane,
    phases: list[str] | None = None,
    force: bool = False,
    use_frontier: bool = True,
    include_agents_md: bool | None = None,
    interview_exchanges: list[OnboardingInterviewExchange] | None = None,
    provider_name: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    frontier_registry: FrontierProviderRegistry | None = None,
    frontier_provider: FrontierProvider | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    branch_name: str = ONBOARD_BRANCH_NAME,
) -> SkillOnboardingResult:
    """Onboard a remote target repository in an isolated worktree and open/update a PR."""
    from vibefab.github_client import ensure_default_labels_best_effort

    ensure_default_labels_best_effort(github, repo_name=config.target_repo)
    handle = workspace.prepare_issue_workspace(
        issue_number=0,
        branch_name=branch_name,
        base_branch=config.default_branch,
        is_rework=False,
    )
    try:
        target_cfg = TargetRepoConfig.load_or_detect(
            handle.worktree_path,
            override_path=config.target_repo_config_override,
        )
        result = onboard_repo_skills(
            handle.worktree_path,
            target_config=target_cfg,
            factory_config=config,
            phases=phases,
            force=force,
            use_frontier=use_frontier,
            write_files=True,
            include_agents_md=include_agents_md,
            interview_exchanges=interview_exchanges,
            provider_name=provider_name,
            model=model,
            effort=effort,
            frontier_registry=frontier_registry,
            frontier_provider=frontier_provider,
            on_event=on_event,
        )
        if not result.written_paths:
            return result

        committed = workspace.commit_all(
            handle,
            message=f"chore(vibefab): onboard phase skills ({', '.join(result.target_phases or ['AGENTS.md'])})",
        )
        if committed:
            workspace.push_branch(handle)
            pr_body = render_onboarding_pr_body(result)
            pr_info = github.open_or_update_pr(
                head_branch=branch_name,
                base_branch=config.default_branch,
                title="chore(vibefab): onboard repository phase skills",
                body=pr_body,
            )
            result.branch_name = branch_name
            result.pr_number = pr_info.number
            result.pr_url = pr_info.html_url
        return result
    finally:
        try:
            workspace.cleanup_workspace(handle)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to clean up onboarding worktree %s: %s", handle.worktree_path, exc)

