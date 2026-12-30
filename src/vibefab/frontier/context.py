"""3-Layer Context & Skill Composer (Core Skills + Repo Agent Files/.factory.yml + Repo Overlay)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field

from vibefab.config import TargetRepoConfig

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*(?:\n|\Z)", re.DOTALL)

AGENT_RULE_FILENAMES: tuple[str, ...] = ("AGENTS.md", "GEMINI.md", "CLAUDE.md")

OVERLAY_CONVENTION_PATHS: tuple[str, ...] = (
    ".agents/skills/vibefab-refinement/SKILL.md",
    ".vibefab/skills/refinement/SKILL.md",
    ".agents/skills/vibefab-issue-planner/SKILL.md",
    ".agents/skills/factory-refinement/SKILL.md",
    ".agents/skills/refinement/SKILL.md",
    ".factory/skills/refinement/SKILL.md",
    ".agents/skills/factory-issue-planner/SKILL.md",
    ".agents/skills/issue-planner/SKILL.md",
)

GRILL_SKILL_REPO_PATHS: tuple[str, ...] = (
    ".agents/skills/grill-me/SKILL.md",
    ".vibefab/skills/grill-me/SKILL.md",
    ".claude/skills/grill-me/SKILL.md",
    ".agents/skills/vibefab-grill-me/SKILL.md",
)

GRILL_SKILL_HOME_PATHS: tuple[str, ...] = (
    ".agents/skills/grill-me/SKILL.md",
    ".claude/skills/grill-me/SKILL.md",
    ".gemini/antigravity/skills/grill-me/SKILL.md",
)


class DiscoveredSkill(BaseModel):
    """Parsed metadata and body for a core or target-repository skill."""

    name: str
    path: str
    source: str
    description: str = ""
    instructions: str = ""
    bundled_files: list[str] = Field(default_factory=list)
    learned_invariants: str = ""


class DiscoveredAgentFile(BaseModel):
    """An `AGENTS.md`, `GEMINI.md`, `CLAUDE.md`, or `.agents/rules/*.md` file found in a repo."""

    path: str
    content: str


class RepoRefinementContext(BaseModel):
    """Complete discovered context for refining a target repository."""

    repo_root: str
    target_config: TargetRepoConfig
    agent_files: list[DiscoveredAgentFile] = Field(default_factory=list)
    overlay_skill: DiscoveredSkill | None = None
    grill_skill: DiscoveredSkill | None = None
    standing_invariants: list[str] = Field(default_factory=list)
    frozen_boundaries: list[str] = Field(default_factory=list)


def _package_skills_root() -> Path:
    """Locate VibeFab's bundled `.agents/skills/` directory."""
    # Works for editable repo layout (`VibeFab/.agents/skills`) and packaged skills.
    here = Path(__file__).resolve()
    candidates = [
        here.parents[1] / "skills",
        here.parents[3] / ".agents" / "skills",
    ]
    for candidate in candidates:
        if candidate.is_dir():
            return candidate
    return candidates[-1]


def parse_skill_file(
    skill_file: Path,
    *,
    base_root: Path | None = None,
    source: str = "convention",
    max_chars: int = 24_000,
) -> DiscoveredSkill:
    """Read a `SKILL.md` file, strip YAML frontmatter, and discover bundled references."""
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
    name = str(frontmatter.get("name") or skill_dir.name).strip()
    description = str(frontmatter.get("description") or "").strip()

    bundled: list[str] = []
    for sub in ("references", "scripts", "resources", "assets"):
        sub_dir = skill_dir / sub
        if sub_dir.is_dir():
            for child in sorted(sub_dir.rglob("*")):
                if child.is_file():
                    bundled.append(str(child.relative_to(skill_dir)).replace("\\", "/"))

    learned_text = ""
    learned_file = skill_dir / "references" / "learned-invariants.md"
    if learned_file.is_file():
        learned_text = learned_file.read_text(encoding="utf-8", errors="replace").strip()[:8000]

    rel_path = str(skill_file)
    if base_root is not None:
        try:
            rel_path = str(skill_file.resolve().relative_to(base_root.resolve())).replace("\\", "/")
        except ValueError:
            rel_path = str(skill_file)

    return DiscoveredSkill(
        name=name,
        path=rel_path,
        source=source,
        description=description,
        instructions=body,
        bundled_files=bundled,
        learned_invariants=learned_text,
    )


