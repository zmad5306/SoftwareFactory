"""Typer CLI entry point for VibeFab (`vibefab`, with `factory` alias)."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table

from vibefab.audit import AuditStore
from vibefab.config import FactoryConfig, resolve_default_config_path
from vibefab.models import RunSummary
from vibefab.orchestrator import FactoryOrchestrator

app = typer.Typer(
    name="vibefab",
    help="VibeFab: Autonomous 8-phase GitHub-driven software factory.",
    no_args_is_help=True,
)
console = Console()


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


def _load_config(config_path: Path | None, profile: str | None = None) -> FactoryConfig:
    resolved = resolve_default_config_path(config_path)
    if not resolved.is_file():
        console.print(
            f"[red]Config file not found:[/red] {resolved}\n"
            "Copy `vibefab.example.yml` to `vibefab.yml` and set your target_repo."
        )
        raise typer.Exit(code=1)
    cfg = FactoryConfig.from_yaml(resolved)
    if profile:
        cfg.active_profile = profile
    cfg.get_active_profile()
    return cfg


def _print_run_summary(summary: RunSummary) -> None:
    table = Table(title=f"VibeFab Run Result — Issue #{summary.issue_number}")
    table.add_column("Field", style="cyan")
    table.add_column("Value")
    table.add_row("Run ID", summary.run_id)
    table.add_row("Issue", f"#{summary.issue_number} {summary.issue_title}")
    table.add_row("Mode", "Rework" if summary.is_rework else "New Feature")
    table.add_row("Final Status", summary.final_status.value)
    table.add_row("Branch", summary.branch_name)
    if summary.pr_url:
        table.add_row("PR", f"#{summary.pr_number} ({summary.pr_url})")
    table.add_row("Rework Cycles", str(summary.rework_cycles))
    table.add_row(
        "Tokens / Cost",
        f"{summary.usage.total_tokens:,} tokens (cached: {summary.usage.cached_tokens:,}) "
        f"~${summary.usage.estimated_cost_usd:.4f}",
    )
    if summary.reason:
        table.add_row("Reason", summary.reason)
    console.print(table)


@app.command("run")
def cmd_run(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    issue: Annotated[
        int | None, typer.Option("--issue", "-i", help="Run a specific GitHub issue number")
    ] = None,
    rework: Annotated[
        bool, typer.Option("--rework", help="Force rework mode (re-enter at Plan)")
    ] = False,
    allow_unready: Annotated[
        bool,
        typer.Option(
            "--allow-unready",
            help="Explicitly override readiness guard to run status:backlog or unlabeled issues",
        ),
    ] = False,
    profile: Annotated[
        str | None, typer.Option("--profile", "-p", help="Override active model profile")
    ] = None,
    skip_external_uat: Annotated[
        bool,
        typer.Option(
            "--skip-merge",
            "--skip-external-uat",
            help="Skip inline Merge gate even if enabled",
        ),
    ] = False,
    uat_provider: Annotated[
        str | None,
        typer.Option("--merge-provider", "--uat-provider", help="Override Merge gate provider"),
    ] = None,
    uat_model: Annotated[
        str | None,
        typer.Option("--merge-model", "--uat-model", help="Override Merge gate model"),
    ] = None,
    uat_effort: Annotated[
        str | None,
        typer.Option("--merge-effort", "--uat-effort", help="Override Merge gate effort level"),
    ] = None,
    uat_skill: Annotated[
        str | None,
        typer.Option("--merge-skill", "--uat-skill", help="Override Merge gate skill name or path"),
    ] = None,
    keep_worktree: Annotated[
        bool, typer.Option("--keep-worktree", help="Preserve git worktree after run")
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Run one issue (specified by --issue, or highest-priority eligible issue from the queue)."""
    _configure_logging(verbose=verbose)
    cfg = _load_config(config, profile=profile)
    orchestrator = FactoryOrchestrator(cfg, keep_worktree=keep_worktree)
    summary: RunSummary | None
    if issue is not None:
        try:
            summary = orchestrator.run_issue(
                issue,
                force_rework=rework,
                allow_unready=allow_unready,
                skip_external_uat=skip_external_uat,
                uat_provider_name=uat_provider,
                uat_model=uat_model,
                uat_effort=uat_effort,
                uat_skill=uat_skill,
            )
        except ValueError as exc:
            console.print(f"[red]Error:[/red] {exc}")
            raise typer.Exit(code=1) from exc
    else:
        summary = orchestrator.run_next()
        if summary is None:
            console.print("[yellow]No eligible issues found in queue.[/yellow]")
            return
    _print_run_summary(summary)


def _run_merge_gate_command(
    *,
    config: Path | None,
    issue: int | None,
    provider: str | None,
    model: str | None,
    effort: str | None,
    skill: str | None,
    no_merge: bool,
    list_providers: bool,
    keep_worktree: bool,
    verbose: bool,
) -> None:
    from vibefab.uat.executor import default_uat_registry

    if list_providers:
        table = Table(title="Registered Merge Gate Providers")
        table.add_column("Provider", style="cyan")
        table.add_column("Default Model")
        table.add_column("Default Effort")
        table.add_column("Availability")
        for name in default_uat_registry.list_providers():
            inst = default_uat_registry.create(name)
            ok, detail = inst.is_available()
            status_str = f"[green]available[/green] ({detail})" if ok else f"[yellow]unavailable[/yellow] ({detail})"
            table.add_row(name, inst.default_model, inst.default_effort, status_str)
        console.print(table)
        return

    _configure_logging(verbose=verbose)
    cfg = _load_config(config)
    orchestrator = FactoryOrchestrator(cfg, keep_worktree=keep_worktree)
    auto_merge_override = False if no_merge else None
    summary: RunSummary | None
    if issue is not None:
        summary = orchestrator.run_uat(
            issue,
            provider=provider,
            model=model,
            effort=effort,
            skill=skill,
            auto_merge=auto_merge_override,
        )
    else:
        summary = orchestrator.run_next_uat(
            provider=provider,
            model=model,
            effort=effort,
            skill=skill,
            auto_merge=auto_merge_override,
        )
        if summary is None:
            console.print("[yellow]No status:ready-for-merge issues with open PRs found.[/yellow]")
            return
    _print_run_summary(summary)


