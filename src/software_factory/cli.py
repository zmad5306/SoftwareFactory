"""Typer CLI entry point for SoftwareFactory (`factory`)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table

from software_factory.audit import AuditStore
from software_factory.config import FactoryConfig
from software_factory.models import RunSummary
from software_factory.orchestrator import FactoryOrchestrator

app = typer.Typer(
    name="factory",
    help="SoftwareFactory: Autonomous 6-role GitHub-driven software factory.",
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
    root = logging.getLogger("software_factory")
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(level)
    root.propagate = False
    for noisy in ("httpx", "httpcore", "LiteLLM", "litellm", "openai", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _load_config(config_path: Path, profile: str | None = None) -> FactoryConfig:
    if not config_path.is_file():
        console.print(
            f"[red]Config file not found:[/red] {config_path}\n"
            "Copy `factory.example.yml` to `factory.yml` and set your target_repo."
        )
        raise typer.Exit(code=1)
    cfg = FactoryConfig.from_yaml(config_path)
    if profile:
        cfg.active_profile = profile
    cfg.get_active_profile()
    return cfg


def _print_run_summary(summary: RunSummary) -> None:
    table = Table(title=f"Factory Run Result — Issue #{summary.issue_number}")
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
    config: Annotated[Path, typer.Option("--config", "-c", help="Path to factory.yml")] = Path(
        "factory.yml"
    ),
    issue: Annotated[
        int | None, typer.Option("--issue", "-i", help="Run a specific GitHub issue number")
    ] = None,
    rework: Annotated[
        bool, typer.Option("--rework", help="Force rework mode (re-enter at Architect)")
    ] = False,
    profile: Annotated[
        str | None, typer.Option("--profile", "-p", help="Override active model profile")
    ] = None,
    skip_external_uat: Annotated[
        bool,
        typer.Option("--skip-external-uat", help="Skip inline external UAT even if enabled"),
    ] = False,
    uat_provider: Annotated[
        str | None, typer.Option("--uat-provider", help="Override external UAT provider")
    ] = None,
    uat_model: Annotated[
        str | None, typer.Option("--uat-model", help="Override external UAT model")
    ] = None,
    uat_effort: Annotated[
        str | None, typer.Option("--uat-effort", help="Override external UAT effort level")
    ] = None,
    uat_skill: Annotated[
        str | None, typer.Option("--uat-skill", help="Override external UAT skill name or path")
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
        summary = orchestrator.run_issue(
            issue,
            force_rework=rework,
            skip_external_uat=skip_external_uat,
            uat_provider_name=uat_provider,
            uat_model=uat_model,
            uat_effort=uat_effort,
            uat_skill=uat_skill,
        )
    else:
        summary = orchestrator.run_next()
        if summary is None:
            console.print("[yellow]No eligible issues found in queue.[/yellow]")
            return
    _print_run_summary(summary)


@app.command("uat")
def cmd_uat(
    config: Annotated[Path, typer.Option("--config", "-c", help="Path to factory.yml")] = Path(
        "factory.yml"
    ),
    issue: Annotated[
        int | None,
        typer.Option(
            "--issue",
            "-i",
            help="Run external UAT on a specific issue's PR (defaults to first ready-for-uat issue)",
        ),
    ] = None,
    provider: Annotated[
        str | None,
        typer.Option("--provider", help="External UAT provider (e.g. antigravity, command, mock)"),
    ] = None,
    model: Annotated[
        str | None,
        typer.Option("--model", "-m", help="UAT model override (e.g. neon, gemini-4-neon, carbon)"),
    ] = None,
    effort: Annotated[
        str | None,
        typer.Option("--effort", "-e", help="UAT effort override (low, medium, high, xhigh, max)"),
    ] = None,
    skill: Annotated[
        str | None,
        typer.Option("--skill", "-s", help="UAT skill name or relative SKILL.md path"),
    ] = None,
    no_merge: Annotated[
        bool,
        typer.Option("--no-merge", help="Evaluate and post PR comment without auto-merging"),
    ] = False,
    list_providers: Annotated[
        bool,
        typer.Option("--list-providers", help="List registered external UAT providers and exit"),
    ] = False,
    keep_worktree: Annotated[
        bool, typer.Option("--keep-worktree", help="Preserve git worktree after UAT run")
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Run automated external UAT acceptance review on an open Pull Request."""
    from software_factory.uat.executor import default_uat_registry

    if list_providers:
        table = Table(title="Registered External UAT Providers")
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
            console.print("[yellow]No status:ready-for-uat issues with open PRs found.[/yellow]")
            return
    _print_run_summary(summary)


