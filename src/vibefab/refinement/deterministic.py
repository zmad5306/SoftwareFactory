"""Deterministic repo probes, grounding, DAG validation, sanitization checks, and 10-point DoR engine."""

from __future__ import annotations

import fnmatch
import os
import re
import subprocess
from pathlib import Path
from typing import Literal

from vibefab.config import CollisionHotspotConfig, SanitizationConfig
from vibefab.frontier.context import RepoRefinementContext
from vibefab.models import PullRequestInfo
from vibefab.refinement.models import (
    ADRAssessment,
    CandidateModule,
    DoRAuditReport,
    DoRGateResult,
    DraftStory,
    FrozenBoundaryItem,
    GateStatus,
    GroundingReport,
    OpenPRCollision,
    RefinementDraft,
    RefinementSession,
    SanitizationFinding,
    SanitizationResult,
    SequenceCounter,
    StoryDoRReport,
)
from vibefab.router import extract_subsystems, parse_estimated_loc_hint

_VAGUE_AC_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bworks?\s+well\b", re.IGNORECASE),
    re.compile(r"\bclean\s+ui\b", re.IGNORECASE),
    re.compile(r"\bgood\s+ux\b", re.IGNORECASE),
    re.compile(r"\bhandles?\s+errors?\s+gracefully\b", re.IGNORECASE),
    re.compile(r"\bfast\s+and\s+reliable\b", re.IGNORECASE),
    re.compile(r"\bproperly\s+implemented\b", re.IGNORECASE),
)

_MIGRATION_PATH_RE = re.compile(r"(?:migrations?|alembic/versions)/\d+[_-]", re.IGNORECASE)

_SKIP_WALK_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        "node_modules",
        "target",
        ".venv",
        "venv",
        "__pycache__",
        "dist",
        "build",
        ".vibefab-state",
        ".factory-state",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        ".next",
        ".turbo",
    }
)

_SOURCE_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".py",
        ".rs",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".go",
        ".java",
        ".kt",
        ".swift",
        ".c",
        ".cc",
        ".cpp",
        ".h",
        ".hpp",
        ".sql",
        ".sh",
        ".toml",
        ".yml",
        ".yaml",
        ".json",
    }
)

_STOP_WORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "into",
        "when",
        "where",
        "what",
        "which",
        "should",
        "must",
        "will",
        "have",
        "has",
        "not",
        "are",
        "was",
        "were",
        "been",
        "being",
        "can",
        "could",
        "would",
        "make",
        "add",
        "fix",
        "update",
        "use",
        "using",
        "used",
        "all",
        "any",
        "only",
        "also",
        "then",
        "than",
        "more",
        "most",
        "some",
        "such",
        "each",
        "both",
        "after",
        "before",
        "over",
        "under",
        "between",
        "through",
        "during",
        "without",
        "within",
        "ensure",
        "implement",
        "support",
        "allow",
        "handle",
        "check",
        "return",
        "error",
        "errors",
        "issue",
        "story",
        "stories",
        "finding",
        "findings",
        "audit",
        "system",
        "repo",
        "code",
        "file",
        "files",
        "test",
        "tests",
        "none",
        "true",
        "false",
    }
)

_PATH_MENTION_RE = re.compile(
    r"(?:`([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.*-]+)+)`|"
    r"(?<![A-Za-z0-9_/-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z0-9]{1,8})(?![A-Za-z0-9_.-]))"
)
_ADR_NUM_RE = re.compile(r"^ADR-(\d{3,6})[_-]", re.IGNORECASE)


def _match_glob(path: str, pattern: str) -> bool:
    norm_path = path.replace("\\", "/").lstrip("./")
    norm_pat = pattern.replace("\\", "/").lstrip("./")
    if fnmatch.fnmatch(norm_path, norm_pat):
        return True
    if norm_pat.endswith("/**"):
        prefix = norm_pat[:-3].rstrip("/")
        return norm_path == prefix or norm_path.startswith(prefix + "/")
    return False


def probe_sequence_counters(
    repo_path: Path,
    hotspots: list[CollisionHotspotConfig],
) -> list[SequenceCounter]:
    """Scan declared sequential hotspots (or common migration directories) for highest numbers."""
    counters: list[SequenceCounter] = []
    seen_locs: set[str] = set()

    def _scan_dir(label: str, directory: Path, pattern: str) -> None:
        if not directory.is_dir():
            return
        rel_dir = str(directory.relative_to(repo_path)).replace("\\", "/")
        if rel_dir in seen_locs:
            return
        seen_locs.add(rel_dir)
        rx = re.compile(pattern or r"^(\d{3,6})[_-]")
        highest_val: int | None = None
        highest_width = 4
        highest_str = ""
        for entry in sorted(directory.iterdir()):
            if not entry.is_file():
                continue
            m = rx.match(entry.name)
            if m and m.groups():
                raw_num = m.group(1)
                val = int(raw_num)
                if highest_val is None or val > highest_val:
                    highest_val = val
                    highest_width = len(raw_num)
                    highest_str = raw_num
        if highest_val is not None:
            counters.append(
                SequenceCounter(
                    name=label,
                    current_max=highest_str,
                    next_available=str(highest_val + 1).zfill(highest_width),
                    location=rel_dir + "/",
                )
            )

    for hs in hotspots:
        if hs.kind != "sequential_migration":
            continue
        base_dir_str = hs.path.split("*")[0].rstrip("/")
        if base_dir_str:
            _scan_dir(
                f"sequence:{Path(base_dir_str).name}",
                repo_path / base_dir_str,
                hs.pattern or r"^(\d{3,6})[_-]",
            )

    # Auto-detect common root and monorepo/workspace migration folders
    for common in ("migrations", "alembic/versions", "db/migrations"):
        _scan_dir(f"migrations:{common}", repo_path / common, r"^(\d{3,6})[_-]")

    for parent_name in ("crates", "packages", "services", "apps", "src"):
        parent_dir = repo_path / parent_name
        if not parent_dir.is_dir():
            continue
        for child in sorted(parent_dir.iterdir()):
            if not child.is_dir():
                continue
            mig_dir = child / "migrations"
            if mig_dir.is_dir():
                _scan_dir(
                    f"migrations:{child.name}",
                    mig_dir,
                    r"^(\d{3,6})[_-]",
                )

    return counters


