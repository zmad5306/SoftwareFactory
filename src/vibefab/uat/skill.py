"""UAT skill discovery (convention + configuration), settings resolution, and prompt builder."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Literal

import yaml

from vibefab.config import (
    DEFAULT_UAT_EFFORT,
    DEFAULT_UAT_PROVIDER,
    ExternalUATConfig,
    TargetRepoConfig,
    canonical_provider_name,
    default_model_for_provider,
)
from vibefab.integrity import format_integrity_report_markdown
from vibefab.models import (
    CommandEvidence,
    GitHubIssue,
    IntegrityCheckReport,
    ParsedIssueMetadata,
    PullRequestInfo,
)
from vibefab.uat.models import (
    UAT_CONTRACT_VERSION,
    ResolvedUATSettings,
    ResolvedUATSkill,
    uat_verdict_json_schema,
)
from vibefab.verification_hygiene import format_hygiene_warnings_block

# Convention paths checked in order inside a target repository worktree.
CONVENTION_SKILL_PATHS: tuple[str, ...] = (
    ".agents/skills/vibefab-merge/SKILL.md",
    ".vibefab/skills/merge/SKILL.md",
    ".agents/skills/vibefab-uat/SKILL.md",
    ".vibefab/skills/uat/SKILL.md",
    ".agents/skills/factory-merge/SKILL.md",
    ".agents/skills/merge-review/SKILL.md",
    ".agents/skills/merge/SKILL.md",
    ".factory/skills/merge/SKILL.md",
    ".agents/skills/factory-uat/SKILL.md",
    ".agents/skills/uat-review/SKILL.md",
    ".agents/skills/uat/SKILL.md",
    ".factory/skills/uat/SKILL.md",
)

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)


def _parse_skill_markdown(
    skill_file: Path,
    repo_root: Path,
    source: Literal["cli", "issue", "repo_config", "factory_config", "convention", "global"],
    max_chars: int = 24_000,
) -> ResolvedUATSkill:
    raw = skill_file.read_text(encoding="utf-8", errors="replace")
    frontmatter: dict[str, Any] = {}
    body = raw.strip()

    match = _FRONTMATTER_RE.match(raw)
    if match:
        try:
            loaded = yaml.safe_load(match.group(1))
            if isinstance(loaded, dict):
                frontmatter = loaded
        except yaml.YAMLError:
            frontmatter = {}
        body = raw[match.end() :].strip()

    if len(body) > max_chars:
        body = body[:max_chars] + "\n... [truncated]"

    skill_dir = skill_file.parent
    name = str(frontmatter.get("name") or skill_dir.name).strip() or "vibefab-merge"
    description = str(frontmatter.get("description") or "").strip()

    bundled: list[str] = []
    for sub in ("references", "scripts", "resources", "assets"):
        sub_dir = skill_dir / sub
        if sub_dir.is_dir():
            for child in sorted(sub_dir.rglob("*")):
                if child.is_file():
                    bundled.append(str(child.relative_to(skill_dir)).replace("\\", "/"))

    try:
        rel_path = str(skill_file.resolve().relative_to(repo_root.resolve())).replace("\\", "/")
    except ValueError:
        rel_path = str(skill_file)

    return ResolvedUATSkill(
        name=name,
        path=rel_path,
        source=source,
        description=description,
        instructions=body,
        bundled_files=bundled,
    )


def _resolve_explicit_skill_spec(
    repo_path: Path,
    spec: str,
    source: Literal["cli", "issue", "repo_config", "factory_config"],
) -> ResolvedUATSkill:
    cleaned = spec.strip()
    # Allow leading slash notation like `/factory-uat`
    stripped_name = cleaned.lstrip("/")

    # 1. Direct file or directory path relative to repo root
    candidates: list[Path] = []
    direct = repo_path / cleaned
    if direct.is_file():
        candidates.append(direct)
    elif direct.is_dir() and (direct / "SKILL.md").is_file():
        candidates.append(direct / "SKILL.md")

    # 2. Named skill under standard repo skill directories
    if "/" not in stripped_name and "\\" not in stripped_name:
        for base in (repo_path / ".agents" / "skills", repo_path / ".vibefab" / "skills", repo_path / ".factory" / "skills"):
            named = base / stripped_name / "SKILL.md"
            if named.is_file():
                candidates.append(named)

    # 3. Absolute path if user explicitly pointed to a SKILL.md outside repo
    abs_path = Path(cleaned).expanduser()
    if abs_path.is_absolute():
        if abs_path.is_file():
            candidates.append(abs_path)
        elif abs_path.is_dir() and (abs_path / "SKILL.md").is_file():
            candidates.append(abs_path / "SKILL.md")

    for candidate in candidates:
        return _parse_skill_markdown(candidate, repo_path, source=source)

    # 4. Fallback: treat as a globally installed skill name on the host CLI (e.g. ~/.agents/skills)
    return ResolvedUATSkill(
        name=stripped_name,
        path=None,
        source="global",
        description=f"Global skill '{stripped_name}' configured via {source}.",
        instructions="",
    )


def _scan_frontmatter_uat_role(repo_path: Path) -> Path | None:
    """Scan `.agents/skills/*/SKILL.md` for a skill declaring `factory_role: uat`."""
    skills_root = repo_path / ".agents" / "skills"
    if not skills_root.is_dir():
        return None
    for skill_md in sorted(skills_root.glob("*/SKILL.md")):
        try:
            raw = skill_md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        match = _FRONTMATTER_RE.match(raw)
        if not match:
            continue
        try:
            fm = yaml.safe_load(match.group(1))
        except yaml.YAMLError:
            continue
        if isinstance(fm, dict):
            role_val = str(fm.get("vibefab_role") or fm.get("factory_role") or fm.get("software_factory_role") or "").strip().lower()
            if role_val in {"merge", "merge_gate", "uat", "external_uat", "acceptance", "code_review"}:
                return skill_md
    return None


def discover_uat_skill(
    repo_path: Path,
    *,
    cli_skill: str | None = None,
    issue_skill: str | None = None,
    repo_skill: str | None = None,
    factory_skill: str | None = None,
) -> ResolvedUATSkill | None:
    """Resolve the target repository's UAT skill by configuration or convention.

    Precedence:
      1. Explicit CLI `--skill` override
      2. Per-issue metadata/label (`uat_skill` / `uat.skill`)
      3. Target repo `.factory.yml` (`uat.skill` / `uat.skill_path`)
      4. Factory `factory.yml` (`external_uat.skill`)
      5. Repository convention (`.agents/skills/factory-uat/SKILL.md`, `uat-review`, `uat`,
         `.factory/skills/uat/SKILL.md`, or frontmatter `factory_role: uat`)
    """
    explicit_order: list[tuple[str | None, Literal["cli", "issue", "repo_config", "factory_config"]]] = [
        (cli_skill, "cli"),
        (issue_skill, "issue"),
        (repo_skill, "repo_config"),
        (factory_skill, "factory_config"),
    ]
    for spec, source in explicit_order:
        if spec and spec.strip():
            return _resolve_explicit_skill_spec(repo_path, spec, source=source)

    for rel_path in CONVENTION_SKILL_PATHS:
        candidate = repo_path / rel_path
        if candidate.is_file():
            return _parse_skill_markdown(candidate, repo_path, source="convention")

    tagged = _scan_frontmatter_uat_role(repo_path)
    if tagged is not None:
        return _parse_skill_markdown(tagged, repo_path, source="convention")

    return None


def resolve_uat_settings(
    *,
    factory_uat: ExternalUATConfig,
    target_config: TargetRepoConfig,
    issue_metadata: ParsedIssueMetadata,
    worktree_path: Path,
    cli_provider: str | None = None,
    cli_model: str | None = None,
    cli_effort: str | None = None,
    cli_skill: str | None = None,
    force_enabled: bool = False,
) -> ResolvedUATSettings:
    """Merge external UAT configuration from CLI > Issue > Repo `.factory.yml` > `factory.yml` > Smart Defaults."""
    repo_uat = target_config.uat
    issue_uat = issue_metadata.uat

    sources: dict[str, str] = {}

    if force_enabled:
        enabled = True
        sources["enabled"] = "cli"
    elif repo_uat.enabled is not None:
        enabled = repo_uat.enabled
        sources["enabled"] = "repo_config"
    else:
        enabled = factory_uat.enabled
        sources["enabled"] = "factory_config"

    def _pick(
        field_name: str,
        cli_val: str | None,
        issue_val: str | None,
        repo_val: str | None,
        factory_val: str | None,
        default_val: str,
    ) -> str:
        for val, src in (
            (cli_val, "cli"),
            (issue_val, "issue"),
            (repo_val, "repo_config"),
            (factory_val, "factory_config"),
        ):
            if val is not None and str(val).strip():
                sources[field_name] = src
                return str(val).strip()
        sources[field_name] = "default"
        return default_val

    provider = _pick(
        "provider",
        cli_provider,
        issue_uat.provider,
        repo_uat.provider,
        factory_uat.provider,
        DEFAULT_UAT_PROVIDER,
    )
    model = _pick(
        "model",
        cli_model,
        issue_uat.model,
        repo_uat.model,
        factory_uat.model,
        default_model_for_provider(provider),
    )
    source_rank = {
        "default": 0,
        "factory_config": 1,
        "repo_config": 2,
        "issue": 3,
        "cli": 4,
    }
    if (
        source_rank.get(sources["provider"], 0) > source_rank.get(sources["model"], 0)
        and canonical_provider_name(provider) != canonical_provider_name(factory_uat.provider)
    ):
        model = default_model_for_provider(provider)
        sources["model"] = "default"
    effort = _pick(
        "effort",
        cli_effort,
        issue_uat.effort,
        repo_uat.effort,
        factory_uat.effort,
        DEFAULT_UAT_EFFORT,
    )

    skill = discover_uat_skill(
        worktree_path,
        cli_skill=cli_skill,
        issue_skill=issue_uat.skill,
        repo_skill=repo_uat.configured_skill,
        factory_skill=factory_uat.skill,
    )
    sources["skill"] = skill.source if skill is not None else "none"

    auto_merge = repo_uat.auto_merge if repo_uat.auto_merge is not None else factory_uat.auto_merge
    merge_method = repo_uat.merge_method or factory_uat.merge_method
    timeout_seconds = repo_uat.timeout_seconds or factory_uat.timeout_seconds

    return ResolvedUATSettings(
        enabled=enabled,
        provider=provider,
        model=model,
        effort=effort,
        skill=skill,
        auto_merge=auto_merge,
        merge_method=merge_method,
        delete_branch_on_merge=factory_uat.delete_branch_on_merge,
        require_skill=factory_uat.require_skill,
        timeout_seconds=timeout_seconds,
        max_uat_rounds=factory_uat.max_uat_rounds,
        convergence_bonus_rounds=factory_uat.convergence_bonus_rounds,
        on_provider_error=factory_uat.on_provider_error,
        sources=sources,
    )


def build_uat_prompt(
    *,
    repo_name: str,
    issue: GitHubIssue,
    metadata: ParsedIssueMetadata,
    pr: PullRequestInfo,
    changed_files: list[str],
    diff_text: str,
    target_config: TargetRepoConfig,
    skill: ResolvedUATSkill | None,
    qa_command_evidence: list[CommandEvidence] | None = None,
    integrity_report: IntegrityCheckReport | None = None,
    consolidated_adversarial_security: bool = False,
    adversarial_security_paths_hit: list[str] | None = None,
    adversarial_security_reasons: list[str] | None = None,
    skip_test_rerun_when_verified: bool = False,
    verified_head_sha: str = "",
    sandbox_services: list[str] | None = None,
    parent_story_context: str = "",
    max_diff_chars: int = 24_000,
) -> str:
    """Assemble the complete UAT prompt with skill activation and strict JSON contract."""
    from vibefab.roles.prompts import ADVERSARIAL_SECURITY_CHECKLIST

    sections: list[str] = []

    if skill is not None:
        activation = f"Use the `/{skill.name}` skill"
        if skill.path:
            activation += f" (defined at `{skill.path}`)"
        activation += " to perform final UAT acceptance review on this Pull Request."
        sections.append(activation)
    else:
        sections.append(
            "Perform a strict final UAT acceptance review on this Pull Request produced by VibeFab."
        )

    all_qa_passed = bool(qa_command_evidence) and all(ev.passed for ev in (qa_command_evidence or []))
    skip_rerun_active = bool(skip_test_rerun_when_verified and all_qa_passed)

    review_instruction = (
        "Inspect the code and diff, verify every Acceptance Criterion, and decide whether this PR "
        "should be **approved and merged** (`approve`) or sent back to VibeFab for rework (`request_changes`)."
        if skip_rerun_active
        else (
            "Inspect the code, verify every Acceptance Criterion, run any required repository checks/tests, "
            "and decide whether this PR should be **approved and merged** (`approve`) or sent back to "
            "VibeFab for rework (`request_changes`)."
        )
    )

    sections.append(
        "\n".join(
            [
                f"## VibeFab External UAT Contract (v{UAT_CONTRACT_VERSION})",
                "You are running inside the checked-out PR worktree for the branch under review.",
                review_instruction,
                "",
                "**CRITICAL — Control Plane Ownership:**",
                "- Do **NOT** run `gh pr merge`, `git push`, `gh pr comment`, or edit GitHub issue labels yourself.",
                "- VibeFab enforces the contract deterministically from your structured JSON verdict:",
                "  - `decision: \"approve\"` -> VibeFab merges the PR and closes the issue.",
                "  - `decision: \"request_changes\"` -> VibeFab posts your `feedback` and `findings` on the PR and transitions the issue to `status:changes-requested` for autonomous rework.",
                "- Keep the working tree clean (do not leave untracked debug files or uncommitted edits).",
            ]
        )
    )

    if consolidated_adversarial_security:
        adv_context_lines = [
            "## Consolidated Adversarial Security + Merge Review (Mandatory)",
            "This PR was routed as **High Risk** and consolidated into a single Frontier pass "
            "(standalone pre-Accept Frontier adversarial security was consolidated into this review).",
            "You MUST perform BOTH the full acceptance review AND the Attacker-Mindset Adversarial "
            "Security audit below before issuing your verdict. Return `decision: \"request_changes\"` "
            "if ANY critical or major cryptographic, authentication, DoS, concurrency, or secret-hygiene "
            "vulnerability is found.",
        ]
        if adversarial_security_reasons:
            adv_context_lines.append(
                f"- **High-Risk Triggers:** {'; '.join(adversarial_security_reasons)}"
            )
        if adversarial_security_paths_hit:
            adv_context_lines.append(
                "- **High-Risk Paths Touched:** "
                + ", ".join(f"`{p}`" for p in adversarial_security_paths_hit[:12])
            )
        adv_context_lines.extend(["", ADVERSARIAL_SECURITY_CHECKLIST.strip()])
        sections.append("\n".join(adv_context_lines))

    if skill is not None and skill.instructions:
        bundled_note = ""
        if skill.bundled_files:
            bundled_note = (
                "\n\nBundled skill files (relative to skill directory): "
                + ", ".join(f"`{f}`" for f in skill.bundled_files)
            )
        sections.append(
            f"## Repository UAT Skill Instructions (`{skill.name}` — `{skill.path or 'global'}`)\n"
            f"{skill.instructions}{bundled_note}"
        )

    ac_lines = (
        "\n".join(f"- [ ] {ac}" for ac in metadata.acceptance_criteria)
        if metadata.acceptance_criteria
        else "_(No explicit bulleted acceptance criteria section parsed; evaluate against issue body.)_"
    )
    sections.append(
        "\n".join(
            [
                "## Target Repository & Pull Request",
                f"- **Repository:** `{repo_name}`",
                f"- **Issue:** `#{issue.number}` — {issue.title}",
                f"- **Pull Request:** `#{pr.number}` (`{pr.head_branch}` -> `{pr.base_branch}`)",
                f"- **PR URL:** {pr.html_url or '(local)'}",
                f"- **Detected Stack:** `{target_config.stack}`",
                "",
                "### Issue Body",
                issue.body or "_(empty)_",
                "",
                "### Parsed Acceptance Criteria",
                ac_lines,
                "",
                "### Pull Request Description (Factory QA & Internal Reviews)",
                (pr.body or "_(empty)_")[:8000],
            ]
        )
    )

    if parent_story_context.strip():
        sections.append(parent_story_context.strip())

    if skip_rerun_active and qa_command_evidence:
        ev_lines = ["## Verified Deterministic Test Evidence (Already Passed on PR HEAD)"]
        if verified_head_sha:
            ev_lines.append(f"- **Verified HEAD SHA:** `{verified_head_sha}`")
        if sandbox_services:
            ev_lines.append(
                "- **Active Sandbox Sidecars:** "
                + ", ".join(f"`{svc}`" for svc in sandbox_services)
            )
        ev_lines.append("")
        ev_lines.append("| Step | Command | Exit | Duration |")
        ev_lines.append("| --- | --- | --- | --- |")
        for ev in qa_command_evidence:
            ev_lines.append(
                f"| `{ev.name}` | `{ev.command}` | `{ev.exit_code}` (PASS) | `{ev.duration_seconds:.2f}s` |"
            )
        ev_lines.extend(
            [
                "",
                "> **Token-Efficiency Instruction:** Every deterministic command above already passed "
                "on this exact PR HEAD commit. Focus your review on inspecting the diff, implementation "
                "correctness, security invariants, and test coverage directly — do **NOT** re-run the "
                "full workspace test suite (e.g., `cargo test --workspace` / `pytest`) unless you identify "
                "a specific verification gap or suspect an untested edge case.",
            ]
        )
        sections.append("\n".join(ev_lines))

    hygiene_block = (
        format_hygiene_warnings_block(qa_command_evidence) if qa_command_evidence else ""
    )
    if hygiene_block:
        sections.append(f"## Verification Hygiene Alerts\n{hygiene_block}")

    if integrity_report is not None:
        integrity_md = format_integrity_report_markdown(integrity_report)
        blocking_note = (
            "\n\n> **MANDATORY BLOCKING GUARD:** One or more deterministic conformance carve-out "
            "or production stub violations were detected above. You MUST return "
            "`decision: \"request_changes\"` with concrete remediation instructions — never approve "
            "a PR that weakens a shared conformance suite or leaves stubbed production code."
            if not integrity_report.passed
            else ""
        )
        sections.append(f"## Deterministic Integrity Guard Report\n{integrity_md}{blocking_note}")

    if changed_files:
        files_preview = "\n".join(f"- `{f}`" for f in changed_files[:80])
        if len(changed_files) > 80:
            files_preview += f"\n- ... ({len(changed_files) - 80} more files)"
        sections.append(f"## Changed Files ({len(changed_files)})\n{files_preview}")

    if diff_text.strip():
        snippet = diff_text
        if len(snippet) > max_diff_chars:
            snippet = (
                snippet[:max_diff_chars]
                + f"\n... [diff truncated at {max_diff_chars} chars; run `git diff origin/{pr.base_branch}...HEAD` in the worktree for full diff]"
            )
        sections.append(f"## Diff Preview (`{pr.base_branch}...{pr.head_branch}`)\n```diff\n{snippet}\n```")

    schema_json = json.dumps(uat_verdict_json_schema(), indent=2)
    sections.append(
        "\n".join(
            [
                "## Required Structured Output",
                "Return ONLY a JSON object conforming to this schema:",
                f"```json\n{schema_json}\n```",
                "Rules:",
                "- Set `decision` to `\"approve\"` ONLY if all acceptance criteria pass and no critical/major defects remain.",
                "- If `decision` is `\"request_changes\"`, populate `feedback` with clear, actionable instructions (file paths, failing checks, expected behavior) so VibeFab's Architect and Developer can fix every issue on the next rework pass.",
            ]
        )
    )

    return "\n\n---\n\n".join(sections)
