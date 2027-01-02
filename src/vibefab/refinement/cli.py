"""Full CLI parity for VibeFab Refinement Studio (`vibefab refine ...`)."""

from __future__ import annotations

import json
import logging
import re
import subprocess
import sys
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Annotated, Any, cast

import click
import typer
from rich.console import Console
from rich.logging import RichHandler
from rich.panel import Panel
from rich.table import Table
from typer.core import TyperGroup

from vibefab.audit import AuditStore
from vibefab.config import FactoryConfig, resolve_default_config_path
from vibefab.frontier import default_frontier_registry
from vibefab.github_client import RestGitHubClient
from vibefab.refinement.engine import RefinementEngine
from vibefab.refinement.models import (
    DOR_GATE_DEFINITIONS,
    ADRPolicyMode,
    DraftStory,
    PublishResult,
    RefinementDepth,
    RefinementDraft,
    RefinementGroundingMode,
    RefinementLesson,
    RefinementMode,
    RefinementSession,
    render_epic_markdown,
    render_story_markdown,
)
from vibefab.refinement.store import RefinementStore

console = Console()

_VALID_MODES: tuple[str, ...] = ("idea", "bug", "security", "existing_issue", "refactor")
_VALID_DEPTHS: tuple[str, ...] = ("auto", "fast", "guided", "full")
_VALID_GROUNDING_MODES: tuple[str, ...] = ("deterministic", "local", "frontier")
_VALID_ADR_POLICIES: tuple[str, ...] = ("auto", "adr_pr_first", "inline_with_stories")
_VALID_ADR_MODES: tuple[str, ...] = ("adr_pr_first", "inline_with_stories")
_VALID_REFINE_ACTIONS: tuple[str, ...] = (
    "tighten_edge_cases",
    "split",
    "check_collisions",
    "custom",
)
_VALID_LESSON_STATUSES: tuple[str, ...] = ("pending", "promoted", "dismissed")
_GATE_NAMES: dict[int, str] = {gid: name for gid, name, _ in DOR_GATE_DEFINITIONS}


class _RefineCommandGroup(TyperGroup):
    """Allow legacy/shorthand `vibefab refine "IDEA"` or `vibefab refine --issue N` alongside subcommands."""

    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        if args and args[0] not in ("-h", "--help") and self.get_command(ctx, args[0]) is None:
            args = ["run", *args]
        return super().parse_args(ctx, args)


refine_cli = typer.Typer(
    cls=_RefineCommandGroup,
    help=(
        "Refinement Studio CLI: repo grounding, Grill Me / Decision Cards, story slicing, "
        "10-point DoR audit & auto-fix, GitHub publishing, and lesson harvesting.\n\n"
        'Shorthand: `vibefab refine "Your idea"` or `vibefab refine --issue 42` '
        "routes to `vibefab refine run`."
    ),
    no_args_is_help=True,
)

lessons_cli = typer.Typer(
    help="List, harvest, promote, and dismiss standing refinement invariants from past runs.",
    no_args_is_help=True,
)
refine_cli.add_typer(lessons_cli, name="lessons")


# ---------------------------------------------------------------------------
# Internal Helpers: Logging, Config, Repo Resolution, Engine & Lookups
# ---------------------------------------------------------------------------