def probe_open_pr_collisions(
    open_prs: list[tuple[PullRequestInfo, list[str]]],
    hotspots: list[CollisionHotspotConfig],
) -> list[OpenPRCollision]:
    """Deterministically flag open PRs touching declared collision hot spots."""
    results: list[OpenPRCollision] = []
    issue_ref_re = re.compile(r"(?:closes?|fixes?|issue[- ]?|#)(\d+)", re.IGNORECASE)

    for pr, files in open_prs:
        issue_num: int | None = None
        for text in (pr.head_branch, pr.title, pr.body[:400]):
            m = issue_ref_re.search(text)
            if m:
                issue_num = int(m.group(1))
                break

        direct_hits: list[str] = []
        soft_hits: list[str] = []
        for fpath in files:
            for hs in hotspots:
                if _match_glob(fpath, hs.path):
                    if hs.kind == "sequential_migration":
                        direct_hits.append(fpath)
                    else:
                        soft_hits.append(fpath)

        if direct_hits:
            results.append(
                OpenPRCollision(
                    pr_number=pr.number,
                    issue_number=issue_num,
                    pr_title=pr.title,
                    severity="direct",
                    overlapping_paths=sorted(set(direct_hits)),
                    recommendation=(
                        f"Touches sequential hotspot ({', '.join(sorted(set(direct_hits))[:2])}). "
                        f"Reserve next sequence slot and sequence dependent stories after PR #{pr.number}."
                    ),
                    pinned_dependency=issue_num is not None,
                )
            )
        elif soft_hits:
            results.append(
                OpenPRCollision(
                    pr_number=pr.number,
                    issue_number=issue_num,
                    pr_title=pr.title,
                    severity="soft",
                    overlapping_paths=sorted(set(soft_hits)),
                    recommendation=(
                        f"Touches shared router/state hotspot ({', '.join(sorted(set(soft_hits))[:2])}). "
                        "Note rebase point in stories touching these files."
                    ),
                    pinned_dependency=False,
                )
            )
        else:
            results.append(
                OpenPRCollision(
                    pr_number=pr.number,
                    issue_number=issue_num,
                    pr_title=pr.title,
                    severity="clear",
                    overlapping_paths=files[:5],
                    recommendation="No declared hotspot overlap — safe to run in parallel.",
                    pinned_dependency=False,
                )
            )

    return results


def toposort_draft_stories(stories: list[DraftStory]) -> tuple[list[DraftStory], str | None]:
    """Topologically sort draft stories by `depends_on_keys` and detect cycles or unknown keys."""
    by_key: dict[str, DraftStory] = {}
    for st in stories:
        key = st.key.strip()
        if not key:
            return stories, "Every drafted story must have a non-empty key."
        if key in by_key:
            return stories, f"Duplicate story key '{key}'."
        by_key[key] = st

    in_degree: dict[str, int] = {k: 0 for k in by_key}
    dependents: dict[str, list[str]] = {k: [] for k in by_key}
    for key, st in by_key.items():
        seen: set[str] = set()
        for dep in st.depends_on_keys:
            d = dep.strip()
            if not d or d in seen:
                continue
            if d not in by_key:
                return stories, f"Story '{key}' references unknown dependency key '{d}'."
            if d == key:
                return stories, f"Story '{key}' cannot depend on itself."
            seen.add(d)
            in_degree[key] += 1
            dependents[d].append(key)

    order_idx = {st.key.strip(): i for i, st in enumerate(stories)}
    ready = sorted([k for k, deg in in_degree.items() if deg == 0], key=lambda k: order_idx[k])
    ordered: list[DraftStory] = []
    waves: dict[str, int] = {}

    while ready:
        cur = ready.pop(0)
        st = by_key[cur]
        dep_waves = [waves.get(d.strip(), 0) for d in st.depends_on_keys if d.strip() in waves]
        waves[cur] = (max(dep_waves) + 1) if dep_waves else 1
        st.wave = waves[cur]
        ordered.append(st)
        for nxt in dependents[cur]:
            in_degree[nxt] -= 1
            if in_degree[nxt] == 0:
                ready.append(nxt)
                ready.sort(key=lambda k: order_idx[k])

    if len(ordered) != len(stories):
        return stories, "Circular dependency cycle detected among drafted stories."
    return ordered, None


def run_sanitization_scan(
    draft: RefinementDraft,
    sanitization_cfg: SanitizationConfig,
    *,
    force_enabled: bool = False,
) -> SanitizationResult:
    """Scan Epic and all Story cards for forbidden regexes (clean-room sanitization gate)."""
    if not (force_enabled or sanitization_cfg.enabled):
        return SanitizationResult(passed=True, findings=[])

    patterns = list(sanitization_cfg.forbidden_patterns)
    compiled: list[tuple[str, re.Pattern[str]]] = []
    for raw_pat in patterns:
        try:
            compiled.append((raw_pat, re.compile(raw_pat, re.IGNORECASE)))
        except re.error:
            continue

    findings: list[SanitizationFinding] = []
    if not compiled:
        return SanitizationResult(passed=True, findings=[])

    epic_blob = f"{draft.epic.title}\n{draft.epic.summary}"
    for raw_pat, rx in compiled:
        m = rx.search(epic_blob)
        if m:
            findings.append(
                SanitizationFinding(story_key="EPIC", pattern=raw_pat, matched_text=m.group(0))
            )

    for st in draft.stories:
        blob = "\n".join(
            [
                st.title,
                st.problem_goal,
                st.contract_spec,
                *st.invariants,
                *st.non_goals,
                *st.adversarial_edge_cases,
                *st.acceptance_criteria,
            ]
        )
        for raw_pat, rx in compiled:
            m = rx.search(blob)
            if m:
                findings.append(
                    SanitizationFinding(
                        story_key=st.key,
                        pattern=raw_pat,
                        matched_text=m.group(0),
                    )
                )

    return SanitizationResult(passed=len(findings) == 0, findings=findings)