@app.command("merge")
def cmd_merge(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    issue: Annotated[
        int | None,
        typer.Option(
            "--issue",
            "-i",
            help="Run the Merge gate on a specific issue's PR (defaults to first ready-for-merge issue)",
        ),
    ] = None,
    provider: Annotated[
        str | None,
        typer.Option(
            "--provider",
            help="Merge gate provider (e.g. antigravity, claude, codex, command, mock)",
        ),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            "-m",
            help="Merge gate model override (e.g. neon, opus, sonnet, gpt-5.4)",
        ),
    ] = None,
    effort: Annotated[
        str | None,
        typer.Option("--effort", "-e", help="Merge gate effort override (low, medium, high, xhigh, max)"),
    ] = None,
    skill: Annotated[
        str | None,
        typer.Option("--skill", "-s", help="Merge gate skill name or relative SKILL.md path"),
    ] = None,
    no_merge: Annotated[
        bool,
        typer.Option("--no-merge", help="Evaluate and post PR comment without auto-merging"),
    ] = False,
    list_providers: Annotated[
        bool,
        typer.Option("--list-providers", help="List registered Merge gate providers and exit"),
    ] = False,
    keep_worktree: Annotated[
        bool, typer.Option("--keep-worktree", help="Preserve git worktree after Merge gate run")
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Run the automated Merge gate acceptance review on an open Pull Request."""
    _run_merge_gate_command(
        config=config,
        issue=issue,
        provider=provider,
        model=model,
        effort=effort,
        skill=skill,
        no_merge=no_merge,
        list_providers=list_providers,
        keep_worktree=keep_worktree,
        verbose=verbose,
    )


@app.command("uat", hidden=True)
def cmd_uat(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    issue: Annotated[int | None, typer.Option("--issue", "-i")] = None,
    provider: Annotated[str | None, typer.Option("--provider")] = None,
    model: Annotated[str | None, typer.Option("--model", "-m")] = None,
    effort: Annotated[str | None, typer.Option("--effort", "-e")] = None,
    skill: Annotated[str | None, typer.Option("--skill", "-s")] = None,
    no_merge: Annotated[bool, typer.Option("--no-merge")] = False,
    list_providers: Annotated[bool, typer.Option("--list-providers")] = False,
    keep_worktree: Annotated[bool, typer.Option("--keep-worktree")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    """Legacy alias for `vibefab merge`."""
    _run_merge_gate_command(
        config=config,
        issue=issue,
        provider=provider,
        model=model,
        effort=effort,
        skill=skill,
        no_merge=no_merge,
        list_providers=list_providers,
        keep_worktree=keep_worktree,
        verbose=verbose,
    )


@app.command("rescope")
def cmd_rescope(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    issue: Annotated[
        int | None,
        typer.Option(
            "--issue",
            "-i",
            help="Rescope a specific issue number (defaults to first status:needs-rescope issue)",
        ),
    ] = None,
    provider: Annotated[
        str | None,
        typer.Option(
            "--provider",
            help="Rescope provider (e.g. antigravity, claude, codex, command, mock)",
        ),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            "-m",
            help="Rescope model override (e.g. neon, opus, sonnet, gpt-5.4)",
        ),
    ] = None,
    effort: Annotated[
        str | None,
        typer.Option("--effort", "-e", help="Rescope effort override (low, medium, high, xhigh, max)"),
    ] = None,
    skill: Annotated[
        str | None,
        typer.Option("--skill", "-s", help="Issue planner skill name or relative SKILL.md path"),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Post proposed decomposition as a comment without creating child issues"),
    ] = False,
    apply: Annotated[
        bool,
        typer.Option("--apply", help="Force auto-creating child issues and re-wiring depends_on"),
    ] = False,
    list_providers: Annotated[
        bool,
        typer.Option("--list-providers", help="List registered rescope providers and exit"),
    ] = False,
    keep_worktree: Annotated[
        bool, typer.Option("--keep-worktree", help="Preserve git worktree after rescope run")
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Decompose an oversized GitHub issue into atomic, VibeFab-ready child stories."""
    from vibefab.rescope import create_default_rescope_registry

    if list_providers:
        reg = create_default_rescope_registry()
        table = Table(title="Registered Issue Rescope Providers")
        table.add_column("Provider", style="cyan")
        table.add_column("Default Model")
        table.add_column("Default Effort")
        table.add_column("Availability")
        for name in reg.list_providers():
            inst = reg.create(name)
            ok, detail = inst.is_available()
            status_str = (
                f"[green]available[/green] ({detail})"
                if ok
                else f"[yellow]unavailable[/yellow] ({detail})"
            )
            table.add_row(name, inst.default_model, inst.default_effort, status_str)
        console.print(table)
        return

    if dry_run and apply:
        console.print("[red]Error:[/red] Pass only one of --dry-run or --apply.")
        raise typer.Exit(code=2)

    _configure_logging(verbose=verbose)
    cfg = _load_config(config)
    orchestrator = FactoryOrchestrator(cfg, keep_worktree=keep_worktree)
    auto_apply_override: bool | None = None
    if dry_run:
        auto_apply_override = False
    elif apply:
        auto_apply_override = True

    summary: RunSummary | None
    if issue is not None:
        summary = orchestrator.run_rescope(
            issue,
            provider=provider,
            model=model,
            effort=effort,
            skill=skill,
            auto_apply=auto_apply_override,
        )
    else:
        summary = orchestrator.run_next_rescope(
            provider=provider,
            model=model,
            effort=effort,
            skill=skill,
            auto_apply=auto_apply_override,
        )
        if summary is None:
            console.print("[yellow]No status:needs-rescope issues found.[/yellow]")
            return
    _print_run_summary(summary)


@app.command("resolve-block")
def cmd_resolve_block(
    issue: Annotated[
        int | None,
        typer.Option(
            "--issue",
            "-i",
            help="Resolve a specific issue number (defaults to first status:blocked / status:needs-human issue)",
        ),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    provider: Annotated[
        str | None,
        typer.Option(
            "--provider",
            help="Frontier provider (e.g. antigravity, claude, codex, command, mock)",
        ),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            "-m",
            help="Frontier model override (e.g. neon, opus, sonnet, gpt-5.4)",
        ),
    ] = None,
    effort: Annotated[
        str | None,
        typer.Option("--effort", "-e", help="Frontier effort override (low, medium, high, xhigh, max)"),
    ] = None,
    force: Annotated[
        bool,
        typer.Option(
            "--force/--no-force",
            help="Allow resolving even if prior attempts reached max_attempts_per_issue (default: true for explicit --issue)",
        ),
    ] = True,
    list_providers: Annotated[
        bool,
        typer.Option("--list-providers", help="List registered Frontier providers and exit"),
    ] = False,
    keep_worktree: Annotated[
        bool,
        typer.Option("--keep-worktree", help="Preserve git worktree after resolution run"),
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Use the Frontier model to diagnose and automatically resolve a blocked or needs-human issue."""
    from vibefab.frontier import default_frontier_registry

    if list_providers:
        table = Table(title="Registered Frontier Block Resolver Providers")
        table.add_column("Provider", style="cyan")
        table.add_column("Default Model")
        table.add_column("Default Effort")
        table.add_column("Availability")
        for info in default_frontier_registry.describe_providers():
            status_str = (
                f"[green]available[/green] ({info['detail']})"
                if info["available"]
                else f"[yellow]unavailable[/yellow] ({info['detail']})"
            )
            table.add_row(
                str(info["name"]),
                str(info["default_model"]),
                str(info["default_effort"]),
                status_str,
            )
        console.print(table)
        return

    _configure_logging(verbose=verbose)
    cfg = _load_config(config)
    orchestrator = FactoryOrchestrator(cfg, keep_worktree=keep_worktree)

    summary: RunSummary | None
    try:
        if issue is not None:
            summary = orchestrator.run_block_resolver(
                issue,
                provider=provider,
                model=model,
                effort=effort,
                force=force,
            )
        else:
            summary = orchestrator.run_next_block_resolver(
                provider=provider,
                model=model,
                effort=effort,
                force=force,
            )
            if summary is None:
                console.print(
                    "[yellow]No eligible status:blocked or status:needs-human issues found.[/yellow]"
                )
                return
    except (KeyError, ValueError) as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=2) from exc

    _print_run_summary(summary)


@app.command("daemon")
def cmd_daemon(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    interval: Annotated[
        int | None, typer.Option("--interval", help="Override poll interval (seconds)")
    ] = None,
    profile: Annotated[
        str | None, typer.Option("--profile", "-p", help="Override active model profile")
    ] = None,
    max_parallel: Annotated[
        int | None,
        typer.Option(
            "--max-parallel",
            "-j",
            min=1,
            max=16,
            help="Override max concurrently running issues (1 = serial mode)",
        ),
    ] = None,
    max_polls: Annotated[
        int | None, typer.Option("--max-polls", help="Optional cap on poll iterations")
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Continuously poll GitHub and execute eligible issues in parallel up to HW headroom."""
    _configure_logging(verbose=verbose)
    cfg = _load_config(config, profile=profile)
    if interval is not None:
        cfg.poll_interval_seconds = interval
    if max_parallel is not None:
        cfg.parallel.max_parallel_issues = max_parallel
        cfg.parallel.enabled = max_parallel > 1
    eff_parallel = cfg.parallel.effective_max_parallel
    console.print(
        f"[green]Starting VibeFab daemon[/green] for [bold]{cfg.target_repo}[/bold] "
        f"(profile={cfg.active_profile}, poll={cfg.poll_interval_seconds}s, "
        f"max_parallel={eff_parallel}, local_llm_slots={min(cfg.parallel.max_local_llm_workers, eff_parallel)}, "
        f"merge_gate={'on' if cfg.external_uat.enabled else 'off'})"
    )
    import os
    import signal
    import threading

    orchestrator = FactoryOrchestrator(cfg)
    stop_event = threading.Event()
    force_abort = threading.Event()
    drain_started = threading.Event()
    prev_handlers: dict[signal.Signals, Any] = {}

    if hasattr(signal, "SIGUSR1") and hasattr(signal, "SIGUSR2"):
        def _on_pause_sig(_signum: int, _frame: Any) -> None:
            orchestrator.pause(reason="Paused via SIGUSR1")
            console.print("[yellow]VibeFab daemon paused (SIGUSR1) — send SIGUSR2 to resume.[/yellow]")

        def _on_resume_sig(_signum: int, _frame: Any) -> None:
            orchestrator.resume()
            console.print("[green]VibeFab daemon resumed (SIGUSR2).[/green]")

        prev_handlers[signal.SIGUSR1] = signal.signal(signal.SIGUSR1, _on_pause_sig)
        prev_handlers[signal.SIGUSR2] = signal.signal(signal.SIGUSR2, _on_resume_sig)
        console.print(
            f"[dim]Tip: kill -USR1 {os.getpid()} to pause all work, "
            f"kill -USR2 {os.getpid()} to resume.[/dim]"
        )

    def _on_shutdown_sig(signum: int, _frame: Any) -> None:
        try:
            sig_name = signal.Signals(signum).name
        except ValueError:
            sig_name = f"signal {signum}"
        if not drain_started.is_set():
            drain_started.set()
            console.print(
                f"[yellow]Received {sig_name} — draining active runs and saving checkpoints "
                f"(send again to force stop)...[/yellow]"
            )
            threading.Thread(
                target=orchestrator.graceful_shutdown_drain,
                kwargs={
                    "reason": f"Graceful shutdown ({sig_name})",
                    "stop_event": stop_event,
                    "abort_event": force_abort,
                },
                name="vibefab-daemon-shutdown",
                daemon=True,
            ).start()
        else:
            force_abort.set()
            stop_event.set()
            orchestrator._get_pause_controller().suspend_for_shutdown()

    for sig in (signal.SIGTERM, signal.SIGINT):
        prev_handlers[sig] = signal.signal(sig, _on_shutdown_sig)

    try:
        orchestrator.run_daemon(
            max_polls=max_polls,
            on_summary=_print_run_summary,
            stop_event=stop_event,
        )
    finally:
        for sig, prev in prev_handlers.items():
            signal.signal(sig, prev)


@app.command("status")
def cmd_status(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
) -> None:
    """Inspect the current GitHub issue queue and scheduling order."""
    cfg = _load_config(config)
    orchestrator = FactoryOrchestrator(cfg)
    snap = orchestrator.queue_status()

    table = Table(
        title=(
            f"VibeFab Queue — {cfg.target_repo} "
            f"(max_parallel={cfg.parallel.effective_max_parallel}, "
            f"story_affinity={'on' if cfg.parallel.story_affinity_enabled else 'off'})"
        )
    )
    table.add_column("Bucket", style="cyan")
    table.add_column("Count", justify="right")
    table.add_column("Issues")
    table.add_row(
        "status:changes-requested (preempts)",
        str(len(snap.changes_requested)),
        ", ".join(
            f"#{w.issue.number} ({w.metadata.priority.label})" for w in snap.changes_requested
        )
        or "-",
    )
    table.add_row(
        "status:ready (eligible)",
        str(len(snap.ready_eligible)),
        ", ".join(f"#{w.issue.number} ({w.metadata.priority.label})" for w in snap.ready_eligible)
        or "-",
    )
    table.add_row(
        "status:ready (waiting on deps)",
        str(len(snap.waiting_on_dependencies)),
        ", ".join(f"#{num} (needs {deps})" for num, deps in snap.waiting_on_dependencies) or "-",
    )
    table.add_row(
        "status:in-progress",
        str(len(snap.in_progress)),
        ", ".join(f"#{n}" for n in snap.in_progress) or "-",
    )
    table.add_row(
        "status:ready-for-merge",
        str(len(snap.ready_for_merge)),
        ", ".join(f"#{n}" for n in snap.ready_for_merge) or "-",
    )
    table.add_row(
        "status:blocked", str(len(snap.blocked)), ", ".join(f"#{n}" for n in snap.blocked) or "-"
    )
    table.add_row(
        "status:needs-human",
        str(len(snap.needs_human)),
        ", ".join(f"#{n}" for n in snap.needs_human) or "-",
    )
    if snap.active_parent_stories or snap.partial_parent_stories:
        story_parts: list[str] = []
        if snap.active_parent_stories:
            story_parts.append(
                "active: " + ", ".join(f"#{n}" for n in snap.active_parent_stories)
            )
        if snap.partial_parent_stories:
            story_parts.append(
                "in-flight: " + ", ".join(f"#{n}" for n in snap.partial_parent_stories)
            )
        table.add_row(
            "story affinity parents",
            str(len(snap.active_parent_stories) + len(snap.partial_parent_stories)),
            " | ".join(story_parts),
        )
    console.print(table)


def _fmt_compact_tokens(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 10_000:
        return f"{n / 1_000:.1f}k"
    return f"{n:,}"


def _fmt_provenance_badge(badge: str) -> str:
    labels = {
        "local_only": "[green]Local Only[/green]",
        "frontier_unblocked": "[yellow]Frontier Unblocked[/yellow]",
        "frontier_security_audited": "[magenta]Frontier Sec Audit[/magenta]",
        "frontier_merged": "[cyan]Frontier Merged[/cyan]",
        "frontier_rescoped": "[blue]Rescoped[/blue]",
    }
    return labels.get(badge, badge)


def _fmt_tier_tag(tier: str) -> str:
    if tier == "frontier":
        return "[yellow]frontier[/yellow]"
    if tier == "deterministic":
        return "[dim]check[/dim]"
    return "[green]local[/green]"


audit_cli = typer.Typer(
    name="audit",
    help=(
        "Holistic whole-repository Frontier system audits (`run`, `list`, `show`, `refine`), "
        "or inspect local run provenance logs when invoked without a subcommand."
    ),
    invoke_without_command=True,
)
app.add_typer(audit_cli, name="audit")


def _print_system_audit_report(report: Any) -> None:
    from rich.panel import Panel

    counts = report.severity_counts()
    grade_style = (
        "bold green"
        if str(report.overall_grade).startswith("A")
        else (
            "bold cyan"
            if str(report.overall_grade).startswith("B")
            else ("bold yellow" if str(report.overall_grade).startswith("C") else "bold red")
        )
    )
    console.print(
        Panel(
            f"Audit ID: [cyan]{report.audit_id}[/cyan] · Repo: [bold]{report.target_repo}[/bold] "
            f"@ [mono]{report.commit_sha or 'HEAD'}[/mono]\n"
            f"Status: {report.status} · Overall Grade: [{grade_style}]{report.overall_grade}[/{grade_style}] · "
            f"Trigger: {report.trigger} · Merged PRs since last audit: {report.merged_prs_since_last_audit}\n"
            f"Findings: [red]{counts['critical']} critical[/red] · [yellow]{counts['high']} high[/yellow] · "
            f"[cyan]{counts['medium']} medium[/cyan] · [dim]{counts['low']} low[/dim]\n"
            f"Provider: {report.provider}/{report.model} · Duration: {report.duration_seconds:.1f}s\n\n"
            f"{report.executive_summary or report.error}",
            title="Holistic System Audit Report",
            border_style="cyan",
        )
    )

    if report.scorecards:
        sc_table = Table(title="Component Scorecards")
        sc_table.add_column("Component", style="cyan")
        sc_table.add_column("Grade", justify="center")
        sc_table.add_column("Findings", justify="right")
        sc_table.add_column("Strengths")
        for sc in report.scorecards:
            sc_table.add_row(
                sc.component,
                sc.grade,
                str(len(sc.finding_ids)),
                "; ".join(sc.strengths[:2]) if sc.strengths else "-",
            )
        console.print(sc_table)

    if report.findings:
        f_table = Table(title="Audit Findings")
        f_table.add_column("ID", style="cyan")
        f_table.add_column("Severity")
        f_table.add_column("Status")
        f_table.add_column("Category")
        f_table.add_column("Component")
        f_table.add_column("Title")
        f_table.add_column("Tracking")
        sev_colors = {
            "critical": "bold red",
            "high": "yellow",
            "medium": "cyan",
            "low": "dim",
        }
        status_styles = {
            "open": ("dim", "OPEN"),
            "in_refinement": ("cyan", "IN REFINEMENT"),
            "pending_fix": ("yellow", "PENDING FIX"),
            "resolved": ("green", "RESOLVED"),
        }
        for f in report.findings:
            style = sev_colors.get(f.severity, "white")
            st_style, st_label = status_styles.get(f.status, ("dim", f.status.upper()))
            tracking_parts: list[str] = []
            if f.published_issue_numbers:
                tracking_parts.append(" ".join(f"#{n}" for n in f.published_issue_numbers))
            if f.refinement_session_id:
                tracking_parts.append(f.refinement_session_id)
            f_table.add_row(
                f.id,
                f"[{style}]{f.severity.upper()}[/{style}]",
                f"[{st_style}]{st_label}[/{st_style}]",
                f.category,
                f.component,
                f.title,
                " · ".join(tracking_parts) if tracking_parts else "-",
            )
        console.print(f_table)


@audit_cli.callback(invoke_without_command=True)
def cmd_audit(
    ctx: typer.Context,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", help="Number of recent runs to show")] = 20,
    run_id: Annotated[
        str | None, typer.Option("--run-id", help="Show per-role events for a specific run")
    ] = None,
) -> None:
    """Display local SQLite run audit logs (or use `vibefab audit run|list|show|refine` for holistic audits)."""
    if ctx.invoked_subcommand is not None:
        return

    from rich.panel import Panel

    from vibefab.audit import (
        aggregate_provenance_summaries,
        compute_run_provenance,
    )

    cfg = _load_config(config)
    store = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)

    if run_id:
        events = store.get_role_events(run_id)
        if not events:
            console.print(f"[yellow]No role events found for run_id={run_id}[/yellow]")
            return
        prov = compute_run_provenance(events)
        table = Table(title=f"Role Audit Trail — {run_id}")
        table.add_column("#", justify="right")
        table.add_column("Tier")
        table.add_column("Role", style="cyan")
        table.add_column("Model")
        table.add_column("Decision")
        table.add_column("Uncached", justify="right")
        table.add_column("Total", justify="right")
        table.add_column("Cached", justify="right")
        table.add_column("Cost ($)", justify="right")
        for ev in events:
            total = int(ev["prompt_tokens"]) + int(ev["completion_tokens"])
            uncached = int(ev.get("uncached_tokens") or 0)
            eff_role = str(ev.get("effective_role") or ev["role"])
            tier = str(ev.get("tier") or "local")
            table.add_row(
                str(ev["iteration"]),
                _fmt_tier_tag(tier),
                eff_role,
                str(ev["model"]),
                str(ev["decision"]),
                f"{uncached:,}",
                f"{total:,}",
                f"{int(ev['cached_tokens']):,}",
                f"{float(ev['estimated_cost_usd']):.4f}",
            )
        console.print(table)
        unblock_note = " | Fallback Unblock: [yellow]YES[/yellow]" if prov["used_fallback_unblock"] else ""
        console.print(
            Panel(
                f"Provenance: {_fmt_provenance_badge(str(prov['badge']))}{unblock_note}\n"
                f"Local: {prov['local_calls']} calls · {prov['local_uncached_tokens']:,} uncached tokens ({prov['local_share_pct']:.1f}%)   "
                f"Frontier: {prov['frontier_calls']} calls · {prov['frontier_uncached_tokens']:,} uncached tokens ({prov['frontier_share_pct']:.1f}%)",
                title="Run Provenance",
                border_style="cyan",
            )
        )
        return

    runs = store.list_runs(limit=limit)
    if not runs:
        console.print("[yellow]No factory runs recorded yet.[/yellow]")
        return

    prov_map = store.get_runs_provenance_map([r.run_id for r in runs])
    agg = aggregate_provenance_summaries([prov_map[r.run_id] for r in runs])

    table = Table(title="VibeFab Recent Runs")
    table.add_column("Run ID", style="cyan")
    table.add_column("Issue")
    table.add_column("Status")
    table.add_column("Tier / Provenance")
    table.add_column("Rework", justify="right")
    table.add_column("Uncached (L / F)", justify="right")
    table.add_column("Cost ($)", justify="right")
    table.add_column("PR")
    for r in runs:
        prov = prov_map.get(r.run_id) or compute_run_provenance([])
        badge_str = _fmt_provenance_badge(str(prov["badge"]))
        calls_str = f"L:{prov['local_calls']}"
        if prov["frontier_calls"] > 0:
            calls_str += f" F:{prov['frontier_calls']}"
        if prov["used_fallback_unblock"]:
            calls_str += " [yellow][Unblock][/yellow]"
        tok_split = (
            f"{_fmt_compact_tokens(int(prov['local_uncached_tokens']))} / "
            f"{_fmt_compact_tokens(int(prov['frontier_uncached_tokens']))}"
        )
        table.add_row(
            r.run_id,
            f"#{r.issue_number}",
            r.final_status.value,
            f"{badge_str} ({calls_str})",
            str(r.rework_cycles),
            tok_split,
            f"{r.usage.estimated_cost_usd:.4f}",
            f"#{r.pr_number}" if r.pr_number else "-",
        )
    console.print(table)
    console.print(
        Panel(
            f"Runs: {agg['total_runs']} total · [green]{agg['local_only_runs']} local-only[/green] "
            f"({agg['local_only_pct']:.1f}%) · [yellow]{agg['fallback_unblocked_runs']} fallback-unblocked[/yellow] · "
            f"[magenta]{agg.get('adversarial_security_runs', 0)} adv-security[/magenta] · "
            f"[cyan]{agg['frontier_merged_runs']} frontier-merged[/cyan]\n"
            f"Calls: Local {agg['local_calls']} vs Frontier {agg['frontier_calls']} "
            f"(plan={agg['frontier_calls_by_purpose'].get('plan', 0)}, "
            f"unblock={agg['frontier_calls_by_purpose']['fallback_unblock']}, "
            f"adv_sec={agg['frontier_calls_by_purpose'].get('adversarial_security', 0)}, "
            f"merge={agg['frontier_calls_by_purpose']['merge']}, "
            f"rescope={agg['frontier_calls_by_purpose']['rescope']})\n"
            f"Uncached Tokens: Local {agg['local_uncached_tokens']:,} ({agg['local_share_pct']:.1f}%) vs "
            f"Frontier {agg['frontier_uncached_tokens']:,} ({agg['frontier_share_pct']:.1f}%)",
            title="Local vs. Frontier Audit Summary",
            border_style="cyan",
        )
    )


@audit_cli.command("run")
def cmd_audit_run(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Optional local repository checkout path"),
    ] = None,
    focus: Annotated[
        list[str] | None,
        typer.Option("--focus", "-f", help="Priority crate/package/component to focus on (repeatable)"),
    ] = None,
    provider: Annotated[
        str | None,
        typer.Option("--provider", help="Frontier provider override (antigravity, claude, codex, command, mock)"),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option("--model", "-m", help="Frontier model override"),
    ] = None,
    effort: Annotated[
        str | None,
        typer.Option("--effort", "-e", help="Frontier effort override (low, medium, high, xhigh, max)"),
    ] = None,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON SystemAuditReport"),
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Run a holistic whole-repository Frontier system audit on the live default branch."""
    import json as _json

    from vibefab.notifications import NotificationService
    from vibefab.refinement.cli import _resolve_repo_path
    from vibefab.system_audit import SystemAuditEngine

    _configure_logging(verbose=verbose)
    cfg = _load_config(config)
    store = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    notif = NotificationService(audit=store, config_provider=lambda: cfg.notifications)
    engine = SystemAuditEngine(
        config=cfg,
        audit_store=store,
        repo_path_resolver=lambda r: _resolve_repo_path(cfg, r, explicit_repo_path=repo_path),
        notifications=notif,
    )

    def _on_ev(ev: dict[str, Any]) -> None:
        if not as_json and ev.get("type") == "system_audit_event":
            label = str(ev.get("label") or "").strip()
            if label:
                console.print(f"[dim]· {label}[/dim]")

    report = engine.run_audit(
        focus_components=focus,
        provider=provider,
        model=model,
        effort=effort,
        repo_path=repo_path,
        on_event=_on_ev,
    )
    if as_json:
        typer.echo(_json.dumps(report.model_dump(), indent=2))
    else:
        _print_system_audit_report(report)
    if report.status == "failed":
        raise typer.Exit(code=1)


@audit_cli.command("list")
def cmd_audit_list(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    limit: Annotated[int, typer.Option("--limit", "-n", help="Maximum number of audits to show")] = 20,
    all_repos: Annotated[
        bool,
        typer.Option("--all-repos", help="Include audits from all repositories"),
    ] = False,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Emit JSON list of SystemAuditReport objects"),
    ] = False,
) -> None:
    """List persisted holistic system audit reports."""
    import json as _json

    cfg = _load_config(config)
    store = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    audits = store.list_system_audits(
        target_repo=None if all_repos else cfg.target_repo,
        limit=limit,
    )
    if as_json:
        typer.echo(_json.dumps([a.model_dump() for a in audits], indent=2))
        return
    if not audits:
        console.print("[yellow]No holistic system audits recorded yet. Run `vibefab audit run`.[/yellow]")
        return

    table = Table(title=f"Holistic System Audits ({'all repos' if all_repos else cfg.target_repo})")
    table.add_column("Audit ID", style="cyan")
    table.add_column("Grade", justify="center")
    table.add_column("Status")
    table.add_column("Trigger")
    table.add_column("Commit")
    table.add_column("Crit / High / Med / Low", justify="right")
    table.add_column("Created At")
    for a in audits:
        c = a.severity_counts()
        table.add_row(
            a.audit_id,
            a.overall_grade,
            a.status,
            a.trigger,
            a.commit_sha or "-",
            f"{c['critical']} / {c['high']} / {c['medium']} / {c['low']}",
            a.created_at[:19],
        )
    console.print(table)


@audit_cli.command("show")
def cmd_audit_show(
    audit_id: Annotated[str, typer.Argument(help="Audit ID (or unique prefix)")],
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Emit full JSON SystemAuditReport"),
    ] = False,
) -> None:
    """Show full component scorecards and findings for a holistic system audit."""
    import json as _json

    cfg = _load_config(config)
    store = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    report = store.get_system_audit(audit_id)
    if report is None:
        matches = [a for a in store.list_system_audits(limit=100) if a.audit_id.startswith(audit_id)]
        if len(matches) == 1:
            report = matches[0]
        elif len(matches) > 1:
            console.print(f"[red]Ambiguous audit prefix '{audit_id}' ({len(matches)} matches).[/red]")
            raise typer.Exit(code=1)
    if report is None:
        console.print(f"[red]System audit not found:[/red] {audit_id}")
        raise typer.Exit(code=1)

    if as_json:
        typer.echo(_json.dumps(report.model_dump(), indent=2))
        return
    _print_system_audit_report(report)
    for f in report.findings:
        ev = ", ".join(f.evidence_paths) or "(none)"
        issues_str = ", ".join(f"#{n}" for n in f.published_issue_numbers) or "-"
        console.print(
            f"\n[bold cyan]{f.id}[/bold cyan] [{f.severity.upper()}] ({f.category}) "
            f"[{f.status.upper()}] — [bold]{f.title}[/bold]\n"
            f"  Component: {f.component}\n"
            f"  Issues: {issues_str} · Refinement: {f.refinement_session_id or '-'}\n"
            f"  Evidence: {ev}\n"
            f"  Impact: {f.reproduction_or_impact or f.description}\n"
            f"  Fix: {f.recommended_fix or '-'}"
        )


@audit_cli.command("refine")
def cmd_audit_refine(
    audit_id: Annotated[str, typer.Argument(help="Audit ID to hand off to Refinement Studio")],
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    severity: Annotated[
        str,
        typer.Option(
            "--severity",
            help="Comma-separated severities to include (e.g. 'critical,high')",
        ),
    ] = "critical,high",
    finding: Annotated[
        list[str] | None,
        typer.Option("--finding", "-f", help="Explicit finding ID(s) to send (overrides --severity)"),
    ] = None,
    mode: Annotated[
        str | None,
        typer.Option("--mode", help="Override Refinement Studio mode (security_finding | bug_report)"),
    ] = None,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Emit JSON payload containing session_id and updated audit"),
    ] = False,
) -> None:
    """Create a pre-populated Refinement Studio session from holistic audit findings."""
    import json as _json

    from vibefab.refinement.cli import _build_engine
    from vibefab.system_audit import SystemAuditEngine

    cfg = _load_config(config)
    ref_engine, _ref_store, store, cleanup = _build_engine(cfg)
    try:
        report = store.get_system_audit(audit_id)
        if report is None:
            matches = [a for a in store.list_system_audits(limit=100) if a.audit_id.startswith(audit_id)]
            if len(matches) == 1:
                report = matches[0]
        if report is None:
            console.print(f"[red]System audit not found:[/red] {audit_id}")
            raise typer.Exit(code=1)

        if finding:
            selected_ids = [fid.strip() for fid in finding if fid.strip()]
        else:
            allowed_sevs = {s.strip().lower() for s in severity.split(",") if s.strip()}
            selected_ids = [f.id for f in report.findings if f.severity.lower() in allowed_sevs]
            if not selected_ids:
                console.print(
                    f"[yellow]No findings matching severities ({', '.join(sorted(allowed_sevs))}) "
                    f"in audit {report.audit_id}.[/yellow]"
                )
                raise typer.Exit(code=1)

        sys_engine = SystemAuditEngine(config=cfg, audit_store=store)
        session, updated_report = sys_engine.send_findings_to_refinement(
            report.audit_id,
            finding_ids=selected_ids,
            refinement_engine=ref_engine,
            mode=mode,
        )
        if as_json:
            typer.echo(
                _json.dumps(
                    {
                        "session_id": session.id,
                        "session": session.model_dump(),
                        "audit": updated_report.model_dump(),
                    },
                    indent=2,
                )
            )
        else:
            console.print(
                f"[green]Created Refinement Studio session[/green] [bold cyan]{session.id}[/bold cyan] "
                f"(mode: {session.mode}) with {len(selected_ids)} finding(s) from [cyan]{report.audit_id}[/cyan]."
            )
            console.print(f"Title: {session.title}")
            console.print(
                f"[dim]Next: run `vibefab refine ground {session.id}` or open Refinement Studio in `vibefab ui`.[/dim]"
            )
    except ValueError as exc:
        console.print(f"[red]Error:[/red] {exc}")
        raise typer.Exit(code=1) from exc
    finally:
        cleanup()


@app.command("init-labels")
def cmd_init_labels(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
) -> None:
    """Create VibeFab status:*, priority:P0..P3, story, and epic labels on the target GitHub repo."""
    from vibefab.github_client import default_vibefab_label_specs

    cfg = _load_config(config)
    orchestrator = FactoryOrchestrator(cfg)
    ensure_labels_fn = getattr(orchestrator.github, "ensure_labels", None)
    if callable(ensure_labels_fn):
        created = ensure_labels_fn(default_vibefab_label_specs())
    else:
        created = orchestrator.github.ensure_factory_labels()
    if created:
        console.print(f"[green]Created labels:[/green] {', '.join(created)}")
    else:
        console.print("[green]All VibeFab labels already exist.[/green]")


@app.command("ui")
def cmd_ui(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    host: Annotated[str, typer.Option("--host", help="Host interface to bind")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", help="HTTP port to listen on")] = 8420,
    profile: Annotated[
        str | None, typer.Option("--profile", "-p", help="Override active model profile")
    ] = None,
    max_parallel: Annotated[
        int | None,
        typer.Option(
            "--max-parallel",
            "-j",
            min=1,
            max=16,
            help="Override max concurrently running issues (1 = serial mode)",
        ),
    ] = None,
    demo: Annotated[
        bool,
        typer.Option(
            "--demo",
            help="Launch in interactive sandbox demo mode (no GitHub token or local LLM needed)",
        ),
    ] = False,
    no_open: Annotated[
        bool,
        typer.Option("--no-open", help="Do not automatically open the browser"),
    ] = False,
    hud: Annotated[
        bool,
        typer.Option(
            "--hud",
            help="Also drive a connected Thermalright Trofeo Vision 9.16\" USB LCD HUD",
        ),
    ] = False,
    hud_rotate: Annotated[
        int | None,
        typer.Option("--hud-rotate", help="Override HUD rotation in degrees (0, 90, 180, 270)"),
    ] = None,
    hud_layout: Annotated[
        str | None,
        typer.Option(
            "--hud-layout",
            help="Override HUD layout (jumbotron, cockpit, pipeline, queue, thermals, compact)",
        ),
    ] = None,
    hud_views: Annotated[
        str | None,
        typer.Option(
            "--hud-views",
            help="Comma-separated jumbotron slide order (e.g. cockpit,pipeline,queue,thermals or all)",
        ),
    ] = None,
    hud_cycle_seconds: Annotated[
        float | None,
        typer.Option(
            "--hud-cycle-seconds",
            min=2.0,
            max=300.0,
            help="Seconds per slide in jumbotron mode",
        ),
    ] = None,
    hud_brightness: Annotated[
        float | None,
        typer.Option("--hud-brightness", min=0.05, max=1.0, help="Override HUD brightness (0.05-1.0)"),
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Launch the local VibeFab web dashboard."""
    import signal
    import threading
    import time
    import webbrowser
    from types import FrameType

    import uvicorn

    from vibefab.ui.demo import create_demo_runtime
    from vibefab.ui.runtime import FactoryRuntimeManager
    from vibefab.ui.server import create_app

    _configure_logging(verbose=verbose)
    if demo:
        runtime = create_demo_runtime()
        if max_parallel is not None:
            runtime.config.parallel.max_parallel_issues = max_parallel
            runtime.config.parallel.enabled = max_parallel > 1
        console.print(
            f"[green]VibeFab UI (DEMO sandbox)[/green] running at "
            f"[bold]http://{host}:{port}[/bold] (repo={runtime.config.target_repo}, "
            f"max_parallel={runtime.config.parallel.effective_max_parallel})"
        )
    else:
        cfg = _load_config(config, profile=profile)
        if max_parallel is not None:
            cfg.parallel.max_parallel_issues = max_parallel
            cfg.parallel.enabled = max_parallel > 1
        runtime = FactoryRuntimeManager(config=cfg)
        console.print(
            f"[green]VibeFab UI[/green] running at [bold]http://{host}:{port}[/bold] "
            f"(repo={cfg.target_repo}, profile={cfg.active_profile}, "
            f"max_parallel={cfg.parallel.effective_max_parallel})"
        )

    hud_service = None
    hud_enabled = hud or runtime.config.hud.enabled
    if hud_enabled:
        from vibefab.hud.collector import RuntimeHudCollector
        from vibefab.hud.renderer import VALID_LAYOUTS
        from vibefab.hud.service import (
            HudRuntimeOptions,
            HudService,
            normalize_jumbotron_views,
        )

        hud_cfg = runtime.config.hud
        rotate_val = hud_rotate if hud_rotate is not None else hud_cfg.rotate
        if rotate_val not in (0, 90, 180, 270):
            console.print("[red]Invalid --hud-rotate value. Choose one of: 0, 90, 180, 270.[/red]")
            runtime.close()
            raise typer.Exit(code=2)
        layout_val = (hud_layout or hud_cfg.layout).strip().lower()
        if layout_val not in VALID_LAYOUTS:
            console.print(
                f"[red]Invalid --hud-layout value. Choose one of: {', '.join(VALID_LAYOUTS)}.[/red]"
            )
            runtime.close()
            raise typer.Exit(code=2)
        raw_views = (
            [v.strip() for v in hud_views.split(",") if v.strip()]
            if hud_views
            else list(hud_cfg.jumbotron_views)
        )
        views_tuple = normalize_jumbotron_views(raw_views)
        cycle_val = (
            hud_cycle_seconds
            if hud_cycle_seconds is not None
            else hud_cfg.jumbotron_interval_seconds
        )
        opts = HudRuntimeOptions(
            vid=hud_cfg.device_vid,
            pid=hud_cfg.device_pid,
            serial=hud_cfg.serial,
            width=hud_cfg.width,
            height=hud_cfg.height,
            rotate=rotate_val,
            fps=hud_cfg.fps,
            keepalive_seconds=hud_cfg.keepalive_seconds,
            jpeg_quality=hud_cfg.jpeg_quality,
            brightness=hud_brightness if hud_brightness is not None else hud_cfg.brightness,
            layout=layout_val,
            jumbotron_views=views_tuple,
            jumbotron_interval_seconds=cycle_val,
            dry_run=hud_cfg.dry_run,
            preview_out=hud_cfg.preview_out,
        )
        hud_service = HudService(RuntimeHudCollector(runtime), options=opts)
        hud_service.start()
        mode_desc = (
            f"jumbotron[{','.join(views_tuple)} @ {cycle_val:.0f}s]"
            if layout_val == "jumbotron"
            else layout_val
        )
        console.print(
            f"[cyan]VibeFab USB LCD HUD[/cyan] enabled "
            f"({opts.width}x{opts.height}, mode={mode_desc}, rotate={opts.rotate}°, "
            f"preview=http://{host}:{port}/api/hud/preview.png)"
        )

    web_app = create_app(runtime, hud_service=hud_service)
    url = f"http://{host}:{port}"

    if not no_open:
        def _open_later() -> None:
            time.sleep(0.8)
            webbrowser.open(url)

        threading.Thread(target=_open_later, daemon=True).start()

    exit_signal_name: list[str] = []
    force_abort = threading.Event()

    class _VibeFabUvicornServer(uvicorn.Server):
        def handle_exit(self, sig: int, frame: FrameType | None) -> None:
            if not exit_signal_name:
                try:
                    exit_signal_name.append(signal.Signals(sig).name)
                except ValueError:
                    exit_signal_name.append(f"signal {sig}")
            else:
                force_abort.set()
            # Close open `/api/stream` SSE connections immediately so uvicorn exits
            # right away instead of hanging until timeout_graceful_shutdown or SIGKILL.
            runtime.close_sse_streams()
            super().handle_exit(sig, frame)

    uv_config = uvicorn.Config(
        web_app,
        host=host,
        port=port,
        log_level="info" if verbose else "warning",
        access_log=verbose,
        timeout_graceful_shutdown=5,
    )
    server = _VibeFabUvicornServer(uv_config)

    try:
        server.run()
    finally:
        if hud_service is not None:
            hud_service.stop()
        if demo:
            runtime.close()
        else:
            sig_label = exit_signal_name[0] if exit_signal_name else "exit"
            prev_drain_handlers: dict[signal.Signals, Any] = {}

            def _on_force_abort(_signum: int, _frame: FrameType | None) -> None:
                force_abort.set()

            for sig in (signal.SIGTERM, signal.SIGINT):
                prev_drain_handlers[sig] = signal.signal(sig, _on_force_abort)
            try:
                runtime.graceful_shutdown(
                    reason=f"Graceful shutdown ({sig_label})",
                    abort_event=force_abort,
                )
            finally:
                for sig, prev in prev_drain_handlers.items():
                    signal.signal(sig, prev)


# ---------------------------------------------------------------------------
# GitHub App CLI Subcommands (`vibefab github-app ...`)
# ---------------------------------------------------------------------------

github_app_cli = typer.Typer(
    help="Create, connect, and verify a GitHub App for VibeFab.",
    no_args_is_help=True,
)
app.add_typer(github_app_cli, name="github-app")


def _load_optional_config(config_path: Path | None) -> FactoryConfig:
    resolved = resolve_default_config_path(config_path)
    if resolved.is_file():
        return FactoryConfig.from_yaml(resolved)
    return FactoryConfig(target_repo="owner/repo")


@github_app_cli.command("setup")
def cmd_github_app_setup(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    name: Annotated[
        str, typer.Option("--name", help="Display name for the new private GitHub App")
    ] = "VibeFab",
    org: Annotated[
        str | None,
        typer.Option(
            "--org",
            help="GitHub organization slug to own this private App (omit for your personal account)",
        ),
    ] = None,
    port: Annotated[
        int, typer.Option("--port", help="Temporary localhost port for the Manifest callback")
    ] = 8425,
    webhook_url: Annotated[
        str | None,
        typer.Option("--webhook-url", help="Optional public webhook URL (/api/webhooks/github)"),
    ] = None,
    no_open: Annotated[
        bool, typer.Option("--no-open", help="Do not automatically open the browser")
    ] = False,
) -> None:
    """Create and connect a private, single-account/org GitHub App via GitHub's Manifest flow."""
    import html
    import json
    import secrets
    import threading
    import webbrowser
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import parse_qs, urlparse

    from vibefab.github_auth import (
        GitHubAppCredentialsStore,
        build_github_app_manifest,
        exchange_manifest_code,
        manifest_creation_url,
    )

    cfg = _load_optional_config(config)
    state_token = secrets.token_urlsafe(24)
    redirect_url = f"http://127.0.0.1:{port}/callback"
    manifest = build_github_app_manifest(
        redirect_url=redirect_url,
        app_name=name,
        webhook_url=webhook_url,
    )
    action_url = manifest_creation_url(
        web_base=cfg.github.web_base,
        org=org,
        state=state_token,
    )
    manifest_json_escaped = html.escape(json.dumps(manifest), quote=True)
    action_url_escaped = html.escape(action_url, quote=True)

    result_box: dict[str, object] = {}
    done_event = threading.Event()
    store = GitHubAppCredentialsStore(cfg.state_dir)

    class _ManifestHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:  # noqa: A002
            return None

        def _send_html(self, status_code: int, body: str) -> None:
            encoded = body.encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path in {"/", ""}:
                page = (
                    "<!doctype html><html><body style='font-family:system-ui;padding:2rem'>"
                    "<h2>Redirecting to GitHub to create your private VibeFab App...</h2>"
                    f"<form id='mf' method='post' action='{action_url_escaped}'>"
                    f"<input type='hidden' name='manifest' value='{manifest_json_escaped}'/>"
                    "<button type='submit' style='padding:10px 18px;font-size:15px'>"
                    "Continue to GitHub</button></form>"
                    "<script>document.getElementById('mf').submit();</script>"
                    "</body></html>"
                )
                self._send_html(200, page)
                return

            if parsed.path == "/callback":
                qs = parse_qs(parsed.query)
                code = (qs.get("code") or [""])[0]
                returned_state = (qs.get("state") or [""])[0]
                if not code or returned_state != state_token:
                    result_box["error"] = "Invalid or missing code/state from GitHub callback."
                    self._send_html(
                        400,
                        "<html><body style='font-family:system-ui;padding:2rem'>"
                        "<h2>Setup failed</h2><p>Invalid callback parameters.</p></body></html>",
                    )
                    done_event.set()
                    return

                try:
                    conversion = exchange_manifest_code(code, api_base=cfg.github.api_base)
                    saved = store.save_from_manifest_conversion(conversion)
                    result_box["saved"] = saved
                    slug = str(saved.get("app_slug") or "")
                    install_url = (
                        f"{cfg.github.web_base.rstrip('/')}/apps/{slug}/installations/new"
                        if slug
                        else ""
                    )
                    install_btn = (
                        f"<p><a href='{html.escape(install_url, quote=True)}' "
                        "style='display:inline-block;padding:10px 16px;background:#1d76db;"
                        "color:#fff;text-decoration:none;border-radius:6px'>"
                        "Install App on Your Repositories &rarr;</a></p>"
                        if install_url
                        else ""
                    )
                    self._send_html(
                        200,
                        "<html><body style='font-family:system-ui;padding:2rem;max-width:600px'>"
                        "<h2>VibeFab Private GitHub App Connected!</h2>"
                        f"<p>App ID: <code>{html.escape(str(saved['app_id']))}</code><br/>"
                        f"Slug: <code>{html.escape(slug or '-')}</code><br/>"
                        "Visibility: <strong>Private (this account/org only)</strong></p>"
                        f"{install_btn}"
                        "<p>You can close this tab and return to your terminal.</p>"
                        "</body></html>",
                    )
                except Exception as exc:  # noqa: BLE001
                    result_box["error"] = str(exc)
                    self._send_html(
                        500,
                        "<html><body style='font-family:system-ui;padding:2rem'>"
                        f"<h2>Setup failed</h2><p>{html.escape(str(exc))}</p></body></html>",
                    )
                finally:
                    done_event.set()
                return

            self._send_html(404, "Not found")

    server = ThreadingHTTPServer(("127.0.0.1", port), _ManifestHandler)
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()

    setup_url = f"http://127.0.0.1:{port}/"
    scope_desc = f"organization '{org}'" if org else "your personal GitHub account"
    console.print(
        f"[green]Private GitHub App Manifest setup ready[/green] (scoped to {scope_desc}).\n"
        f"Open [bold]{setup_url}[/bold] in your browser to create a private App owned solely by "
        f"{scope_desc} with least-privilege permissions (contents/issues/pull_requests: write, metadata: read)."
    )
    if not no_open:
        webbrowser.open(setup_url)

    try:
        while not done_event.wait(0.25):
            pass
    except KeyboardInterrupt:
        console.print("\n[yellow]GitHub App setup cancelled.[/yellow]")
        raise typer.Exit(code=130) from None
    finally:
        server.shutdown()
        server.server_close()

    if "error" in result_box:
        console.print(f"[red]GitHub App setup failed:[/red] {result_box['error']}")
        raise typer.Exit(code=1)

    saved_data = result_box.get("saved")
    assert isinstance(saved_data, dict)
    slug = str(saved_data.get("app_slug") or "")
    install_url = (
        f"{cfg.github.web_base.rstrip('/')}/apps/{slug}/installations/new" if slug else "-"
    )

    table = Table(title="Private GitHub App Connected")
    table.add_column("Field", style="cyan")
    table.add_column("Value")
    table.add_row("App ID", str(saved_data.get("app_id", "")))
    table.add_row("App Slug", slug or "-")
    if saved_data.get("app_owner"):
        table.add_row("Owner (Account/Org)", str(saved_data["app_owner"]))
    table.add_row("Visibility", "Private (this account/org only)")
    table.add_row("Bot Commit Author", f"{slug}[bot]" if slug else "vibefab[bot]")
    table.add_row("Private Key Saved", str(saved_data.get("private_key_path", "")))
    table.add_row("Credentials File", str(store.metadata_path.resolve()))
    table.add_row("Webhook Secret", "Saved (0600)" if saved_data.get("webhook_secret") else "Not set")
    table.add_row("Next Step — Install App", install_url)
    console.print(table)


@github_app_cli.command("status")
def cmd_github_app_status(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    verify: Annotated[
        bool,
        typer.Option(
            "--verify/--no-verify",
            help="Verify credentials live against GitHub API and check target_repo installation",
        ),
    ] = True,
) -> None:
    """Inspect active GitHub authentication mode (GitHub App vs token fallback) and verify access."""
    from vibefab.github_auth import (
        create_github_auth_provider,
        resolve_webhook_auto_run,
        resolve_webhook_secret,
    )

    resolved_config = resolve_default_config_path(config)
    cfg = _load_optional_config(resolved_config)
    has_config_file = resolved_config.is_file()
    target_repo = cfg.target_repo if has_config_file else None

    try:
        provider = create_github_auth_provider(cfg)
        summary = provider.status_summary(repo=target_repo, verify=verify)
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]GitHub authentication error:[/red] {exc}")
        raise typer.Exit(code=1) from None

    webhook_ok = bool(resolve_webhook_secret(cfg.github, cfg.state_dir))
    webhook_auto = resolve_webhook_auto_run(cfg.github, cfg.state_dir)

    table = Table(title="VibeFab GitHub Authentication Status")
    table.add_column("Field", style="cyan")
    table.add_column("Value")
    table.add_row("Active Mode", str(summary.get("mode", "unknown")))
    table.add_row("Configured auth_mode", cfg.github.auth_mode)
    table.add_row("Source", str(summary.get("source", "-")))
    if summary.get("mode") == "app":
        table.add_row("App ID", str(summary.get("app_id") or "-"))
        table.add_row("App Slug", str(summary.get("app_slug") or "-"))
        if summary.get("app_owner"):
            table.add_row("Owner (Account/Org)", str(summary["app_owner"]))
        table.add_row("Git Commit Author", f"{summary.get('bot_name')} <{summary.get('bot_email')}>")
        if summary.get("installations_count") is not None:
            table.add_row("Installations", str(summary["installations_count"]))
        if target_repo:
            inst_status = (
                f"Installed (id={summary.get('installation_id')})"
                if summary.get("installation_ok")
                else ("Not checked" if not verify else "Not installed / inaccessible")
            )
            table.add_row(f"Target Repo ({target_repo})", inst_status)
        if summary.get("install_url"):
            table.add_row("Install URL", str(summary["install_url"]))
    else:
        table.add_row("Token Available", "Yes" if summary.get("token_available") else "No")
        if summary.get("user_login"):
            table.add_row("Authenticated User", str(summary["user_login"]))
        table.add_row(
            "Recommendation",
            "Run `vibefab github-app setup` to upgrade from personal token to a GitHub App.",
        )
    table.add_row(
        "Webhook Receiver",
        f"Secret configured (auto_run={'on' if webhook_auto else 'off'})"
        if webhook_ok
        else "Not configured (optional)",
    )
    if summary.get("error"):
        table.add_row("Error", f"[red]{summary['error']}[/red]")
    console.print(table)
    if summary.get("error"):
        raise typer.Exit(code=1)


@github_app_cli.command("disconnect")
def cmd_github_app_disconnect(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    yes: Annotated[bool, typer.Option("--yes", "-y", help="Skip confirmation prompt")] = False,
) -> None:
    """Remove persisted GitHub App credentials from `.vibefab-state/` (or legacy `.factory-state/`)."""
    from vibefab.github_auth import GitHubAppCredentialsStore

    cfg = _load_optional_config(config)
    store = GitHubAppCredentialsStore(cfg.state_dir)
    if not store.exists() and not store.default_pem_path.is_file():
        console.print("[yellow]No persisted GitHub App credentials found in state_dir.[/yellow]")
        return
    if not yes and not typer.confirm(
        f"Remove stored GitHub App credentials from {cfg.state_dir}?"
    ):
        raise typer.Exit(code=0)
    store.clear()
    console.print(f"[green]Removed stored GitHub App credentials from {cfg.state_dir}.[/green]")


@app.command("cleanup")
def cmd_cleanup(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    include_wip: Annotated[
        bool,
        typer.Option(
            "--include-wip",
            help="Also delete preserved escalation WIP checkpoint branches",
        ),
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Remove leftover issue/UAT git worktrees and stale local `vibefab/*` (and legacy `factory/*`) branches to reclaim disk space."""
    from vibefab.workspace.git_worktree import prune_orphaned_worktrees

    _configure_logging(verbose=verbose)
    cfg = _load_optional_config(config)
    result = prune_orphaned_worktrees(cfg.workspaces_dir, keep_wip_branches=not include_wip)
    wip_suffix = (
        f" (preserved {len(result.preserved_wip_branches)} WIP checkpoint branch(es); "
        "pass --include-wip to remove)"
        if result.preserved_wip_branches
        else ""
    )
    if not result.removed_worktrees and not result.deleted_branches:
        console.print(
            f"[green]Workspace directory is already clean ({cfg.workspaces_dir}){wip_suffix}.[/green]"
        )
        return
    console.print(
        f"[green]Removed {len(result.removed_worktrees)} worktree(s) and "
        f"{len(result.deleted_branches)} stale local branch(es), "
        f"reclaimed {result.reclaimed_mb:.2f} MB{wip_suffix}.[/green]"
    )


@app.command("notify-test")
def cmd_notify_test(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    issue: Annotated[
        int | None, typer.Option("--issue", "-i", help="Optional issue number to include in alert")
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Send a test human-needed alert to verify mobile push (ntfy/Pushover) and webhook channels."""
    from vibefab.notifications import NotificationService

    _configure_logging(verbose=verbose)
    cfg = _load_optional_config(config)
    audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    service = NotificationService(audit=audit, config_provider=lambda: cfg.notifications)
    record = service.send_test_notification(target_repo=cfg.target_repo, issue_number=issue)
    results = record.get("delivery_results") or []

    console.print(
        f"[green]Recorded test notification #{record['id']}[/green] — {record['title']}"
    )
    if not results:
        console.print(
            "[yellow]No external push channels are enabled in config. "
            "Configure `notifications.ntfy`, `notifications.pushover`, or `notifications.webhooks` "
            "(or configure them in `vibefab ui` -> Alerts).[/yellow]"
        )
        return

    table = Table(title="External Push Delivery Results")
    table.add_column("Channel", style="cyan")
    table.add_column("Status")
    table.add_column("Details")
    had_failure = False
    for res in results:
        ok = bool(res.get("ok"))
        if not ok:
            had_failure = True
        status_text = f"[green]OK ({res.get('status_code', 200)})[/green]" if ok else "[red]FAILED[/red]"
        detail = str(res.get("error") or res.get("target") or "")
        table.add_row(str(res.get("channel") or "unknown"), status_text, detail)
    console.print(table)
    if had_failure:
        raise typer.Exit(code=1)


from vibefab.refinement.cli import (  # noqa: E402
    _build_engine as _build_refinement_engine,
)
from vibefab.refinement.cli import refine_cli  # noqa: E402

app.add_typer(refine_cli, name="refine")


@app.command("harvest-lessons")
def cmd_harvest_lessons(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Local path to target repository checkout"),
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Scan recent Merge rejections & needs-human runs and propose standing refinement invariants."""
    _configure_logging(verbose=verbose)
    cfg = _load_config(config)
    engine, _store, audit, close = _build_refinement_engine(cfg, repo_path=repo_path)
    try:
        lessons = engine.harvest_lessons(audit, repo_full_name=cfg.target_repo)
    finally:
        close()
    console.print(f"[green]Harvested {len(lessons)} lesson(s) for {cfg.target_repo}.[/green]")
    for les in lessons:
        console.print(f"- [{les.status}] {les.id} {les.title}: {les.rule_text}")


# ---------------------------------------------------------------------------
# Deterministic Standing Repo Lessons CLI (`vibefab lessons show | harvest`)
# ---------------------------------------------------------------------------

lessons_cli = typer.Typer(
    help="Inspect and deterministically harvest standing repository lessons (0 LLM tokens).",
    no_args_is_help=True,
)
app.add_typer(lessons_cli, name="lessons")


@lessons_cli.command("show")
def cmd_lessons_show(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    repo: Annotated[
        str | None,
        typer.Option("--repo", help="Override target_repo slug (default: config.target_repo)"),
    ] = None,
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Optional local checkout path to also read .vibefab/lessons.md"),
    ] = None,
    max_items: Annotated[
        int | None,
        typer.Option("--max-items", help="Maximum lessons to include (default: config.lessons.max_items)"),
    ] = None,
    max_chars: Annotated[
        int | None,
        typer.Option("--max-chars", help="Maximum prompt characters (default: config.lessons.max_chars)"),
    ] = None,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit structured JSON output"),
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Show active standing lessons merged from `.vibefab/lessons.md` and `<state_dir>/lessons/<repo>.json`."""
    from vibefab.lessons import (
        format_lessons_for_prompt,
        lessons_store_path,
        load_repo_standing_lessons,
    )

    _configure_logging(verbose=verbose)
    cfg = _load_config(config)
    target_repo = (repo or cfg.target_repo).strip()
    eff_max_items = max_items if max_items is not None else cfg.lessons.max_items
    eff_max_chars = max_chars if max_chars is not None else cfg.lessons.max_chars
    store_file = lessons_store_path(cfg.state_dir, target_repo)
    lessons = load_repo_standing_lessons(
        cfg.state_dir,
        target_repo,
        repo_path=repo_path,
        max_items=eff_max_items,
    )
    prompt_block = format_lessons_for_prompt(
        lessons,
        max_items=eff_max_items,
        max_chars=eff_max_chars,
    )
    if json_output:
        payload = {
            "target_repo": target_repo,
            "store_path": str(store_file),
            "count": len(lessons),
            "lessons": [les.model_dump(mode="json") for les in lessons],
            "prompt_preview": prompt_block,
        }
        console.print_json(json.dumps(payload))
        return

    if not lessons:
        console.print(
            f"[yellow]No standing lessons found for {target_repo}[/yellow] "
            f"(store: {store_file}). Run `vibefab lessons harvest` to extract recurring lessons."
        )
        return

    table = Table(title=f"Standing Repo Lessons — {target_repo}")
    table.add_column("Category", style="cyan", no_wrap=True)
    table.add_column("Count", justify="right", no_wrap=True)
    table.add_column("Sources", style="magenta")
    table.add_column("Last Seen", no_wrap=True)
    table.add_column("Rule")
    for les in lessons:
        count_label = "pinned" if les.pinned else f"{les.occurrences}x"
        last_seen_short = (les.last_seen or "")[:19].replace("T", " ") or "—"
        table.add_row(
            les.category,
            count_label,
            ", ".join(les.sources) or "—",
            last_seen_short,
            les.rule,
        )
    console.print(table)
    console.print(f"[dim]Store: {store_file} | Prompt size: {len(prompt_block)}/{eff_max_chars} chars[/dim]")


@lessons_cli.command("harvest")
def cmd_lessons_harvest(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    repo: Annotated[
        str | None,
        typer.Option("--repo", help="Override target_repo slug (default: config.target_repo)"),
    ] = None,
    max_runs: Annotated[
        int | None,
        typer.Option("--max-runs", help="Maximum recent runs to inspect in audit.sqlite"),
    ] = None,
    max_audits: Annotated[
        int | None,
        typer.Option("--max-audits", help="Maximum completed System Audits to inspect"),
    ] = None,
    min_occurrences: Annotated[
        int,
        typer.Option("--min-occurrences", help="Minimum occurrences required to keep a harvested pattern"),
    ] = 1,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit structured JSON output"),
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Deterministically harvest recurring Merge Gate, Security Review, and System Audit lessons (0 LLM tokens)."""
    from vibefab.lessons import harvest_recurring_lessons, lessons_store_path

    _configure_logging(verbose=verbose)
    cfg = _load_config(config)
    target_repo = (repo or cfg.target_repo).strip()
    audit = AuditStore(
        cfg.audit_db_path,
        cfg.audit_artifacts_dir,
        system_audits_dir=cfg.system_audits_dir,
    )
    lessons = harvest_recurring_lessons(
        audit,
        target_repo,
        state_dir=cfg.state_dir,
        max_runs=max_runs if max_runs is not None else cfg.lessons.max_runs_to_scan,
        max_audits=max_audits if max_audits is not None else cfg.lessons.max_audits_to_scan,
        min_occurrences=max(1, min_occurrences),
        max_lessons=max(cfg.lessons.max_items, 30),
        persist=True,
    )
    store_file = lessons_store_path(cfg.state_dir, target_repo)
    if json_output:
        payload = {
            "target_repo": target_repo,
            "store_path": str(store_file),
            "count": len(lessons),
            "lessons": [les.model_dump(mode="json") for les in lessons],
        }
        console.print_json(json.dumps(payload))
        return

    console.print(
        f"[green]Harvested {len(lessons)} recurring lesson(s) for {target_repo}[/green] "
        f"-> {store_file}"
    )
    for les in lessons:
        console.print(f"- [{les.category}] ({les.occurrences}x) {les.rule}")


# ---------------------------------------------------------------------------
# Testing Sandbox CLI Subcommands (`vibefab sandbox check | smoke`)
# ---------------------------------------------------------------------------

sandbox_cli = typer.Typer(
    help="Inspect, preflight, and smoke-test the isolated Testing Sandbox (Docker/Podman + Xvfb/Playwright).",
    no_args_is_help=True,
)
app.add_typer(sandbox_cli, name="sandbox")


def _make_sandbox_git_runner(
    cfg: FactoryConfig,
    repo_path: Path | None = None,
) -> tuple[Any, str]:
    from vibefab.github_auth import create_github_auth_provider
    from vibefab.orchestrator import _default_clone_url
    from vibefab.workspace.git_worktree import GitWorktreeRunner

    if repo_path is not None:
        resolved_path = repo_path.resolve()
        if not resolved_path.is_dir():
            console.print(f"[red]Repository path not found:[/red] {resolved_path}")
            raise typer.Exit(code=1)
        clone_url = str(resolved_path)
        git_runner = GitWorktreeRunner(
            clone_url=clone_url,
            workspaces_dir=cfg.workspaces_dir,
            repo_slug=cfg.target_repo,
        )
        return git_runner, clone_url

    auth = create_github_auth_provider(cfg)
    git_token_provider = None
    git_author_provider = None
    if auth is not None and auth.mode == "app":
        target_repo = cfg.target_repo
        git_token_provider = lambda: auth.get_token(repo=target_repo)  # noqa: E731
        git_author_provider = auth.get_git_author
    clone_url = _default_clone_url(cfg)
    git_runner = GitWorktreeRunner(
        clone_url=clone_url,
        workspaces_dir=cfg.workspaces_dir,
        repo_slug=cfg.target_repo,
        git_token_provider=git_token_provider,
        git_author_provider=git_author_provider,
    )
    return git_runner, clone_url


@sandbox_cli.command("check")
def cmd_sandbox_check(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    repo_path: Annotated[
        Path | None,
        typer.Option(
            "--repo-path",
            help="Optional local path to target repository to load `.vibefab.yml` / `.factory.yml` and Dockerfile directly",
        ),
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Verify Docker/Podman availability, resolve sandbox config, and validate/build the sandbox image."""
    from vibefab.config import TargetRepoConfig, resolve_sandbox_config
    from vibefab.safety import EnvironmentToolchainError, check_toolchain_preflight
    from vibefab.workspace.docker_runner import DockerWorkspaceRunner
    from vibefab.workspace.git_worktree import build_command_env

    _configure_logging(verbose=verbose)
    cfg = _load_config(config)
    git_runner, _clone_url = _make_sandbox_git_runner(cfg, repo_path=repo_path)

    inspect_repo_path: Path | None = None
    if repo_path is not None:
        inspect_repo_path = repo_path.resolve()
    elif (git_runner.base_clone_path / ".git").exists():
        inspect_repo_path = git_runner.base_clone_path

    if inspect_repo_path is not None:
        target_cfg = TargetRepoConfig.load_or_detect(
            inspect_repo_path,
            override_path=cfg.target_repo_config_override,
        )
    elif cfg.target_repo_config_override is not None and cfg.target_repo_config_override.is_file():
        target_cfg = TargetRepoConfig.load_or_detect(
            Path.cwd(),
            override_path=cfg.target_repo_config_override,
        )
    else:
        target_cfg = TargetRepoConfig()

    try:
        resolved = resolve_sandbox_config(
            cfg.sandbox,
            target_cfg.sandbox,
            stack=target_cfg.stack,
        )
    except ValueError as exc:
        console.print(f"[red]Sandbox policy error:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    table = Table(title=f"Testing Sandbox Configuration — {cfg.target_repo}")
    table.add_column("Setting", style="cyan")
    table.add_column("Value")
    table.add_row("Backend", resolved.backend)
    table.add_row("Runtime CLI", resolved.runtime_binary if resolved.is_containerized else "host")
    table.add_row("Target Config", f"{target_cfg.source} (stack={target_cfg.stack})")
    if resolved.dockerfile:
        table.add_row("Dockerfile", resolved.dockerfile)
    else:
        table.add_row("Image", resolved.image or "(none)")
    table.add_row("Network", resolved.network)
    table.add_row("Xvfb", "enabled" if resolved.xvfb else "disabled")
    table.add_row(
        "Limits",
        f"cpus={resolved.cpus}, memory={resolved.memory}, pids_limit={resolved.pids_limit}",
    )
    table.add_row("Caches", ", ".join(resolved.mount_caches) or "(none)")
    table.add_row(
        "UI Verification",
        (
            f"enabled (mode={resolved.ui_verification.mode}, trigger={resolved.ui_verification.trigger})"
            if resolved.ui_verification.enabled
            else "disabled"
        ),
    )
    if resolved.clamped_fields:
        table.add_row("Server Ceilings Applied", "; ".join(resolved.clamped_fields))
    if resolved.blocked_env_vars:
        table.add_row("Blocked Secret Envs", ", ".join(resolved.blocked_env_vars))
    console.print(table)

    if resolved.is_containerized:
        runner = DockerWorkspaceRunner(
            git_runner=git_runner,
            sandbox_config=resolved,
            repo_slug=cfg.target_repo,
        )
        try:
            preflight_info = runner.preflight(repo_path=inspect_repo_path)
        except EnvironmentToolchainError as exc:
            console.print(f"[red]Sandbox preflight FAILED:[/red] {exc}")
            raise typer.Exit(code=1) from exc

        status_bits = [f"image={preflight_info['image']}"]
        if preflight_info.get("built"):
            status_bits.append("built=yes")
        if preflight_info.get("pulled"):
            status_bits.append("pulled=yes")
        if preflight_info.get("xvfb_verified"):
            status_bits.append("xvfb-run=ok")
        console.print(
            f"[green]Sandbox preflight PASSED[/green] ({resolved.backend}: {', '.join(status_bits)})"
        )
        return

    missing = check_toolchain_preflight(
        target_cfg.commands,
        env_path=build_command_env().get("PATH"),
    )
    if missing:
        console.print("[red]Host toolchain preflight FAILED:[/red] " + "; ".join(missing))
        raise typer.Exit(code=1)
    console.print("[green]Worktree host preflight PASSED.[/green]")


@sandbox_cli.command("smoke")
def cmd_sandbox_smoke(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    repo_path: Annotated[
        Path | None,
        typer.Option(
            "--repo-path",
            help="Optional local git repository path to exercise without cloning from GitHub",
        ),
    ] = None,
    branch: Annotated[
        str | None,
        typer.Option("--branch", help="Base branch to check out (defaults to config.default_branch)"),
    ] = None,
    skip_ui: Annotated[
        bool,
        typer.Option("--skip-ui", help="Skip headless UI verification even if enabled"),
    ] = False,
    artifacts_dir: Annotated[
        Path | None,
        typer.Option("--artifacts-dir", help="Directory to save UI verification report & screenshots"),
    ] = None,
    keep_worktree: Annotated[
        bool,
        typer.Option("--keep-worktree", help="Preserve temporary git worktree after smoke run"),
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Boot a temporary worktree & sandbox container, run build/test + UI verification, and clean up."""
    import uuid
    from datetime import UTC, datetime

    from vibefab.config import TargetRepoConfig, resolve_sandbox_config
    from vibefab.models import RoleName
    from vibefab.roles.runner import _run_deterministic_checks
    from vibefab.safety import EnvironmentToolchainError
    from vibefab.ui_verification import (
        format_ui_verification_summary,
        run_ui_verification,
    )
    from vibefab.workspace.base import WorkspaceRunner
    from vibefab.workspace.docker_runner import DockerWorkspaceRunner

    _configure_logging(verbose=verbose)
    cfg = _load_config(config)
    effective_branch = (branch or cfg.default_branch or "main").strip()
    git_runner, _clone_url = _make_sandbox_git_runner(cfg, repo_path=repo_path)

    smoke_id = f"smoke-{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}-{uuid.uuid4().hex[:6]}"
    out_dir = (
        artifacts_dir.resolve()
        if artifacts_dir is not None
        else (cfg.state_dir / "sandbox-smoke" / smoke_id).resolve()
    )

    console.print(
        f"[cyan]Preparing temporary worktree[/cyan] for [bold]{cfg.target_repo}[/bold] "
        f"(branch={effective_branch})..."
    )
    handle = git_runner.prepare_issue_workspace(
        issue_number=0,
        branch_name=f"factory/{smoke_id}",
        base_branch=effective_branch,
        is_rework=False,
    )

    active_runner: WorkspaceRunner = git_runner
    try:
        target_cfg = TargetRepoConfig.load_or_detect(
            handle.worktree_path,
            override_path=cfg.target_repo_config_override,
        )
        try:
            resolved = resolve_sandbox_config(
                cfg.sandbox,
                target_cfg.sandbox,
                stack=target_cfg.stack,
            )
        except ValueError as exc:
            console.print(f"[red]Sandbox policy error:[/red] {exc}")
            raise typer.Exit(code=1) from exc

        if resolved.is_containerized:
            docker_runner = DockerWorkspaceRunner(
                git_runner=git_runner,
                sandbox_config=resolved,
                repo_slug=cfg.target_repo,
                run_id=smoke_id,
            )
            try:
                preflight_info = docker_runner.preflight(repo_path=handle.worktree_path)
                docker_runner.ensure_container(handle)
            except EnvironmentToolchainError as exc:
                console.print(f"[red]Sandbox startup FAILED:[/red] {exc}")
                raise typer.Exit(code=1) from exc
            active_runner = docker_runner
            console.print(
                f"[green]Sandbox container ready[/green] "
                f"(backend={resolved.backend}, image={preflight_info['image']}, "
                f"xvfb={'on' if resolved.xvfb else 'off'})"
            )
        else:
            console.print(
                f"[cyan]Running smoke checks on worktree backend[/cyan] (stack={target_cfg.stack})"
            )

        timeout = max(cfg.guardrails.command_timeout_seconds, target_cfg.timeouts.command_seconds)
        try:
            evidence, failures, _unresolved, cmds_passed = _run_deterministic_checks(
                workspace=active_runner,
                handle=handle,
                target_config=target_cfg,
                timeout=timeout,
                role=RoleName.TEST,
                event_prefix="smoke_command",
            )
        except EnvironmentToolchainError as exc:
            console.print(f"[red]Toolchain error during smoke checks:[/red] {exc}")
            raise typer.Exit(code=1) from exc

        cmd_table = Table(title=f"Sandbox Smoke Commands ({resolved.backend})")
        cmd_table.add_column("Step", style="cyan")
        cmd_table.add_column("Command")
        cmd_table.add_column("Status")
        cmd_table.add_column("Duration", justify="right")
        for ev in evidence:
            badge = "[green]PASS[/green]" if ev.passed else f"[red]FAIL (exit {ev.exit_code})[/red]"
            cmd_table.add_row(ev.name, ev.command, badge, f"{ev.duration_seconds}s")
        console.print(cmd_table)

        if not cmds_passed:
            for ev in evidence:
                if not ev.passed:
                    detail = (ev.stderr or ev.stdout).strip()[-1000:]
                    if detail:
                        console.print(f"[red]--- {ev.name} output ---[/red]\n{detail}")

        ui_passed = True
        ui_report = None
        if resolved.ui_verification.enabled and not skip_ui:
            console.print(
                f"[cyan]Running headless UI verification[/cyan] (mode={resolved.ui_verification.mode})..."
            )
            ui_report = run_ui_verification(
                workspace=active_runner,
                handle=handle,
                sandbox_config=resolved,
                timeout_seconds=timeout,
                output_dir=out_dir,
                force=True,
            )
            if ui_report is not None:
                ui_passed = ui_report.passed
                console.print(format_ui_verification_summary(ui_report))
                console.print(f"[dim]Saved UI verification artifacts to:[/dim] {out_dir}")

        if cmds_passed and ui_passed:
            console.print("[green]Sandbox smoke PASSED.[/green]")
        else:
            if failures:
                console.print("[red]Failures:[/red] " + "; ".join(failures))
            console.print("[red]Sandbox smoke FAILED.[/red]")
            raise typer.Exit(code=1)
    finally:
        if not keep_worktree:
            active_runner.cleanup_workspace(handle)
        elif isinstance(active_runner, DockerWorkspaceRunner):
            active_runner.stop_container(handle)


skills_cli = typer.Typer(
    name="skills",
    help="Inspect, validate, and onboard repository Phase Skills and AGENTS.md.",
    no_args_is_help=True,
)
app.add_typer(skills_cli, name="skills")


@skills_cli.command("contract")
def cmd_skills_contract(
    phase: Annotated[
        str | None,
        typer.Option("--phase", help="Show contract details for a single phase"),
    ] = None,
) -> None:
    """Display the VibeFab Phase Skill Interface specification."""
    from vibefab.skills import (
        ORDERED_PHASE_KEYS,
        PHASE_SKILL_CONTRACTS,
        SKILL_CONTRACT_VERSION,
        normalize_phase_key,
    )

    keys = list(ORDERED_PHASE_KEYS)
    if phase:
        norm = normalize_phase_key(phase)
        if norm not in PHASE_SKILL_CONTRACTS:
            console.print(f"[red]Unknown phase:[/red] {phase}")
            raise typer.Exit(code=1)
        keys = [norm]

    table = Table(title=f"VibeFab Phase Skill Interface (contract_version: {SKILL_CONTRACT_VERSION})")
    table.add_column("Phase", style="cyan")
    table.add_column("Requirement")
    table.add_column("Default Path")
    table.add_column("Mode")
    table.add_column("Max Chars", justify="right")
    table.add_column("Purpose")
    for key in keys:
        c = PHASE_SKILL_CONTRACTS[key]
        table.add_row(
            c.phase,
            c.requirement,
            c.default_rel_path,
            "read-only" if c.read_only else "write/exec",
            str(c.max_chars),
            c.summary,
        )
    console.print(table)


def _print_skills_report(report: Any) -> None:
    status_tag = "[green]READY[/green]" if report.ready else "[yellow]ONBOARDING NEEDED[/yellow]"
    agents_tag = (
        f"[green]{report.agents_md_path}[/green]"
        if report.has_agents_md
        else "[yellow]missing[/yellow]"
    )
    console.print(
        f"Phase Skills Status: {status_tag}  "
        f"(stack={report.detected_stack}, AGENTS.md={agents_tag}, "
        f"ui_surfaces={report.has_ui_surfaces}, security_surfaces={report.has_security_surfaces})"
    )
    table = Table(title=f"Phase Skills — {report.repo_path}")
    table.add_column("Phase", style="cyan")
    table.add_column("Required")
    table.add_column("Status")
    table.add_column("Skill Path")
    table.add_column("Size / Budget", justify="right")
    table.add_column("Notes")
    for p in report.phases:
        if p.status == "ok":
            badge = "[green]OK[/green]"
        elif p.status == "missing":
            badge = "[red]MISSING[/red]"
        elif p.status == "invalid":
            badge = "[red]INVALID[/red]"
        elif p.status == "disabled":
            badge = "[dim]DISABLED[/dim]"
        else:
            badge = "[dim]OPTIONAL[/dim]"
        notes = "; ".join(p.errors) if p.errors else ("; ".join(p.warnings) if p.warnings else p.reason)
        size_str = f"{p.char_count} / {p.max_chars}" if p.char_count else f"— / {p.max_chars}"
        table.add_row(
            p.phase,
            "yes" if p.required else "no",
            badge,
            p.skill_path or p.expected_path,
            size_str,
            notes,
        )
    console.print(table)


@skills_cli.command("check")
def cmd_skills_check(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Optional path to vibefab.yml"),
    ] = None,
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Local repository checkout path (defaults to cwd)"),
    ] = None,
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Emit machine-readable JSON report"),
    ] = False,
) -> None:
    """Validate repository phase skills and AGENTS.md against the VibeFab Phase Skill Interface."""
    import json as _json

    from vibefab.skills import validate_repo_skills

    cfg: FactoryConfig | None = None
    if config is not None:
        cfg = _load_config(config)
    target_path = (repo_path or Path.cwd()).resolve()
    report = validate_repo_skills(target_path, factory_config=cfg)
    if as_json:
        console.print(_json.dumps(report.model_dump(exclude={"resolved_skills"}), indent=2))
    else:
        _print_skills_report(report)
    if not report.ready:
        if not as_json:
            console.print(
                "[yellow]Tip:[/yellow] Run `vibefab skills onboard --repo-path "
                f"{target_path} --interactive` to onboard with Grill Me + Frontier."
            )
        raise typer.Exit(code=1)


@skills_cli.command("onboard")
def cmd_skills_onboard(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Optional path to vibefab.yml"),
    ] = None,
    repo_path: Annotated[
        Path | None,
        typer.Option("--repo-path", help="Local repository checkout path (defaults to cwd)"),
    ] = None,
    provider: Annotated[
        str | None,
        typer.Option("--provider", help="Frontier provider (antigravity, claude, codex, command, mock)"),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option("--model", "-m", help="Frontier model override"),
    ] = None,
    effort: Annotated[
        str | None,
        typer.Option("--effort", "-e", help="Frontier effort override"),
    ] = None,
    phase: Annotated[
        list[str] | None,
        typer.Option("--phase", help="Specific phase(s) to generate (repeatable)"),
    ] = None,
    interactive: Annotated[
        bool,
        typer.Option("--interactive", "-I", help="Run a Grill Me interview before generating skills & AGENTS.md"),
    ] = False,
    no_frontier: Annotated[
        bool,
        typer.Option("--no-frontier", help="Use deterministic offline templates instead of a frontier CLI"),
    ] = False,
    force: Annotated[
        bool,
        typer.Option("--force", help="Regenerate even already-valid skills"),
    ] = False,
    include_agents_md: Annotated[
        bool | None,
        typer.Option(
            "--include-agents-md/--no-agents-md",
            help="Generate AGENTS.md when missing (or overwrite with --force)",
        ),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Preview generated files without writing to disk"),
    ] = False,
    open_pr: Annotated[
        bool,
        typer.Option("--open-pr", help="Onboard target_repo from vibefab.yml on a branch and open a PR"),
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Onboard a repository by generating phase skills (and AGENTS.md if missing) via Grill Me + Frontier."""
    from vibefab.frontier import FrontierProviderError
    from vibefab.skills import (
        OnboardingInterviewExchange,
        onboard_repo_and_open_pr,
        onboard_repo_skills,
        run_onboarding_interview_turn,
    )

    _configure_logging(verbose=verbose)
    cfg: FactoryConfig | None = None
    if config is not None or open_pr:
        cfg = _load_config(config)

    target_path = (repo_path or Path.cwd()).resolve()
    exchanges: list[OnboardingInterviewExchange] = []

    if interactive:
        console.print("[bold cyan]VibeFab Grill Me — Repository Onboarding Interview[/bold cyan]")
        while True:
            turn = run_onboarding_interview_turn(
                target_path,
                exchanges=exchanges,
                factory_config=cfg,
                use_frontier=not no_frontier,
                provider_name=provider,
                model=model,
                effort=effort,
            )
            if turn.done:
                console.print(f"[green]{turn.summary}[/green]")
                break
            console.print(f"\n[bold]{turn.topic or 'Question'}[/bold] ({turn.turn_number}/{turn.max_turns})")
            console.print(turn.question)
            if turn.why_it_matters:
                console.print(f"[dim]{turn.why_it_matters}[/dim]")
            default_choice = ""
            for idx, opt in enumerate(turn.options, start=1):
                rec = " [green](Recommended)[/green]" if opt.recommended else ""
                desc = f" — {opt.description}" if opt.description else ""
                console.print(f"  {idx}. {opt.label}{rec}{desc}")
                if opt.recommended and not default_choice:
                    default_choice = str(idx)
            raw_ans = typer.prompt(
                "Choose option number, type a custom answer, or 'skip' to generate now",
                default=default_choice or "1",
            ).strip()
            if raw_ans.lower() in {"skip", "done", "finish"}:
                break
            selected_id: str | None = None
            answer_text = raw_ans
            if raw_ans.isdigit():
                idx_num = int(raw_ans) - 1
                if 0 <= idx_num < len(turn.options):
                    chosen = turn.options[idx_num]
                    selected_id = chosen.id
                    answer_text = (
                        f"{chosen.label}: {chosen.description}" if chosen.description else chosen.label
                    )
            exchanges.append(
                OnboardingInterviewExchange(
                    question=turn.question,
                    topic=turn.topic,
                    why_it_matters=turn.why_it_matters,
                    answer=answer_text,
                    selected_option_id=selected_id,
                    options=turn.options,
                )
            )

    try:
        if open_pr:
            assert cfg is not None
            orchestrator = FactoryOrchestrator(cfg)
            result = onboard_repo_and_open_pr(
                config=cfg,
                workspace=orchestrator.workspace,
                github=orchestrator.github,
                phases=phase,
                force=force,
                use_frontier=not no_frontier,
                include_agents_md=include_agents_md,
                interview_exchanges=exchanges or None,
                provider_name=provider,
                model=model,
                effort=effort,
            )
        else:
            result = onboard_repo_skills(
                target_path,
                factory_config=cfg,
                phases=phase,
                force=force,
                use_frontier=not no_frontier,
                write_files=not dry_run,
                include_agents_md=include_agents_md,
                interview_exchanges=exchanges or None,
                provider_name=provider,
                model=model,
                effort=effort,
            )
            if not dry_run and cfg is not None:
                from vibefab.github_client import ensure_default_labels_best_effort

                try:
                    ensure_default_labels_best_effort(
                        FactoryOrchestrator(cfg).github,
                        repo_name=cfg.target_repo,
                    )
                except Exception as label_exc:  # noqa: BLE001
                    logging.getLogger(__name__).debug(
                        "Best-effort label bootstrap skipped during skills onboard: %s",
                        label_exc,
                    )
    except (FrontierProviderError, ValueError) as exc:
        console.print(f"[red]Onboarding failed:[/red] {exc}")
        raise typer.Exit(code=1) from exc

    console.print(f"[green]{result.summary}[/green]")
    if result.written_paths:
        console.print("Written files:")
        for p in result.written_paths:
            console.print(f"  - {p}")
    elif dry_run and (result.generated_skills or result.generated_agents_md):
        console.print("[cyan]Dry run — would generate:[/cyan]")
        if result.generated_agents_md:
            console.print(f"  - AGENTS.md ({len(result.generated_agents_md)} chars)")
        for sk in result.generated_skills.values():
            console.print(f"  - {sk.path} ({sk.char_count}/{sk.max_chars} chars)")
    if result.pr_url:
        console.print(f"[bold green]Opened onboarding PR:[/bold green] {result.pr_url}")
    if result.warnings:
        for w in result.warnings:
            console.print(f"[yellow]Warning:[/yellow] {w}")
    _print_skills_report(result.validation_after)


dataset_cli = typer.Typer(
    help="Inspect and export secret-redacted SFT & DPO fine-tuning datasets from VibeFab runs.",
    no_args_is_help=True,
)
app.add_typer(dataset_cli, name="dataset")


@dataset_cli.command("stats")
def cmd_dataset_stats(
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    repo: Annotated[
        str | None,
        typer.Option("--repo", help="Filter by target_repo (defaults to active config target_repo)"),
    ] = None,
    all_repos: Annotated[
        bool,
        typer.Option("--all-repos", help="Include trajectories across all repositories in audit.sqlite"),
    ] = False,
    only_merged: Annotated[
        bool,
        typer.Option(
            "--only-merged/--include-unmerged",
            help="Include only status:done merged runs for SFT/build-rework (default: --only-merged)",
        ),
    ] = True,
    max_chars: Annotated[
        int,
        typer.Option("--max-chars", help="Maximum character length per SFT example"),
    ] = 128_000,
    max_dpo_chars: Annotated[
        int,
        typer.Option(
            "--max-dpo-chars",
            help="Maximum character length per DPO pair (prompt + chosen + rejected)",
        ),
    ] = 200_000,
    max_tool_result_chars: Annotated[
        int,
        typer.Option(
            "--max-tool-result-chars",
            help="Maximum character length per tool-result turn when compacting",
        ),
    ] = 3_000,
    compact_tool_outputs: Annotated[
        bool,
        typer.Option(
            "--compact-tool-outputs/--no-compact-tool-outputs",
            help="Deterministically compact oversized tool-result outputs for training (default: enabled)",
        ),
    ] = True,
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Print machine-readable JSON statistics"),
    ] = False,
) -> None:
    """Summarize eligible SFT trajectories and DPO preference pairs in AuditStore."""
    import json

    from vibefab.dataset import DatasetExportOptions, compute_dataset_stats

    cfg = _load_config(config)
    audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    target_repo = None if all_repos else (repo or cfg.target_repo)
    opts = DatasetExportOptions(
        target_repo=target_repo,
        all_repos=all_repos,
        only_merged=only_merged,
        max_chars_per_example=max_chars,
        max_chars_per_dpo_example=max_dpo_chars,
        compact_tool_outputs=compact_tool_outputs,
        max_tool_result_chars=max_tool_result_chars,
    )
    stats = compute_dataset_stats(audit, opts)

    if json_output:
        typer.echo(json.dumps(stats.model_dump(), indent=2))
        return

    scope_label = "all repositories" if all_repos else (target_repo or "all repositories")
    table = Table(title=f"VibeFab Dataset Stats — {scope_label}")
    table.add_column("Metric", style="cyan")
    table.add_column("Value")
    table.add_row("Runs Scanned", f"{stats.runs_scanned} ({stats.merged_runs} merged / status:done)")
    table.add_row("Unique Issues", str(stats.unique_issues))
    table.add_row("Filter", "merged only (status:done)" if stats.only_merged else "include unmerged")
    sft_compacted_note = (
        f" ({stats.compacted_sft_examples} compacted)" if stats.compacted_sft_examples else ""
    )
    table.add_row(
        "SFT Trajectories",
        f"[bold green]{stats.sft_total}[/bold green]{sft_compacted_note}",
    )
    if stats.sft_by_tier:
        tier_str = ", ".join(f"{k}={v}" for k, v in stats.sft_by_tier.items())
        table.add_row("  SFT by Tier", tier_str)
    if stats.sft_by_role:
        role_str = ", ".join(f"{k}={v}" for k, v in stats.sft_by_role.items())
        table.add_row("  SFT by Role", role_str)
    table.add_row(
        "  SFT Averages",
        f"{stats.sft_avg_tokens:,.0f} uncached tok · {stats.sft_avg_turns:.1f} turns · "
        f"{stats.sft_avg_chars:,.0f} chars",
    )
    dpo_compacted_note = (
        f" ({stats.compacted_dpo_examples} compacted)" if stats.compacted_dpo_examples else ""
    )
    table.add_row(
        "DPO Preference Pairs",
        f"[bold magenta]{stats.dpo_total}[/bold magenta]{dpo_compacted_note}",
    )
    for kind in ("build_rework", "merge_rework", "review_calibration"):
        table.add_row(f"  DPO · {kind}", str(stats.dpo_by_pair_kind.get(kind, 0)))
    table.add_row(
        "Compacted Examples",
        f"SFT={stats.compacted_sft_examples}, DPO={stats.compacted_dpo_examples}",
    )
    if stats.skipped_reasons:
        skip_str = ", ".join(f"{k}={v}" for k, v in stats.skipped_reasons.items())
        table.add_row("Skipped Events", skip_str)
    table.add_row("Readiness", f"[bold]{stats.readiness_status}[/bold] — {stats.readiness_guidance}")
    console.print(table)


@dataset_cli.command("export")
def cmd_dataset_export(
    out: Annotated[
        Path,
        typer.Option("--out", "-o", help="Output directory for JSONL files and manifest.json"),
    ],
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml (falls back to factory.yml)"),
    ] = None,
    repo: Annotated[
        str | None,
        typer.Option("--repo", help="Filter by target_repo (defaults to active config target_repo)"),
    ] = None,
    all_repos: Annotated[
        bool,
        typer.Option("--all-repos", help="Include trajectories across all repositories"),
    ] = False,
    fmt: Annotated[
        str,
        typer.Option("--format", "-f", help="Export format: sft, dpo, or both"),
    ] = "both",
    roles: Annotated[
        str | None,
        typer.Option("--roles", help="Optional comma-separated role filter (e.g. plan,build,security_review)"),
    ] = None,
    only_merged: Annotated[
        bool,
        typer.Option(
            "--only-merged/--include-unmerged",
            help="Include only status:done merged runs for SFT/build-rework (default: --only-merged)",
        ),
    ] = True,
    eval_split: Annotated[
        float,
        typer.Option("--eval-split", help="Fraction of unique issues reserved for eval split (0.0-0.5)"),
    ] = 0.1,
    max_chars: Annotated[
        int,
        typer.Option("--max-chars", help="Maximum character length per exported SFT example"),
    ] = 128_000,
    max_dpo_chars: Annotated[
        int,
        typer.Option(
            "--max-dpo-chars",
            help="Maximum character length per exported DPO pair (prompt + chosen + rejected)",
        ),
    ] = 200_000,
    max_tool_result_chars: Annotated[
        int,
        typer.Option(
            "--max-tool-result-chars",
            help="Maximum character length per tool-result turn when compacting",
        ),
    ] = 3_000,
    compact_tool_outputs: Annotated[
        bool,
        typer.Option(
            "--compact-tool-outputs/--no-compact-tool-outputs",
            help="Deterministically compact oversized tool-result outputs for training (default: enabled)",
        ),
    ] = True,
    no_redact: Annotated[
        bool,
        typer.Option("--no-redact", help="Disable deterministic secret redaction (NOT recommended)"),
    ] = False,
    seed: Annotated[
        int,
        typer.Option("--seed", help="Deterministic hash seed for issue-grouped train/eval split"),
    ] = 42,
    strip_compacted: Annotated[
        bool,
        typer.Option("--strip-compacted", help="Simplify verbose [compacted ...] tool output stubs"),
    ] = False,
) -> None:
    """Export secret-redacted SFT and/or DPO JSONL datasets with issue-grouped train/eval splits."""
    from typing import Literal, cast

    from vibefab.dataset import DatasetExportOptions, export_dataset

    fmt_clean = fmt.strip().lower()
    if fmt_clean not in {"sft", "dpo", "both"}:
        console.print(f"[red]Invalid --format '{fmt}'. Choose one of: sft, dpo, both.[/red]")
        raise typer.Exit(code=2)
    if eval_split < 0.0 or eval_split > 0.5:
        console.print("[red]--eval-split must be between 0.0 and 0.5.[/red]")
        raise typer.Exit(code=2)

    cfg = _load_config(config)
    audit = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)
    target_repo = None if all_repos else (repo or cfg.target_repo)
    role_list = [r.strip() for r in (roles or "").split(",") if r.strip()]

    opts = DatasetExportOptions(
        target_repo=target_repo,
        all_repos=all_repos,
        format=cast(Literal["sft", "dpo", "both"], fmt_clean),
        roles=role_list,
        only_merged=only_merged,
        eval_split=eval_split,
        max_chars_per_example=max_chars,
        max_chars_per_dpo_example=max_dpo_chars,
        compact_tool_outputs=compact_tool_outputs,
        max_tool_result_chars=max_tool_result_chars,
        redact_secrets=not no_redact,
        seed=seed,
        strip_compacted=strip_compacted,
    )
    result = export_dataset(audit, out, opts)
    splits = result.manifest["splits"]

    table = Table(title="VibeFab Dataset Export Summary")
    table.add_column("Field", style="cyan")
    table.add_column("Value")
    table.add_row("Output Directory", result.output_dir)
    table.add_row("Format", fmt_clean)
    table.add_row(
        "Issue Split (Leak-Free)",
        f"{splits['train_issues']} train / {splits['eval_issues']} eval "
        f"({splits['total_issues']} total unique issues)",
    )
    if fmt_clean in {"sft", "both"}:
        table.add_row(
            "SFT Examples",
            f"{splits['sft_train']} train / {splits['sft_eval']} eval (total {result.stats.sft_total})",
        )
    if fmt_clean in {"dpo", "both"}:
        dpo_kinds = ", ".join(
            f"{k}={v}" for k, v in result.stats.dpo_by_pair_kind.items()
        ) or "none"
        table.add_row(
            "DPO Pairs",
            f"{splits['dpo_train']} train / {splits['dpo_eval']} eval "
            f"(total {result.stats.dpo_total}; {dpo_kinds})",
        )
    table.add_row(
        "Compacted Examples",
        f"SFT={result.stats.compacted_sft_examples}, DPO={result.stats.compacted_dpo_examples}",
    )
    table.add_row(
        "Secret Redactions",
        f"{result.redactions_applied}"
        + (" (disabled via --no-redact)" if no_redact else " applied"),
    )
    table.add_row("Manifest", result.manifest_path)
    console.print(table)


# ---------------------------------------------------------------------------
# Headless USB LCD HUD Subcommands (`vibefab hud ...`)
# ---------------------------------------------------------------------------

hud_cli = typer.Typer(
    help="Drive a Thermalright Trofeo Vision 9.16\" USB LCD HUD on headless Ubuntu Server.",
    no_args_is_help=True,
)
app.add_typer(hud_cli, name="hud")


def _build_hud_collector(
    *,
    api_url: str | None,
    config: Path | None,
    demo: bool,
) -> tuple[Any, Any | None]:
    """Construct the HUD snapshot collector and an optional cleanup hook."""
    from vibefab.hud.collector import HttpHudCollector, LocalHudCollector, RuntimeHudCollector

    if demo:
        from vibefab.ui.demo import create_demo_runtime

        demo_rt = create_demo_runtime()
        return RuntimeHudCollector(demo_rt), demo_rt.close

    if api_url:
        http_col = HttpHudCollector(api_url)
        return http_col, http_col.close

    cfg = None
    if config is not None:
        cfg = _load_config(config)
    else:
        for candidate in (Path("vibefab.yml"), Path("factory.yml")):
            if candidate.is_file():
                cfg = _load_config(candidate)
                break

    if cfg is not None and cfg.hud.api_url:
        http_col = HttpHudCollector(cfg.hud.api_url)
        return http_col, http_col.close

    return LocalHudCollector(cfg), None


@hud_cli.command("run")
def cmd_hud_run(
    api_url: Annotated[
        str | None,
        typer.Option(
            "--api-url",
            help="Poll a running `vibefab ui` server (e.g. http://127.0.0.1:8420)",
        ),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml for local standalone mode"),
    ] = None,
    demo: Annotated[
        bool,
        typer.Option("--demo", help="Stream synthetic VibeFab demo telemetry to the LCD"),
    ] = False,
    width: Annotated[
        int,
        typer.Option("--width", min=320, max=3840, help="Panel canvas width (default 1920)"),
    ] = 1920,
    height: Annotated[
        int,
        typer.Option(
            "--height",
            min=240,
            max=2160,
            help="Panel canvas height (Trofeo Vision 9.16 native is 462)",
        ),
    ] = 462,
    rotate: Annotated[
        int,
        typer.Option("--rotate", "-r", help="Rotate output degrees: 0, 90, 180, or 270"),
    ] = 0,
    fps: Annotated[
        float,
        typer.Option("--fps", min=0.2, max=10.0, help="HUD redraw rate in frames per second"),
    ] = 1.5,
    keepalive: Annotated[
        float,
        typer.Option(
            "--keepalive",
            min=0.25,
            max=2.0,
            help="Max seconds between USB frames to prevent boot-logo revert",
        ),
    ] = 1.0,
    quality: Annotated[
        int,
        typer.Option("--quality", "-q", min=30, max=95, help="Initial JPEG quality (30-95)"),
    ] = 85,
    brightness: Annotated[
        float,
        typer.Option("--brightness", min=0.05, max=1.0, help="Software brightness (0.05-1.0)"),
    ] = 1.0,
    layout: Annotated[
        str,
        typer.Option(
            "--layout",
            help="HUD mode: jumbotron (cycles views) or pin cockpit|pipeline|queue|thermals|compact",
        ),
    ] = "jumbotron",
    views: Annotated[
        str | None,
        typer.Option(
            "--views",
            help="Comma-separated views for jumbotron cycling (default: cockpit,pipeline,queue,thermals; or 'all')",
        ),
    ] = None,
    cycle_seconds: Annotated[
        float,
        typer.Option(
            "--cycle-seconds",
            min=2.0,
            max=300.0,
            help="Seconds per slide when --layout jumbotron is active",
        ),
    ] = 12.0,
    vid: Annotated[
        str,
        typer.Option("--vid", help="USB Vendor ID in hex (default 0416)"),
    ] = "0416",
    pid: Annotated[
        str | None,
        typer.Option("--pid", help="USB Product ID in hex (default: auto 5408/5409)"),
    ] = None,
    serial: Annotated[
        str | None,
        typer.Option("--serial", help="Optional USB serial number when multiple LCDs are attached"),
    ] = None,
    preview_out: Annotated[
        Path | None,
        typer.Option("--preview-out", help="Continuously save latest PNG frame to this path"),
    ] = None,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Render HUD frames without opening the USB LCD device"),
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Run the headless VibeFab USB LCD HUD daemon."""
    from vibefab.hud.renderer import VALID_LAYOUTS
    from vibefab.hud.service import (
        HudRuntimeOptions,
        HudService,
        normalize_jumbotron_views,
    )

    _configure_logging(verbose=verbose)
    if rotate not in (0, 90, 180, 270):
        console.print("[red]Invalid --rotate value. Choose one of: 0, 90, 180, 270.[/red]")
        raise typer.Exit(code=2)
    layout_clean = layout.strip().lower()
    if layout_clean not in VALID_LAYOUTS:
        console.print(
            f"[red]Invalid --layout value. Choose one of: {', '.join(VALID_LAYOUTS)}.[/red]"
        )
        raise typer.Exit(code=2)

    try:
        vid_int = int(vid, 16)
        pid_int = int(pid, 16) if pid else None
    except ValueError as exc:
        console.print(f"[red]Invalid hex USB ID: {exc}[/red]")
        raise typer.Exit(code=2) from exc

    views_tuple = normalize_jumbotron_views(
        [v.strip() for v in views.split(",") if v.strip()] if views else None
    )
    collector, cleanup = _build_hud_collector(api_url=api_url, config=config, demo=demo)
    opts = HudRuntimeOptions(
        vid=vid_int,
        pid=pid_int,
        serial=serial,
        width=width,
        height=height,
        rotate=rotate,
        fps=fps,
        keepalive_seconds=keepalive,
        jpeg_quality=quality,
        brightness=brightness,
        layout=layout_clean,
        jumbotron_views=views_tuple,
        jumbotron_interval_seconds=cycle_seconds,
        dry_run=dry_run,
        preview_out=preview_out,
    )
    service = HudService(collector, options=opts)
    mode_label = (
        "DEMO" if demo else (f"HTTP {api_url}" if api_url else "LOCAL STANDALONE")
    )
    layout_desc = (
        f"jumbotron[{','.join(views_tuple)} @ {cycle_seconds:.0f}s]"
        if layout_clean == "jumbotron"
        else layout_clean
    )
    console.print(
        f"[green]VibeFab Trofeo Vision HUD[/green] starting "
        f"(mode={mode_label}, {width}x{height}, layout={layout_desc}, "
        f"rotate={rotate}°, fps={fps}, dry_run={dry_run})"
    )
    try:
        service.run_forever()
    finally:
        if cleanup is not None:
            cleanup()


@hud_cli.command("probe")
def cmd_hud_probe(
    vid: Annotated[str, typer.Option("--vid", help="USB Vendor ID in hex")] = "0416",
    pid: Annotated[str | None, typer.Option("--pid", help="USB Product ID in hex")] = None,
    no_handshake: Annotated[
        bool,
        typer.Option("--no-handshake", help="Only enumerate USB descriptors without handshaking"),
    ] = False,
) -> None:
    """Detect connected Thermalright Trofeo Vision USB LCDs and verify permissions/handshake."""
    from vibefab.hud.trofeo_usb import TrofeoDependencyError, probe_trofeo_devices

    try:
        vid_int = int(vid, 16)
        pid_int = int(pid, 16) if pid else None
    except ValueError as exc:
        console.print(f"[red]Invalid hex USB ID: {exc}[/red]")
        raise typer.Exit(code=2) from exc

    try:
        results = probe_trofeo_devices(
            vid=vid_int,
            pid=pid_int,
            perform_handshake=not no_handshake,
        )
    except TrofeoDependencyError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=1) from exc
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]USB probe failed: {exc}[/red]")
        raise typer.Exit(code=1) from exc

    if not results:
        console.print(
            "[yellow]No Thermalright Trofeo Vision USB LCD detected "
            "(expected 0416:5408 or 0416:5409).[/yellow]\n"
            "Check cable connection with: [bold]lsusb | grep -i 0416[/bold]"
        )
        raise typer.Exit(code=1)

    table = Table(title="Detected Thermalright Trofeo Vision USB LCDs")
    table.add_column("USB ID", style="cyan")
    table.add_column("Bus:Addr")
    table.add_column("Endpoints")
    table.add_column("Protocol / PM / SUB")
    table.add_column("Native Canvas")
    table.add_column("Status")

    has_error = False
    for r in results:
        bus_addr = f"{r.bus:03d}:{r.address:03d}" if (r.bus and r.address) else "--"
        ep_str = (
            f"if{r.interface_number} OUT=0x{r.ep_out:02x} IN=0x{r.ep_in:02x}"
            if (r.ep_out is not None and r.ep_in is not None)
            else "--"
        )
        if r.handshake is not None:
            proto = f"{r.handshake.variant} (PM={r.handshake.pm}, SUB={r.handshake.sub})"
            canvas = f"{r.handshake.resolution[0]}x{r.handshake.resolution[1]}"
            status = "[green]READY[/green]"
        elif r.error:
            has_error = True
            proto = "--"
            canvas = "--"
            status = f"[red]{r.error}[/red]"
        else:
            proto = "detected (no handshake)"
            canvas = "1920x462"
            status = "[yellow]ENUMERATED[/yellow]"
        table.add_row(r.usb_id, bus_addr, ep_str, proto, canvas, status)

    console.print(table)
    if has_error:
        console.print(
            "\n[yellow]Hint:[/yellow] If you see a permission error on Ubuntu Server, run:\n"
            "  [bold]sudo vibefab hud setup-linux --install[/bold]  and replug the USB cable."
        )
        raise typer.Exit(code=1)


@hud_cli.command("preview")
def cmd_hud_preview(
    out: Annotated[
        Path,
        typer.Option("--out", "-o", help="Output image path (.png or .jpg)"),
    ] = Path("vibefab-hud-preview.png"),
    api_url: Annotated[
        str | None,
        typer.Option("--api-url", help="Fetch live telemetry from a running `vibefab ui` server"),
    ] = None,
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Path to vibefab.yml for local telemetry"),
    ] = None,
    demo: Annotated[
        bool,
        typer.Option("--demo", help="Render using realistic demo factory telemetry"),
    ] = False,
    width: Annotated[int, typer.Option("--width", min=320, max=3840)] = 1920,
    height: Annotated[int, typer.Option("--height", min=240, max=2160)] = 462,
    rotate: Annotated[int, typer.Option("--rotate", "-r")] = 0,
    brightness: Annotated[float, typer.Option("--brightness", min=0.05, max=1.0)] = 1.0,
    quality: Annotated[int, typer.Option("--quality", "-q", min=30, max=95)] = 85,
    layout: Annotated[
        str,
        typer.Option(
            "--layout",
            help="View to preview: cockpit, pipeline, queue, thermals, compact, or jumbotron",
        ),
    ] = "cockpit",
) -> None:
    """Render a single 1920x462 HUD preview image without requiring the USB screen."""
    from vibefab.hud.renderer import (
        DEFAULT_JUMBOTRON_VIEWS,
        VALID_LAYOUTS,
        HudRenderer,
        JumbotronIndicator,
    )
    from vibefab.hud.trofeo_usb import encode_jpeg_for_panel

    if rotate not in (0, 90, 180, 270):
        console.print("[red]Invalid --rotate value. Choose one of: 0, 90, 180, 270.[/red]")
        raise typer.Exit(code=2)
    layout_clean = layout.strip().lower()
    if layout_clean not in VALID_LAYOUTS:
        console.print(
            f"[red]Invalid --layout value. Choose one of: {', '.join(VALID_LAYOUTS)}.[/red]"
        )
        raise typer.Exit(code=2)

    jb_indicator = (
        JumbotronIndicator(
            view_name=DEFAULT_JUMBOTRON_VIEWS[0],
            view_index=0,
            total_views=len(DEFAULT_JUMBOTRON_VIEWS),
            progress=0.35,
        )
        if layout_clean == "jumbotron"
        else None
    )
    resolved_view = DEFAULT_JUMBOTRON_VIEWS[0] if layout_clean == "jumbotron" else layout_clean

    collector, cleanup = _build_hud_collector(api_url=api_url, config=config, demo=demo)
    try:
        snap = collector.collect()
        is_portrait = rotate in (90, 270)
        render_w = height if is_portrait else width
        render_h = width if is_portrait else height
        renderer = HudRenderer(
            width=render_w,
            height=render_h,
            layout=resolved_view,
            portrait=is_portrait,
        )
        img = renderer.render(snap, jumbotron=jb_indicator)
        out.parent.mkdir(parents=True, exist_ok=True)
        suffix = out.suffix.lower()
        if suffix in {".jpg", ".jpeg"}:
            jpeg_bytes = encode_jpeg_for_panel(
                img, quality=quality, rotate=rotate, brightness=brightness
            )
            out.write_bytes(jpeg_bytes)
            console.print(
                f"[green]Saved HUD JPEG preview[/green] -> [bold]{out}[/bold] "
                f"({len(jpeg_bytes):,} bytes, limit 450,000)"
            )
        else:
            from PIL import Image as PilImage
            from PIL import ImageEnhance

            work = img
            if brightness < 0.999:
                work = ImageEnhance.Brightness(work).enhance(brightness)
            if rotate == 180:
                work = work.transpose(PilImage.Transpose.ROTATE_180)
            work.save(out, format="PNG")
            console.print(
                f"[green]Saved HUD PNG preview[/green] -> [bold]{out}[/bold] "
                f"({work.size[0]}x{work.size[1]}, layout={layout_clean}, "
                f"orientation={'vertical' if is_portrait else 'horizontal'})"
            )
    finally:
        if cleanup is not None:
            cleanup()


@hud_cli.command("setup-linux")
def cmd_hud_setup_linux(
    install: Annotated[
        bool,
        typer.Option(
            "--install",
            help="Write udev rules (and optional systemd service) to /etc (requires sudo)",
        ),
    ] = False,
    systemd: Annotated[
        bool,
        typer.Option(
            "--systemd",
            help="Also generate/install /etc/systemd/system/vibefab-hud.service",
        ),
    ] = False,
    user: Annotated[
        str | None,
        typer.Option("--user", help="Linux user for systemd service (defaults to current user)"),
    ] = None,
    api_url: Annotated[
        str | None,
        typer.Option("--api-url", help="VibeFab UI URL for systemd unit"),
    ] = "http://127.0.0.1:8420",
    config: Annotated[
        Path | None,
        typer.Option("--config", "-c", help="Optional vibefab.yml path instead of --api-url"),
    ] = None,
    rotate: Annotated[int, typer.Option("--rotate", "-r")] = 0,
    layout: Annotated[str, typer.Option("--layout")] = "jumbotron",
    views: Annotated[str | None, typer.Option("--views")] = None,
    cycle_seconds: Annotated[float, typer.Option("--cycle-seconds", min=2.0, max=300.0)] = 12.0,
    fps: Annotated[float, typer.Option("--fps", min=0.2, max=10.0)] = 1.5,
    brightness: Annotated[float, typer.Option("--brightness", min=0.05, max=1.0)] = 1.0,
) -> None:
    """Print or install headless Ubuntu Server udev rules and systemd service unit."""
    import subprocess

    from vibefab.hud.service import (
        SYSTEMD_SERVICE_PATH,
        UDEV_RULE_PATH,
        render_systemd_unit,
        render_udev_rules,
    )

    udev_content = render_udev_rules()
    unit_content = render_systemd_unit(
        user=user,
        api_url=None if config is not None else api_url,
        config_path=config,
        rotate=rotate,
        fps=fps,
        layout=layout,
        views=views,
        cycle_seconds=cycle_seconds,
        brightness=brightness,
    )

    if not install:
        console.print(f"[bold cyan]# 1. Udev rule -> {UDEV_RULE_PATH}[/bold cyan]")
        console.print(udev_content.rstrip())
        if systemd:
            console.print(f"\n[bold cyan]# 2. Systemd service -> {SYSTEMD_SERVICE_PATH}[/bold cyan]")
            console.print(unit_content.rstrip())
        console.print(
            "\n[dim]Run with [bold]sudo vibefab hud setup-linux --install"
            + (" --systemd" if systemd else "")
            + "[/bold] to write these files automatically.[/dim]"
        )
        return

    try:
        UDEV_RULE_PATH.parent.mkdir(parents=True, exist_ok=True)
        UDEV_RULE_PATH.write_text(udev_content, encoding="utf-8")
        console.print(f"[green]Wrote udev rule:[/green] {UDEV_RULE_PATH}")
        subprocess.run(["udevadm", "control", "--reload-rules"], check=False)
        subprocess.run(["udevadm", "trigger"], check=False)
    except PermissionError as exc:
        console.print(
            f"[red]Permission denied writing {UDEV_RULE_PATH}. Re-run with sudo.[/red]"
        )
        raise typer.Exit(code=1) from exc

    if systemd:
        try:
            SYSTEMD_SERVICE_PATH.write_text(unit_content, encoding="utf-8")
            console.print(f"[green]Wrote systemd unit:[/green] {SYSTEMD_SERVICE_PATH}")
            subprocess.run(["systemctl", "daemon-reload"], check=False)
            console.print(
                "[cyan]Enable & start on boot:[/cyan] "
                "[bold]sudo systemctl enable --now vibefab-hud.service[/bold]"
            )
        except PermissionError as exc:
            console.print(
                f"[red]Permission denied writing {SYSTEMD_SERVICE_PATH}. Re-run with sudo.[/red]"
            )
            raise typer.Exit(code=1) from exc

    console.print(
        "[yellow]Unplug and replug the Trofeo Vision USB cable[/yellow], then verify with "
        "[bold]vibefab hud probe[/bold]."
    )


if __name__ == "__main__":
    app()
