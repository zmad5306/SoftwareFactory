"""Deterministic repo probes, DAG validation, sanitization checks, and 10-point DoR engine."""

from __future__ import annotations

import fnmatch
import re
from pathlib import Path

from software_factory.config import CollisionHotspotConfig, SanitizationConfig
from software_factory.frontier.context import RepoGroomingContext
from software_factory.grooming.models import (
    DoRAuditReport,
    DoRGateResult,
    DraftStory,
    GateStatus,
    GroomingDraft,
    GroundingReport,
    OpenPRCollision,
    SanitizationFinding,
    SanitizationResult,
    SequenceCounter,
    StoryDoRReport,
)
from software_factory.models import PullRequestInfo

_VAGUE_AC_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bworks?\s+well\b", re.IGNORECASE),
    re.compile(r"\bclean\s+ui\b", re.IGNORECASE),
    re.compile(r"\bgood\s+ux\b", re.IGNORECASE),
    re.compile(r"\bhandles?\s+errors?\s+gracefully\b", re.IGNORECASE),
    re.compile(r"\bfast\s+and\s+reliable\b", re.IGNORECASE),
    re.compile(r"\bproperly\s+implemented\b", re.IGNORECASE),
)

_MIGRATION_PATH_RE = re.compile(r"(?:migrations?|alembic/versions)/\d+[_-]", re.IGNORECASE)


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

    # Auto-detect common migration folders if none declared
    for common in ("migrations", "alembic/versions", "db/migrations"):
        _scan_dir(f"migrations:{common}", repo_path / common, r"^(\d{3,6})[_-]")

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
    draft: GroomingDraft,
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
    draft: GroomingDraft,
    grounding: GroundingReport | None,
    repo_path: Path | None,
    repo_context: RepoGroomingContext | None,
    sanitization_enabled: bool = False,
) -> DoRAuditReport:
    """Run fast, zero-token deterministic checks across all 10 Definition-of-Ready gates."""
    _, dag_error = toposort_draft_stories(draft.stories)
    sanitization_cfg = (
        repo_context.target_config.grooming.sanitization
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

        # Gate 1: Single PR sized?
        mig_paths = [m for m in st.target_modules if _MIGRATION_PATH_RE.search(m)]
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
        elif len(st.target_modules) > 8:
            gates.append(
                DoRGateResult(
                    gate_id=1,
                    status="warn",
                    source="deterministic",
                    evidence=f"Story lists {len(st.target_modules)} target modules (target is 2-5 focused files).",
                    fix_hint="Consider splitting into smaller vertical or bottom-up stories.",
                )
            )
        else:
            gates.append(
                DoRGateResult(
                    gate_id=1,
                    status="pass",
                    source="deterministic",
                    evidence=f"Scoped to {len(st.target_modules)} module(s) and {len(mig_paths)} migration(s).",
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