def run_deterministic_dor_checks(
    *,
    draft: RefinementDraft,
    grounding: GroundingReport | None,
    repo_path: Path | None,
    repo_context: RepoRefinementContext | None,
    sanitization_enabled: bool = False,
) -> DoRAuditReport:
    """Run fast, zero-token deterministic checks across all 10 Definition-of-Ready gates."""
    _, dag_error = toposort_draft_stories(draft.stories)
    sanitization_cfg = (
        repo_context.target_config.refinement.sanitization
        if repo_context is not None
        else SanitizationConfig()
    )
    sanitization = run_sanitization_scan(
        draft,
        sanitization_cfg,
        force_enabled=sanitization_enabled,
    )
    san_by_story: dict[str, list[SanitizationFinding]] = {}
    for f in sanitization.findings:
        san_by_story.setdefault(f.story_key, []).append(f)

    expected_cmds: list[str] = []
    if repo_context is not None:
        expected_cmds = [cmd for _, cmd in repo_context.target_config.commands.ordered_verification_steps()]
    elif grounding is not None and grounding.verification_commands:
        expected_cmds = [v for v in grounding.verification_commands.values() if v.strip()]

    pinned_direct_issues: set[int] = set()
    direct_collision_paths: dict[str, OpenPRCollision] = {}
    if grounding is not None:
        for col in grounding.open_pr_collisions:
            if col.severity == "direct":
                if col.pinned_dependency and col.issue_number:
                    pinned_direct_issues.add(col.issue_number)
                for p in col.overlapping_paths:
                    direct_collision_paths[p] = col

    story_reports: list[StoryDoRReport] = []
    fail_count = 0
    warn_count = 0

    for st in draft.stories:
        gates: list[DoRGateResult] = []

        # Gate 1: Human-Story PR sized?
        mig_paths = [m for m in st.target_modules if _MIGRATION_PATH_RE.search(m)]
        story_subsystems = extract_subsystems(st.target_modules)
        story_est_loc = parse_estimated_loc_hint(
            f"{st.problem_goal}\n{st.contract_spec}",
            None,
        )
        if len(mig_paths) > 1:
            gates.append(
                DoRGateResult(
                    gate_id=1,
                    status="fail",
                    source="deterministic",
                    evidence=f"Story declares {len(mig_paths)} migrations ({', '.join(mig_paths)}); max 1 per story.",
                    fix_hint="Split into sequential stories with at most 1 migration each.",
                )
            )
        elif len(story_subsystems) > 3:
            gates.append(
                DoRGateResult(
                    gate_id=1,
                    status="fail",
                    source="deterministic",
                    evidence=(
                        f"Story spans {len(story_subsystems)} subsystems "
                        f"({', '.join(story_subsystems[:5])}); max 3 per single-PR human story."
                    ),
                    fix_hint="Split independent multi-subsystem features into separate Stories.",
                )
            )
        elif story_est_loc > 2500:
            gates.append(
                DoRGateResult(
                    gate_id=1,
                    status="fail",
                    source="deterministic",
                    evidence=(
                        f"Story estimated scope (~{story_est_loc} LOC) exceeds the 2,500 LOC "
                        "single-PR ceiling."
                    ),
                    fix_hint="Split epic-sized scope into cohesive feature Stories (~300-1,500 LOC each).",
                )
            )
        elif len(st.target_modules) > 16:
            gates.append(
                DoRGateResult(
                    gate_id=1,
                    status="warn",
                    source="deterministic",
                    evidence=(
                        f"Story lists {len(st.target_modules)} target modules across "
                        f"{len(story_subsystems)} subsystem(s) — verify this is one cohesive feature rather than multiple unrelated capabilities."
                    ),
                    fix_hint="Keep cohesive features together (multi-step Build decomposes internally), and split only if bundling independent features.",
                )
            )
        else:
            gates.append(
                DoRGateResult(
                    gate_id=1,
                    status="pass",
                    source="deterministic",
                    evidence=(
                        f"Scoped to {len(st.target_modules)} module(s), "
                        f"{len(story_subsystems)} subsystem(s), and {len(mig_paths)} migration(s)."
                    ),
                )
            )

        # Gate 2: Dependencies explicit & acyclic?
        if dag_error:
            gates.append(
                DoRGateResult(
                    gate_id=2,
                    status="fail",
                    source="deterministic",
                    evidence=dag_error,
                    fix_hint="Fix depends_on_keys to form a valid acyclic DAG.",
                )
            )
        else:
            gates.append(
                DoRGateResult(
                    gate_id=2,
                    status="pass",
                    source="deterministic",
                    evidence=f"Acyclic DAG verified (wave {st.wave}; deps={st.depends_on_keys or ['none']}).",
                )
            )

        # Gate 3: Zero architectural ambiguity?
        if not st.contract_spec.strip():
            gates.append(
                DoRGateResult(
                    gate_id=3,
                    status="fail",
                    source="deterministic",
                    evidence="Schema / API / Wire Contract section is empty.",
                    fix_hint="Specify exact routes, types, status/error codes, or internal contract.",
                )
            )
        else:
            gates.append(
                DoRGateResult(
                    gate_id=3,
                    status="pass",
                    source="deterministic",
                    evidence="Explicit contract specification present.",
                )
            )

        # Gate 4: Exact target modules named & verified?
        if not st.target_modules:
            gates.append(
                DoRGateResult(
                    gate_id=4,
                    status="fail",
                    source="deterministic",
                    evidence="No target_modules listed.",
                    fix_hint="Ground exact file/module paths against origin/main.",
                )
            )
        elif repo_path is not None and repo_path.is_dir():
            missing: list[str] = []
            for mod in st.target_modules:
                clean = mod.split("*")[0].rstrip("/")
                if not clean:
                    continue
                target_p = repo_path / clean
                # Allow new files if their parent directory exists in the repo
                if not target_p.exists() and not target_p.parent.exists():
                    missing.append(mod)
            if missing:
                gates.append(
                    DoRGateResult(
                        gate_id=4,
                        status="warn",
                        source="deterministic",
                        evidence=f"Parent directory not found on main for: {', '.join(missing[:3])}",
                        fix_hint="Verify module paths against the checked-out repository.",
                    )
                )
            else:
                gates.append(
                    DoRGateResult(
                        gate_id=4,
                        status="pass",
                        source="deterministic",
                        evidence=f"All {len(st.target_modules)} target module paths verified against repo.",
                    )
                )
        else:
            gates.append(
                DoRGateResult(
                    gate_id=4,
                    status="pass",
                    source="deterministic",
                    evidence=f"{len(st.target_modules)} exact target module path(s) listed.",
                )
            )

        # Gate 5: Frozen boundaries stated?
        if not st.frozen_boundaries:
            gates.append(
                DoRGateResult(
                    gate_id=5,
                    status="fail",
                    source="deterministic",
                    evidence="No frozen_boundaries specified.",
                    fix_hint="List untouchable security/config files and non-goals explicitly.",
                )
            )
        else:
            gates.append(
                DoRGateResult(
                    gate_id=5,
                    status="pass",
                    source="deterministic",
                    evidence=f"{len(st.frozen_boundaries)} frozen boundary path(s) & {len(st.non_goals)} non-goal(s) declared.",
                )
            )

        # Gate 6: Negative / adversarial cases listed?
        if len(st.adversarial_edge_cases) < 3:
            gates.append(
                DoRGateResult(
                    gate_id=6,
                    status="fail",
                    source="deterministic",
                    evidence=f"Only {len(st.adversarial_edge_cases)} adversarial edge case(s) listed (minimum 3 required).",
                    fix_hint="Add concrete failure/race/tamper/boundary edge cases with expected error codes.",
                )
            )
        else:
            gates.append(
                DoRGateResult(
                    gate_id=6,
                    status="pass",
                    source="deterministic",
                    evidence=f"{len(st.adversarial_edge_cases)} concrete adversarial edge cases specified.",
                )
            )

        # Gate 7: Objective Acceptance Criteria?
        vague_hits: list[str] = []
        for ac in st.acceptance_criteria:
            for pat in _VAGUE_AC_PATTERNS:
                m = pat.search(ac)
                if m:
                    vague_hits.append(m.group(0))
        if len(st.acceptance_criteria) < 2:
            gates.append(
                DoRGateResult(
                    gate_id=7,
                    status="fail",
                    source="deterministic",
                    evidence="Fewer than 2 Acceptance Criteria defined.",
                    fix_hint="Add concrete positive + negative test Acceptance Criteria.",
                )
            )
        elif vague_hits:
            gates.append(
                DoRGateResult(
                    gate_id=7,
                    status="fail",
                    source="deterministic",
                    evidence=f"Subjective wording detected in AC: {', '.join(repr(v) for v in vague_hits)}.",
                    fix_hint="Rewrite vague wording into verifiable test assertions and exact error codes.",
                )
            )
        else:
            gates.append(
                DoRGateResult(
                    gate_id=7,
                    status="pass",
                    source="deterministic",
                    evidence=f"{len(st.acceptance_criteria)} objective Acceptance Criteria defined.",
                )
            )

        # Gate 8: No hidden collision with open PRs?
        unsequenced: list[str] = []
        for mod in st.target_modules:
            for col_path, col in direct_collision_paths.items():
                if (
                    (mod == col_path or Path(mod).parent == Path(col_path).parent)
                    and col.issue_number
                    and col.issue_number not in st.depends_on_issues
                ):
                    unsequenced.append(f"PR #{col.pr_number} (#{col.issue_number}) on {col_path}")
        if unsequenced:
            gates.append(
                DoRGateResult(
                    gate_id=8,
                    status="fail",
                    source="deterministic",
                    evidence=f"Direct open-PR hotspot overlap not sequenced: {'; '.join(unsequenced[:2])}.",
                    fix_hint="Add prerequisite issue number to depends_on_issues or adjust sequence slot.",
                )
            )
        else:
            gates.append(
                DoRGateResult(
                    gate_id=8,
                    status="pass",
                    source="deterministic",
                    evidence="No unsequenced direct collisions with active open PRs.",
                )
            )

        # Gate 9: Verification commands stated?
        combined_verify = " ".join([*st.verification_commands, *st.acceptance_criteria])
        if not st.verification_commands and not any(c in combined_verify for c in expected_cmds):
            gates.append(
                DoRGateResult(
                    gate_id=9,
                    status="fail",
                    source="deterministic",
                    evidence="No verification commands specified.",
                    fix_hint="Include the repository's lint, test, and security audit commands.",
                )
            )
        elif expected_cmds and not any(cmd in combined_verify for cmd in expected_cmds):
            gates.append(
                DoRGateResult(
                    gate_id=9,
                    status="warn",
                    source="deterministic",
                    evidence="Repository default verification command(s) from .factory.yml not explicitly referenced.",
                    fix_hint=f"Include `{expected_cmds[0]}` in verification_commands.",
                )
            )
        else:
            gates.append(
                DoRGateResult(
                    gate_id=9,
                    status="pass",
                    source="deterministic",
                    evidence="Explicit verification commands included.",
                )
            )

        # Gate 10: Tracker metadata & sanitization?
        meta_issues: list[str] = []
        if not st.title.strip().startswith("[Story]"):
            meta_issues.append("Title should start with `[Story]`")
        if "story" not in {lbl.lower() for lbl in st.labels}:
            meta_issues.append("Missing `story` label")
        if san_by_story.get(st.key) or san_by_story.get("EPIC"):
            meta_issues.append("Sanitization scan found forbidden pattern match")
        if meta_issues:
            gates.append(
                DoRGateResult(
                    gate_id=10,
                    status="fail",
                    source="deterministic",
                    evidence="; ".join(meta_issues),
                    fix_hint="Apply `[Story]` prefix, required labels, and remove leaked references.",
                )
            )
        else:
            gates.append(
                DoRGateResult(
                    gate_id=10,
                    status="pass",
                    source="deterministic",
                    evidence="Title prefix, priority/labels, and clean-room sanitization verified.",
                )
            )

        st_fails = sum(1 for g in gates if g.status == "fail")
        st_warns = sum(1 for g in gates if g.status == "warn")
        fail_count += st_fails
        warn_count += st_warns
        story_reports.append(
            StoryDoRReport(story_key=st.key, passed=st_fails == 0, gates=gates)
        )

    return DoRAuditReport(
        overall_passed=fail_count == 0 and len(story_reports) > 0,
        failing_gate_count=fail_count,
        warning_gate_count=warn_count,
        stories=story_reports,
        sanitization=sanitization,
        summary=(
            f"Deterministic 10-point DoR scan across {len(story_reports)} story/stories: "
            f"{fail_count} failure(s), {warn_count} warning(s)."
        ),
        auditor_model="deterministic",
    )


