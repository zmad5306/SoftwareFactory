"""Holistic whole-repository Frontier System Audit models, runner, and Refinement handoff."""

from __future__ import annotations

import base64
import json
import logging
import re
import subprocess
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from vibefab.config import FactoryConfig
from vibefab.frontier import (
    DiscoveredSkill,
    FrontierProviderError,
    FrontierProviderRegistry,
    FrontierTurnRequest,
    RepoRefinementContext,
    build_repo_refinement_context,
    default_frontier_registry,
    load_bundled_core_skill,
)
from vibefab.frontier.context import _package_skills_root, parse_skill_file
from vibefab.models import TokenUsage

if TYPE_CHECKING:
    from vibefab.audit import AuditStore
    from vibefab.notifications import NotificationService
    from vibefab.refinement.engine import RefinementEngine
    from vibefab.refinement.models import RefinementMode, RefinementSession

logger = logging.getLogger(__name__)

AuditSeverity = Literal["critical", "high", "medium", "low"]
AuditFindingStatus = Literal["open", "in_refinement", "pending_fix", "resolved"]
AuditCategory = Literal[
    "integration_drift",
    "conformance_parity",
    "adversarial_security",
    "protocol_reality",
    "test_hygiene",
    "architecture",
]
AuditTrigger = Literal["manual", "periodic", "epic_complete"]
AuditStatus = Literal["running", "completed", "failed"]

VALID_GRADES: frozenset[str] = frozenset(
    {
        "A+",
        "A",
        "A-",
        "B+",
        "B",
        "B-",
        "C+",
        "C",
        "C-",
        "D+",
        "D",
        "D-",
        "F",
    }
)

SEVERITY_ORDER: dict[str, int] = {
    "critical": 0,
    "high": 1,
    "medium": 2,
    "low": 3,
}

SYSTEM_AUDIT_OVERLAY_PATHS: tuple[str, ...] = (
    ".agents/skills/vibefab-system-audit/SKILL.md",
    ".vibefab/skills/system-audit/SKILL.md",
    ".agents/skills/factory-system-audit/SKILL.md",
    ".agents/skills/system-audit/SKILL.md",
    ".factory/skills/system-audit/SKILL.md",
)

EventCallback = Callable[[dict[str, Any]], None]


def _normalize_grade(raw: str, *, allow_na: bool = False) -> str:
    cleaned = str(raw or "").strip().upper()
    if cleaned in VALID_GRADES:
        return cleaned
    if allow_na and cleaned in {"", "N/A", "NA", "PENDING"}:
        return "N/A"
    # Extract leading letter grade with optional +/- if provider returned e.g. "B+ (good)"
    match = re.match(r"^([A-DF][+-]?)", cleaned)
    if match and match.group(1) in VALID_GRADES:
        return match.group(1)
    return "N/A" if allow_na else "C"


def _normalize_severity(raw: Any) -> AuditSeverity:
    val = str(raw or "").strip().lower()
    if val in {"critical", "crit", "p0", "blocker", "sev0"}:
        return "critical"
    if val in {"high", "major", "p1", "sev1"}:
        return "high"
    if val in {"medium", "med", "moderate", "p2", "sev2"}:
        return "medium"
    if val in {"low", "minor", "info", "informational", "p3", "sev3"}:
        return "low"
    return "medium"


def _normalize_finding_status(raw: Any) -> AuditFindingStatus:
    val = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    if val in {"pending_fix", "pending", "queued", "issue_created"}:
        return "pending_fix"
    if val in {"in_refinement", "refining", "refinement"}:
        return "in_refinement"
    if val in {"resolved", "fixed", "done", "closed"}:
        return "resolved"
    return "open"


def _normalize_category(raw: Any) -> AuditCategory:
    val = str(raw or "").strip().lower().replace("-", "_").replace(" ", "_")
    mapping: dict[str, AuditCategory] = {
        "integration_drift": "integration_drift",
        "integration": "integration_drift",
        "wiring": "integration_drift",
        "cross_pr_integration": "integration_drift",
        "conformance_parity": "conformance_parity",
        "parity": "conformance_parity",
        "conformance": "conformance_parity",
        "backend_parity": "conformance_parity",
        "adversarial_security": "adversarial_security",
        "security": "adversarial_security",
        "crypto": "adversarial_security",
        "security_crypto": "adversarial_security",
        "protocol_reality": "protocol_reality",
        "protocol": "protocol_reality",
        "mock_echo": "protocol_reality",
        "test_hygiene": "test_hygiene",
        "testing": "test_hygiene",
        "verification": "test_hygiene",
        "tests": "test_hygiene",
        "architecture": "architecture",
        "arch": "architecture",
    }
    return mapping.get(val, "architecture")


class SystemAuditFinding(BaseModel):
    """Single actionable system-level finding discovered by a holistic repository audit."""

    id: str
    severity: AuditSeverity
    category: AuditCategory
    component: str
    title: str
    description: str
    evidence_paths: list[str] = Field(default_factory=list)
    reproduction_or_impact: str = ""
    recommended_fix: str = ""
    status: AuditFindingStatus = "open"
    refinement_session_id: str | None = None
    published_issue_numbers: list[int] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _infer_legacy_status(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        raw_status = data.get("status")
        if raw_status is not None and str(raw_status).strip():
            out = dict(data)
            out["status"] = _normalize_finding_status(raw_status)
            return out
        out = dict(data)
        pub_nums = out.get("published_issue_numbers")
        if isinstance(pub_nums, list) and len(pub_nums) > 0:
            out["status"] = "pending_fix"
        elif out.get("refinement_session_id"):
            out["status"] = "in_refinement"
        else:
            out["status"] = "open"
        return out

    @field_validator("severity", mode="before")
    @classmethod
    def _coerce_severity(cls, v: Any) -> AuditSeverity:
        return _normalize_severity(v)

    @field_validator("category", mode="before")
    @classmethod
    def _coerce_category(cls, v: Any) -> AuditCategory:
        return _normalize_category(v)

    @field_validator("status", mode="before")
    @classmethod
    def _coerce_status(cls, v: Any) -> AuditFindingStatus:
        return _normalize_finding_status(v)


class ComponentScorecard(BaseModel):
    """Per-crate/package/module health scorecard inside a holistic system audit."""

    component: str
    grade: str = "B"
    strengths: list[str] = Field(default_factory=list)
    finding_ids: list[str] = Field(default_factory=list)

    @field_validator("grade", mode="before")
    @classmethod
    def _coerce_grade(cls, v: Any) -> str:
        return _normalize_grade(str(v or "C"), allow_na=False)


class AutoRemediationBatchResult(BaseModel):
    """Outcome of one component-grouped Fast-Refine auto-remediation batch."""

    component: str
    finding_ids: list[str] = Field(default_factory=list)
    session_id: str = ""
    published_issue_numbers: list[int] = Field(default_factory=list)
    status: Literal["published", "ready_to_publish", "skipped", "error"] = "published"
    error: str = ""


def _default_auto_remediate_severities() -> list[AuditSeverity]:
    return ["critical", "high"]


class AutoRemediationSummary(BaseModel):
    """Summary of autonomous Audit -> Fast-Refine -> GitHub Queue remediation."""

    enabled: bool = True
    triggered: bool = True
    severities: list[AuditSeverity] = Field(default_factory=_default_auto_remediate_severities)
    queue_label: str = "status:ready"
    priority_label: str = "priority:P0"
    max_issues_per_audit: int = 6
    skipped_existing_session: list[str] = Field(default_factory=list)
    skipped_duplicate_open_issues: dict[str, int] = Field(default_factory=dict)
    capped_finding_ids: list[str] = Field(default_factory=list)
    batches: list[AutoRemediationBatchResult] = Field(default_factory=list)
    sessions_created: list[str] = Field(default_factory=list)
    published_issue_numbers: list[int] = Field(default_factory=list)
    errors: list[str] = Field(default_factory=list)


class SystemAuditReport(BaseModel):
    """Complete persisted report for a holistic whole-repository Frontier audit."""

    audit_id: str
    target_repo: str
    commit_sha: str = ""
    merged_prs_since_last_audit: int = 0
    trigger: AuditTrigger = "manual"
    overall_grade: str = "N/A"
    executive_summary: str = ""
    scorecards: list[ComponentScorecard] = Field(default_factory=list)
    findings: list[SystemAuditFinding] = Field(default_factory=list)
    model: str = ""
    provider: str = ""
    effort: str = ""
    focus_components: list[str] = Field(default_factory=list)
    skill_used: str = ""
    usage: TokenUsage = Field(default_factory=TokenUsage)
    created_at: str = Field(default_factory=lambda: datetime.now(UTC).isoformat())
    duration_seconds: float = 0.0
    status: AuditStatus = "running"
    error: str = ""
    auto_remediation: AutoRemediationSummary | None = None

    @field_validator("overall_grade", mode="before")
    @classmethod
    def _coerce_overall_grade(cls, v: Any) -> str:
        return _normalize_grade(str(v or "N/A"), allow_na=True)

    def severity_counts(self) -> dict[str, int]:
        counts = {"critical": 0, "high": 0, "medium": 0, "low": 0}
        for finding in self.findings:
            counts[finding.severity] = counts.get(finding.severity, 0) + 1
        return counts


SYSTEM_AUDIT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["overall_grade", "executive_summary", "scorecards", "findings"],
    "properties": {
        "overall_grade": {
            "type": "string",
            "enum": sorted(VALID_GRADES),
            "description": "Overall letter grade for the repository (A+ through F).",
        },
        "executive_summary": {
            "type": "string",
            "description": "Concise 2-4 sentence executive assessment of system-level health and key drift risks.",
        },
        "scorecards": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["component", "grade", "strengths", "finding_ids"],
                "properties": {
                    "component": {"type": "string"},
                    "grade": {"type": "string", "enum": sorted(VALID_GRADES)},
                    "strengths": {"type": "array", "items": {"type": "string"}},
                    "finding_ids": {"type": "array", "items": {"type": "string"}},
                },
            },
        },
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "id",
                    "severity",
                    "category",
                    "component",
                    "title",
                    "description",
                    "evidence_paths",
                    "reproduction_or_impact",
                    "recommended_fix",
                ],
                "properties": {
                    "id": {"type": "string"},
                    "severity": {"type": "string", "enum": ["critical", "high", "medium", "low"]},
                    "category": {
                        "type": "string",
                        "enum": [
                            "integration_drift",
                            "conformance_parity",
                            "adversarial_security",
                            "protocol_reality",
                            "test_hygiene",
                            "architecture",
                        ],
                    },
                    "component": {"type": "string"},
                    "title": {"type": "string"},
                    "description": {"type": "string"},
                    "evidence_paths": {"type": "array", "items": {"type": "string"}},
                    "reproduction_or_impact": {"type": "string"},
                    "recommended_fix": {"type": "string"},
                },
            },
        },
    },
}