@app.command("daemon")
def cmd_daemon(
    config: Annotated[Path, typer.Option("--config", "-c", help="Path to factory.yml")] = Path(
        "factory.yml"
    ),
    interval: Annotated[
        int | None, typer.Option("--interval", help="Override poll interval (seconds)")
    ] = None,
    profile: Annotated[
        str | None, typer.Option("--profile", "-p", help="Override active model profile")
    ] = None,
    max_polls: Annotated[
        int | None, typer.Option("--max-polls", help="Optional cap on poll iterations")
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Continuously poll GitHub and execute eligible issues one at a time."""
    _configure_logging(verbose=verbose)
    cfg = _load_config(config, profile=profile)
    if interval is not None:
        cfg.poll_interval_seconds = interval
    console.print(
        f"[green]Starting SoftwareFactory daemon[/green] for [bold]{cfg.target_repo}[/bold] "
        f"(profile={cfg.active_profile}, poll={cfg.poll_interval_seconds}s, "
        f"external_uat={'on' if cfg.external_uat.enabled else 'off'})"
    )
    orchestrator = FactoryOrchestrator(cfg)
    orchestrator.run_daemon(max_polls=max_polls, on_summary=_print_run_summary)


@app.command("status")
def cmd_status(
    config: Annotated[Path, typer.Option("--config", "-c", help="Path to factory.yml")] = Path(
        "factory.yml"
    ),
) -> None:
    """Inspect the current GitHub issue queue and scheduling order."""
    cfg = _load_config(config)
    orchestrator = FactoryOrchestrator(cfg)
    snap = orchestrator.queue_status()

    table = Table(title=f"SoftwareFactory Queue — {cfg.target_repo}")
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
        "status:ready-for-uat",
        str(len(snap.ready_for_uat)),
        ", ".join(f"#{n}" for n in snap.ready_for_uat) or "-",
    )
    table.add_row(
        "status:blocked", str(len(snap.blocked)), ", ".join(f"#{n}" for n in snap.blocked) or "-"
    )
    table.add_row(
        "status:needs-human",
        str(len(snap.needs_human)),
        ", ".join(f"#{n}" for n in snap.needs_human) or "-",
    )
    console.print(table)


@app.command("audit")
def cmd_audit(
    config: Annotated[Path, typer.Option("--config", "-c", help="Path to factory.yml")] = Path(
        "factory.yml"
    ),
    limit: Annotated[int, typer.Option("--limit", "-n", help="Number of recent runs to show")] = 20,
    run_id: Annotated[
        str | None, typer.Option("--run-id", help="Show per-role events for a specific run")
    ] = None,
) -> None:
    """Display local SQLite audit logs, token usage, and estimated USD costs."""
    cfg = _load_config(config)
    store = AuditStore(db_path=cfg.audit_db_path, artifacts_dir=cfg.audit_artifacts_dir)

    if run_id:
        events = store.get_role_events(run_id)
        if not events:
            console.print(f"[yellow]No role events found for run_id={run_id}[/yellow]")
            return
        table = Table(title=f"Role Audit Trail — {run_id}")
        table.add_column("#", justify="right")
        table.add_column("Role", style="cyan")
        table.add_column("Model")
        table.add_column("Decision")
        table.add_column("Tokens", justify="right")
        table.add_column("Cached", justify="right")
        table.add_column("Cost ($)", justify="right")
        for ev in events:
            total = ev["prompt_tokens"] + ev["completion_tokens"]
            table.add_row(
                str(ev["iteration"]),
                ev["role"],
                ev["model"],
                ev["decision"],
                f"{total:,}",
                f"{ev['cached_tokens']:,}",
                f"{ev['estimated_cost_usd']:.4f}",
            )
        console.print(table)
        return

    runs = store.list_runs(limit=limit)
    if not runs:
        console.print("[yellow]No factory runs recorded yet.[/yellow]")
        return

    table = Table(title="SoftwareFactory Recent Runs")
    table.add_column("Run ID", style="cyan")
    table.add_column("Issue")
    table.add_column("Status")
    table.add_column("Rework", justify="right")
    table.add_column("Tokens", justify="right")
    table.add_column("Cost ($)", justify="right")
    table.add_column("PR")
    for r in runs:
        table.add_row(
            r.run_id,
            f"#{r.issue_number}",
            r.final_status.value,
            str(r.rework_cycles),
            f"{r.usage.total_tokens:,}",
            f"{r.usage.estimated_cost_usd:.4f}",
            f"#{r.pr_number}" if r.pr_number else "-",
        )
    console.print(table)


@app.command("init-labels")
def cmd_init_labels(
    config: Annotated[Path, typer.Option("--config", "-c", help="Path to factory.yml")] = Path(
        "factory.yml"
    ),
) -> None:
    """Create SoftwareFactory status:* and priority:P0..P3 labels on the target GitHub repo."""
    cfg = _load_config(config)
    orchestrator = FactoryOrchestrator(cfg)
    created = orchestrator.github.ensure_factory_labels()
    if created:
        console.print(f"[green]Created labels:[/green] {', '.join(created)}")
    else:
        console.print("[green]All SoftwareFactory labels already exist.[/green]")


@app.command("ui")
def cmd_ui(
    config: Annotated[Path, typer.Option("--config", "-c", help="Path to factory.yml")] = Path(
        "factory.yml"
    ),
    host: Annotated[str, typer.Option("--host", help="Host interface to bind")] = "127.0.0.1",
    port: Annotated[int, typer.Option("--port", help="HTTP port to listen on")] = 8420,
    profile: Annotated[
        str | None, typer.Option("--profile", "-p", help="Override active model profile")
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
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Enable debug logging")] = False,
) -> None:
    """Launch the local SoftwareFactory web dashboard."""
    import threading
    import time
    import webbrowser

    import uvicorn

    from software_factory.ui.demo import create_demo_runtime
    from software_factory.ui.runtime import FactoryRuntimeManager
    from software_factory.ui.server import create_app

    _configure_logging(verbose=verbose)
    if demo:
        runtime = create_demo_runtime()
        console.print(
            f"[green]SoftwareFactory UI (DEMO sandbox)[/green] running at "
            f"[bold]http://{host}:{port}[/bold] (repo={runtime.config.target_repo})"
        )
    else:
        cfg = _load_config(config, profile=profile)
        runtime = FactoryRuntimeManager(config=cfg)
        console.print(
            f"[green]SoftwareFactory UI[/green] running at [bold]http://{host}:{port}[/bold] "
            f"(repo={cfg.target_repo}, profile={cfg.active_profile})"
        )

    web_app = create_app(runtime)
    url = f"http://{host}:{port}"

    if not no_open:
        def _open_later() -> None:
            time.sleep(0.8)
            webbrowser.open(url)

        threading.Thread(target=_open_later, daemon=True).start()

    try:
        uvicorn.run(
            web_app,
            host=host,
            port=port,
            log_level="info" if verbose else "warning",
            access_log=verbose,
        )
    finally:
        runtime.close()


if __name__ == "__main__":
    app()