def merge_dor_reports(
    deterministic: DoRAuditReport,
    auditor: DoRAuditReport | None,
) -> DoRAuditReport:
    """Fail-closed merge of deterministic checks and cold-context frontier DoR audit."""
    if auditor is None:
        return deterministic

    rank: dict[GateStatus, int] = {"pass": 0, "warn": 1, "fail": 2}
    auditor_by_key = {s.story_key: {g.gate_id: g for g in s.gates} for s in auditor.stories}

    merged_stories: list[StoryDoRReport] = []
    fail_count = 0
    warn_count = 0

    for det_story in deterministic.stories:
        aud_gates = auditor_by_key.get(det_story.story_key, {})
        merged_gates: list[DoRGateResult] = []
        for det_g in det_story.gates:
            aud_g = aud_gates.get(det_g.gate_id)
            if aud_g is None:
                merged_gates.append(det_g)
                continue
            worst = det_g if rank[det_g.status] >= rank[aud_g.status] else aud_g
            evidence_parts = [p for p in (det_g.evidence, aud_g.evidence) if p and p != det_g.evidence]
            merged_evidence = det_g.evidence
            if aud_g.evidence and aud_g.evidence != det_g.evidence:
                merged_evidence = (
                    f"{det_g.evidence} | Auditor: {aud_g.evidence}"
                    if det_g.evidence
                    else aud_g.evidence
                )
            elif evidence_parts:
                merged_evidence = " | ".join(evidence_parts)
            merged_gates.append(
                DoRGateResult(
                    gate_id=det_g.gate_id,
                    status=worst.status,
                    source="hybrid",
                    evidence=merged_evidence,
                    fix_hint=worst.fix_hint or aud_g.fix_hint or det_g.fix_hint,
                )
            )
        st_fails = sum(1 for g in merged_gates if g.status == "fail")
        st_warns = sum(1 for g in merged_gates if g.status == "warn")
        fail_count += st_fails
        warn_count += st_warns
        merged_stories.append(
            StoryDoRReport(
                story_key=det_story.story_key,
                passed=st_fails == 0,
                gates=merged_gates,
            )
        )

    return DoRAuditReport(
        overall_passed=fail_count == 0 and deterministic.sanitization.passed and len(merged_stories) > 0,
        failing_gate_count=fail_count,
        warning_gate_count=warn_count,
        stories=merged_stories,
        sanitization=deterministic.sanitization,
        summary=auditor.summary or deterministic.summary,
        auditor_model=auditor.auditor_model or "hybrid",
    )