def _git_head_sha(repo_path: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repo_path),
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except OSError:
        pass
    return ""


def _safe_slug(repo_full_name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9._-]+", "_", repo_full_name.strip("/")) or "repo"


def ensure_readonly_audit_worktree(
    *,
    base_repo: Path,
    audit_worktrees_dir: Path,
    repo_full_name: str,
    default_branch: str = "main",
    git_token: str | None = None,
    lock: threading.Lock | None = None,
) -> tuple[Path, str]:
    """Ensure a clean, detached read-only worktree synced to `origin/<default_branch>` (or HEAD)."""
    base_repo = base_repo.resolve()
    slug = _safe_slug(repo_full_name)
    audit_wt = (audit_worktrees_dir / slug).resolve()
    branch = (default_branch or "main").strip() or "main"

    def _sync() -> tuple[Path, str]:
        if not (base_repo / ".git").exists():
            return base_repo, _git_head_sha(base_repo)

        # Fetch origin/<default_branch> if origin exists; tolerate offline/local-only repos.
        has_origin = subprocess.run(
            ["git", "-C", str(base_repo), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        if has_origin.returncode == 0:
            fetch_cmd: list[str] = ["git", "-C", str(base_repo)]
            if git_token:
                basic = base64.b64encode(f"x-access-token:{git_token}".encode()).decode("ascii")
                fetch_cmd.extend(
                    ["-c", f"http.https://github.com/.extraheader=AUTHORIZATION: basic {basic}"]
                )
            fetch_cmd.extend(["fetch", "--quiet", "origin", branch])
            try:
                subprocess.run(
                    fetch_cmd,
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=25,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                logger.debug("System audit fetch skipped for %s: %s", slug, exc)

        target_sha = ""
        for ref in (f"origin/{branch}", branch, "HEAD"):
            verify = subprocess.run(
                ["git", "-C", str(base_repo), "rev-parse", "--verify", f"{ref}^{{commit}}"],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
            if verify.returncode == 0 and verify.stdout.strip():
                target_sha = verify.stdout.strip()
                break

        if not target_sha:
            return base_repo, _git_head_sha(base_repo)

        try:
            audit_wt.parent.mkdir(parents=True, exist_ok=True)
            if not (audit_wt / ".git").exists():
                add_proc = subprocess.run(
                    [
                        "git",
                        "-C",
                        str(base_repo),
                        "worktree",
                        "add",
                        "--detach",
                        "--force",
                        str(audit_wt),
                        target_sha,
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=30,
                )
                if add_proc.returncode != 0:
                    logger.warning(
                        "Could not create read-only audit worktree for %s: %s",
                        slug,
                        (add_proc.stderr or add_proc.stdout).strip()[:300],
                    )
                    return base_repo, _git_head_sha(base_repo)
            else:
                cur = subprocess.run(
                    ["git", "-C", str(audit_wt), "rev-parse", "HEAD"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=5,
                )
                if cur.returncode != 0 or cur.stdout.strip() != target_sha:
                    subprocess.run(
                        [
                            "git",
                            "-C",
                            str(audit_wt),
                            "checkout",
                            "--detach",
                            "--force",
                            target_sha,
                        ],
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=20,
                    )
                # Ensure the read-only worktree stays pristine with no stale untracked artifacts
                subprocess.run(
                    ["git", "-C", str(audit_wt), "clean", "-fdq"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=15,
                )
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.warning("Failed syncing audit worktree for %s: %s", slug, exc)
            return base_repo, _git_head_sha(base_repo)

        resolved_wt = audit_wt if audit_wt.is_dir() else base_repo
        return resolved_wt, _git_head_sha(resolved_wt) or target_sha[:7]

    if lock is not None:
        with lock:
            return _sync()
    return _sync()


def discover_system_audit_overlay_skill(
    repo_path: Path,
    *,
    override_skill: str | None = None,
    repo_skill: str | None = None,
    factory_skill: str | None = None,
) -> DiscoveredSkill | None:
    """Resolve optional target-repo system-audit overlay skill distinct from bundled core skill."""
    bundled_file = (_package_skills_root() / "vibefab-system-audit" / "SKILL.md").resolve()

    for spec, source in (
        (override_skill, "override"),
        (repo_skill, "repo_config"),
        (factory_skill, "factory_config"),
    ):
        if not spec or not spec.strip():
            continue
        cleaned = spec.strip().lstrip("/")
        candidates = [
            repo_path / cleaned,
            repo_path / cleaned / "SKILL.md",
            repo_path / ".agents" / "skills" / cleaned / "SKILL.md",
            repo_path / ".vibefab" / "skills" / cleaned / "SKILL.md",
            repo_path / ".factory" / "skills" / cleaned / "SKILL.md",
        ]
        abs_p = Path(spec.strip()).expanduser()
        if abs_p.is_absolute():
            candidates.extend([abs_p, abs_p / "SKILL.md"])
        for cand in candidates:
            if cand.is_file() and cand.resolve() != bundled_file:
                return parse_skill_file(cand, base_root=repo_path, source=source)

    for rel in SYSTEM_AUDIT_OVERLAY_PATHS:
        cand = repo_path / rel
        if cand.is_file() and cand.resolve() != bundled_file:
            return parse_skill_file(cand, base_root=repo_path, source="repo_convention")

    return None


def compose_system_audit_prompt(
    *,
    target_repo: str,
    commit_sha: str,
    default_branch: str,
    merged_prs_since_last_audit: int,
    trigger: AuditTrigger,
    repo_context: RepoRefinementContext,
    audit_overlay_skill: DiscoveredSkill | None = None,
    focus_components: list[str] | None = None,
    recent_merged_titles: list[str] | None = None,
) -> tuple[str, str]:
    """Compose the holistic whole-repository audit prompt and return `(prompt, skill_label)`."""
    sections: list[str] = []
    core = load_bundled_core_skill("vibefab-system-audit")
    skill_label = "vibefab-system-audit"

    if core is not None and core.instructions:
        sections.append(f"# VibeFab Core Skill: `{core.name}`\n\n{core.instructions}")
    else:
        sections.append(
            "# VibeFab Core Skill: `vibefab-system-audit`\n\n"
            "Perform a holistic whole-repository audit across: "
            "(1) Cross-PR Integration & Wiring, (2) Conformance & Backend Parity, "
            "(3) Adversarial Security & Crypto Invariants, (4) External Protocol Reality (Mock-Echo Check), "
            "and (5) Test & Verification Hygiene."
        )

    sections.append(
        "\n".join(
            [
                "## Control Plane Ownership & Read-Only Contract (Non-Negotiable)",
                "- Inspect the **entire live repository** in this detached read-only worktree — NOT a single PR diff.",
                "- Do **NOT** modify repository files, commit, push, or run GitHub mutation commands (`gh issue create`, `gh pr create`).",
                "- Every finding MUST reference real repository paths verified in this checkout.",
            ]
        )
    )

    tcfg = repo_context.target_config
    cmd_lines = [
        f"  - `{name}`: `{cmd}`"
        for name, cmd in tcfg.commands.ordered_verification_steps()
    ]
    repo_meta_lines = [
        "## Target Repository Context",
        f"- **Repository:** `{target_repo}`",
        f"- **Default Branch / Audited Commit:** `{default_branch}` @ `{commit_sha or 'HEAD'}`",
        f"- **Trigger:** `{trigger}` ({merged_prs_since_last_audit} merged factory PR(s) since previous audit)",
        f"- **Detected Stack:** `{tcfg.stack}` (source: `{tcfg.source}`)",
    ]
    if cmd_lines:
        repo_meta_lines.append("- **Declared Verification Commands:**")
        repo_meta_lines.extend(cmd_lines)
    if repo_context.frozen_boundaries:
        repo_meta_lines.append(
            "- **Frozen / Protected Boundaries:** "
            + ", ".join(f"`{p}`" for p in repo_context.frozen_boundaries)
        )
    if repo_context.standing_invariants:
        repo_meta_lines.append("- **Standing Repository Invariants:**")
        repo_meta_lines.extend(f"  - {inv}" for inv in repo_context.standing_invariants)
    sections.append("\n".join(repo_meta_lines))

    if repo_context.agent_files:
        agent_blocks = ["## Target Repository Agent Instructions (`AGENTS.md` / Rules)"]
        for af in repo_context.agent_files:
            agent_blocks.append(f"### `{af.path}`\n{af.content}")
        sections.append("\n\n".join(agent_blocks))

    overlay = audit_overlay_skill or repo_context.overlay_skill
    if overlay is not None and overlay.instructions:
        skill_label = f"{skill_label}+{overlay.name}"
        sections.append(
            f"## Repository Audit / Domain Policy Overlay (`{overlay.name}` — `{overlay.path}`)\n"
            "Enforce these repository-specific invariants and security boundaries during your whole-repo audit:\n\n"
            f"{overlay.instructions}"
        )

    task_lines = [
        "## Holistic Audit Scope & Assignment",
        "Inspect the live repository thoroughly across all 5 audit lenses:",
        "1. **Cross-PR Integration & Wiring (`integration_drift`):** Are newly added traits, stores, middleware, routes, and services actually wired into the application entrypoints/routers, or orphaned?",
        "2. **Conformance & Backend Parity (`conformance_parity`):** Do all backend implementations (e.g., InMemory vs. Postgres/SQLite, Local vs. Remote drivers) enforce the full contract and run under the same conformance suite without carve-outs?",
        "3. **Adversarial Security & Crypto Invariants (`adversarial_security`):** Audit key binding/UKS, AAD/transcript completeness, pre-auth DoS ceilings, secret/memory scrubbing, and rate-limit/concurrency/lock-order races.",
        "4. **External Protocol Reality — Mock-Echo Check (`protocol_reality`):** Compare HTTP/API/storage drivers + test mocks against real-world RFC/vendor wire semantics to catch mock-echo bugs.",
        "5. **Test & Verification Hygiene (`test_hygiene`):** Check verification scripts and test suites for silent-skip exits (exit 0 when a tool is missing), abnormally slow unit tests, or suppressed/flaky assertions.",
    ]
    cleaned_focus = [c.strip() for c in (focus_components or []) if c and c.strip()]
    if cleaned_focus:
        task_lines.append("")
        task_lines.append(
            "**Priority Focus Components:** Give extra deep coverage to "
            + ", ".join(f"`{c}`" for c in cleaned_focus)
            + " while still checking cross-component integration boundaries."
        )
    if recent_merged_titles:
        task_lines.append("")
        task_lines.append("**Recently Merged Factory Runs (check wiring & drift across these):**")
        task_lines.extend(f"- {title}" for title in recent_merged_titles[:20])

    sections.append("\n".join(task_lines))
    sections.append(
        "## Required JSON Output Schema\n"
        "Return ONLY a single valid JSON object matching this schema (no trailing prose):\n"
        f"```json\n{json.dumps(SYSTEM_AUDIT_JSON_SCHEMA, indent=2)}\n```"
    )
    return "\n\n---\n\n".join(sections), skill_label


def parse_system_audit_payload(
    payload: dict[str, Any],
) -> tuple[str, str, list[ComponentScorecard], list[SystemAuditFinding]]:
    """Normalize and validate raw frontier JSON output into structured audit models."""
    overall_grade = _normalize_grade(str(payload.get("overall_grade") or "C"), allow_na=False)
    executive_summary = str(payload.get("executive_summary") or "").strip()

    raw_findings = payload.get("findings")
    findings: list[SystemAuditFinding] = []
    used_ids: set[str] = set()
    if isinstance(raw_findings, list):
        for idx, item in enumerate(raw_findings, start=1):
            if not isinstance(item, dict):
                continue
            raw_id = str(item.get("id") or f"FIND-{idx:03d}").strip()
            if not raw_id or raw_id in used_ids:
                raw_id = f"FIND-{idx:03d}"
                while raw_id in used_ids:
                    idx += 1
                    raw_id = f"FIND-{idx:03d}"
            used_ids.add(raw_id)
            ev_raw = item.get("evidence_paths")
            evidence = (
                [str(p).strip() for p in ev_raw if str(p).strip()]
                if isinstance(ev_raw, list)
                else ([str(ev_raw).strip()] if isinstance(ev_raw, str) and ev_raw.strip() else [])
            )
            findings.append(
                SystemAuditFinding(
                    id=raw_id,
                    severity=_normalize_severity(item.get("severity")),
                    category=_normalize_category(item.get("category")),
                    component=str(item.get("component") or "core").strip() or "core",
                    title=str(item.get("title") or "Untitled finding").strip(),
                    description=str(item.get("description") or "").strip(),
                    evidence_paths=evidence,
                    reproduction_or_impact=str(item.get("reproduction_or_impact") or "").strip(),
                    recommended_fix=str(item.get("recommended_fix") or "").strip(),
                    refinement_session_id=(
                        str(item["refinement_session_id"]).strip()
                        if item.get("refinement_session_id")
                        else None
                    ),
                )
            )

    findings.sort(key=lambda f: (SEVERITY_ORDER.get(f.severity, 9), f.id))
    valid_finding_ids = {f.id for f in findings}

    raw_scorecards = payload.get("scorecards")
    scorecards: list[ComponentScorecard] = []
    seen_components: set[str] = set()
    if isinstance(raw_scorecards, list):
        for item in raw_scorecards:
            if not isinstance(item, dict):
                continue
            comp = str(item.get("component") or "").strip()
            if not comp or comp in seen_components:
                continue
            seen_components.add(comp)
            strengths_raw = item.get("strengths")
            strengths = (
                [str(s).strip() for s in strengths_raw if str(s).strip()]
                if isinstance(strengths_raw, list)
                else []
            )
            fids_raw = item.get("finding_ids")
            fids = (
                [str(fid).strip() for fid in fids_raw if str(fid).strip() in valid_finding_ids]
                if isinstance(fids_raw, list)
                else []
            )
            # Ensure every finding belonging to this component is linked
            for f in findings:
                if f.component == comp and f.id not in fids:
                    fids.append(f.id)
            scorecards.append(
                ComponentScorecard(
                    component=comp,
                    grade=_normalize_grade(str(item.get("grade") or "B"), allow_na=False),
                    strengths=strengths,
                    finding_ids=fids,
                )
            )

    # Synthesize scorecards for any finding components not explicitly listed
    for f in findings:
        if f.component not in seen_components:
            seen_components.add(f.component)
            comp_findings = [x for x in findings if x.component == f.component]
            sevs = {x.severity for x in comp_findings}
            inferred_grade = (
                "D"
                if "critical" in sevs
                else ("C" if "high" in sevs else ("B-" if "medium" in sevs else "B+"))
            )
            scorecards.append(
                ComponentScorecard(
                    component=f.component,
                    grade=inferred_grade,
                    strengths=[],
                    finding_ids=[x.id for x in comp_findings],
                )
            )

    if not executive_summary:
        counts = {"critical": 0, "high": 0, "medium": 0, "low": 0}
        for f in findings:
            counts[f.severity] += 1
        executive_summary = (
            f"Holistic system audit completed with overall grade {overall_grade}: "
            f"{counts['critical']} critical, {counts['high']} high, "
            f"{counts['medium']} medium, and {counts['low']} low findings across "
            f"{len(scorecards)} component(s)."
        )

    return overall_grade, executive_summary, scorecards, findings


def build_demo_system_audit_report(
    *,
    target_repo: str = "acme/payments-gateway",
    commit_sha: str = "8c4e91f",
    merged_prs_since_last_audit: int = 12,
    trigger: AuditTrigger = "manual",
    audit_id: str | None = None,
    focus_components: list[str] | None = None,
    created_at: str | None = None,
) -> SystemAuditReport:
    """Create a realistic holistic audit fixture showcasing all 5 lenses for `--demo` mode."""
    aid = audit_id or f"audit-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"
    findings = [
        SystemAuditFinding(
            id="FIND-001",
            severity="critical",
            category="integration_drift",
            component="src/gateway/app.py",
            title="SlidingWindowLimiter implemented in PR #10 but never mounted on /auth/token router",
            description=(
                "Issue #10 introduced `SlidingWindowLimiter` in `src/auth/rate_limit.py` with full unit tests, "
                "but the main FastAPI router factory in `src/gateway/app.py` never registers the dependency or "
                "middleware on `/auth/token` and `/auth/refresh`. Credential-stuffing traffic bypasses throttling entirely."
            ),
            evidence_paths=[
                "src/auth/rate_limit.py",
                "src/gateway/app.py",
                "src/auth/routes.py",
            ],
            reproduction_or_impact=(
                "Sending 500 consecutive POST requests to `/auth/token` from a single IP returns HTTP 401/200 "
                "instead of HTTP 429 Too Many Requests with `Retry-After`."
            ),
            recommended_fix=(
                "Instantiate a shared `SlidingWindowLimiter` inside `create_app()` in `src/gateway/app.py`, "
                "wire it as a FastAPI dependency on `/auth/token` and `/auth/refresh`, and add an end-to-end "
                "integration test asserting HTTP 429 + `Retry-After` through the mounted ASGI app."
            ),
        ),
        SystemAuditFinding(
            id="FIND-002",
            severity="critical",
            category="adversarial_security",
            component="src/auth/tokens.py",
            title="Token verification omits audience & tenant binding across key rotation windows (UKS risk)",
            description=(
                "`TokenSigner.verify()` validates the Ed25519 signature and `exp` claim, but does not bind "
                "the `aud` or `tenant_id` header into the signed transcript when dual-key rotation is active. "
                "A token minted for sandbox merchant A can be replayed against production merchant B."
            ),
            evidence_paths=[
                "src/auth/tokens.py",
                "src/auth/middleware.py",
            ],
            reproduction_or_impact=(
                "Present a valid JWT signed with the secondary rotation key whose `aud` differs from the target "
                "service; `verify()` succeeds and populates `request.state.principal` without rejecting the mismatch."
            ),
            recommended_fix=(
                "Require explicit `expected_audience` and `tenant_id` domain separation in `TokenSigner.verify()`, "
                "reject `alg: none` and unknown `kid` fail-closed before cryptographic verification, and add negative "
                "cross-tenant replay tests."
            ),
        ),
        SystemAuditFinding(
            id="FIND-003",
            severity="high",
            category="conformance_parity",
            component="src/idempotency/store.py",
            title="PostgresIdempotencyStore lacks atomic payload-hash mismatch check enforced by InMemoryStore",
            description=(
                "`InMemoryIdempotencyStore` raises `IdempotencyConflictError` (HTTP 409) when an existing key is "
                "reused with a different request fingerprint. `PostgresIdempotencyStore` executes `ON CONFLICT DO NOTHING` "
                "and silently returns the cached response without comparing `payload_sha256`, and is skipped in the conformance suite."
            ),
            evidence_paths=[
                "src/idempotency/store.py",
                "src/idempotency/postgres.py",
                "tests/test_idempotency_conformance.py",
            ],
            reproduction_or_impact=(
                "Reusing an `Idempotency-Key` with a higher charge amount on Postgres silently replays the earlier "
                "receipt instead of failing closed with HTTP 409 Conflict."
            ),
            recommended_fix=(
                "Run both `InMemoryIdempotencyStore` and `PostgresIdempotencyStore` through a single parameterized "
                "conformance suite and enforce fingerprint comparison inside the same row-locked Postgres transaction."
            ),
        ),
        SystemAuditFinding(
            id="FIND-004",
            severity="high",
            category="protocol_reality",
            component="src/webhooks/dispatcher.py",
            title="Webhook client follows 302 redirects and treats 408/429 as non-retryable 4xx (mock-echo bug)",
            description=(
                "Both `WebhookDispatcher` and `MockWebhookReceiver` treat all `400..499` responses as terminal client "
                "errors and enable default redirect following. In production, merchant endpoints frequently return "
                "`429 Too Many Requests` or `408 Request Timeout` (which MUST retry) and `302` redirects can leak "
                "signed payloads or trigger SSRF to internal metadata IPs."
            ),
            evidence_paths=[
                "src/webhooks/dispatcher.py",
                "tests/test_webhooks.py",
            ],
            reproduction_or_impact=(
                "Rate-limited merchant receivers drop `charge.succeeded` events permanently on HTTP 429, and a "
                "malicious 302 redirect causes the dispatcher to POST signed headers to `169.254.169.254`."
            ),
            recommended_fix=(
                "Disable redirects (`follow_redirects=False`) fail-closed on 3xx, classify HTTP 408 and 429 as "
                "retryable (honoring bounded `Retry-After`), and update webhook tests to assert real RFC 9110 semantics."
            ),
        ),
        SystemAuditFinding(
            id="FIND-005",
            severity="medium",
            category="test_hygiene",
            component="scripts/verify.sh",
            title="Verification script exits 0 silently when mypy or bandit binary is missing from PATH",
            description=(
                "`scripts/verify.sh` guards static analysis with `if command -v mypy; then mypy src; fi`, causing "
                "containerized runs without `mypy` installed to report a green exit code 0 while skipping type checking."
            ),
            evidence_paths=[
                "scripts/verify.sh",
                ".vibefab.yml",
            ],
            reproduction_or_impact=(
                "Type regressions merge cleanly whenever a worker image lacks `mypy` on `PATH`."
            ),
            recommended_fix=(
                "Fail closed with exit code 1 and an explicit missing-tool diagnostic whenever a mandatory verification "
                "binary is absent in `scripts/verify.sh`."
            ),
        ),
        SystemAuditFinding(
            id="FIND-006",
            severity="low",
            category="architecture",
            component="src/gateway/config.py",
            title="Orphaned `webhook_max_inflight` config key parsed in Settings but never passed to worker pool",
            description=(
                "`GatewaySettings.webhook_max_inflight` is validated at startup and documented in `.env.example`, "
                "but `WebhookWorker` uses a hardcoded semaphore of 16."
            ),
            evidence_paths=[
                "src/gateway/config.py",
                "src/webhooks/worker.py",
            ],
            reproduction_or_impact=(
                "Operators tuning `WEBHOOK_MAX_INFLIGHT` in production observe no change in concurrency behavior."
            ),
            recommended_fix=(
                "Thread `settings.webhook_max_inflight` into `WebhookWorker.__init__()` and add a unit test verifying "
                "the semaphore respects configured bounds."
            ),
        ),
    ]

    cleaned_focus = [c.strip() for c in focus_components if c.strip()] if focus_components else []

    scorecards = [
        ComponentScorecard(
            component="src/gateway/app.py",
            grade="D+",
            strengths=[
                "Clean FastAPI dependency layout and structured health check routes",
            ],
            finding_ids=["FIND-001"],
        ),
        ComponentScorecard(
            component="src/auth/tokens.py",
            grade="D",
            strengths=[
                "Uses Ed25519 asymmetric signing with dual-key grace period scaffolding",
            ],
            finding_ids=["FIND-002"],
        ),
        ComponentScorecard(
            component="src/idempotency/store.py",
            grade="C",
            strengths=[
                "Clear SHA-256 request fingerprinting helper and TTL expiration logic",
            ],
            finding_ids=["FIND-003"],
        ),
        ComponentScorecard(
            component="src/webhooks/dispatcher.py",
            grade="C-",
            strengths=[
                "Jittered exponential backoff math and structured delivery telemetry",
            ],
            finding_ids=["FIND-004"],
        ),
        ComponentScorecard(
            component="scripts/verify.sh",
            grade="B-",
            strengths=[
                "Fast pytest execution (<4s) with isolated fixtures",
            ],
            finding_ids=["FIND-005"],
        ),
        ComponentScorecard(
            component="src/gateway/config.py",
            grade="B+",
            strengths=[
                "Strict Pydantic v2 schema validation with clear defaults",
            ],
            finding_ids=["FIND-006"],
        ),
    ]

    return SystemAuditReport(
        audit_id=aid,
        target_repo=target_repo,
        commit_sha=commit_sha,
        merged_prs_since_last_audit=merged_prs_since_last_audit,
        trigger=trigger,
        overall_grade="C-",
        executive_summary=(
            "Across 12 merged PRs, individual modules are cleanly structured and unit-tested, but holistic "
            "inspection uncovered 2 critical issues (unwired auth rate-limiter middleware and cross-tenant token "
            "replay risk) plus 2 high-severity parity/protocol gaps (Postgres idempotency conflict mismatch and "
            "webhook 302/429 mock-echo bug). Send Critical/High findings directly to Refinement Studio to slice "
            "DoR-verified remediation stories."
        ),
        scorecards=scorecards,
        findings=findings,
        model="mock-frontier",
        provider="mock",
        effort="high",
        focus_components=cleaned_focus,
        skill_used="vibefab-system-audit",
        usage=TokenUsage(
            prompt_tokens=18_420,
            cached_tokens=6_100,
            completion_tokens=2_940,
            estimated_cost_usd=0.094,
        ),
        created_at=created_at or datetime.now(UTC).isoformat(),
        duration_seconds=3.8,
        status="completed",
        error="",
    )


def build_refinement_brief_from_findings(
    report: SystemAuditReport,
    findings: list[SystemAuditFinding],
) -> tuple[str, str, RefinementMode]:
    """Build `(title, raw_input_markdown, mode)` to seed a Refinement Studio session from audit findings."""
    has_security = any(f.category == "adversarial_security" for f in findings)
    mode: RefinementMode = "security" if has_security else "bug"

    sevs = sorted(
        {f.severity for f in findings},
        key=lambda s: SEVERITY_ORDER.get(s, 9),
    )
    sev_label = "/".join(s.upper() for s in sevs)
    if len(findings) == 1:
        title = f"[System Audit {findings[0].id}] {findings[0].title}"
    else:
        title = (
            f"Remediate {len(findings)} System Audit Findings "
            f"({sev_label}) — {report.commit_sha or report.audit_id}"
        )
    if len(title) > 120:
        title = title[:117].rstrip() + "..."

    lines: list[str] = [
        f"# Holistic System Audit Remediation (`{report.audit_id}`)",
        "",
        f"- **Repository:** `{report.target_repo}`",
        f"- **Audited Commit:** `{report.commit_sha or 'HEAD'}`",
        f"- **Overall Audit Grade:** `{report.overall_grade}`",
        f"- **Audit Created At:** `{report.created_at}`",
        f"- **Selected Findings:** {len(findings)}",
        "",
        "## Executive Summary",
        report.executive_summary or "(none)",
        "",
        "## Findings to Remediate",
    ]
    for f in findings:
        ev_str = ", ".join(f"`{p}`" for p in f.evidence_paths) if f.evidence_paths else "(none)"
        lines.extend(
            [
                "",
                f"### [{f.severity.upper()}] {f.id}: {f.title}",
                f"- **Component:** `{f.component}`",
                f"- **Category:** `{f.category}`",
                f"- **Evidence Paths:** {ev_str}",
                f"- **Description:** {f.description}",
                f"- **Reproduction / Impact:** {f.reproduction_or_impact or '(see description)'}",
                f"- **Recommended Fix:** {f.recommended_fix or '(determine during refinement)'}",
            ]
        )

    lines.extend(
        [
            "",
            "## Refinement Instructions",
            "- Slice these findings into minimal, single-PR atomic stories with explicit regression & adversarial tests.",
            "- Verify all cited evidence paths against live `origin/<default_branch>` and preserve frozen boundaries.",
        ]
    )
    return title, "\n".join(lines), mode


def normalize_refinement_mode_override(raw_mode: str | None) -> RefinementMode | None:
    """Accept canonical modes plus prompt-friendly aliases (`security_finding`, `bug_report`)."""
    if not raw_mode or not raw_mode.strip():
        return None
    cleaned = raw_mode.strip().lower()
    alias_map: dict[str, RefinementMode] = {
        "security": "security",
        "security_finding": "security",
        "bug": "bug",
        "bug_report": "bug",
        "refactor": "refactor",
        "idea": "idea",
        "existing_issue": "existing_issue",
    }
    if cleaned not in alias_map:
        raise ValueError(
            f"Unsupported refinement mode '{raw_mode}'. "
            "Use 'security_finding', 'bug_report', 'security', 'bug', 'refactor', or 'idea'."
        )
    return alias_map[cleaned]


_AUDIT_DEDUP_STOP_WORDS: frozenset[str] = frozenset(
    {
        "system",
        "audit",
        "finding",
        "story",
        "issue",
        "error",
        "should",
        "must",
        "when",
        "with",
        "from",
        "that",
        "this",
        "into",
        "without",
        "before",
        "after",
        "during",
        "using",
        "across",
        "missing",
        "lacks",
        "never",
        "fails",
        "check",
        "checks",
        "tests",
        "testing",
        "client",
        "server",
    }
)


def normalize_component_group(component: str) -> str:
    """Group finding components into clean crate/package batch keys."""
    clean = (component or "").strip().replace("\\", "/").lstrip("./").rstrip("/")
    if not clean:
        return "core"
    parts = [p for p in clean.split("/") if p]
    if not parts:
        return "core"
    if parts[0] in {"crates", "packages", "services", "apps"} and len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    if parts[0] == "src" and len(parts) >= 3 and parts[1] == "vibefab":
        return f"src/vibefab/{parts[2]}"
    if parts[0] == "src" and len(parts) >= 2:
        return f"src/{parts[1]}"
    if "/" in clean:
        return str(Path(clean).parent).replace("\\", "/")
    return clean


def _extract_finding_symbols(finding: SystemAuditFinding) -> set[str]:
    """Extract distinctive code symbol identifiers from backticks and title/description."""
    text = f"{finding.title}\n{finding.description}"
    symbols: set[str] = set()
    # Backticked symbols like `SlidingWindowLimiter` or `TokenSigner.verify()`
    for raw in re.findall(r"`([^`\n]{4,80})`", text):
        cleaned = raw.strip().rstrip("()")
        # Skip plain file paths (handled separately) or HTTP status numbers
        if "/" in cleaned or cleaned.isdigit() or " " in cleaned:
            continue
        if len(cleaned) >= 5:
            symbols.add(cleaned.lower())
            if "." in cleaned:
                tail = cleaned.split(".")[-1]
                if len(tail) >= 5:
                    symbols.add(tail.lower())
            if "::" in cleaned:
                tail = cleaned.split("::")[-1]
                if len(tail) >= 5:
                    symbols.add(tail.lower())
    # CamelCase / snake_case identifiers in title
    for tok in re.findall(r"\b(?:[A-Z][a-z0-9]+[A-Z][A-Za-z0-9]*|[a-z]+_[a-z0-9_]{3,})\b", finding.title):
        if len(tok) >= 6:
            symbols.add(tok.lower())
    return symbols


def _extract_finding_title_keywords(title: str) -> set[str]:
    tokens = re.findall(r"[A-Za-z][A-Za-z0-9_]{4,}", title.lower())
    return {t for t in tokens if t not in _AUDIT_DEDUP_STOP_WORDS}


def find_duplicate_open_issue_for_finding(
    finding: SystemAuditFinding,
    open_issues: list[Any],
    *,
    audit_id: str = "",
) -> int | None:
    """Return an open GitHub issue number if it already tracks remediation for `finding`."""
    fid = (finding.id or "").strip()
    fid_rx = re.compile(rf"\b{re.escape(fid)}\b", re.IGNORECASE) if fid else None
    comp_norm = normalize_component_group(finding.component).lower()
    comp_raw = (finding.component or "").strip().replace("\\", "/").lower()
    comp_stem = Path(comp_raw).stem.lower() if comp_raw else ""

    path_anchors: set[str] = set()
    for p in [comp_raw, comp_norm, *(ep.strip().replace("\\", "/").lower() for ep in finding.evidence_paths)]:
        if not p:
            continue
        path_anchors.add(p)
        base = Path(p).name
        if len(base) >= 5 and "." in base:
            path_anchors.add(base)
    if len(comp_stem) >= 5 and comp_stem not in _AUDIT_DEDUP_STOP_WORDS:
        path_anchors.add(comp_stem)

    symbols = _extract_finding_symbols(finding)
    title_kws = _extract_finding_title_keywords(finding.title)

    for iss in open_issues:
        if getattr(iss, "state", "open") != "open":
            continue
        if getattr(iss, "is_pull_request", False):
            continue
        issue_num = int(getattr(iss, "number", 0) or 0)
        if issue_num <= 0:
            continue
        issue_title = str(getattr(iss, "title", "") or "")
        issue_body = str(getattr(iss, "body", "") or "")
        haystack = f"{issue_title}\n{issue_body}"
        haystack_lower = haystack.lower()

        # 1. Exact audit_id + finding_id anchor
        if audit_id and audit_id.lower() in haystack_lower and fid_rx and fid_rx.search(haystack):
            return issue_num

        # 2. Component / evidence-path overlap + symbol or title-keyword signature overlap
        has_component_overlap = any(anchor in haystack_lower for anchor in path_anchors)
        matching_kws = {kw for kw in title_kws if kw in haystack_lower}

        if fid_rx and fid_rx.search(haystack) and (has_component_overlap or len(matching_kws) >= 2):
            return issue_num

        if has_component_overlap:
            if any(
                re.search(rf"(?<![a-z0-9_]){re.escape(sym)}(?![a-z0-9_])", haystack_lower)
                for sym in symbols
            ):
                return issue_num
            if title_kws:
                ratio = len(matching_kws) / len(title_kws)
                if len(matching_kws) >= 3 or (len(matching_kws) >= 2 and ratio >= 0.5):
                    return issue_num

    return None


def group_findings_by_component(
    findings: list[SystemAuditFinding],
) -> list[tuple[str, list[SystemAuditFinding]]]:
    """Group findings by normalized component (crate/package), ordered by highest severity first."""
    buckets: dict[str, list[SystemAuditFinding]] = {}
    for finding in findings:
        key = normalize_component_group(finding.component)
        buckets.setdefault(key, []).append(finding)

    ordered_batches: list[tuple[str, list[SystemAuditFinding]]] = []
    for comp, items in buckets.items():
        items.sort(key=lambda f: (SEVERITY_ORDER.get(f.severity, 9), f.id))
        ordered_batches.append((comp, items))

    ordered_batches.sort(
        key=lambda pair: (
            min(SEVERITY_ORDER.get(f.severity, 9) for f in pair[1]),
            pair[0],
        )
    )
    return ordered_batches


def _parse_priority_override(
    priority_label: str,
) -> tuple[Literal["P0", "P1", "P2", "P3"], list[str]]:
    """Parse `priority:P0`..`priority:P3` into `(DraftStory.priority, extra_labels)`."""
    clean = (priority_label or "").strip()
    m = re.match(r"^(?:priority:)?(P[0-3])$", clean, re.IGNORECASE)
    if m:
        prio = m.group(1).upper()
        return prio, []  # type: ignore[return-value]
    return "P0", ([clean] if clean else [])


class SystemAuditEngine:
    """Orchestrates whole-repo read-only Frontier audits, persistence, notifications, and Refinement handoff."""

    def __init__(
        self,
        *,
        config: FactoryConfig,
        audit_store: AuditStore,
        repo_path_resolver: Callable[[str], Path | None] | None = None,
        registry: FrontierProviderRegistry | None = None,
        notifications: NotificationService | None = None,
        git_token_provider: Callable[[], str | None] | None = None,
        refinement_engine: RefinementEngine | None = None,
        github_provider: Callable[[], Any] | None = None,
        on_remediation_published: Callable[[SystemAuditReport, list[int]], None] | None = None,
        demo_mode: bool = False,
    ) -> None:
        self.config = config
        self.audit_store = audit_store
        self._repo_path_resolver = repo_path_resolver
        self.registry = registry or default_frontier_registry
        self.notifications = notifications
        self._git_token_provider = git_token_provider
        self.refinement_engine = refinement_engine
        self._github_provider = github_provider
        self._on_remediation_published = on_remediation_published
        self.demo_mode = demo_mode
        self._lock = threading.RLock()
        self._worktree_lock = threading.Lock()
        self._remediation_locks: dict[str, threading.Lock] = {}
        self._running_by_repo: dict[str, str] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._live_activities: dict[str, list[dict[str, Any]]] = {}

    def _remediation_lock(self, audit_id: str) -> threading.Lock:
        with self._lock:
            lock = self._remediation_locks.get(audit_id)
            if lock is None:
                lock = threading.Lock()
                self._remediation_locks[audit_id] = lock
            return lock

    def get_running_audit_id(self, target_repo: str | None = None) -> str | None:
        repo = (target_repo or self.config.target_repo).lower()
        with self._lock:
            return self._running_by_repo.get(repo)

    def get_live_activities(self, audit_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return list(self._live_activities.get(audit_id, []))

    def cancel_audit(self, audit_id: str) -> bool:
        with self._lock:
            ev = self._cancel_events.get(audit_id)
            if ev is not None:
                ev.set()
                return True
        return False

    def _effective_provider_name(self, requested: str | None = None) -> str:
        if self.demo_mode:
            return "mock"
        return (requested or self.config.system_audit.provider or "antigravity").strip().lower()

    def _resolve_model(self, provider_name: str, requested_model: str | None) -> str:
        if requested_model and requested_model.strip():
            return requested_model.strip()
        if self.demo_mode:
            return "mock-frontier"
        if self.registry.resolve_name(provider_name) != self.registry.resolve_name(
            self.config.system_audit.provider
        ):
            return self.registry.create(
                provider_name,
                self.config.system_audit.provider_options(provider_name),
            ).default_model
        return self.config.system_audit.model.strip()

    def _record_activity(
        self,
        audit_id: str,
        entry: dict[str, Any],
        on_event: EventCallback | None,
    ) -> None:
        with self._lock:
            bucket = self._live_activities.setdefault(audit_id, [])
            bucket.append(entry)
            if len(bucket) > 200:
                del bucket[:-200]
        if on_event is not None:
            try:
                on_event(
                    {
                        "type": "system_audit_event",
                        "audit_id": audit_id,
                        **entry,
                    }
                )
            except Exception:  # noqa: BLE001
                logger.debug("Ignoring system_audit_event callback error", exc_info=True)

    def _emit_lifecycle(
        self,
        event_type: str,
        report: SystemAuditReport,
        on_event: EventCallback | None,
    ) -> None:
        if on_event is None:
            return
        try:
            on_event(
                {
                    "type": event_type,
                    "audit_id": report.audit_id,
                    "target_repo": report.target_repo,
                    "status": report.status,
                    "overall_grade": report.overall_grade,
                    "audit": report.model_dump(),
                    "timestamp": datetime.now(UTC).isoformat(),
                }
            )
        except Exception:  # noqa: BLE001
            logger.debug("Ignoring system audit lifecycle callback error", exc_info=True)

    def _resolve_worktree(
        self,
        *,
        target_repo: str,
        explicit_repo_path: Path | None = None,
    ) -> tuple[Path, str]:
        if explicit_repo_path is not None:
            resolved = explicit_repo_path.resolve()
            if not resolved.is_dir():
                raise ValueError(f"Repository path not found: {resolved}")
            token = self._git_token_provider() if self._git_token_provider else None
            return ensure_readonly_audit_worktree(
                base_repo=resolved,
                audit_worktrees_dir=self.config.audit_worktrees_dir,
                repo_full_name=target_repo,
                default_branch=self.config.default_branch,
                git_token=token,
                lock=self._worktree_lock,
            )

        if self._repo_path_resolver is not None:
            found = self._repo_path_resolver(target_repo)
            if found is not None and found.is_dir():
                token = self._git_token_provider() if self._git_token_provider else None
                return ensure_readonly_audit_worktree(
                    base_repo=found,
                    audit_worktrees_dir=self.config.audit_worktrees_dir,
                    repo_full_name=target_repo,
                    default_branch=self.config.default_branch,
                    git_token=token,
                    lock=self._worktree_lock,
                )

        # Fallback: managed workspace clone
        managed = self.config.workspaces_dir / _safe_slug(target_repo) / "repo"
        if (managed / ".git").exists():
            token = self._git_token_provider() if self._git_token_provider else None
            return ensure_readonly_audit_worktree(
                base_repo=managed,
                audit_worktrees_dir=self.config.audit_worktrees_dir,
                repo_full_name=target_repo,
                default_branch=self.config.default_branch,
                git_token=token,
                lock=self._worktree_lock,
            )

        if self.demo_mode:
            return Path.cwd(), "8c4e91f"

        raise RuntimeError(
            f"Could not locate a local git checkout for '{target_repo}'. "
            "Configure `repos_dir` or pass `--repo-path` to run a holistic system audit."
        )

    def start_audit_record(
        self,
        *,
        target_repo: str | None = None,
        trigger: AuditTrigger = "manual",
        focus_components: list[str] | None = None,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
    ) -> tuple[SystemAuditReport, threading.Event]:
        """Reserve an audit ID, guard against duplicate concurrent audits per repo, and persist initial row."""
        repo = (target_repo or self.config.target_repo).strip()
        repo_key = repo.lower()
        provider_name = self._effective_provider_name(provider)
        eff_model = self._resolve_model(provider_name, model)
        eff_effort = (effort or self.config.system_audit.effort or "high").strip().lower()
        cleaned_focus = [c.strip() for c in (focus_components or []) if c and c.strip()]

        with self._lock:
            existing_id = self._running_by_repo.get(repo_key)
            if existing_id is not None:
                raise RuntimeError(
                    f"A holistic system audit ('{existing_id}') is already running for {repo}."
                )
            audit_id = f"audit-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"
            cancel_ev = threading.Event()
            self._running_by_repo[repo_key] = audit_id
            self._cancel_events[audit_id] = cancel_ev
            self._live_activities[audit_id] = []

        prior_completed = [
            a
            for a in self.audit_store.list_system_audits(target_repo=repo, limit=10)
            if a.status == "completed"
        ]
        since_iso = prior_completed[0].created_at if prior_completed else None
        merged_since = self.audit_store.count_merged_runs_since(repo, since_iso=since_iso)

        report = SystemAuditReport(
            audit_id=audit_id,
            target_repo=repo,
            commit_sha="",
            merged_prs_since_last_audit=merged_since,
            trigger=trigger,
            overall_grade="N/A",
            executive_summary="",
            scorecards=[],
            findings=[],
            model=eff_model,
            provider=provider_name,
            effort=eff_effort,
            focus_components=cleaned_focus,
            skill_used="vibefab-system-audit",
            usage=TokenUsage(),
            created_at=datetime.now(UTC).isoformat(),
            duration_seconds=0.0,
            status="running",
            error="",
        )
        try:
            self.audit_store.save_system_audit(report)
        except Exception:
            with self._lock:
                self._running_by_repo.pop(repo_key, None)
                self._cancel_events.pop(audit_id, None)
            raise
        return report, cancel_ev

    def execute_prepared_audit(
        self,
        report: SystemAuditReport,
        cancel_event: threading.Event,
        *,
        repo_path: Path | None = None,
        on_event: EventCallback | None = None,
    ) -> SystemAuditReport:
        """Execute a previously reserved `running` audit report synchronously and persist the final result."""
        started = time.monotonic()
        repo_key = report.target_repo.lower()
        self._emit_lifecycle("system_audit_started", report, on_event)
        self._record_activity(
            report.audit_id,
            {
                "kind": "stage",
                "label": f"Starting holistic system audit on {report.target_repo} ({report.provider}/{report.model})",
                "status": "running",
                "timestamp": datetime.now(UTC).isoformat(),
            },
            on_event,
        )

        try:
            if self.demo_mode and report.provider == "mock":
                return self._run_demo_audit(report, started, on_event)

            worktree_path, commit_sha = self._resolve_worktree(
                target_repo=report.target_repo,
                explicit_repo_path=repo_path,
            )
            report.commit_sha = commit_sha
            self.audit_store.save_system_audit(report)

            self._record_activity(
                report.audit_id,
                {
                    "kind": "prep",
                    "label": f"Synced read-only worktree at {self.config.default_branch} @ {commit_sha or 'HEAD'}",
                    "status": "ok",
                    "timestamp": datetime.now(UTC).isoformat(),
                },
                on_event,
            )

            repo_ctx = build_repo_refinement_context(
                worktree_path,
                target_config_override=self.config.target_repo_config_override,
                factory_skill=self.config.refinement.skill,
            )
            repo_audit_skill = getattr(
                getattr(repo_ctx.target_config, "system_audit", None), "configured_skill", None
            )
            audit_overlay = discover_system_audit_overlay_skill(
                worktree_path,
                repo_skill=repo_audit_skill,
                factory_skill=self.config.system_audit.skill,
            )

            recent_runs = self.audit_store.list_runs(limit=25, target_repo=report.target_repo)
            recent_merged = [
                f"#{r.issue_number} {r.issue_title}"
                for r in recent_runs
                if r.final_status.value == "status:done"
            ]

            prompt, skill_label = compose_system_audit_prompt(
                target_repo=report.target_repo,
                commit_sha=commit_sha,
                default_branch=self.config.default_branch,
                merged_prs_since_last_audit=report.merged_prs_since_last_audit,
                trigger=report.trigger,
                repo_context=repo_ctx,
                audit_overlay_skill=audit_overlay,
                focus_components=report.focus_components,
                recent_merged_titles=recent_merged,
            )
            report.skill_used = skill_label

            opts = self.config.system_audit.provider_options(report.provider)
            # Enforce stream_json telemetry & read-only posture for holistic audits
            if self.registry.resolve_name(report.provider) in {"antigravity", "claude", "codex"}:
                opts = {**opts, "stream_json": True}
            if self.registry.resolve_name(report.provider) == "codex":
                opts = {**opts, "sandbox": "read-only"}

            provider_inst = self.registry.create(report.provider, opts)

            def _forward_event(ev: dict[str, Any]) -> None:
                ev_type = str(ev.get("type") or "")
                label = str(
                    ev.get("label")
                    or ev.get("summary")
                    or ev.get("message")
                    or ev.get("tool")
                    or ev_type
                    or "Inspecting repository..."
                ).strip()
                if ev_type == "frontier_cli_started":
                    label = (
                        f"Running {ev.get('provider', report.provider)}/"
                        f"{ev.get('model', report.model)} ({ev.get('effort', report.effort)})"
                    )
                elif ev_type in {"tool_use", "tool_call"} and ev.get("tool"):
                    target_path = ev.get("path") or ev.get("file") or ev.get("command") or ""
                    label = f"{ev['tool']}: {target_path}".strip(": ")
                self._record_activity(
                    report.audit_id,
                    {
                        "kind": str(ev.get("kind") or ("tool" if "tool" in ev_type else "frontier")),
                        "label": label[:240],
                        "detail": str(ev.get("detail") or "")[:300],
                        "status": str(ev.get("status") or "running"),
                        "timestamp": datetime.now(UTC).isoformat(),
                    },
                    on_event,
                )

            req = FrontierTurnRequest(
                prompt=prompt,
                worktree_path=worktree_path,
                model=report.model,
                effort=report.effort,
                json_schema=SYSTEM_AUDIT_JSON_SCHEMA,
                required_keys=("overall_grade", "executive_summary", "scorecards", "findings"),
                timeout_seconds=self.config.system_audit.timeout_seconds,
                read_only=True,
                skill_name=skill_label,
                repo_name=report.target_repo,
                stage="system_audit",
            )
            turn_res = provider_inst.run_turn(
                req,
                on_event=_forward_event,
                cancel_event=cancel_event,
            )

            overall_grade, exec_summary, scorecards, findings = parse_system_audit_payload(
                turn_res.payload
            )
            report.overall_grade = overall_grade
            report.executive_summary = exec_summary
            report.scorecards = scorecards
            report.findings = findings
            report.model = turn_res.model or report.model
            report.provider = turn_res.provider or report.provider
            report.usage = turn_res.usage
            report.duration_seconds = round(time.monotonic() - started, 2)
            report.status = "completed"
            report.error = ""
            self.audit_store.save_system_audit(report)

            self._record_activity(
                report.audit_id,
                {
                    "kind": "stage",
                    "label": (
                        f"Audit completed — Grade {report.overall_grade} "
                        f"({len(report.findings)} finding(s) across {len(report.scorecards)} component(s))"
                    ),
                    "status": "ok",
                    "timestamp": datetime.now(UTC).isoformat(),
                },
                on_event,
            )
            self._emit_lifecycle("system_audit_completed", report, on_event)
            self._maybe_notify_findings(report)
            try:
                from vibefab.lessons import maybe_refresh_repo_lessons

                maybe_refresh_repo_lessons(
                    self.audit_store,
                    self.config,
                    target_repo=report.target_repo,
                )
            except Exception as les_exc:  # noqa: BLE001
                logger.debug("Skipping post-audit lessons refresh: %s", les_exc)
            if self.config.system_audit.auto_remediate_enabled:
                report = self.auto_remediate_report(report, on_event=on_event)
            return report
        except Exception as exc:  # noqa: BLE001
            err_msg = str(exc)
            logger.warning("Holistic system audit %s failed: %s", report.audit_id, err_msg)
            report.status = "failed"
            report.error = err_msg
            report.duration_seconds = round(time.monotonic() - started, 2)
            self.audit_store.save_system_audit(report)
            self._record_activity(
                report.audit_id,
                {
                    "kind": "error",
                    "label": f"Audit failed: {err_msg[:220]}",
                    "status": "error",
                    "timestamp": datetime.now(UTC).isoformat(),
                },
                on_event,
            )
            self._emit_lifecycle("system_audit_failed", report, on_event)
            return report
        finally:
            with self._lock:
                if self._running_by_repo.get(repo_key) == report.audit_id:
                    self._running_by_repo.pop(repo_key, None)
                self._cancel_events.pop(report.audit_id, None)

    def _run_demo_audit(
        self,
        report: SystemAuditReport,
        started: float,
        on_event: EventCallback | None,
    ) -> SystemAuditReport:
        demo_steps = [
            ("prep", "Synced detached read-only worktree at main @ 8c4e91f"),
            ("tool", "Inspecting lens 1/5: Cross-PR integration & router wiring (src/gateway/app.py)"),
            ("tool", "Inspecting lens 2/5: Conformance & backend parity (InMemory vs. Postgres stores)"),
            ("tool", "Inspecting lens 3/5: Adversarial security & crypto invariants (src/auth/tokens.py)"),
            ("tool", "Inspecting lens 4/5: External protocol reality & webhook mock-echo check"),
            ("tool", "Inspecting lens 5/5: Test & verification hygiene (scripts/verify.sh)"),
        ]
        for kind, label in demo_steps:
            self._record_activity(
                report.audit_id,
                {
                    "kind": kind,
                    "label": label,
                    "status": "ok" if kind == "prep" else "running",
                    "timestamp": datetime.now(UTC).isoformat(),
                },
                on_event,
            )
            time.sleep(0.08)

        demo = build_demo_system_audit_report(
            target_repo=report.target_repo,
            commit_sha="8c4e91f",
            merged_prs_since_last_audit=report.merged_prs_since_last_audit or 12,
            trigger=report.trigger,
            audit_id=report.audit_id,
            focus_components=report.focus_components,
            created_at=report.created_at,
        )
        demo.duration_seconds = round(max(0.4, time.monotonic() - started), 2)
        self.audit_store.save_system_audit(demo)
        self._record_activity(
            demo.audit_id,
            {
                "kind": "stage",
                "label": f"Audit completed — Grade {demo.overall_grade} ({len(demo.findings)} findings)",
                "status": "ok",
                "timestamp": datetime.now(UTC).isoformat(),
            },
            on_event,
        )
        self._emit_lifecycle("system_audit_completed", demo, on_event)
        self._maybe_notify_findings(demo)
        if self.config.system_audit.auto_remediate_enabled:
            demo = self.auto_remediate_report(demo, on_event=on_event)
        return demo

    def _maybe_notify_findings(self, report: SystemAuditReport) -> None:
        if not self.config.system_audit.notify_on_critical_or_high:
            return
        if self.notifications is None:
            return
        counts = report.severity_counts()
        if counts["critical"] == 0 and counts["high"] == 0:
            return
        try:
            self.notifications.notify_system_audit_findings(report)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to dispatch system audit notification: %s", exc)

    def auto_remediate_report(
        self,
        report: SystemAuditReport,
        *,
        refinement_engine: RefinementEngine | None = None,
        github: Any | None = None,
        force: bool = False,
        on_event: EventCallback | None = None,
    ) -> SystemAuditReport:
        """Autonomously batch matching audit findings by component, Fast-Refine, and queue on GitHub."""
        sa_cfg = self.config.system_audit
        if not force and not sa_cfg.auto_remediate_enabled:
            return report

        with self._remediation_lock(report.audit_id):
            latest = self.audit_store.get_system_audit(report.audit_id)
            if latest is not None:
                report = latest
            return self._auto_remediate_report_locked(
                report,
                refinement_engine=refinement_engine,
                github=github,
                force=force,
                on_event=on_event,
            )

    def _auto_remediate_report_locked(
        self,
        report: SystemAuditReport,
        *,
        refinement_engine: RefinementEngine | None = None,
        github: Any | None = None,
        force: bool = False,
        on_event: EventCallback | None = None,
    ) -> SystemAuditReport:
        sa_cfg = self.config.system_audit

        severities = list(sa_cfg.auto_remediate_severities) or ["critical", "high"]
        allowed_sevs = set(severities)
        max_issues = max(1, int(sa_cfg.auto_remediate_max_issues_per_audit))
        queue_label = (sa_cfg.auto_remediate_queue_label or "status:ready").strip() or "status:ready"
        priority_label = (sa_cfg.auto_remediate_priority_label or "priority:P0").strip() or "priority:P0"
        priority_override, extra_prio_labels = _parse_priority_override(priority_label)

        summary = AutoRemediationSummary(
            enabled=sa_cfg.auto_remediate_enabled or force,
            triggered=True,
            severities=severities,  # type: ignore[arg-type]
            queue_label=queue_label,
            priority_label=priority_label,
            max_issues_per_audit=max_issues,
        )

        eff_refinement = refinement_engine or self.refinement_engine
        if eff_refinement is None:
            msg = "Auto-remediation skipped: no RefinementEngine configured."
            logger.warning(msg)
            summary.errors.append(msg)
            report.auto_remediation = summary
            self.audit_store.save_system_audit(report)
            self._emit_lifecycle("system_audit_updated", report, on_event)
            return report

        eff_github = github
        if eff_github is None and self._github_provider is not None:
            try:
                eff_github = self._github_provider()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Auto-remediation could not resolve GitHub client: %s", exc)
                eff_github = None

        open_issues: list[Any] = []
        if eff_github is not None:
            try:
                open_issues = list(eff_github.list_issues(state="open"))
            except Exception as exc:  # noqa: BLE001
                logger.warning("Auto-remediation open-issue deduplication fetch failed: %s", exc)
                open_issues = []

        # 1. Filter by severity, skip findings already linked to refinement, and deduplicate vs open GitHub issues
        eligible: list[SystemAuditFinding] = []
        for finding in report.findings:
            if finding.severity not in allowed_sevs:
                continue
            if (
                finding.refinement_session_id
                or finding.published_issue_numbers
                or finding.status in {"pending_fix", "resolved"}
            ):
                summary.skipped_existing_session.append(finding.id)
                continue
            dup_issue = find_duplicate_open_issue_for_finding(
                finding,
                open_issues,
                audit_id=report.audit_id,
            )
            if dup_issue is not None:
                summary.skipped_duplicate_open_issues[finding.id] = dup_issue
                continue
            eligible.append(finding)

        if not eligible:
            self._record_activity(
                report.audit_id,
                {
                    "kind": "check",
                    "label": (
                        "Auto-remediation: 0 new eligible findings "
                        f"({len(summary.skipped_duplicate_open_issues)} open duplicate(s), "
                        f"{len(summary.skipped_existing_session)} already in refinement)"
                    ),
                    "status": "ok",
                    "timestamp": datetime.now(UTC).isoformat(),
                },
                on_event,
            )
            report.auto_remediation = summary
            self.audit_store.save_system_audit(report)
            self._emit_lifecycle("system_audit_updated", report, on_event)
            return report

        # 2. Group remaining findings by component into clean batches
        batches = group_findings_by_component(eligible)
        remaining_budget = max_issues
        findings_by_id = {f.id: f for f in report.findings}

        self._record_activity(
            report.audit_id,
            {
                "kind": "stage",
                "label": (
                    f"Auto-remediation starting: {len(eligible)} finding(s) across "
                    f"{len(batches)} component batch(es) (cap={max_issues}, {priority_label} -> {queue_label})"
                ),
                "status": "running",
                "timestamp": datetime.now(UTC).isoformat(),
            },
            on_event,
        )

        # 3. For each component batch: create fast-refine session, run 1-shot fast refine, and auto-publish
        for comp_key, batch_findings in batches:
            batch_fids = [f.id for f in batch_findings]
            if remaining_budget <= 0:
                summary.capped_finding_ids.extend(batch_fids)
                summary.batches.append(
                    AutoRemediationBatchResult(
                        component=comp_key,
                        finding_ids=batch_fids,
                        status="skipped",
                        error=f"Reached auto_remediate_max_issues_per_audit cap ({max_issues}).",
                    )
                )
                continue

            batch_res = AutoRemediationBatchResult(
                component=comp_key,
                finding_ids=batch_fids,
                status="error",
            )
            try:
                default_title, raw_input, inferred_mode = build_refinement_brief_from_findings(
                    report, batch_findings
                )
                audit_anchor = (
                    f"System Audit `{report.audit_id}` · Findings: {', '.join(batch_fids)} "
                    f"· Component: `{comp_key}`"
                )
                enriched_input = (
                    f"{raw_input}\n\n"
                    f"## Autonomous Queue Metadata\n"
                    f"- Include `{audit_anchor}` in each story's Problem / Goal so future re-audits deduplicate cleanly.\n"
                    f"- Max stories for this batch: {remaining_budget}\n"
                )
                session = eff_refinement.create_session(
                    title=default_title,
                    raw_input=enriched_input,
                    mode=inferred_mode,
                    refinement_depth="fast",
                    adr_policy="inline_with_stories",
                    grill_enabled=False,
                    repo_full_name=report.target_repo,
                    source_audit_id=report.audit_id,
                    source_audit_finding_ids=batch_fids,
                )
                batch_res.session_id = session.id
                summary.sessions_created.append(session.id)

                for fid in batch_fids:
                    if fid in findings_by_id:
                        findings_by_id[fid].refinement_session_id = session.id
                        if findings_by_id[fid].status == "open":
                            findings_by_id[fid].status = "in_refinement"
                self.audit_store.save_system_audit(report)

                session = eff_refinement.run_fast_refine(
                    session.id,
                    auto_publish=False,
                    priority_override=priority_override,
                    extra_labels=extra_prio_labels,
                    max_stories=remaining_budget,
                    create_epic=False,
                    on_event=on_event,
                )

                # Ensure every drafted story embeds the audit + finding ID anchor for reliable future dedup
                if session.draft is not None and session.draft.stories:
                    anchor_line = f"[{audit_anchor}]"
                    changed_anchor = False
                    for st in session.draft.stories:
                        if report.audit_id not in st.problem_goal and not any(
                            fid in st.problem_goal for fid in batch_fids
                        ):
                            st.problem_goal = (
                                f"{st.problem_goal.strip()}\n\n{anchor_line}"
                                if st.problem_goal.strip()
                                else anchor_line
                            )
                            changed_anchor = True
                    if changed_anchor:
                        eff_refinement.store.save_session(session)

                if session.dor_report is not None and session.dor_report.overall_passed:
                    session, pub_res = eff_refinement.publish_session(
                        session.id,
                        queue_label=queue_label,
                        adr_mode="inline_with_stories",
                        dry_run=False,
                    )
                    created_nums = [ref.number for ref in pub_res.story_issues]
                    batch_res.published_issue_numbers = created_nums
                    batch_res.status = "published"
                    summary.published_issue_numbers.extend(created_nums)
                    remaining_budget = max(0, remaining_budget - len(created_nums))
                    # Refresh in-memory findings from the persisted audit updated by publish_session
                    # (and ensure every finding in this batch has published_issue_numbers + pending_fix).
                    reloaded_after_pub = self.audit_store.get_system_audit(report.audit_id)
                    reloaded_by_id = (
                        {f.id: f for f in reloaded_after_pub.findings}
                        if reloaded_after_pub is not None
                        else {}
                    )
                    for fid in batch_fids:
                        if fid in findings_by_id:
                            persisted_f = reloaded_by_id.get(fid)
                            existing_nums = (
                                persisted_f.published_issue_numbers
                                if persisted_f is not None and persisted_f.published_issue_numbers
                                else findings_by_id[fid].published_issue_numbers
                            )
                            findings_by_id[fid].published_issue_numbers = list(
                                dict.fromkeys([*existing_nums, *created_nums])
                            )
                            if findings_by_id[fid].published_issue_numbers:
                                findings_by_id[fid].status = "pending_fix"
                    self._record_activity(
                        report.audit_id,
                        {
                            "kind": "tool",
                            "label": (
                                f"Auto-remediated `{comp_key}` ({', '.join(batch_fids)}) -> "
                                f"queued {', '.join(f'#{n}' for n in created_nums)} ({priority_label}, {queue_label})"
                            ),
                            "status": "ok",
                            "timestamp": datetime.now(UTC).isoformat(),
                        },
                        on_event,
                    )
                else:
                    fail_cnt = (
                        session.dor_report.failing_gate_count
                        if session.dor_report is not None
                        else 1
                    )
                    batch_res.status = "ready_to_publish"
                    batch_res.error = (
                        f"Deterministic DoR left {fail_cnt} blocking gate failure(s); "
                        f"session {session.id} saved for review."
                    )
                    summary.errors.append(f"{comp_key}: {batch_res.error}")
            except Exception as exc:  # noqa: BLE001
                err_text = str(exc)
                logger.warning(
                    "Auto-remediation batch '%s' (%s) failed for audit %s: %s",
                    comp_key,
                    ", ".join(batch_fids),
                    report.audit_id,
                    err_text,
                )
                batch_res.status = "error"
                batch_res.error = err_text
                summary.errors.append(f"{comp_key}: {err_text}")

            summary.batches.append(batch_res)
            report.auto_remediation = summary
            self.audit_store.save_system_audit(report)

        report.auto_remediation = summary
        self.audit_store.save_system_audit(report)
        self._record_activity(
            report.audit_id,
            {
                "kind": "stage",
                "label": (
                    f"Auto-remediation complete: queued {len(summary.published_issue_numbers)} "
                    f"issue(s) across {len(summary.sessions_created)} fast-refine session(s)"
                    + (
                        f", skipped {len(summary.skipped_duplicate_open_issues)} open duplicate(s)"
                        if summary.skipped_duplicate_open_issues
                        else ""
                    )
                ),
                "status": "ok" if not summary.errors else "warn",
                "timestamp": datetime.now(UTC).isoformat(),
            },
            on_event,
        )
        self._emit_lifecycle("system_audit_updated", report, on_event)
        if summary.published_issue_numbers and self._on_remediation_published is not None:
            try:
                self._on_remediation_published(report, list(summary.published_issue_numbers))
            except Exception:  # noqa: BLE001
                logger.debug("Ignoring on_remediation_published callback error", exc_info=True)
        return report

    def run_audit(
        self,
        *,
        target_repo: str | None = None,
        trigger: AuditTrigger = "manual",
        focus_components: list[str] | None = None,
        provider: str | None = None,
        model: str | None = None,
        effort: str | None = None,
        repo_path: Path | None = None,
        on_event: EventCallback | None = None,
    ) -> SystemAuditReport:
        """Run a full holistic system audit synchronously and return the final persisted report."""
        report, cancel_ev = self.start_audit_record(
            target_repo=target_repo,
            trigger=trigger,
            focus_components=focus_components,
            provider=provider,
            model=model,
            effort=effort,
        )
        return self.execute_prepared_audit(
            report,
            cancel_ev,
            repo_path=repo_path,
            on_event=on_event,
        )

    def send_findings_to_refinement(
        self,
        audit_id: str,
        *,
        finding_ids: list[str] | Literal["all_high_critical"],
        refinement_engine: RefinementEngine,
        mode: str | None = None,
        title: str | None = None,
        include_already_remediated: bool = False,
        github: Any | None = None,
    ) -> tuple[RefinementSession, SystemAuditReport]:
        """Create a pre-populated Refinement Studio session from selected audit findings and link IDs.

        Serialized per `audit_id` with `auto_remediate_report` and deduplicated against findings
        already linked to a refinement session, published issues, or open duplicate GitHub issues
        so concurrent/manual clicks never double-publish the same audit findings.
        """
        with self._remediation_lock(audit_id):
            report = self.audit_store.get_system_audit(audit_id)
            if report is None:
                raise KeyError(f"System audit '{audit_id}' not found.")

            if finding_ids == "all_high_critical":
                selected = [f for f in report.findings if f.severity in {"critical", "high"}]
                if not selected:
                    raise ValueError(
                        f"System audit '{audit_id}' has no critical or high severity findings to send."
                    )
            else:
                wanted = {fid.strip() for fid in finding_ids if fid and fid.strip()}
                if not wanted:
                    raise ValueError("Select at least one finding ID to send to Refinement Studio.")
                selected = [f for f in report.findings if f.id in wanted]
                missing = wanted - {f.id for f in selected}
                if missing:
                    raise ValueError(
                        f"Finding ID(s) not found in audit '{audit_id}': {', '.join(sorted(missing))}"
                    )

            if not include_already_remediated:
                eff_github = github
                if eff_github is None and self._github_provider is not None:
                    try:
                        eff_github = self._github_provider()
                    except Exception as exc:  # noqa: BLE001
                        logger.debug(
                            "send_findings_to_refinement could not resolve GitHub client: %s",
                            exc,
                        )
                        eff_github = None

                open_issues: list[Any] = []
                if eff_github is not None:
                    try:
                        open_issues = list(eff_github.list_issues(state="open"))
                    except Exception as exc:  # noqa: BLE001
                        logger.debug(
                            "send_findings_to_refinement open-issue dedup fetch failed: %s",
                            exc,
                        )
                        open_issues = []

                uncovered: list[SystemAuditFinding] = []
                already_covered_notes: list[str] = []
                for finding in selected:
                    if finding.status == "resolved":
                        already_covered_notes.append(f"{finding.id} (resolved)")
                        continue
                    if finding.published_issue_numbers:
                        refs = ", ".join(f"#{n}" for n in finding.published_issue_numbers)
                        already_covered_notes.append(f"{finding.id} ({refs})")
                        continue
                    if finding.refinement_session_id:
                        already_covered_notes.append(
                            f"{finding.id} (session {finding.refinement_session_id})"
                        )
                        continue
                    dup_issue = find_duplicate_open_issue_for_finding(
                        finding,
                        open_issues,
                        audit_id=report.audit_id,
                    )
                    if dup_issue is not None:
                        already_covered_notes.append(f"{finding.id} (open #{dup_issue})")
                        continue
                    uncovered.append(finding)

                if not uncovered:
                    detail = ", ".join(already_covered_notes[:8])
                    raise ValueError(
                        f"All selected findings in '{audit_id}' are already queued or linked to "
                        f"refinement: {detail}."
                    )
                selected = uncovered

            default_title, raw_input, inferred_mode = build_refinement_brief_from_findings(
                report, selected
            )
            eff_mode = normalize_refinement_mode_override(mode) or inferred_mode
            eff_title = (title or "").strip() or default_title
            selected_ids = [f.id for f in selected]

            session = refinement_engine.create_session(
                title=eff_title,
                raw_input=raw_input,
                mode=eff_mode,
                refinement_depth="fast",
                adr_policy="inline_with_stories",
                grill_enabled=False,
                repo_full_name=report.target_repo,
                source_audit_id=report.audit_id,
                source_audit_finding_ids=selected_ids,
            )
            updated = self.audit_store.link_system_audit_findings_to_refinement(
                audit_id,
                selected_ids,
                session.id,
            )
            return session, updated or report


__all__ = [
    "AuditCategory",
    "AuditFindingStatus",
    "AuditSeverity",
    "AuditStatus",
    "AuditTrigger",
    "AutoRemediationBatchResult",
    "AutoRemediationSummary",
    "ComponentScorecard",
    "FrontierProviderError",
    "SEVERITY_ORDER",
    "SYSTEM_AUDIT_JSON_SCHEMA",
    "SystemAuditEngine",
    "SystemAuditFinding",
    "SystemAuditReport",
    "VALID_GRADES",
    "build_demo_system_audit_report",
    "build_refinement_brief_from_findings",
    "compose_system_audit_prompt",
    "discover_system_audit_overlay_skill",
    "ensure_readonly_audit_worktree",
    "find_duplicate_open_issue_for_finding",
    "group_findings_by_component",
    "normalize_component_group",
    "normalize_refinement_mode_override",
    "parse_system_audit_payload",
]