def _configure_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    handler = RichHandler(
        console=Console(stderr=True),
        show_path=False,
        rich_tracebacks=True,
        markup=False,
    )
    root = logging.getLogger("vibefab")
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)
    root.propagate = False
    for noisy in ("httpx", "httpcore", "LiteLLM", "litellm", "openai", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _load_config(config_path: Path | None) -> FactoryConfig:
    resolved = resolve_default_config_path(config_path)
    if not resolved.is_file():
        console.print(
            f"[red]Config file not found:[/red] {resolved}\n"
            "Copy `vibefab.example.yml` to `vibefab.yml` and set your target_repo."
        )
        raise typer.Exit(code=1)
    return FactoryConfig.from_yaml(resolved)


def _load_optional_config(config_path: Path | None) -> FactoryConfig:
    resolved = resolve_default_config_path(config_path)
    if resolved.is_file():
        return FactoryConfig.from_yaml(resolved)
    return FactoryConfig(target_repo="owner/repo")


def _git_remote_matches_repo(directory: Path, repo_full_name: str) -> bool:
    if not (directory / ".git").exists():
        return False
    try:
        proc = subprocess.run(
            ["git", "-C", str(directory), "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except OSError:
        return False
    if proc.returncode != 0:
        return False
    remote = proc.stdout.strip().lower().removesuffix(".git")
    return repo_full_name.strip("/").lower() in remote


def _resolve_repo_path(
    cfg: FactoryConfig,
    repo_full_name: str,
    explicit_repo_path: Path | None = None,
) -> Path | None:
    if explicit_repo_path is not None:
        resolved = explicit_repo_path.resolve()
        if not resolved.is_dir():
            console.print(f"[red]Repository path not found:[/red] {resolved}")
            raise typer.Exit(code=1)
        return resolved

    cwd = Path.cwd()
    if _git_remote_matches_repo(cwd, repo_full_name):
        return cwd

    owner_repo = repo_full_name.strip("/")
    safe_slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", owner_repo)
    managed_candidates = (
        cfg.refinement_worktrees_dir / safe_slug,
        cfg.workspaces_dir / safe_slug / "repo",
    )
    for cand in managed_candidates:
        if (cand / ".git").exists():
            return cand

    repo_short = owner_repo.split("/")[-1]
    for base in (cwd, cwd.parent):
        for cand in (base / owner_repo, base / repo_short):
            if cand != cwd and (cand / ".git").exists():
                return cand

    if (cwd / ".git").exists():
        return cwd
    return None


def _build_engine(
    cfg: FactoryConfig,
    *,
    repo_path: Path | None = None,
) -> tuple[RefinementEngine, RefinementStore, AuditStore, Callable[[], None]]:
    validated_repo: Path | None = None
    if repo_path is not None:
        validated_repo = repo_path.resolve()
        if not validated_repo.is_dir():
            console.print(f"[red]Repository path not found:[/red] {validated_repo}")
            raise typer.Exit(code=1)

    audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    store = RefinementStore(db_path=cfg.audit_db_path)
    gh_box: list[RestGitHubClient] = []

    def _github_provider() -> RestGitHubClient:
        if not gh_box:
            gh_box.append(
                RestGitHubClient(
                    repo=cfg.target_repo,
                    api_base=cfg.github.api_base,
                    github_config=cfg.github,
                    state_dir=cfg.state_dir,
                )
            )
        return gh_box[0]

    def _repo_resolver(repo_name: str) -> Path | None:
        return _resolve_repo_path(cfg, repo_name, explicit_repo_path=validated_repo)

    engine = RefinementEngine(
        config=cfg,
        store=store,
        github_provider=_github_provider,
        repo_path_resolver=_repo_resolver,
        audit_store=audit,
    )

    def _close() -> None:
        if gh_box and hasattr(gh_box[0], "close"):
            gh_box[0].close()

    return engine, store, audit, _close


def _require_session(store: RefinementStore, session_id: str) -> RefinementSession:
    token = session_id.strip()
    exact = store.get_session(token)
    if exact is not None:
        return exact

    matches = [
        s
        for s in store.list_sessions(limit=200)
        if s.id.startswith(token) or s.id.removeprefix("refine-").startswith(token)
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        ids = ", ".join(s.id for s in matches[:8])
        console.print(f"[red]Ambiguous session prefix '{token}':[/red] matches {ids}")
        raise typer.Exit(code=1)
    console.print(f"[red]Refinement session not found:[/red] {token}")
    raise typer.Exit(code=1)


def _require_lesson(store: RefinementStore, lesson_id: str) -> RefinementLesson:
    token = lesson_id.strip()
    exact = store.get_lesson(token)
    if exact is not None:
        return exact

    matches = [
        les
        for les in store.list_lessons()
        if les.id.startswith(token) or les.id.removeprefix("les-").startswith(token)
    ]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        ids = ", ".join(les.id for les in matches[:8])
        console.print(f"[red]Ambiguous lesson prefix '{token}':[/red] matches {ids}")
        raise typer.Exit(code=1)
    console.print(f"[red]Refinement lesson not found:[/red] {token}")
    raise typer.Exit(code=1)


def _validate_choice(name: str, value: str, allowed: tuple[str, ...]) -> str:
    clean = value.strip().lower()
    if clean not in allowed:
        console.print(
            f"[red]Invalid {name} '{value}'.[/red] Allowed values: {', '.join(allowed)}"
        )
        raise typer.Exit(code=2)
    return clean


def _read_text_input(inline: str | None, input_file: Path | None) -> str:
    parts: list[str] = []
    if inline and inline.strip():
        parts.append(inline.strip())
    if input_file is not None:
        if str(input_file) == "-":
            parts.append(sys.stdin.read().strip())
        else:
            if not input_file.is_file():
                console.print(f"[red]Input file not found:[/red] {input_file}")
                raise typer.Exit(code=1)
            parts.append(input_file.read_text(encoding="utf-8").strip())
    return "\n\n".join(p for p in parts if p)


def _parse_kv_pairs(items: list[str], flag_name: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    for raw in items:
        if "=" not in raw:
            console.print(f"[red]Invalid {flag_name} value '{raw}'.[/red] Expected KEY=VALUE.")
            raise typer.Exit(code=2)
        key, val = raw.split("=", 1)
        key = key.strip()
        if not key:
            console.print(f"[red]Empty key in {flag_name} value '{raw}'.[/red]")
            raise typer.Exit(code=2)
        parsed[key] = val.strip()
    return parsed


def _run_stage_guarded(
    engine: RefinementEngine,
    session_id: str,
    fn: Callable[[], RefinementSession],
) -> RefinementSession:
    try:
        return fn()
    except KeyboardInterrupt:
        engine.cancel_session(session_id, clear_stale=True)
        console.print(
            f"\n[yellow]Interrupted refinement stage for {session_id}. "
            f"Resume anytime with `vibefab refine resume {session_id}`.[/yellow]"
        )
        raise typer.Exit(code=130) from None
    except (KeyError, ValueError, RuntimeError) as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from None


def _emit_json(data: Any) -> None:
    typer.echo(json.dumps(data, indent=2, default=str))


# ---------------------------------------------------------------------------
# Rich Terminal Renderers
# ---------------------------------------------------------------------------


def _render_providers_table(cfg: FactoryConfig | None = None) -> None:
    provider_cfg = cfg.refinement.providers if cfg is not None else None
    table = Table(title="Registered Frontier Refinement Providers")
    table.add_column("Provider", style="cyan")
    table.add_column("Default Model")
    table.add_column("Resume")
    table.add_column("Stream")
    table.add_column("Availability")
    for item in default_frontier_registry.describe_providers(provider_cfg):
        caps = item["capabilities"]
        status_str = (
            f"[green]available[/green] ({item['detail']})"
            if item["available"]
            else f"[yellow]unavailable[/yellow] ({item['detail']})"
        )
        table.add_row(
            str(item["name"]),
            str(item["default_model"]),
            "yes" if caps["supports_session_resume"] else "no",
            "yes" if caps["supports_stream_events"] else "no",
            status_str,
        )
    console.print(table)


def _render_grounding(session: RefinementSession) -> None:
    g = session.grounding
    if g is None:
        console.print("[yellow]No grounding report yet.[/yellow]")
        return

    lines = [
        f"Stack: [bold]{g.detected_stack}[/bold] · Base SHA: [cyan]{g.base_sha or '-'}[/cyan] · "
        f"Config file: {'yes' if g.factory_yml_found else 'no'}",
        f"Agent files: {', '.join(g.discovered_agent_files) or '-'}",
        f"Overlay skill: {g.overlay_skill or '(none)'}",
    ]
    if g.summary:
        lines.append(f"Summary: {g.summary}")
    if g.adr_assessment.recommended:
        reasons = "; ".join(g.adr_assessment.reasons) or "cross-cutting architecture"
        lines.append(
            f"[yellow]ADR Recommended:[/yellow] {g.adr_assessment.suggested_adr_path or 'docs/adr/...'} ({reasons})"
        )
    console.print(Panel("\n".join(lines), title=f"Stage 2 Grounding — {session.id}", border_style="cyan"))

    if g.candidate_modules:
        mod_table = Table(title="Candidate Modules")
        mod_table.add_column("Path", style="cyan")
        mod_table.add_column("Exists")
        mod_table.add_column("Role")
        mod_table.add_column("Patterns")
        for m in g.candidate_modules:
            mod_table.add_row(
                m.path,
                "[green]yes[/green]" if m.exists_on_main else "[yellow]new[/yellow]",
                m.role,
                m.pattern_notes,
            )
        console.print(mod_table)

    if g.open_pr_collisions:
        col_table = Table(title="Open PR Collisions")
        col_table.add_column("PR", style="cyan")
        col_table.add_column("Severity")
        col_table.add_column("Overlapping Paths")
        col_table.add_column("Recommendation")
        for c in g.open_pr_collisions:
            sev_color = {"direct": "red", "soft": "yellow", "clear": "green"}.get(c.severity, "white")
            col_table.add_row(
                f"#{c.pr_number}" + (f" (Issue #{c.issue_number})" if c.issue_number else ""),
                f"[{sev_color}]{c.severity}[/{sev_color}]",
                ", ".join(c.overlapping_paths[:4]) or "-",
                c.recommendation,
            )
        console.print(col_table)

    if g.sequence_counters:
        seq_str = ", ".join(
            f"{s.name}: max={s.current_max} -> next={s.next_available} ({s.location})"
            for s in g.sequence_counters
        )
        console.print(f"[dim]Sequence counters:[/dim] {seq_str}")
    if g.frozen_boundaries:
        fb_str = ", ".join(f.path for f in g.frozen_boundaries)
        console.print(f"[dim]Frozen boundaries:[/dim] {fb_str}")


def _render_refinement(session: RefinementSession) -> None:
    ref = session.refinement
    if ref is None:
        console.print("[yellow]No Stage 3 refinement data yet.[/yellow]")
        return

    if ref.grill is not None and ref.grill.active:
        gr = ref.grill
        status = (
            "[green]Completed[/green]"
            if gr.completed
            else f"[yellow]In Progress (turn {gr.turn_count})[/yellow]"
        )
        body_lines = [f"Grill Me Status: {status}"]
        if gr.resolved_branches:
            body_lines.append(f"Resolved branches: {', '.join(gr.resolved_branches)}")
        if gr.remaining_branches:
            body_lines.append(f"Remaining branches: {', '.join(gr.remaining_branches)}")
        if gr.shared_understanding_summary:
            body_lines.append(f"\n{gr.shared_understanding_summary}")
        console.print(Panel("\n".join(body_lines), title="Stage 3 — Grill Me Interview", border_style="magenta"))

        if gr.exchanges:
            ex_table = Table(title="Locked Grill Me Q&A")
            ex_table.add_column("#", justify="right")
            ex_table.add_column("Branch", style="cyan")
            ex_table.add_column("Question")
            ex_table.add_column("Locked Answer", style="green")
            for ex in gr.exchanges:
                ex_table.add_row(str(ex.turn), ex.branch or "-", ex.question.question, ex.answer_summary)
            console.print(ex_table)

    if ref.decision_cards:
        dc_table = Table(title="Stage 3 — Architectural Decision Cards")
        dc_table.add_column("ID", style="cyan")
        dc_table.add_column("Title")
        dc_table.add_column("Selected / Custom Answer")
        for card in ref.decision_cards:
            if card.custom_answer:
                chosen = f"[green]Custom:[/green] {card.custom_answer}"
            elif card.selected_option_id:
                opt_label = next(
                    (o.label for o in card.options if o.id == card.selected_option_id),
                    card.selected_option_id,
                )
                chosen = f"[green]{card.selected_option_id}[/green] — {opt_label}"
            else:
                chosen = "[yellow](undecided)[/yellow]"
            dc_table.add_row(card.id, card.title, chosen)
        console.print(dc_table)

    if ref.inline_technical_decisions:
        console.print("[bold]Inline Technical Decisions:[/bold]")
        for item in ref.inline_technical_decisions:
            console.print(f"  - {item}")

    if ref.adr_proposal.required or ref.adr_proposal.markdown.strip():
        adr = ref.adr_proposal
        console.print(
            Panel(
                f"Required: {'yes' if adr.required else 'optional'} · "
                f"Delivery mode: [cyan]{session.adr_mode_selected}[/cyan]\n"
                f"Path: [bold]{adr.path or '(unset)'}[/bold]\n"
                f"Title: {adr.title or '(untitled)'}\n"
                f"Markdown length: {len(adr.markdown)} chars",
                title="Design ADR Proposal",
                border_style="yellow",
            )
        )


def _render_draft(
    session: RefinementSession,
    *,
    show_markdown: bool = False,
    story_key: str | None = None,
) -> None:
    draft = session.draft
    if draft is None or not draft.stories:
        console.print("[yellow]No drafted stories yet.[/yellow]")
        return

    if story_key is not None:
        story = next((s for s in draft.stories if s.key == story_key), None)
        if story is None:
            keys = ", ".join(s.key for s in draft.stories)
            console.print(f"[red]Story '{story_key}' not found.[/red] Available keys: {keys}")
            raise typer.Exit(code=1)
        if show_markdown:
            typer.echo(
                render_story_markdown(
                    story,
                    epic_title=draft.epic.title if draft.epic.create_epic else "",
                    adr_reference=draft.epic.adr_reference,
                )
            )
            return
        _render_single_story_detail(story)
        return

    epic = draft.epic
    epic_lines = [
        f"Create Epic: {'yes' if epic.create_epic else 'no'} · Title: [bold]{epic.title or session.title}[/bold]",
        f"Milestone: {epic.milestone or '(none)'} · Labels: {', '.join(epic.labels) or '-'}",
    ]
    if epic.adr_reference:
        epic_lines.append(f"ADR Reference: {epic.adr_reference}")
    if draft.rationale:
        epic_lines.append(f"Rationale: {draft.rationale}")
    console.print(Panel("\n".join(epic_lines), title=f"Stage 4 Draft — {len(draft.stories)} Story/Stories", border_style="cyan"))

    st_table = Table(title="Drafted Story DAG")
    st_table.add_column("Key", style="cyan")
    st_table.add_column("Wave", justify="right")
    st_table.add_column("Pri")
    st_table.add_column("Title")
    st_table.add_column("Depends On")
    st_table.add_column("Target Modules")
    for st in draft.stories:
        deps = [*st.depends_on_keys, *(f"#{n}" for n in st.depends_on_issues)]
        st_table.add_row(
            st.key,
            str(st.wave),
            st.priority,
            st.title,
            ", ".join(deps) or "-",
            ", ".join(st.target_modules[:3]) + ("..." if len(st.target_modules) > 3 else ""),
        )
    console.print(st_table)

    if show_markdown:
        if epic.create_epic:
            console.print("\n[bold cyan]=== Epic Markdown ===[/bold cyan]")
            typer.echo(render_epic_markdown(epic, stories=draft.stories))
        for st in draft.stories:
            console.print(f"\n[bold cyan]=== Story [{st.key}] Markdown ===[/bold cyan]")
            typer.echo(
                render_story_markdown(
                    st,
                    epic_title=epic.title if epic.create_epic else "",
                    adr_reference=epic.adr_reference,
                )
            )


def _render_single_story_detail(story: DraftStory) -> None:
    deps = [*story.depends_on_keys, *(f"#{n}" for n in story.depends_on_issues)]
    header = (
        f"Title: [bold]{story.title}[/bold]\n"
        f"Layer: {story.layer} · Wave: {story.wave} · Lane: {story.parallel_lane} · "
        f"Priority: [cyan]{story.priority}[/cyan]\n"
        f"Depends on: {', '.join(deps) or 'None'} · Labels: {', '.join(story.labels) or '-'}\n"
        f"Scope: {story.estimated_scope or '-'} · Reserved Seq: {story.reserved_sequence or '-'}"
    )
    console.print(Panel(header, title=f"Story [{story.key}]", border_style="cyan"))
    if story.problem_goal:
        console.print(f"[bold]Problem / Goal:[/bold] {story.problem_goal}")
    if story.target_modules:
        console.print(f"[bold]Target Modules:[/bold] {', '.join(story.target_modules)}")
    if story.contract_spec:
        console.print(f"[bold]Contract Spec:[/bold] {story.contract_spec}")
    if story.invariants:
        console.print("[bold]Invariants:[/bold]")
        for inv in story.invariants:
            console.print(f"  - {inv}")
    if story.non_goals:
        console.print("[bold]Non-Goals:[/bold]")
        for ng in story.non_goals:
            console.print(f"  - {ng}")
    if story.frozen_boundaries:
        console.print(f"[bold]Frozen Boundaries:[/bold] {', '.join(story.frozen_boundaries)}")
    if story.adversarial_edge_cases:
        console.print("[bold]Adversarial Edge Cases:[/bold]")
        for case in story.adversarial_edge_cases:
            console.print(f"  - {case}")
    if story.acceptance_criteria:
        console.print("[bold]Acceptance Criteria:[/bold]")
        for ac in story.acceptance_criteria:
            console.print(f"  - [ ] {ac}")
    if story.verification_commands:
        console.print("[bold]Verification Commands:[/bold]")
        for cmd in story.verification_commands:
            console.print(f"  - `{cmd}`")


def _render_dor_report(session: RefinementSession) -> None:
    dor = session.dor_report
    if dor is None:
        console.print("[yellow]No DoR report yet.[/yellow]")
        return

    verdict = "[green]PASS[/green]" if dor.overall_passed else "[red]NEEDS FIX[/red]"
    console.print(
        Panel(
            f"Verdict: {verdict} · Failing gates: {dor.failing_gate_count} · "
            f"Warnings: {dor.warning_gate_count} · Auditor: {dor.auditor_model or 'deterministic'}\n"
            f"Summary: {dor.summary or '-'}",
            title=f"Stage 5 — 10-Point Definition-of-Ready Audit ({session.id})",
            border_style="green" if dor.overall_passed else "yellow",
        )
    )

    table = Table(title="DoR Gate Breakdown")
    table.add_column("Story", style="cyan")
    table.add_column("Gate")
    table.add_column("Status")
    table.add_column("Source")
    table.add_column("Evidence / Fix Hint")
    for sr in dor.stories:
        for gate in sr.gates:
            if gate.status == "pass" and dor.overall_passed:
                continue
            color = {"pass": "green", "warn": "yellow", "fail": "red"}.get(gate.status, "white")
            gate_label = f"#{gate.gate_id} {_GATE_NAMES.get(gate.gate_id, '')}".strip()
            detail = gate.evidence
            if gate.fix_hint and gate.status != "pass":
                detail = f"{detail}\n[yellow]Fix:[/yellow] {gate.fix_hint}" if detail else f"[yellow]Fix:[/yellow] {gate.fix_hint}"
            table.add_row(
                sr.story_key,
                gate_label,
                f"[{color}]{gate.status.upper()}[/{color}]",
                gate.source,
                detail or "-",
            )
    if table.row_count > 0:
        console.print(table)

    if dor.sanitization.findings:
        san_table = Table(title="Clean-Room Sanitization Findings")
        san_table.add_column("Story", style="cyan")
        san_table.add_column("Pattern")
        san_table.add_column("Matched Text", style="red")
        for f in dor.sanitization.findings:
            san_table.add_row(f.story_key, f.pattern, f.matched_text)
        console.print(san_table)


def _render_publish_result(pub: PublishResult) -> None:
    if pub.dry_run:
        table = Table(
            title=f"Publish Dry-Run Plan (queue={pub.queue_label}, adr_mode={pub.adr_mode})"
        )
        table.add_column("#", justify="right")
        table.add_column("Operation", style="cyan")
        table.add_column("Action")
        table.add_column("Details")
        for m in pub.mutations:
            table.add_row(str(m.order), m.kind, m.label, m.detail or "-")
        console.print(table)
        return

    lines = [
        f"Queue Label: [cyan]{pub.queue_label}[/cyan] · ADR Mode: [cyan]{pub.adr_mode}[/cyan]",
    ]
    if pub.adr_pr_url:
        lines.append(f"ADR PR: #{pub.adr_pr_number} ({pub.adr_pr_url})")
    if pub.epic_issue is not None:
        lines.append(
            f"Epic: #{pub.epic_issue.number} — {pub.epic_issue.title}"
            + (f" ({pub.epic_issue.html_url})" if pub.epic_issue.html_url else "")
        )
    if pub.milestone_number is not None:
        lines.append(f"Milestone: #{pub.milestone_number}")
    if pub.sub_issues_linked:
        lines.append(f"Native Sub-issues Linked: {pub.sub_issues_linked}")
    if pub.updated_source_issue is not None:
        lines.append(f"Updated Source Issue In-Place: #{pub.updated_source_issue}")
    if pub.superseded_source_issue is not None:
        lines.append(f"Superseded Source Issue: #{pub.superseded_source_issue}")
    if pub.rewired_dependents:
        lines.append(f"Rewired Dependents: {', '.join(f'#{n}' for n in pub.rewired_dependents)}")
    if pub.linked_audit_id:
        fids = ", ".join(pub.linked_audit_finding_ids) if pub.linked_audit_finding_ids else "all linked"
        lines.append(
            f"Linked Audit: [cyan]{pub.linked_audit_id}[/cyan] ({fids}) -> [yellow]pending_fix[/yellow]"
        )
    console.print(Panel("\n".join(lines), title="Published to GitHub", border_style="green"))

    if pub.story_issues:
        st_table = Table(title="Published Story Issues")
        st_table.add_column("Key", style="cyan")
        st_table.add_column("Issue")
        st_table.add_column("Title")
        st_table.add_column("URL")
        for ref in pub.story_issues:
            st_table.add_row(ref.key, f"#{ref.number}", ref.title, ref.html_url or "-")
        console.print(st_table)


def _render_lessons_table(lessons: list[RefinementLesson], repo: str) -> None:
    if not lessons:
        console.print(f"[yellow]No refinement lessons found for {repo}.[/yellow]")
        return
    table = Table(title=f"Refinement Lessons — {repo}")
    table.add_column("ID", style="cyan")
    table.add_column("Status")
    table.add_column("Hits", justify="right")
    table.add_column("Title")
    table.add_column("Rule / Invariant")
    for les in lessons:
        color = {"pending": "yellow", "promoted": "green", "dismissed": "dim"}.get(les.status, "white")
        rule = les.rule_text
        if les.promoted_pr_url:
            rule = f"{rule}\n[cyan]PR:[/cyan] {les.promoted_pr_url}"
        table.add_row(
            les.id,
            f"[{color}]{les.status}[/{color}]",
            str(les.occurrences),
            les.title,
            rule,
        )
    console.print(table)


# ---------------------------------------------------------------------------
# Interactive Stage 3 Flows (Grill Me + Non-Grill Decision Cards & ADR)
# ---------------------------------------------------------------------------


def _is_interactive_tty() -> bool:
    return bool(sys.stdin.isatty())


def _run_interactive_grill(
    engine: RefinementEngine,
    session: RefinementSession,
    *,
    interactive: bool = True,
    quiet: bool = False,
) -> RefinementSession:
    if (
        session.refinement is None
        or session.refinement.grill is None
        or not session.refinement.grill.active
        or session.refinement.grill.completed
    ):
        return session

    is_tty = interactive and _is_interactive_tty()
    if not is_tty:
        if not quiet:
            console.print(
                "[yellow]Non-interactive mode; locking recommended Grill Me default and wrapping up Stage 3.[/yellow]"
            )
        return _run_stage_guarded(
            engine,
            session.id,
            lambda: engine.answer_grill_question(session.id, finish_early=True),
        )

    sid = session.id
    while (
        session.refinement is not None
        and session.refinement.grill is not None
        and not session.refinement.grill.completed
        and session.refinement.grill.current_question is not None
    ):
        gr = session.refinement.grill
        q = gr.current_question
        assert q is not None
        console.print(
            f"\n[bold magenta]Grill Me · Question {gr.turn_count}[/bold magenta] "
            f"[dim]({gr.current_branch or q.category})[/dim]"
        )
        if gr.current_codebase_context:
            console.print(f"[dim]Verified in codebase: {gr.current_codebase_context}[/dim]")
        console.print(f"[bold]{q.question}[/bold]")
        if q.why_it_matters:
            console.print(f"[dim]Why it matters: {q.why_it_matters}[/dim]")
        default_idx = 1
        for idx, opt in enumerate(q.options, start=1):
            if opt.recommended:
                default_idx = idx
            rec_tag = " [green](Recommended)[/green]" if opt.recommended else ""
            console.print(f"  [cyan]{idx}.[/cyan] {opt.label}{rec_tag}")
            if opt.pros:
                console.print(f"     [dim]+ {'; '.join(opt.pros)}[/dim]")
            if opt.cons:
                console.print(f"     [dim]- {'; '.join(opt.cons)}[/dim]")

        raw_reply = typer.prompt(
            f"Choose 1-{max(1, len(q.options))}, type a custom answer, or 'done' to wrap up",
            default=str(default_idx),
        ).strip()
        if raw_reply.lower() in {"done", "wrap", "wrap up", "stop", "skip"}:
            session = _run_stage_guarded(
                engine,
                sid,
                lambda: engine.answer_grill_question(sid, finish_early=True),
            )
            break
        if raw_reply.isdigit() and 1 <= int(raw_reply) <= len(q.options):
            chosen_opt = q.options[int(raw_reply) - 1]
            session = _run_stage_guarded(
                engine,
                sid,
                partial(
                    engine.answer_grill_question,
                    sid,
                    selected_option_id=chosen_opt.id,
                ),
            )
        else:
            session = _run_stage_guarded(
                engine,
                sid,
                partial(
                    engine.answer_grill_question,
                    sid,
                    selected_option_id="",
                    custom_answer=raw_reply,
                ),
            )

    if (
        not quiet
        and session.refinement is not None
        and session.refinement.grill is not None
        and session.refinement.grill.shared_understanding_summary
    ):
        console.print(
            f"\n[green]Shared Understanding:[/green]\n"
            f"{session.refinement.grill.shared_understanding_summary}\n"
        )
    return session


def _run_interactive_decisions(
    engine: RefinementEngine,
    session: RefinementSession,
    *,
    interactive: bool = True,
    accept_recommended: bool = False,
    quiet: bool = False,
) -> RefinementSession:
    ref = session.refinement
    if ref is None:
        return session
    if not ref.decision_cards and not ref.adr_proposal.required:
        return session

    selections: dict[str, str] = {}
    custom_answers: dict[str, str] = {}
    adr_mode: str | None = None
    adr_markdown: str | None = None

    if accept_recommended or not (interactive and _is_interactive_tty()):
        for card in ref.decision_cards:
            if card.selected_option_id or card.custom_answer:
                continue
            rec = next((o for o in card.options if o.recommended), None) or (
                card.options[0] if card.options else None
            )
            if rec is not None:
                selections[card.id] = rec.id
        if selections:
            session = engine.submit_decisions(session.id, selections=selections)
            if not quiet:
                console.print(
                    f"[dim]Locked recommended defaults for {len(selections)} Decision Card(s).[/dim]"
                )
        return session

    for idx_card, card in enumerate(ref.decision_cards, start=1):
        console.print(
            f"\n[bold cyan]Decision Card {idx_card}/{len(ref.decision_cards)}: {card.title}[/bold cyan] "
            f"[dim]({card.category} · id={card.id})[/dim]"
        )
        console.print(f"[bold]{card.question}[/bold]")
        if card.why_it_matters:
            console.print(f"[dim]Why it matters: {card.why_it_matters}[/dim]")

        default_idx = 1
        for idx, opt in enumerate(card.options, start=1):
            is_cur = card.selected_option_id == opt.id
            if is_cur or (card.selected_option_id is None and opt.recommended):
                default_idx = idx
            rec_tag = " [green](Recommended)[/green]" if opt.recommended else ""
            cur_tag = " [cyan](Current)[/cyan]" if is_cur else ""
            console.print(f"  [cyan]{idx}.[/cyan] {opt.label}{rec_tag}{cur_tag}")
            if opt.pros:
                console.print(f"     [dim]+ {'; '.join(opt.pros)}[/dim]")
            if opt.cons:
                console.print(f"     [dim]- {'; '.join(opt.cons)}[/dim]")

        prompt_default = card.custom_answer or str(default_idx)
        raw_reply = typer.prompt(
            f"Choose 1-{max(1, len(card.options))} or type a custom decision",
            default=prompt_default,
        ).strip()
        if raw_reply.isdigit() and 1 <= int(raw_reply) <= len(card.options):
            selections[card.id] = card.options[int(raw_reply) - 1].id
            custom_answers[card.id] = ""
        else:
            selections[card.id] = ""
            custom_answers[card.id] = raw_reply

    if ref.adr_proposal.required or ref.adr_proposal.markdown.strip():
        adr = ref.adr_proposal
        console.print(
            f"\n[bold yellow]Design ADR Proposal:[/bold yellow] {adr.title or adr.path} "
            f"([cyan]{adr.path or 'docs/adr/...'}[/cyan])"
        )
        chosen_mode = typer.prompt(
            "ADR delivery mode (adr_pr_first / inline_with_stories)",
            default=session.adr_mode_selected,
        ).strip().lower()
        if chosen_mode in _VALID_ADR_MODES:
            adr_mode = chosen_mode
        if typer.confirm("Edit ADR Markdown in your $EDITOR now?", default=False):
            edited = click.edit(adr.markdown or "", extension=".md")
            if edited is not None:
                adr_markdown = edited

    return engine.submit_decisions(
        session.id,
        selections=selections,
        custom_answers=custom_answers,
        adr_mode_selected=adr_mode,
        adr_markdown=adr_markdown,
    )


def _drive_pipeline(
    engine: RefinementEngine,
    session: RefinementSession,
    *,
    interactive: bool,
    accept_recommended: bool,
    auto_fix: bool,
    dry_run: bool,
    publish: bool,
    queue_label: str | None,
    adr_mode: str | None,
    allow_dor_override: bool,
    json_output: bool,
) -> tuple[RefinementSession, PublishResult | None]:
    """Advance `session` from its current stage through DoR audit and optional publish."""
    if session.stage == "published":
        if not json_output:
            console.print(f"[green]Session {session.id} is already published.[/green]")
            if session.publish_result is not None:
                _render_publish_result(session.publish_result)
        return session, session.publish_result

    if session.stage == "intake" and engine.resolve_depth(session) == "fast":
        if not json_output:
            console.print(
                f"[cyan]Running 1-Shot Fast Refine for {session.id} "
                "(deterministic grounding -> 1 Frontier call -> deterministic DoR)...[/cyan]"
            )
        session = _run_stage_guarded(
            engine,
            session.id,
            lambda: engine.run_fast_refine(session.id, auto_publish=False),
        )
        if not json_output:
            _render_grounding(session)
            _render_draft(session)
            _render_dor_report(session)
    else:
        if session.grounding is None or session.stage == "intake":
            if not json_output:
                console.print(f"[cyan]Running Stage 2 (Repo Grounding) for {session.id}...[/cyan]")
            session = _run_stage_guarded(engine, session.id, lambda: engine.run_grounding(session.id))
            if not json_output:
                _render_grounding(session)

        if session.refinement is None or session.stage == "grounding":
            if not json_output:
                label = "Grill Me Interview via vibefab-grill-me" if session.grill_enabled else "Clarify & ADR"
                console.print(f"[cyan]Running Stage 3 ({label})...[/cyan]")
            session = _run_stage_guarded(engine, session.id, lambda: engine.run_clarify(session.id))

    if session.stage == "clarifying" and session.refinement is not None:
        if session.refinement.grill is not None and session.refinement.grill.active:
            session = _run_interactive_grill(
                engine,
                session,
                interactive=interactive and not json_output,
                quiet=json_output,
            )
        else:
            session = _run_interactive_decisions(
                engine,
                session,
                interactive=interactive and not json_output,
                accept_recommended=accept_recommended,
                quiet=json_output,
            )

    if session.draft is None or not session.draft.stories or session.stage in ("intake", "grounding", "clarifying"):
        if not json_output:
            console.print("[cyan]Running Stage 4 (Slice & Draft)...[/cyan]")
        session = _run_stage_guarded(engine, session.id, lambda: engine.run_slice(session.id))
        if not json_output:
            _render_draft(session)

    if (
        engine.config.refinement.require_cold_dor_audit
        and (session.stage == "slicing" or session.dor_report is None or session.dor_report.auditor_model in ("", "deterministic"))
    ):
        if not json_output:
            console.print("[cyan]Running Cold-Context 10-Point DoR Audit...[/cyan]")
        session = _run_stage_guarded(engine, session.id, lambda: engine.run_dor_audit(session.id))
        if not json_output:
            _render_dor_report(session)
    elif session.dor_report is not None and not json_output:
        _render_dor_report(session)

    if session.dor_report is not None and not session.dor_report.overall_passed:
        should_fix = auto_fix
        if not should_fix and interactive and not json_output and _is_interactive_tty():
            should_fix = typer.confirm(
                f"DoR audit has {session.dor_report.failing_gate_count} failing gate(s). Run DoR Auto-Fix now?",
                default=True,
            )
        if should_fix:
            if not json_output:
                console.print("[cyan]Running DoR Auto-Fix + Re-Audit...[/cyan]")
            session = _run_stage_guarded(engine, session.id, lambda: engine.run_auto_fix_dor(session.id))
            if not json_output:
                _render_dor_report(session)

    pub_result: PublishResult | None = None
    if dry_run or publish:
        try:
            session, pub_result = engine.publish_session(
                session.id,
                queue_label=queue_label,
                adr_mode=adr_mode,
                dry_run=dry_run,
                allow_dor_override=allow_dor_override,
            )
        except (KeyError, ValueError, RuntimeError) as exc:
            console.print(f"[red]Publish failed:[/red] {exc}")
            raise typer.Exit(code=1) from None
        if not json_output:
            _render_publish_result(pub_result)
    elif not json_output:
        console.print(
            f"[dim]Next: inspect with `vibefab refine show {session.id}`, "
            f"edit with `vibefab refine edit {session.id}`, "
            f"preview with `vibefab refine publish {session.id} --dry-run`, "
            f"or publish with `vibefab refine publish {session.id}`.[/dim]"
        )

    return session, pub_result


# ---------------------------------------------------------------------------
# Subcommands: Context, Providers, Session CRUD
# ---------------------------------------------------------------------------


@refine_cli.command("providers")
def cmd_refine_providers(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
) -> None:
    """List registered frontier refinement providers and host availability."""
    cfg = _load_optional_config(config)
    if json_output:
        _emit_json(default_frontier_registry.describe_providers(cfg.refinement.providers))
        return
    _render_providers_table(cfg)


@refine_cli.command("context")
def cmd_refine_context(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Local path to target repository checkout"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
) -> None:
    """Inspect repository refinement readiness (agent files, overlay skill, boundaries, PRs, defaults)."""
    cfg = _load_config(config)
    engine, _store, _audit, close = _build_engine(cfg, repo_path=repo_path)
    try:
        ctx = engine.inspect_repo_context(cfg.target_repo)
    finally:
        close()

    if json_output:
        _emit_json(ctx)
        return

    table = Table(title=f"Refinement Repo Context — {ctx['repo_full_name']}")
    table.add_column("Field", style="cyan")
    table.add_column("Value")
    table.add_row("Branch / SHA", f"{ctx['default_branch']} ({ctx['base_sha'] or '-'})")
    table.add_row("Local Repo Found", "[green]yes[/green]" if ctx["local_repo_found"] else "[yellow]no[/yellow]")
    table.add_row("Detected Stack", str(ctx["detected_stack"]))
    table.add_row("Repo Config (.vibefab/.factory.yml)", "yes" if ctx["factory_yml_found"] else "no")
    table.add_row("Agent Files", ", ".join(ctx["agent_files"]) or "-")
    overlay = ctx.get("overlay_skill")
    table.add_row(
        "Overlay Skill",
        f"{overlay['name']} ({overlay['path']})" if isinstance(overlay, dict) else "(none)",
    )
    grill = ctx.get("grill_skill")
    table.add_row(
        "Grill Me Skill",
        f"{grill['name']} ({grill['path']})" if isinstance(grill, dict) else "-",
    )
    table.add_row("Frozen Boundaries", ", ".join(ctx["frozen_boundaries"]) or "-")
    table.add_row("Standing Invariants", str(len(ctx["standing_invariants"])))
    table.add_row("Open PRs", str(ctx["open_pr_count"]))
    table.add_row("Pending Lessons", str(ctx["pending_lessons_count"]))
    table.add_row(
        "Defaults",
        f"provider={ctx['default_provider']}, model={ctx['default_model']}, "
        f"effort={ctx['default_effort']}, queue={ctx['default_queue_label']}, adr={ctx['adr_default_mode']}",
    )
    console.print(table)


@refine_cli.command("new")
def cmd_refine_new(
    idea: Annotated[
        str | None,
        typer.Argument(help="Raw idea, bug report, or requirements text"),
    ] = None,
    title: Annotated[str | None, typer.Option("--title", "-t", help="Explicit session title")] = None,
    input_file: Annotated[
        Path | None,
        typer.Option("--input-file", "-f", help="Read raw requirements from a file (or '-' for stdin)"),
    ] = None,
    issue: Annotated[
        int | None,
        typer.Option("--issue", "-i", help="Existing GitHub issue number to refine or re-slice"),
    ] = None,
    mode: Annotated[
        str | None,
        typer.Option("--mode", help="Refinement mode: idea, bug, security, existing_issue, refactor"),
    ] = None,
    depth: Annotated[
        str | None,
        typer.Option("--depth", help="Refinement depth: auto, fast (1-shot), full (5-stage)"),
    ] = None,
    adr_policy: Annotated[
        str,
        typer.Option("--adr-policy", help="ADR policy: auto, adr_pr_first, inline_with_stories"),
    ] = "auto",
    sanitize: Annotated[
        bool,
        typer.Option("--sanitize/--no-sanitize", help="Enable clean-room sanitization gate checks"),
    ] = False,
    grill: Annotated[
        bool | None,
        typer.Option("--grill/--no-grill", help="Enable interactive Grill Me interview in Stage 3"),
    ] = None,
    provider: Annotated[str | None, typer.Option("--provider", help="Override frontier provider")] = None,
    model: Annotated[str | None, typer.Option("--model", "-m", help="Override frontier model")] = None,
    effort: Annotated[str | None, typer.Option("--effort", "-e", help="Override frontier effort")] = None,
    overlay_skill: Annotated[
        str | None,
        typer.Option("--overlay-skill", help="Override repo refinement overlay skill name or path"),
    ] = None,
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Local path to target repository checkout"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Create a new persisted refinement session at Stage 1 (intake) without running frontier stages yet."""
    _configure_logging(verbose=verbose)
    raw_input = _read_text_input(idea, input_file)
    if not raw_input and issue is None and not title:
        console.print("[red]Provide an IDEA string, --input-file, --title, or --issue NUMBER.[/red]")
        raise typer.Exit(code=1)

    eff_mode = cast(
        RefinementMode,
        _validate_choice(
            "mode",
            mode or ("existing_issue" if issue is not None else "idea"),
            _VALID_MODES,
        ),
    )
    eff_depth = (
        cast(RefinementDepth, _validate_choice("depth", depth, _VALID_DEPTHS))
        if depth is not None
        else None
    )
    eff_adr_policy = cast(ADRPolicyMode, _validate_choice("adr-policy", adr_policy, _VALID_ADR_POLICIES))

    cfg = _load_config(config)
    engine, _store, _audit, close = _build_engine(cfg, repo_path=repo_path)
    try:
        session = engine.create_session(
            title=(title or raw_input or f"Refine Issue #{issue}")[:100],
            raw_input=raw_input,
            mode=eff_mode,
            refinement_depth=eff_depth,
            source_issue_number=issue,
            adr_policy=eff_adr_policy,
            sanitization_enabled=sanitize,
            grill_enabled=grill,
            provider=provider,
            model=model,
            effort=effort,
            overlay_skill=overlay_skill,
        )
    finally:
        close()

    if json_output:
        _emit_json(session.model_dump(mode="json"))
        return

    console.print(
        f"[green]Created refinement session[/green] [bold cyan]{session.id}[/bold cyan] "
        f"(mode={session.mode}, depth={session.refinement_depth}, provider={session.provider}/{session.model}, "
        f"grill={'on' if session.grill_enabled else 'off'})"
    )
    console.print(
        f"[dim]Next: `vibefab refine fast {session.id}` (1-shot), "
        f"`vibefab refine ground {session.id}`, or `vibefab refine resume {session.id}`.[/dim]"
    )


@refine_cli.command("run")
def cmd_refine_run(
    idea: Annotated[
        str | None,
        typer.Argument(help="Raw idea, bug description, or feature request to refine"),
    ] = None,
    title: Annotated[str | None, typer.Option("--title", "-t", help="Explicit session title")] = None,
    input_file: Annotated[
        Path | None,
        typer.Option("--input-file", "-f", help="Read raw requirements from a file (or '-' for stdin)"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    issue: Annotated[
        int | None,
        typer.Option("--issue", "-i", help="Refine or re-slice an existing GitHub issue"),
    ] = None,
    mode: Annotated[
        str | None,
        typer.Option("--mode", help="Refinement mode: idea, bug, security, existing_issue, refactor"),
    ] = None,
    depth: Annotated[
        str | None,
        typer.Option("--depth", help="Refinement depth: auto, fast (1-shot), full (5-stage)"),
    ] = None,
    adr_policy: Annotated[
        str,
        typer.Option("--adr-policy", help="ADR policy: auto, adr_pr_first, inline_with_stories"),
    ] = "auto",
    adr_mode: Annotated[
        str | None,
        typer.Option("--adr-mode", help="Override ADR publish mode: adr_pr_first, inline_with_stories"),
    ] = None,
    sanitize: Annotated[
        bool,
        typer.Option("--sanitize/--no-sanitize", help="Enable clean-room sanitization gate checks"),
    ] = False,
    provider: Annotated[
        str | None,
        typer.Option(
            "--provider",
            help="Override frontier provider (antigravity/claude/codex/command/mock)",
        ),
    ] = None,
    model: Annotated[str | None, typer.Option("--model", "-m", help="Override frontier model")] = None,
    effort: Annotated[str | None, typer.Option("--effort", "-e", help="Override frontier effort")] = None,
    overlay_skill: Annotated[
        str | None,
        typer.Option("--overlay-skill", help="Override repo refinement overlay skill name or path"),
    ] = None,
    grill: Annotated[
        bool | None,
        typer.Option(
            "--grill/--no-grill",
            help="Use the interactive Grill Me interview in Stage 3 (defaults to enabled for brand new ideas)",
        ),
    ] = None,
    auto_fix: Annotated[
        bool,
        typer.Option("--auto-fix", help="Automatically run DoR Auto-Fix if Stage 5 audit fails"),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Preview the GitHub publish mutation plan without mutating GitHub"),
    ] = False,
    publish: Annotated[
        bool,
        typer.Option("--publish", help="Publish to GitHub immediately if 10-point DoR passes"),
    ] = False,
    allow_dor_override: Annotated[
        bool,
        typer.Option("--allow-dor-override", help="Allow publishing as status:ready even if DoR has failures"),
    ] = False,
    queue_label: Annotated[
        str,
        typer.Option("--queue-label", help="Initial queue label (status:ready or status:backlog)"),
    ] = "status:ready",
    accept_recommended: Annotated[
        bool,
        typer.Option("--accept-recommended", help="Auto-select recommended Decision Card options"),
    ] = False,
    interactive: Annotated[
        bool,
        typer.Option("--interactive/--no-interactive", help="Prompt interactively for Grill Me / Decision Cards"),
    ] = True,
    list_providers: Annotated[
        bool,
        typer.Option("--list-providers", help="List available frontier refinement providers and exit"),
    ] = False,
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Local path to target repository checkout"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Run the Refinement Studio pipeline end-to-end from the CLI (auto-routes fast 1-shot vs full 5-stage)."""
    if list_providers:
        cfg_opt = _load_optional_config(config)
        if json_output:
            _emit_json(default_frontier_registry.describe_providers(cfg_opt.refinement.providers))
        else:
            _render_providers_table(cfg_opt)
        return

    if dry_run and publish:
        console.print("[red]Error:[/red] Pass only one of --dry-run or --publish.")
        raise typer.Exit(code=2)

    _configure_logging(verbose=verbose)
    raw_input = _read_text_input(idea, input_file)
    if not raw_input and issue is None and not title:
        console.print("[red]Provide an IDEA string, --input-file, or --issue NUMBER.[/red]")
        raise typer.Exit(code=1)

    eff_mode = cast(
        RefinementMode,
        _validate_choice(
            "mode",
            mode or ("existing_issue" if issue is not None else "idea"),
            _VALID_MODES,
        ),
    )
    eff_depth = (
        cast(RefinementDepth, _validate_choice("depth", depth, _VALID_DEPTHS))
        if depth is not None
        else None
    )
    eff_adr_policy = cast(ADRPolicyMode, _validate_choice("adr-policy", adr_policy, _VALID_ADR_POLICIES))
    eff_adr_mode = _validate_choice("adr-mode", adr_mode, _VALID_ADR_MODES) if adr_mode else None

    cfg = _load_config(config)
    engine, _store, _audit, close = _build_engine(cfg, repo_path=repo_path)
    try:
        session = engine.create_session(
            title=(title or raw_input or f"Refine Issue #{issue}")[:100],
            raw_input=raw_input,
            mode=eff_mode,
            refinement_depth=eff_depth,
            source_issue_number=issue,
            adr_policy=eff_adr_policy,
            sanitization_enabled=sanitize,
            grill_enabled=grill,
            provider=provider,
            model=model,
            effort=effort,
            overlay_skill=overlay_skill,
        )
        if not json_output:
            console.print(f"[cyan]Created refinement session {session.id}[/cyan]")
        session, pub_result = _drive_pipeline(
            engine,
            session,
            interactive=interactive,
            accept_recommended=accept_recommended,
            auto_fix=auto_fix,
            dry_run=dry_run,
            publish=publish,
            queue_label=queue_label,
            adr_mode=eff_adr_mode,
            allow_dor_override=allow_dor_override,
            json_output=json_output,
        )
    finally:
        close()

    if json_output:
        payload: dict[str, Any] = {"session": session.model_dump(mode="json")}
        if pub_result is not None:
            payload["publish_result"] = pub_result.model_dump(mode="json")
        _emit_json(payload)


@refine_cli.command("resume")
def cmd_refine_resume(
    session_id: Annotated[str, typer.Argument(help="Refinement session ID (or unique prefix)")],
    auto_fix: Annotated[
        bool,
        typer.Option("--auto-fix", help="Automatically run DoR Auto-Fix if Stage 5 audit fails"),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Preview the GitHub publish mutation plan without mutating GitHub"),
    ] = False,
    publish: Annotated[
        bool,
        typer.Option("--publish", help="Publish to GitHub once 10-point DoR passes"),
    ] = False,
    allow_dor_override: Annotated[
        bool,
        typer.Option("--allow-dor-override", help="Allow publishing as status:ready even if DoR has failures"),
    ] = False,
    queue_label: Annotated[
        str | None,
        typer.Option("--queue-label", help="Initial queue label (status:ready or status:backlog)"),
    ] = None,
    adr_mode: Annotated[
        str | None,
        typer.Option("--adr-mode", help="Override ADR publish mode: adr_pr_first, inline_with_stories"),
    ] = None,
    accept_recommended: Annotated[
        bool,
        typer.Option("--accept-recommended", help="Auto-select recommended Decision Card options"),
    ] = False,
    interactive: Annotated[
        bool,
        typer.Option("--interactive/--no-interactive", help="Prompt interactively for Grill Me / Decision Cards"),
    ] = True,
    force: Annotated[
        bool,
        typer.Option("--force", help="Clear a stale active_stage_running lock before resuming"),
    ] = False,
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Local path to target repository checkout"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Resume a saved refinement session from its current stage through DoR audit and optional publish."""
    if dry_run and publish:
        console.print("[red]Error:[/red] Pass only one of --dry-run or --publish.")
        raise typer.Exit(code=2)

    eff_adr_mode = _validate_choice("adr-mode", adr_mode, _VALID_ADR_MODES) if adr_mode else None
    _configure_logging(verbose=verbose)
    cfg = _load_config(config)
    engine, store, _audit, close = _build_engine(cfg, repo_path=repo_path)
    try:
        session = _require_session(store, session_id)
        if session.active_stage_running:
            if force:
                engine.cancel_session(session.id, clear_stale=True)
                session = _require_session(store, session.id)
            else:
                console.print(
                    f"[red]Session {session.id} is marked as running '{session.active_stage_running}'.[/red] "
                    f"Run `vibefab refine cancel {session.id}` or pass `--force` to clear a stale lock."
                )
                raise typer.Exit(code=1)

        session, pub_result = _drive_pipeline(
            engine,
            session,
            interactive=interactive,
            accept_recommended=accept_recommended,
            auto_fix=auto_fix,
            dry_run=dry_run,
            publish=publish,
            queue_label=queue_label,
            adr_mode=eff_adr_mode,
            allow_dor_override=allow_dor_override,
            json_output=json_output,
        )
    finally:
        close()

    if json_output:
        payload: dict[str, Any] = {"session": session.model_dump(mode="json")}
        if pub_result is not None:
            payload["publish_result"] = pub_result.model_dump(mode="json")
        _emit_json(payload)


@refine_cli.command("list")
def cmd_refine_list(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", help="Maximum sessions to display")] = 30,
    all_repos: Annotated[
        bool,
        typer.Option("--all-repos", help="Show sessions across all repositories in state DB"),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
) -> None:
    """List saved refinement sessions."""
    cfg = _load_config(config)
    store = RefinementStore(db_path=cfg.audit_db_path)
    sessions = store.list_sessions(
        repo_full_name=None if all_repos else cfg.target_repo,
        limit=limit,
    )
    if json_output:
        _emit_json([s.model_dump(mode="json") for s in sessions])
        return

    if not sessions:
        console.print("[yellow]No refinement sessions found.[/yellow]")
        return

    title = "Refinement Sessions (all repos)" if all_repos else f"Refinement Sessions — {cfg.target_repo}"
    table = Table(title=title)
    table.add_column("Session ID", style="cyan")
    if all_repos:
        table.add_column("Repo")
    table.add_column("Stage")
    table.add_column("Mode")
    table.add_column("Stories", justify="right")
    table.add_column("DoR")
    table.add_column("Provider / Model")
    table.add_column("Title")
    for s in sessions:
        story_count = len(s.draft.stories) if s.draft else 0
        if s.dor_report is None:
            dor_str = "-"
        elif s.dor_report.overall_passed:
            dor_str = "[green]PASS[/green]"
        else:
            dor_str = f"[red]FAIL ({s.dor_report.failing_gate_count})[/red]"
        stage_str = (
            f"[yellow]{s.stage} (running: {s.active_stage_running})[/yellow]"
            if s.active_stage_running
            else s.stage
        )
        row = [s.id]
        if all_repos:
            row.append(s.repo_full_name)
        row.extend(
            [
                stage_str,
                s.mode,
                str(story_count),
                dor_str,
                f"{s.provider}/{s.model}",
                s.title[:60],
            ]
        )
        table.add_row(*row)
    console.print(table)


@refine_cli.command("show")
def cmd_refine_show(
    session_id: Annotated[str, typer.Argument(help="Refinement session ID (or unique prefix)")],
    story: Annotated[
        str | None,
        typer.Option("--story", "-s", help="Inspect a specific story key (e.g. S1)"),
    ] = None,
    markdown: Annotated[
        bool,
        typer.Option("--markdown", help="Render canonical GitHub Issue Markdown for Epic/Stories"),
    ] = False,
    turns: Annotated[
        bool,
        typer.Option("--turns", help="Include recorded frontier turn history"),
    ] = False,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
) -> None:
    """Inspect a saved refinement session, its stories, DoR gates, or canonical Markdown."""
    cfg = _load_config(config)
    store = RefinementStore(db_path=cfg.audit_db_path)
    session = _require_session(store, session_id)
    turn_records = store.list_turns(session.id) if (turns or json_output) else []

    if json_output:
        data = session.model_dump(mode="json")
        data["turns"] = [t.model_dump(mode="json") for t in turn_records]
        _emit_json(data)
        return

    if story is not None or markdown:
        _render_draft(session, show_markdown=markdown, story_key=story)
        return

    meta = [
        f"Title: [bold]{session.title}[/bold]",
        f"Repo: {session.repo_full_name} ({session.base_branch} @ {session.base_sha or '-'})",
        f"Stage: [cyan]{session.stage}[/cyan] · Mode: {session.mode} · "
        f"Grill: {'on' if session.grill_enabled else 'off'} · "
        f"Sanitize: {'on' if session.sanitization_enabled else 'off'}",
        f"Provider: {session.provider} / {session.model} (effort={session.effort}) · "
        f"ADR policy={session.adr_policy} (selected={session.adr_mode_selected})",
        f"Usage: {session.total_usage.total_tokens:,} tokens "
        f"(cached: {session.total_usage.cached_tokens:,}) ~${session.total_usage.estimated_cost_usd:.4f}",
    ]
    if session.source_issue_number is not None:
        meta.append(f"Source Issue: #{session.source_issue_number}")
    if session.overlay_skill:
        meta.append(f"Overlay Skill: {session.overlay_skill}")
    if session.active_stage_running:
        meta.append(f"[yellow]Active Stage Running:[/yellow] {session.active_stage_running}")
    if session.last_error:
        meta.append(f"[red]Last Error:[/red] {session.last_error}")
    console.print(Panel("\n".join(meta), title=f"Refinement Session — {session.id}", border_style="cyan"))

    if session.grounding is not None:
        _render_grounding(session)
    if session.refinement is not None:
        _render_refinement(session)
    if session.draft is not None:
        _render_draft(session)
    if session.dor_report is not None:
        _render_dor_report(session)
    if session.publish_result is not None:
        _render_publish_result(session.publish_result)

    if turns:
        t_table = Table(title="Frontier Turn History")
        t_table.add_column("Stage", style="cyan")
        t_table.add_column("Provider / Model")
        t_table.add_column("Skill")
        t_table.add_column("Status")
        t_table.add_column("Duration", justify="right")
        t_table.add_column("Cost ($)", justify="right")
        for tr in turn_records:
            t_table.add_row(
                tr.stage,
                f"{tr.provider}/{tr.model}",
                tr.skill_used or "-",
                tr.status,
                f"{tr.duration_seconds:.1f}s",
                f"{tr.usage.estimated_cost_usd:.4f}",
            )
        console.print(t_table)


@refine_cli.command("update")
def cmd_refine_update(
    session_id: Annotated[str, typer.Argument(help="Refinement session ID (or unique prefix)")],
    title: Annotated[str | None, typer.Option("--title", "-t", help="Update session title")] = None,
    raw_input: Annotated[str | None, typer.Option("--raw-input", help="Replace raw requirements text")] = None,
    input_file: Annotated[
        Path | None,
        typer.Option("--input-file", "-f", help="Replace raw requirements from file"),
    ] = None,
    mode: Annotated[str | None, typer.Option("--mode", help="Update refinement mode")] = None,
    adr_policy: Annotated[str | None, typer.Option("--adr-policy", help="Update ADR policy")] = None,
    adr_mode: Annotated[
        str | None,
        typer.Option("--adr-mode", help="Update selected ADR mode (adr_pr_first/inline_with_stories)"),
    ] = None,
    sanitize: Annotated[
        bool | None,
        typer.Option("--sanitize/--no-sanitize", help="Toggle clean-room sanitization"),
    ] = None,
    grill: Annotated[
        bool | None,
        typer.Option("--grill/--no-grill", help="Toggle Stage 3 Grill Me mode"),
    ] = None,
    provider: Annotated[str | None, typer.Option("--provider", help="Update frontier provider")] = None,
    model: Annotated[str | None, typer.Option("--model", "-m", help="Update frontier model")] = None,
    effort: Annotated[str | None, typer.Option("--effort", "-e", help="Update frontier effort")] = None,
    overlay_skill: Annotated[
        str | None,
        typer.Option("--overlay-skill", help="Update repo refinement overlay skill"),
    ] = None,
    draft_file: Annotated[
        Path | None,
        typer.Option("--draft-file", help="Apply an updated RefinementDraft JSON file and refresh DoR"),
    ] = None,
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Local path to target repository checkout"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
) -> None:
    """Update refinement session metadata or apply an edited draft JSON (refreshes deterministic DoR)."""
    patch: dict[str, Any] = {}
    if title is not None:
        patch["title"] = title
    combined_input = _read_text_input(raw_input, input_file)
    if raw_input is not None or input_file is not None:
        patch["raw_input"] = combined_input
    if mode is not None:
        patch["mode"] = _validate_choice("mode", mode, _VALID_MODES)
    if adr_policy is not None:
        patch["adr_policy"] = _validate_choice("adr-policy", adr_policy, _VALID_ADR_POLICIES)
    if adr_mode is not None:
        patch["adr_mode_selected"] = _validate_choice("adr-mode", adr_mode, _VALID_ADR_MODES)
    if sanitize is not None:
        patch["sanitization_enabled"] = sanitize
    if grill is not None:
        patch["grill_enabled"] = grill
    if provider is not None:
        patch["provider"] = provider
    if model is not None:
        patch["model"] = model
    if effort is not None:
        patch["effort"] = effort
    if overlay_skill is not None:
        patch["overlay_skill"] = overlay_skill

    if draft_file is not None:
        if not draft_file.is_file():
            console.print(f"[red]Draft file not found:[/red] {draft_file}")
            raise typer.Exit(code=1)
        try:
            parsed_draft = json.loads(draft_file.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            console.print(f"[red]Invalid JSON in {draft_file}:[/red] {exc}")
            raise typer.Exit(code=1) from None
        if not isinstance(parsed_draft, dict):
            console.print("[red]Draft JSON must be an object matching RefinementDraft.[/red]")
            raise typer.Exit(code=1)
        patch["draft"] = parsed_draft

    if not patch:
        console.print("[yellow]No fields specified to update.[/yellow]")
        raise typer.Exit(code=2)

    cfg = _load_config(config)
    engine, store, _audit, close = _build_engine(cfg, repo_path=repo_path)
    try:
        target = _require_session(store, session_id)
        try:
            updated = engine.update_session(target.id, patch)
        except Exception as exc:  # noqa: BLE001
            console.print(f"[red]Update failed:[/red] {exc}")
            raise typer.Exit(code=1) from None
    finally:
        close()

    if json_output:
        _emit_json(updated.model_dump(mode="json"))
        return

    console.print(f"[green]Updated session {updated.id}[/green] ({', '.join(sorted(patch.keys()))})")
    if "draft" in patch:
        _render_draft(updated)
        _render_dor_report(updated)


@refine_cli.command("edit")
def cmd_refine_edit(
    session_id: Annotated[str, typer.Argument(help="Refinement session ID (or unique prefix)")],
    story: Annotated[
        str | None,
        typer.Option("--story", "-s", help="Edit a single story key (e.g. S1) instead of the full draft"),
    ] = None,
    adr: Annotated[
        bool,
        typer.Option("--adr", help="Edit the Stage 3 Design ADR Markdown instead of the draft"),
    ] = False,
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Local path to target repository checkout"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
) -> None:
    """Open a session's draft, single story, or ADR Markdown in $EDITOR and validate on save."""
    if adr and story:
        console.print("[red]Error:[/red] Pass only one of --adr or --story.")
        raise typer.Exit(code=2)

    cfg = _load_config(config)
    engine, store, _audit, close = _build_engine(cfg, repo_path=repo_path)
    try:
        session = _require_session(store, session_id)
        if adr:
            if session.refinement is None:
                console.print("[red]No Stage 3 refinement / ADR proposal exists yet.[/red]")
                raise typer.Exit(code=1)
            original_md = session.refinement.adr_proposal.markdown
            edited_md = click.edit(original_md, extension=".md")
            if edited_md is None or edited_md == original_md:
                console.print("[yellow]No changes made to ADR.[/yellow]")
                return
            engine.submit_decisions(session.id, selections={}, adr_markdown=edited_md)
            console.print(f"[green]Saved updated ADR Markdown ({len(edited_md)} chars) for {session.id}.[/green]")
            return

        if session.draft is None:
            console.print("[red]No drafted stories exist yet. Run `vibefab refine slice` first.[/red]")
            raise typer.Exit(code=1)

        if story is not None:
            idx = next((i for i, st in enumerate(session.draft.stories) if st.key == story), None)
            if idx is None:
                keys = ", ".join(s.key for s in session.draft.stories)
                console.print(f"[red]Story '{story}' not found.[/red] Available keys: {keys}")
                raise typer.Exit(code=1)
            orig_story_json = json.dumps(session.draft.stories[idx].model_dump(mode="json"), indent=2)
            edited = click.edit(orig_story_json, extension=".json")
            if edited is None or edited.strip() == orig_story_json.strip():
                console.print("[yellow]No changes made.[/yellow]")
                return
            try:
                validated_story = DraftStory.model_validate(json.loads(edited))
            except Exception as exc:  # noqa: BLE001
                console.print(f"[red]Invalid DraftStory JSON (not saved):[/red] {exc}")
                raise typer.Exit(code=1) from None
            draft_payload = session.draft.model_dump(mode="json")
            draft_payload["stories"][idx] = validated_story.model_dump(mode="json")
            updated = engine.update_session(session.id, {"draft": draft_payload})
            console.print(f"[green]Saved updated story [{validated_story.key}] for {session.id}.[/green]")
            _render_dor_report(updated)
            return

        orig_draft_json = json.dumps(session.draft.model_dump(mode="json"), indent=2)
        edited = click.edit(orig_draft_json, extension=".json")
        if edited is None or edited.strip() == orig_draft_json.strip():
            console.print("[yellow]No changes made.[/yellow]")
            return
        try:
            validated_draft = RefinementDraft.model_validate(json.loads(edited))
        except Exception as exc:  # noqa: BLE001
            console.print(f"[red]Invalid RefinementDraft JSON (not saved):[/red] {exc}")
            raise typer.Exit(code=1) from None
        updated = engine.update_session(session.id, {"draft": validated_draft.model_dump(mode="json")})
        console.print(f"[green]Saved updated draft for {session.id}.[/green]")
        _render_draft(updated)
        _render_dor_report(updated)
    finally:
        close()


@refine_cli.command("delete")
def cmd_refine_delete(
    session_id: Annotated[str, typer.Argument(help="Refinement session ID (or unique prefix)")],
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip confirmation prompt")] = False,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
) -> None:
    """Delete a saved refinement session from local state."""
    cfg = _load_config(config)
    store = RefinementStore(db_path=cfg.audit_db_path)
    session = _require_session(store, session_id)
    if not yes and not typer.confirm(f"Delete refinement session {session.id} ({session.title})?"):
        raise typer.Exit(code=0)
    store.delete_session(session.id)
    AuditStore(
        db_path=cfg.audit_db_path,
        artifacts_dir=cfg.audit_artifacts_dir,
    ).unlink_refinement_session_from_system_audits(session.id)
    console.print(f"[green]Deleted refinement session {session.id}.[/green]")


@refine_cli.command("cancel")
def cmd_refine_cancel(
    session_id: Annotated[str, typer.Argument(help="Refinement session ID (or unique prefix)")],
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
) -> None:
    """Clear a stuck/stale running stage lock on a refinement session."""
    cfg = _load_config(config)
    engine, store, _audit, close = _build_engine(cfg)
    try:
        session = _require_session(store, session_id)
        canceled = engine.cancel_session(session.id, clear_stale=True)
    finally:
        close()
    if canceled:
        console.print(f"[green]Cleared active stage lock for {session.id}.[/green]")
    else:
        console.print(f"[yellow]Session {session.id} has no active running stage.[/yellow]")


# ---------------------------------------------------------------------------
# Subcommands: Individual Pipeline Stages (2 -> 6)
# ---------------------------------------------------------------------------


@refine_cli.command("ground")
def cmd_refine_ground(
    session_id: Annotated[str, typer.Argument(help="Refinement session ID (or unique prefix)")],
    grounding_mode: Annotated[
        str | None,
        typer.Option("--grounding-mode", help="Grounding mode: deterministic (0 Frontier tok), local, frontier"),
    ] = None,
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Local path to target repository checkout"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Run Stage 2 (Repo Grounding) on an existing refinement session."""
    _configure_logging(verbose=verbose)
    eff_ground_mode = (
        cast(
            RefinementGroundingMode,
            _validate_choice("grounding-mode", grounding_mode, _VALID_GROUNDING_MODES),
        )
        if grounding_mode is not None
        else None
    )
    cfg = _load_config(config)
    engine, store, _audit, close = _build_engine(cfg, repo_path=repo_path)
    try:
        session = _require_session(store, session_id)
        session = _run_stage_guarded(
            engine,
            session.id,
            lambda: engine.run_grounding(session.id, grounding_mode=eff_ground_mode),
        )
    finally:
        close()

    if json_output:
        _emit_json(session.model_dump(mode="json"))
        return
    _render_grounding(session)


@refine_cli.command("fast")
def cmd_refine_fast(
    session_id: Annotated[str, typer.Argument(help="Refinement session ID (or unique prefix)")],
    publish: Annotated[
        bool,
        typer.Option("--publish", help="Automatically publish to GitHub if deterministic DoR passes"),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Preview GitHub publish plan without mutating GitHub"),
    ] = False,
    queue_label: Annotated[
        str | None,
        typer.Option("--queue-label", help="Initial queue label when publishing (status:ready or status:backlog)"),
    ] = None,
    grounding_mode: Annotated[
        str | None,
        typer.Option("--grounding-mode", help="Grounding mode: deterministic (default) or local"),
    ] = None,
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Local path to target repository checkout"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Run 1-Shot Fast Refine (deterministic grounding -> 1 Frontier call -> deterministic DoR)."""
    if dry_run and publish:
        console.print("[red]Error:[/red] Pass only one of --dry-run or --publish.")
        raise typer.Exit(code=2)

    eff_ground_mode: RefinementGroundingMode | None = None
    if grounding_mode is not None:
        eff_ground_mode = cast(
            RefinementGroundingMode,
            _validate_choice("grounding-mode", grounding_mode, ("deterministic", "local")),
        )

    _configure_logging(verbose=verbose)
    cfg = _load_config(config)
    engine, store, _audit, close = _build_engine(cfg, repo_path=repo_path)
    pub_result: PublishResult | None = None
    try:
        session = _require_session(store, session_id)
        session = _run_stage_guarded(
            engine,
            session.id,
            lambda: engine.run_fast_refine(
                session.id,
                auto_publish=publish,
                queue_label=queue_label,
                grounding_mode=eff_ground_mode,
            ),
        )
        if publish and session.publish_result is not None:
            pub_result = session.publish_result
        elif dry_run:
            session, pub_result = engine.publish_session(
                session.id,
                queue_label=queue_label,
                adr_mode="inline_with_stories",
                dry_run=True,
            )
    finally:
        close()

    if json_output:
        payload: dict[str, Any] = {"session": session.model_dump(mode="json")}
        if pub_result is not None:
            payload["publish_result"] = pub_result.model_dump(mode="json")
        _emit_json(payload)
        return

    _render_grounding(session)
    _render_draft(session)
    _render_dor_report(session)
    if pub_result is not None:
        _render_publish_result(pub_result)
    elif session.stage == "ready_to_publish":
        console.print(
            f"[green]Fast Refine ready to publish![/green] Run "
            f"`vibefab refine publish {session.id}` (or run optional cold audit via "
            f"`vibefab refine dor {session.id}`)."
        )


@refine_cli.command("clarify")
def cmd_refine_clarify(
    session_id: Annotated[str, typer.Argument(help="Refinement session ID (or unique prefix)")],
    interactive: Annotated[
        bool,
        typer.Option("--interactive/--no-interactive", help="Immediately walk through Grill Me / Decision Cards"),
    ] = True,
    accept_recommended: Annotated[
        bool,
        typer.Option("--accept-recommended", help="Auto-select recommended Decision Card options"),
    ] = False,
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Local path to target repository checkout"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Run Stage 3 (Clarify / Decision Cards / Grill Me start) on a session."""
    _configure_logging(verbose=verbose)
    cfg = _load_config(config)
    engine, store, _audit, close = _build_engine(cfg, repo_path=repo_path)
    try:
        session = _require_session(store, session_id)
        session = _run_stage_guarded(engine, session.id, lambda: engine.run_clarify(session.id))
        if interactive and not json_output:
            if session.refinement and session.refinement.grill and session.refinement.grill.active:
                session = _run_interactive_grill(engine, session, interactive=True)
            else:
                session = _run_interactive_decisions(
                    engine,
                    session,
                    interactive=True,
                    accept_recommended=accept_recommended,
                )
        elif accept_recommended and session.refinement and not (session.refinement.grill and session.refinement.grill.active):
            session = _run_interactive_decisions(
                engine,
                session,
                interactive=False,
                accept_recommended=True,
            )
    finally:
        close()

    if json_output:
        _emit_json(session.model_dump(mode="json"))
        return
    _render_refinement(session)


@refine_cli.command("grill")
def cmd_refine_grill(
    session_id: Annotated[str, typer.Argument(help="Refinement session ID (or unique prefix)")],
    option: Annotated[
        str | None,
        typer.Option("--option", help="Option ID to select for the current Grill Me question"),
    ] = None,
    answer: Annotated[
        str | None,
        typer.Option("--answer", help="Custom text answer for the current Grill Me question"),
    ] = None,
    finish_early: Annotated[
        bool,
        typer.Option("--finish-early", help="Wrap up the Grill Me interview early"),
    ] = False,
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Local path to target repository checkout"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Continue or answer a Stage 3 Grill Me interview (interactively or one turn via flags)."""
    _configure_logging(verbose=verbose)
    cfg = _load_config(config)
    engine, store, _audit, close = _build_engine(cfg, repo_path=repo_path)
    try:
        session = _require_session(store, session_id)
        if option is not None or answer is not None or finish_early:
            session = _run_stage_guarded(
                engine,
                session.id,
                lambda: engine.answer_grill_question(
                    session.id,
                    selected_option_id=option if option is not None else ("" if answer is not None else None),
                    custom_answer=answer or "",
                    finish_early=finish_early,
                ),
            )
        else:
            session = _run_interactive_grill(engine, session, interactive=True)
    finally:
        close()

    if json_output:
        _emit_json(session.model_dump(mode="json"))
        return
    _render_refinement(session)


@refine_cli.command("decide")
def cmd_refine_decide(
    session_id: Annotated[str, typer.Argument(help="Refinement session ID (or unique prefix)")],
    select: Annotated[
        list[str] | None,
        typer.Option("--select", help="Select option for a Decision Card: CARD_ID=OPTION_ID (repeatable)"),
    ] = None,
    custom: Annotated[
        list[str] | None,
        typer.Option("--custom", help="Custom answer for a Decision Card: CARD_ID=TEXT (repeatable)"),
    ] = None,
    adr_mode: Annotated[
        str | None,
        typer.Option("--adr-mode", help="Select ADR delivery mode: adr_pr_first or inline_with_stories"),
    ] = None,
    adr_file: Annotated[
        Path | None,
        typer.Option("--adr-file", help="Replace ADR proposal Markdown from a file"),
    ] = None,
    accept_recommended: Annotated[
        bool,
        typer.Option("--accept-recommended", help="Lock the recommended option for all undecided cards"),
    ] = False,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
) -> None:
    """Answer Stage 3 Decision Cards and configure ADR mode/Markdown (interactively or via flags)."""
    eff_adr_mode = _validate_choice("adr-mode", adr_mode, _VALID_ADR_MODES) if adr_mode else None
    selections = _parse_kv_pairs(select or [], "--select")
    custom_answers = _parse_kv_pairs(custom or [], "--custom")
    adr_markdown: str | None = None
    if adr_file is not None:
        if not adr_file.is_file():
            console.print(f"[red]ADR file not found:[/red] {adr_file}")
            raise typer.Exit(code=1)
        adr_markdown = adr_file.read_text(encoding="utf-8")

    cfg = _load_config(config)
    engine, store, _audit, close = _build_engine(cfg)
    try:
        session = _require_session(store, session_id)
        if session.refinement is None:
            console.print("[red]No Stage 3 refinement exists yet. Run `vibefab refine clarify` first.[/red]")
            raise typer.Exit(code=1)

        has_explicit = bool(selections or custom_answers or eff_adr_mode or adr_markdown is not None or accept_recommended)
        if has_explicit:
            if accept_recommended:
                for card in session.refinement.decision_cards:
                    if card.id in selections or card.id in custom_answers:
                        continue
                    rec = next((o for o in card.options if o.recommended), None) or (
                        card.options[0] if card.options else None
                    )
                    if rec is not None:
                        selections[card.id] = rec.id
            session = engine.submit_decisions(
                session.id,
                selections=selections,
                custom_answers=custom_answers,
                adr_mode_selected=eff_adr_mode,
                adr_markdown=adr_markdown,
            )
        else:
            session = _run_interactive_decisions(engine, session, interactive=True)
    finally:
        close()

    if json_output:
        _emit_json(session.model_dump(mode="json"))
        return
    _render_refinement(session)


@refine_cli.command("slice")
def cmd_refine_slice(
    session_id: Annotated[str, typer.Argument(help="Refinement session ID (or unique prefix)")],
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Local path to target repository checkout"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Run Stage 4 (Slice & Draft Epic/Stories + instant deterministic DoR preview)."""
    _configure_logging(verbose=verbose)
    cfg = _load_config(config)
    engine, store, _audit, close = _build_engine(cfg, repo_path=repo_path)
    try:
        session = _require_session(store, session_id)
        session = _run_stage_guarded(engine, session.id, lambda: engine.run_slice(session.id))
    finally:
        close()

    if json_output:
        _emit_json(session.model_dump(mode="json"))
        return
    _render_draft(session)
    _render_dor_report(session)


@refine_cli.command("story")
def cmd_refine_story(
    session_id: Annotated[str, typer.Argument(help="Refinement session ID (or unique prefix)")],
    story_key: Annotated[str, typer.Argument(help="Target story key to refine (e.g. S1)")],
    action: Annotated[
        str,
        typer.Option(
            "--action",
            "-a",
            help="Refinement action: tighten_edge_cases, split, check_collisions, custom",
        ),
    ] = "custom",
    instruction: Annotated[
        str,
        typer.Option("--instruction", "-m", help="Additional PO instruction (required for --action custom)"),
    ] = "",
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Local path to target repository checkout"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Surgically refine or split a single drafted story and refresh deterministic DoR."""
    eff_action = _validate_choice("action", action, _VALID_REFINE_ACTIONS)
    if eff_action == "custom" and not instruction.strip():
        console.print("[red]Error:[/red] Provide --instruction when using --action custom.")
        raise typer.Exit(code=2)

    _configure_logging(verbose=verbose)
    cfg = _load_config(config)
    engine, store, _audit, close = _build_engine(cfg, repo_path=repo_path)
    try:
        session = _require_session(store, session_id)
        session = _run_stage_guarded(
            engine,
            session.id,
            lambda: engine.refine_story(
                session.id,
                story_key,
                action=eff_action,
                instruction=instruction,
            ),
        )
    finally:
        close()

    if json_output:
        _emit_json(session.model_dump(mode="json"))
        return
    _render_draft(session)
    _render_dor_report(session)


@refine_cli.command("audit")
def cmd_refine_audit(
    session_id: Annotated[str, typer.Argument(help="Refinement session ID (or unique prefix)")],
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Local path to target repository checkout"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Run Stage 5 (Cold-Context 10-Point Definition-of-Ready Audit) on a session."""
    _configure_logging(verbose=verbose)
    cfg = _load_config(config)
    engine, store, _audit, close = _build_engine(cfg, repo_path=repo_path)
    try:
        session = _require_session(store, session_id)
        session = _run_stage_guarded(engine, session.id, lambda: engine.run_dor_audit(session.id))
    finally:
        close()

    if json_output:
        _emit_json(session.model_dump(mode="json"))
        return
    _render_dor_report(session)


@refine_cli.command("fix")
def cmd_refine_fix(
    session_id: Annotated[str, typer.Argument(help="Refinement session ID (or unique prefix)")],
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Local path to target repository checkout"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Auto-fix failing 10-point DoR gates and immediately re-run Stage 5 DoR Audit."""
    _configure_logging(verbose=verbose)
    cfg = _load_config(config)
    engine, store, _audit, close = _build_engine(cfg, repo_path=repo_path)
    try:
        session = _require_session(store, session_id)
        session = _run_stage_guarded(engine, session.id, lambda: engine.run_auto_fix_dor(session.id))
    finally:
        close()

    if json_output:
        _emit_json(session.model_dump(mode="json"))
        return
    _render_draft(session)
    _render_dor_report(session)


@refine_cli.command("publish")
def cmd_refine_publish(
    session_id: Annotated[str, typer.Argument(help="Refinement session ID (or unique prefix)")],
    queue_label: Annotated[
        str | None,
        typer.Option("--queue-label", help="Initial queue label (status:ready or status:backlog)"),
    ] = None,
    adr_mode: Annotated[
        str | None,
        typer.Option("--adr-mode", help="ADR delivery mode: adr_pr_first or inline_with_stories"),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Preview ordered GitHub mutations without writing to GitHub"),
    ] = False,
    allow_dor_override: Annotated[
        bool,
        typer.Option("--allow-dor-override", help="Allow publishing as status:ready even if DoR gates fail"),
    ] = False,
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Local path to target repository checkout"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Publish a refined session's Epic, Stories, Sub-issues, and optional ADR PR to GitHub (Stage 6)."""
    eff_adr_mode = _validate_choice("adr-mode", adr_mode, _VALID_ADR_MODES) if adr_mode else None
    _configure_logging(verbose=verbose)
    cfg = _load_config(config)
    engine, store, _audit, close = _build_engine(cfg, repo_path=repo_path)
    try:
        session = _require_session(store, session_id)
        try:
            session, pub = engine.publish_session(
                session.id,
                queue_label=queue_label,
                adr_mode=eff_adr_mode,
                dry_run=dry_run,
                allow_dor_override=allow_dor_override,
            )
        except (KeyError, ValueError, RuntimeError) as exc:
            console.print(f"[red]Publish failed:[/red] {exc}")
            raise typer.Exit(code=1) from None
    finally:
        close()

    if json_output:
        _emit_json(
            {
                "session": session.model_dump(mode="json"),
                "publish_result": pub.model_dump(mode="json"),
            }
        )
        return
    _render_publish_result(pub)


# ---------------------------------------------------------------------------
# Subcommands: Stage 7 Lessons & Repo Overlay Scaffolding
# ---------------------------------------------------------------------------


@lessons_cli.command("list")
def cmd_lessons_list(
    status: Annotated[
        str | None,
        typer.Option("--status", help="Filter by status: pending, promoted, dismissed"),
    ] = None,
    all_repos: Annotated[
        bool,
        typer.Option("--all-repos", help="List lessons across all repositories"),
    ] = False,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
) -> None:
    """List harvested refinement lessons and standing invariants."""
    eff_status = _validate_choice("status", status, _VALID_LESSON_STATUSES) if status else None
    cfg = _load_config(config)
    store = RefinementStore(db_path=cfg.audit_db_path)
    lessons = store.list_lessons(
        repo_full_name=None if all_repos else cfg.target_repo,
        status=eff_status,
    )
    if json_output:
        _emit_json([les.model_dump(mode="json") for les in lessons])
        return
    _render_lessons_table(lessons, "all repos" if all_repos else cfg.target_repo)


@lessons_cli.command("harvest")
def cmd_lessons_harvest(
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Local path to target repository checkout"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Scan recent rework/rejected/needs-human runs and propose standing refinement invariants."""
    _configure_logging(verbose=verbose)
    cfg = _load_config(config)
    engine, _store, audit, close = _build_engine(cfg, repo_path=repo_path)
    try:
        lessons = engine.harvest_lessons(audit, repo_full_name=cfg.target_repo)
    finally:
        close()

    if json_output:
        _emit_json([les.model_dump(mode="json") for les in lessons])
        return
    _render_lessons_table(lessons, cfg.target_repo)


@lessons_cli.command("promote")
def cmd_lessons_promote(
    lesson_id: Annotated[str, typer.Argument(help="Lesson ID (or unique prefix)")],
    open_pr: Annotated[
        bool,
        typer.Option("--open-pr/--no-open-pr", help="Open a GitHub PR updating learned-invariants.md"),
    ] = True,
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Local path to target repository checkout"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Promote a harvested lesson into standing refinement invariants (optionally opening a PR)."""
    _configure_logging(verbose=verbose)
    cfg = _load_config(config)
    engine, store, _audit, close = _build_engine(cfg, repo_path=repo_path)
    try:
        lesson = _require_lesson(store, lesson_id)
        updated = engine.promote_lesson(lesson.id, open_pr=open_pr)
    finally:
        close()

    if json_output:
        _emit_json(updated.model_dump(mode="json"))
        return

    pr_suffix = f" (PR: {updated.promoted_pr_url})" if updated.promoted_pr_url else ""
    console.print(f"[green]Promoted lesson {updated.id}:[/green] {updated.title}{pr_suffix}")


@lessons_cli.command("dismiss")
def cmd_lessons_dismiss(
    lesson_id: Annotated[str, typer.Argument(help="Lesson ID (or unique prefix)")],
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
) -> None:
    """Dismiss a pending refinement lesson so it is not promoted."""
    cfg = _load_config(config)
    engine, store, _audit, close = _build_engine(cfg)
    try:
        lesson = _require_lesson(store, lesson_id)
        updated = engine.dismiss_lesson(lesson.id)
    finally:
        close()

    if json_output:
        _emit_json(updated.model_dump(mode="json"))
        return
    console.print(f"[yellow]Dismissed lesson {updated.id}:[/yellow] {updated.title}")


@refine_cli.command("scaffold-overlay")
def cmd_refine_scaffold_overlay(
    write: Annotated[
        bool,
        typer.Option("--write", help="Write SKILL.md directly into the local repository checkout"),
    ] = False,
    force: Annotated[
        bool,
        typer.Option("--force", help="Overwrite an existing SKILL.md when used with --write/--output"),
    ] = False,
    output: Annotated[
        Path | None,
        typer.Option("--output", "-o", help="Write generated overlay SKILL.md to a specific file path"),
    ] = None,
    open_pr: Annotated[
        bool,
        typer.Option("--open-pr", help="Open a GitHub PR adding .agents/skills/vibefab-refinement/SKILL.md"),
    ] = False,
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Local path to target repository checkout"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON output")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Scaffold a repository-specific `.agents/skills/vibefab-refinement/SKILL.md` overlay."""
    _configure_logging(verbose=verbose)
    cfg = _load_config(config)
    engine, _store, _audit, close = _build_engine(cfg, repo_path=repo_path)
    try:
        result = engine.scaffold_repo_overlay(repo_full_name=cfg.target_repo, open_pr=open_pr)
        written_path: Path | None = None
        if output is not None:
            target_file = output.resolve()
        elif write:
            resolved_repo = _resolve_repo_path(cfg, cfg.target_repo, explicit_repo_path=repo_path)
            if resolved_repo is None:
                console.print(
                    "[red]Could not locate a local checkout for --write.[/red] Pass `--repo-path` or `--output`."
                )
                raise typer.Exit(code=1)
            target_file = (resolved_repo / str(result["path"])).resolve()
        else:
            target_file = None

        if target_file is not None:
            if target_file.exists() and not force:
                console.print(
                    f"[red]Target file already exists:[/red] {target_file} (pass --force to overwrite)"
                )
                raise typer.Exit(code=1)
            target_file.parent.mkdir(parents=True, exist_ok=True)
            target_file.write_text(str(result["content"]), encoding="utf-8")
            written_path = target_file
            result["written_path"] = str(written_path)
    finally:
        close()

    if json_output:
        _emit_json(result)
        return

    if result.get("pr_url"):
        console.print(f"[green]Opened overlay PR:[/green] {result['pr_url']}")
    if written_path is not None:
        console.print(f"[green]Wrote overlay skill to:[/green] {written_path}")
    if not result.get("pr_url") and written_path is None:
        typer.echo(str(result["content"]))