def list_repo_files(repo_path: Path, *, max_files: int = 4000) -> list[str]:
    """Return sorted POSIX-relative tracked/source file paths inside `repo_path`."""
    if not repo_path.is_dir():
        return []
    if (repo_path / ".git").exists():
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_path), "ls-files"],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                files = [
                    line.strip().replace("\\", "/")
                    for line in proc.stdout.splitlines()
                    if line.strip()
                ]
                if files:
                    return sorted(files)[:max_files]
        except (OSError, subprocess.TimeoutExpired):
            pass

    found: list[str] = []
    for root, dirs, filenames in os.walk(repo_path):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_WALK_DIRS)
        rel_root = Path(root).relative_to(repo_path)
        for fname in sorted(filenames):
            rel = str((rel_root / fname) if str(rel_root) != "." else Path(fname)).replace("\\", "/")
            found.append(rel)
            if len(found) >= max_files:
                return found
    return found


def _infer_module_role(rel_path: str) -> str:
    lower = rel_path.lower()
    if _MIGRATION_PATH_RE.search(lower) or lower.endswith(".sql"):
        return "SQL schema migration"
    if "/tests/" in f"/{lower}" or Path(lower).name.startswith("test_") or lower.endswith("_test.rs") or lower.endswith(".test.ts"):
        return "Automated test suite"
    if any(tok in lower for tok in ("router", "routes", "http", "server", "api", "handler", "endpoint")):
        return "HTTP / API router & handlers"
    if any(tok in lower for tok in ("crypto", "auth", "token", "signing", "keystore", "security")):
        return "Security / cryptography module"
    if any(tok in lower for tok in ("storage", "store", "db", "repo", "postgres", "sqlite", "s3", "webdav", "drive")):
        return "Storage / persistence module"
    if any(tok in lower for tok in ("cli", "main.rs", "main.py", "bin/")):
        return "CLI / application entrypoint"
    if lower.endswith((".tsx", ".jsx", ".css", ".html", ".svelte", ".vue")):
        return "UI component / frontend"
    if any(tok in lower for tok in ("config", "settings", "model", "schema", "types")):
        return "Configuration / domain models"
    if lower.endswith(".sh"):
        return "Verification / automation script"
    return "Source module"