def load_bundled_core_skill(skill_name: str) -> DiscoveredSkill | None:
    """Load one of VibeFab's built-in core refinement skills by name (supports vibefab-*, factory-*, and grill-me)."""
    root = _package_skills_root()
    candidates = [skill_name]
    if skill_name in {"grill-me", "grill_me"}:
        candidates.extend(["vibefab-grill-me", "factory-grill-me"])
    elif skill_name.startswith("factory-"):
        candidates.append("vibefab-" + skill_name[len("factory-") :])
    elif skill_name.startswith("vibefab-"):
        candidates.append("factory-" + skill_name[len("vibefab-") :])
    for candidate in candidates:
        skill_file = root / candidate / "SKILL.md"
        if skill_file.is_file():
            return parse_skill_file(skill_file, base_root=root.parent, source="bundled_core")
    return None


def discover_agent_files(
    repo_path: Path,
    *,
    touched_subdirs: list[str] | None = None,
    max_chars_per_file: int = 8_000,
) -> list[DiscoveredAgentFile]:
    """Discover `AGENTS.md`, `GEMINI.md`, `CLAUDE.md`, and `.agents/rules/*.md` hierarchically."""
    resolved_root = repo_path.resolve()
    seen: set[Path] = set()
    found: list[DiscoveredAgentFile] = []

    def _add_file(path: Path) -> None:
        if not path.is_file():
            return
        canon = path.resolve()
        if canon in seen:
            return
        seen.add(canon)
        content = path.read_text(encoding="utf-8", errors="replace").strip()
        if not content:
            return
        if len(content) > max_chars_per_file:
            content = content[:max_chars_per_file] + "\n... [truncated]"
        try:
            rel = str(canon.relative_to(resolved_root)).replace("\\", "/")
        except ValueError:
            rel = str(canon)
        found.append(DiscoveredAgentFile(path=rel, content=content))

    # 1. Root agent instruction files
    for fname in AGENT_RULE_FILENAMES:
        _add_file(repo_path / fname)

    # 2. Workspace rules under .agents/rules/*.md
    rules_dir = repo_path / ".agents" / "rules"
    if rules_dir.is_dir():
        for rule_md in sorted(rules_dir.glob("*.md")):
            _add_file(rule_md)

    # 3. Ancestor agent files for any touched target subdirectories
    for raw_sub in touched_subdirs or []:
        sub_path = (repo_path / raw_sub).resolve()
        try:
            sub_path.relative_to(resolved_root)
        except ValueError:
            continue
        cur = sub_path if sub_path.is_dir() else sub_path.parent
        chain: list[Path] = []
        while cur != resolved_root and resolved_root in cur.parents:
            chain.append(cur)
            cur = cur.parent
        for directory in reversed(chain):
            for fname in AGENT_RULE_FILENAMES:
                _add_file(directory / fname)

    return found


def _scan_frontmatter_refinement_role(repo_path: Path) -> Path | None:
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
            role = str(
                fm.get("vibefab_role")
                or fm.get("factory_role")
                or fm.get("software_factory_role")
                or ""
            ).strip().lower()
            if role in {"refinement", "refine", "issue_planner", "product_owner"}:
                return skill_md
    return None


def discover_refinement_overlay_skill(
    repo_path: Path,
    *,
    override_skill: str | None = None,
    repo_skill: str | None = None,
    factory_skill: str | None = None,
) -> DiscoveredSkill | None:
    """Resolve optional target-repo refinement overlay skill with deterministic precedence."""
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
            if cand.is_file():
                return parse_skill_file(cand, base_root=repo_path, source=source)

    for rel in OVERLAY_CONVENTION_PATHS:
        cand = repo_path / rel
        if cand.is_file():
            return parse_skill_file(cand, base_root=repo_path, source="repo_convention")

    tagged = _scan_frontmatter_refinement_role(repo_path)
    if tagged is not None:
        return parse_skill_file(tagged, base_root=repo_path, source="repo_convention")

    return None