def _extract_input_keywords(text: str) -> list[str]:
    """Extract normalized search tokens (including CamelCase / snake_case sub-tokens)."""
    raw_tokens = re.findall(r"[A-Za-z][A-Za-z0-9_]{2,}", text)
    keywords: list[str] = []
    seen: set[str] = set()
    for raw in raw_tokens:
        # Split CamelCase and snake_case into parts
        split_camel = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", raw)
        candidates = [raw.lower(), *(p.lower() for p in split_camel.split("_") if p)]
        for tok in candidates:
            if len(tok) < 3 or tok in _STOP_WORDS or tok in seen:
                continue
            seen.add(tok)
            keywords.append(tok)
    return keywords[:40]


def _subsystem_key(rel_path: str) -> str:
    """Derive a coarse subsystem/crate/package identifier from a relative module path."""
    parts = [p for p in rel_path.replace("\\", "/").lstrip("./").split("/") if p]
    if not parts:
        return "root"
    if parts[0] in {"crates", "packages", "services", "apps"} and len(parts) >= 2:
        return f"{parts[0]}/{parts[1]}"
    if parts[0] == "src" and len(parts) >= 3:
        return f"{parts[0]}/{parts[1]}/{parts[2]}" if parts[1] == "vibefab" else f"{parts[0]}/{parts[1]}"
    if parts[0] == "src" and len(parts) >= 2:
        return f"src/{parts[1]}"
    return parts[0]


def discover_candidate_modules(
    repo_path: Path | None,
    title: str,
    raw_input: str,
    *,
    max_candidates: int = 12,
) -> list[CandidateModule]:
    """Deterministically match candidate repository modules from explicit paths and keywords."""
    combined = f"{title}\n{raw_input}"
    repo_files = list_repo_files(repo_path) if repo_path is not None else []
    repo_file_set = set(repo_files)

    results: list[CandidateModule] = []
    seen_paths: set[str] = set()

    def _add(path: str, *, role: str = "", pattern_notes: str = "", exists: bool = True) -> None:
        norm = path.strip().replace("\\", "/").lstrip("./").rstrip("/")
        if not norm or norm in seen_paths:
            return
        seen_paths.add(norm)
        results.append(
            CandidateModule(
                path=norm,
                role=role or _infer_module_role(norm),
                pattern_notes=pattern_notes,
                exists_on_main=exists,
            )
        )

    # 1. Explicit path mentions from title / raw_input (highest confidence)
    for m in _PATH_MENTION_RE.finditer(combined):
        raw_p = (m.group(1) or m.group(2) or "").strip()
        if not raw_p or raw_p.startswith(("http://", "https://")):
            continue
        norm_p = raw_p.replace("\\", "/").lstrip("./").rstrip("/")
        # Skip obvious non-paths like version numbers or URLs
        if "://" in norm_p or norm_p.startswith("/api/"):
            continue
        if norm_p in repo_file_set:
            _add(norm_p, pattern_notes="Explicitly referenced in input", exists=True)
            continue
        # Suffix match against tracked repo files (e.g. `server/http.rs` -> `crates/veil-server/src/http.rs`)
        suffix_hits = [f for f in repo_files if f.endswith("/" + norm_p)]
        if suffix_hits:
            for hit in suffix_hits[:2]:
                _add(hit, pattern_notes="Matched path mention from input", exists=True)
            continue
        if repo_path is not None:
            target = repo_path / norm_p
            if target.is_dir():
                dir_prefix = norm_p + "/"
                dir_files = [
                    f
                    for f in repo_files
                    if f.startswith(dir_prefix) and Path(f).suffix.lower() in _SOURCE_EXTENSIONS
                ]
                for hit in dir_files[:3]:
                    _add(hit, pattern_notes=f"Inside referenced directory `{norm_p}`", exists=True)
            elif "*" not in norm_p and target.parent.is_dir() and norm_p.count("/") >= 1:
                _add(
                    norm_p,
                    role="Proposed new module",
                    pattern_notes="Referenced in input; parent directory exists on main",
                    exists=False,
                )
        elif "." in Path(norm_p).name:
            _add(norm_p, pattern_notes="Explicitly referenced in input", exists=True)

        if len(results) >= max_candidates:
            return results[:max_candidates]

    if not repo_files:
        return results[:max_candidates]

    # 2. Keyword scoring against tracked source files
    keywords = _extract_input_keywords(combined)
    if keywords:
        scored: list[tuple[int, str]] = []
        for fpath in repo_files:
            if fpath in seen_paths:
                continue
            ext = Path(fpath).suffix.lower()
            if ext not in _SOURCE_EXTENSIONS:
                continue
            lower_path = fpath.lower()
            stem = Path(lower_path).stem
            segments = set(re.split(r"[/._-]+", lower_path))
            score = 0
            for kw in keywords:
                if kw == stem:
                    score += 6
                elif kw in segments:
                    score += 4
                elif len(kw) >= 4 and kw in lower_path:
                    score += 2
            if score > 0:
                # Slight boost for core source files over lock/config files
                if ext in {".rs", ".py", ".ts", ".tsx", ".go"}:
                    score += 1
                scored.append((score, fpath))

        scored.sort(key=lambda item: (-item[0], len(item[1]), item[1]))
        for score, fpath in scored:
            if len(results) >= max_candidates:
                break
            _add(
                fpath,
                pattern_notes=f"Keyword match (score={score})",
                exists=True,
            )

    return results[:max_candidates]


def _next_adr_path(repo_path: Path | None, adr_dir: str, title: str) -> str:
    clean_dir = (adr_dir or "docs/adr").strip().strip("/") or "docs/adr"
    highest = 0
    if repo_path is not None:
        d = repo_path / clean_dir
        if d.is_dir():
            for entry in d.iterdir():
                if not entry.is_file():
                    continue
                m = _ADR_NUM_RE.match(entry.name)
                if m:
                    highest = max(highest, int(m.group(1)))
    slug = re.sub(r"[^a-z0-9]+", "-", (title or "design").lower()).strip("-")[:36] or "design"
    return f"{clean_dir}/ADR-{highest + 1:04d}-{slug}.md"


def build_deterministic_grounding(
    *,
    session: RefinementSession,
    repo_path: Path | None,
    repo_context: RepoRefinementContext | None,
    open_prs: list[tuple[PullRequestInfo, list[str]]],
    base_sha: str = "",
) -> GroundingReport:
    """Build Stage 2 `GroundingReport` purely deterministically (0 Frontier tokens, <2s)."""
    hotspots = (
        repo_context.target_config.refinement.collision_hotspots
        if repo_context is not None
        else []
    )
    candidates = discover_candidate_modules(repo_path, session.title, session.raw_input)
    sequences = probe_sequence_counters(repo_path, hotspots) if repo_path is not None else []
    collisions = probe_open_pr_collisions(open_prs, hotspots)

    # Cross-check open PR touched files against candidate modules so direct/soft file overlap
    # is flagged even when a file is not declared in `.vibefab.yml` collision_hotspots.
    candidate_paths = {m.path for m in candidates}
    candidate_dirs = {str(Path(m.path).parent) for m in candidates if "/" in m.path}
    files_by_pr = {pr.number: files for pr, files in open_prs}
    enriched_collisions: list[OpenPRCollision] = []
    for col in collisions:
        pr_files = files_by_pr.get(col.pr_number, [])
        exact_overlap = sorted(set(pr_files) & candidate_paths)
        dir_overlap = sorted(
            f for f in pr_files if str(Path(f).parent) in candidate_dirs and f not in exact_overlap
        )
        if col.severity == "clear" and (exact_overlap or dir_overlap):
            overlaps = (exact_overlap or dir_overlap)[:6]
            enriched_collisions.append(
                col.model_copy(
                    update={
                        "severity": "soft",
                        "overlapping_paths": overlaps,
                        "recommendation": (
                            f"Touches candidate module area ({', '.join(overlaps[:2])}); "
                            "coordinate rebase point before merging."
                        ),
                    }
                )
            )
        elif exact_overlap:
            merged_paths = list(dict.fromkeys([*col.overlapping_paths, *exact_overlap]))[:8]
            enriched_collisions.append(
                col.model_copy(update={"overlapping_paths": merged_paths})
            )
        else:
            enriched_collisions.append(col)

    source_label = repo_context.target_config.source if repo_context is not None else ".vibefab.yml"
    frozen_items = [
        FrozenBoundaryItem(
            path=p,
            source=source_label,
            reason="Protected / frozen repository boundary",
        )
        for p in (repo_context.frozen_boundaries if repo_context is not None else [])
    ]
    verify_cmds = (
        dict(repo_context.target_config.commands.ordered_verification_steps())
        if repo_context is not None
        else {}
    )

    # Deterministic ADR trigger evaluation
    subsystems = sorted({_subsystem_key(m.path) for m in candidates})
    adr_reasons: list[str] = []
    adr_triggers = (
        repo_context.target_config.refinement.adr_triggers if repo_context is not None else None
    )
    adr_dir = (
        repo_context.target_config.refinement.adr_dir if repo_context is not None else "docs/adr"
    )
    combined_lower = f"{session.title}\n{session.raw_input}".lower()
    if adr_triggers is not None:
        if len(subsystems) >= adr_triggers.min_subsystems:
            adr_reasons.append(
                f"Spans {len(subsystems)} subsystems ({', '.join(subsystems[:4])})"
            )
        matched_kw = [kw for kw in adr_triggers.keywords if kw.strip() and kw.lower() in combined_lower]
        if matched_kw:
            adr_reasons.append(f"Matches ADR trigger keywords: {', '.join(matched_kw[:4])}")

    if session.adr_policy == "inline_with_stories":
        adr_recommended = False
    elif session.adr_policy == "adr_pr_first":
        adr_recommended = True
    else:
        adr_recommended = bool(
            adr_reasons and session.mode not in ("bug", "existing_issue")
        )

    adr_assessment = ADRAssessment(
        recommended=adr_recommended,
        reasons=adr_reasons,
        suggested_adr_path=_next_adr_path(repo_path, adr_dir, session.title),
    )

    detected_stack = repo_context.target_config.stack if repo_context is not None else "generic"
    agent_files = [a.path for a in repo_context.agent_files] if repo_context is not None else []
    overlay = (
        repo_context.overlay_skill.path
        if (repo_context is not None and repo_context.overlay_skill is not None)
        else None
    )
    factory_yml_found = bool(
        repo_context is not None
        and repo_context.target_config.source.startswith((".vibefab", ".factory"))
    )

    direct_count = sum(1 for c in enriched_collisions if c.severity == "direct")
    soft_count = sum(1 for c in enriched_collisions if c.severity == "soft")
    summary = (
        f"Deterministic grounding on `{session.repo_full_name}` ({detected_stack} @ "
        f"{base_sha or session.base_sha or 'HEAD'}, 0 Frontier tokens): "
        f"{len(candidates)} candidate module(s), {len(sequences)} sequence counter(s), "
        f"{len(frozen_items)} frozen boundary rule(s), "
        f"{direct_count} direct / {soft_count} soft open-PR collision(s)."
    )

    return GroundingReport(
        base_sha=base_sha or session.base_sha,
        detected_stack=detected_stack,
        grounding_mode="deterministic",
        discovered_agent_files=agent_files,
        overlay_skill=overlay,
        factory_yml_found=factory_yml_found,
        candidate_modules=candidates,
        sequence_counters=sequences,
        open_pr_collisions=enriched_collisions,
        frozen_boundaries=frozen_items,
        verification_commands=verify_cmds,
        adr_assessment=adr_assessment,
        summary=summary,
    )