def discover_grill_me_skill(
    repo_path: Path | None = None,
    *,
    include_user_home: bool = True,
) -> DiscoveredSkill | None:
    """Discover a target-repo or user-installed `grill-me` skill distinct from the bundled core skill."""
    bundled_file = (_package_skills_root() / "vibefab-grill-me" / "SKILL.md").resolve()

    if repo_path is not None:
        for rel in GRILL_SKILL_REPO_PATHS:
            cand = repo_path / rel
            if cand.is_file() and cand.resolve() != bundled_file:
                return parse_skill_file(cand, base_root=repo_path, source="repo_grill_me")

    if include_user_home:
        home = Path.home()
        for rel in GRILL_SKILL_HOME_PATHS:
            cand = home / rel
            if cand.is_file() and cand.resolve() != bundled_file:
                return parse_skill_file(cand, base_root=home, source="user_grill_me")

    return None


def build_repo_refinement_context(
    repo_path: Path,
    *,
    target_config_override: Path | None = None,
    override_skill: str | None = None,
    factory_skill: str | None = None,
    touched_subdirs: list[str] | None = None,
    extra_invariants: list[str] | None = None,
) -> RepoRefinementContext:
    """Assemble Layer 2 (agent files + `.factory.yml`) and Layer 3 (repo overlay + grill-me skill)."""
    target_cfg = TargetRepoConfig.load_or_detect(repo_path, override_path=target_config_override)
    agent_files = discover_agent_files(repo_path, touched_subdirs=touched_subdirs)
    overlay = discover_refinement_overlay_skill(
        repo_path,
        override_skill=override_skill,
        repo_skill=target_cfg.refinement.configured_skill,
        factory_skill=factory_skill,
    )
    grill_skill = discover_grill_me_skill(repo_path)

    frozen: list[str] = []
    seen_frozen: set[str] = set()
    for p in [*target_cfg.protected_paths, *target_cfg.refinement.frozen_boundaries]:
        clean = p.strip()
        if clean and clean not in seen_frozen:
            seen_frozen.add(clean)
            frozen.append(clean)

    invariants: list[str] = []
    seen_inv: set[str] = set()
    for inv in [*target_cfg.refinement.standing_invariants, *(extra_invariants or [])]:
        clean = inv.strip()
        if clean and clean not in seen_inv:
            seen_inv.add(clean)
            invariants.append(clean)

    return RepoRefinementContext(
        repo_root=str(repo_path),
        target_config=target_cfg,
        agent_files=agent_files,
        overlay_skill=overlay,
        grill_skill=grill_skill,
        standing_invariants=invariants,
        frozen_boundaries=frozen,
    )


def compose_refinement_prompt(
    *,
    core_skill_name: str,
    repo_context: RepoRefinementContext,
    task_body: str,
    json_schema: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """Compose a 3-layer refinement prompt (Core Skill + Repo Context + Overlay) and return `(prompt, skill_label)`."""
    sections: list[str] = []
    core = load_bundled_core_skill(core_skill_name)
    skill_label = core_skill_name

    # Layer 1: VibeFab Core Skill
    if core is not None and core.instructions:
        sections.append(
            f"# VibeFab Core Skill: `{core.name}`\n\n{core.instructions}"
        )
    else:
        sections.append(f"# VibeFab Core Skill: `{core_skill_name}`")

    # Optional External / Repo Grill Me Skill Addendum (when running Stage 3 Grill Me)
    if (
        core_skill_name in {"vibefab-grill-me", "factory-grill-me", "grill-me", "grill_me"}
        and repo_context.grill_skill is not None
        and repo_context.grill_skill.instructions
    ):
        gs = repo_context.grill_skill
        skill_label = f"{skill_label}+{gs.name}"
        sections.append(
            f"## Supplemental Grill Me Skill (`{gs.name}` — `{gs.path}`)\n"
            "Follow these additional Grill Me interviewing guidelines while preserving the "
            "read-only Control Plane rules and exact JSON output schema below:\n\n"
            f"{gs.instructions}"
        )

    # Control Plane Hard Rule (invariant across all overlays)
    sections.append(
        "\n".join(
            [
                "## Control Plane Ownership (Non-Negotiable)",
                "- Do **NOT** run `gh issue create`, `gh issue edit`, `gh pr create`, `git commit`, or `git push`.",
                "- Do **NOT** modify repository files during refinement stages.",
                "- VibeFab deterministically validates your structured JSON output and executes all GitHub writes after human review.",
            ]
        )
    )

    # Layer 2: Repo Contract & Agent Files
    tcfg = repo_context.target_config
    cmd_lines = [
        f"  - `{name}`: `{cmd}`"
        for name, cmd in tcfg.commands.ordered_verification_steps()
    ]
    repo_meta_lines = [
        "## Target Repository Contract (`.vibefab.yml` / `.factory.yml` & Auto-Detection)",
        f"- **Detected Stack:** `{tcfg.stack}` (source: `{tcfg.source}`)",
        f"- **ADR Directory:** `{tcfg.refinement.adr_dir}`",
    ]
    if cmd_lines:
        repo_meta_lines.append("- **Verification Commands:**")
        repo_meta_lines.extend(cmd_lines)
    if repo_context.frozen_boundaries:
        repo_meta_lines.append(
            "- **Frozen / Protected Boundaries:** "
            + ", ".join(f"`{p}`" for p in repo_context.frozen_boundaries)
        )
    if tcfg.refinement.layer_order:
        repo_meta_lines.append(
            "- **Bottom-Up Layer Order:** "
            + " → ".join(f"`{layer}`" for layer in tcfg.refinement.layer_order)
        )
    if tcfg.refinement.collision_hotspots:
        hs_lines = [
            f"  - `{h.path}` ({h.kind}){f' — {h.note}' if h.note else ''}"
            for h in tcfg.refinement.collision_hotspots
        ]
        repo_meta_lines.append("- **Declared Collision Hot Spots:**")
        repo_meta_lines.extend(hs_lines)
    if repo_context.standing_invariants:
        repo_meta_lines.append("- **Standing Repository Invariants:**")
        repo_meta_lines.extend(f"  - {inv}" for inv in repo_context.standing_invariants)
    sections.append("\n".join(repo_meta_lines))

    if repo_context.agent_files:
        agent_blocks = ["## Target Repository Agent Instructions (`AGENTS.md` / Rules)"]
        for af in repo_context.agent_files:
            agent_blocks.append(f"### `{af.path}`\n{af.content}")
        sections.append("\n\n".join(agent_blocks))

    # Layer 3: Target Repository Refinement Overlay Skill
    if repo_context.overlay_skill is not None:
        ov = repo_context.overlay_skill
        skill_label = f"{skill_label}+{ov.name}"
        overlay_lines = [
            f"## Repository Refinement Policy Overlay (`{ov.name}` — `{ov.path}`)",
            "Apply these repository-specific domain rules, invariants, frozen boundaries, and checklists "
            "on top of the core skill while preserving the exact JSON output schema below:",
            "",
            ov.instructions,
        ]
        if ov.learned_invariants:
            overlay_lines.extend(
                [
                    "",
                    "### Promoted Learned Invariants (`references/learned-invariants.md`)",
                    ov.learned_invariants,
                ]
            )
        if ov.bundled_files:
            overlay_lines.append(
                "\nBundled overlay resources (read-only): "
                + ", ".join(f"`{f}`" for f in ov.bundled_files)
            )
        sections.append("\n".join(overlay_lines))

    # Task Body
    sections.append(task_body.strip())

    # Strict JSON Schema footer
    if json_schema is not None:
        import json as _json

        sections.append(
            "## Required JSON Output Schema\n"
            "Return ONLY a single valid JSON object matching this schema (no trailing prose):\n"
            f"```json\n{_json.dumps(json_schema, indent=2)}\n```"
        )

    return "\n\n---\n\n".join(sections), skill_label