def resolve_effective_refinement_depth(
    session: RefinementSession,
    *,
    default_depth: Literal["auto", "fast", "guided", "full"] = "fast",
) -> Literal["fast", "full"]:
    """Resolve whether a RefinementSession should use 1-Shot `fast` or Guided/Full mode."""
    requested = session.refinement_depth or default_depth
    if requested == "fast":
        return "fast"
    if requested in ("guided", "full"):
        return "full"

    # `auto` routing rule:
    # - Fast 1-shot for well-defined bugs, security findings, and existing issue re-slices.
    # - Fast 1-shot for narrow single-component initiatives without Grill Me / ADR triggers.
    # - Guided Spec for ambiguous multi-subsystem ideas / refactor Epics.
    if session.mode in ("bug", "security", "existing_issue"):
        return "fast"

    if session.grill_enabled:
        return "full"

    if session.grounding is not None:
        g = session.grounding
        subsystems = {_subsystem_key(m.path) for m in g.candidate_modules}
        if (
            1 <= len(subsystems) <= 1
            and len(g.candidate_modules) <= 4
            and not g.adr_assessment.recommended
        ):
            return "fast"

    return "full"


def repair_draft_deterministically(
    draft: RefinementDraft,
    *,
    grounding: GroundingReport | None,
    repo_context: RepoRefinementContext | None,
) -> tuple[RefinementDraft, list[str]]:
    """Repair trivial deterministic DoR omissions in Python (0 Frontier tokens)."""
    repaired = draft.model_copy(deep=True)
    notes: list[str] = []

    fallback_frozen: list[str] = []
    if grounding is not None and grounding.frozen_boundaries:
        fallback_frozen = [f.path for f in grounding.frozen_boundaries if f.path.strip()]
    elif repo_context is not None and repo_context.frozen_boundaries:
        fallback_frozen = [p for p in repo_context.frozen_boundaries if p.strip()]
    if not fallback_frozen:
        fallback_frozen = [".github/workflows/**"]

    fallback_verify: list[str] = []
    if repo_context is not None:
        fallback_verify = [
            cmd for _, cmd in repo_context.target_config.commands.ordered_verification_steps()
        ]
    elif grounding is not None and grounding.verification_commands:
        fallback_verify = [v.strip() for v in grounding.verification_commands.values() if v.strip()]

    direct_collision_paths: dict[str, OpenPRCollision] = {}
    if grounding is not None:
        for col in grounding.open_pr_collisions:
            if col.severity == "direct" and col.issue_number is not None:
                for p in col.overlapping_paths:
                    direct_collision_paths[p] = col

    for st in repaired.stories:
        # 1. Normalize [Story] title prefix (Gate 10)
        clean_title = st.title.strip()
        if not clean_title:
            st.title = f"[Story] {st.key}"
            notes.append(f"{st.key}: filled empty title")
        elif not clean_title.startswith("[Story]"):
            if clean_title.lower().startswith("[story]"):
                st.title = "[Story]" + clean_title[len("[story]") :]
            else:
                st.title = f"[Story] {clean_title}"
            notes.append(f"{st.key}: normalized `[Story]` title prefix")

        # 2. Ensure `story` label (Gate 10)
        if "story" not in {lbl.strip().lower() for lbl in st.labels if lbl.strip()}:
            st.labels = ["story", *[lbl.strip() for lbl in st.labels if lbl.strip()]]
            notes.append(f"{st.key}: added `story` label")

        # 3. Inject repo frozen_boundaries when missing (Gate 5)
        if not st.frozen_boundaries and fallback_frozen:
            st.frozen_boundaries = list(fallback_frozen)
            notes.append(f"{st.key}: injected {len(fallback_frozen)} repo frozen boundary rule(s)")

        # 4. Ensure non_goals has at least a clear scope guard (Gate 5)
        if not st.non_goals:
            st.non_goals = ["Unrelated refactoring or modifying files outside target_modules."]
            notes.append(f"{st.key}: added default non-goal boundary")

        # 5. Inject repo verification_commands when missing (Gate 9)
        if not st.verification_commands and fallback_verify:
            st.verification_commands = list(fallback_verify)
            notes.append(f"{st.key}: injected repo verification commands")

        # 6. Auto-sequence direct open-PR collisions (Gate 8)
        for mod in st.target_modules:
            for col_path, col in direct_collision_paths.items():
                if (
                    (mod == col_path or Path(mod).parent == Path(col_path).parent)
                    and col.issue_number is not None
                    and col.issue_number not in st.depends_on_issues
                ):
                    st.depends_on_issues.append(col.issue_number)
                    notes.append(
                        f"{st.key}: sequenced after #{col.issue_number} (direct PR #{col.pr_number} overlap)"
                    )

    ordered, dag_err = toposort_draft_stories(repaired.stories)
    if dag_err is None:
        repaired.stories = ordered

    return repaired, notes

