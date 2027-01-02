"""FastAPI application serving the VibeFab REST API, live SSE stream, and bundled SPA."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from vibefab.ui.runtime import FactoryRuntimeManager

STATIC_DIR = Path(__file__).resolve().parent / "static"


class RunNextRequest(BaseModel):
    profile: str | None = None


class RunIssueRequest(BaseModel):
    issue_number: int
    force_rework: bool = False
    profile: str | None = None
    allow_unready: bool = False


class RunUATRequest(BaseModel):
    issue_number: int
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    skill: str | None = None
    auto_merge: bool | None = None


class ResolveBlockRequest(BaseModel):
    issue_number: int
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    force: bool = True


class DaemonStartRequest(BaseModel):
    interval_seconds: int | None = None
    profile: str | None = None


class PauseFactoryRequest(BaseModel):
    reason: str = ""


class SelectProfileRequest(BaseModel):
    profile: str


class SelectRepoRequest(BaseModel):
    full_name: str
    default_branch: str | None = None


class RepoSettingsRequest(BaseModel):
    repos_dir: str | None = None


class CustomRepoRequest(BaseModel):
    full_name: str
    default_branch: str = "main"
    activate: bool = True
    source: str = "custom"


class ManifestStartRequest(BaseModel):
    app_name: str = "VibeFab"
    org: str | None = None
    webhook_url: str | None = None
    webhook_auto_run: bool = False
    callback_base_url: str | None = None


class ConfigureGitHubAppRequest(BaseModel):
    app_id: str
    private_key_path: str | None = None
    private_key_pem: str | None = None
    installation_id: int | None = None
    app_slug: str | None = None
    webhook_secret: str | None = None
    webhook_auto_run: bool | None = None


class AckAllNotificationsRequest(BaseModel):
    scope: str = "all"


class TestNotificationRequest(BaseModel):
    issue_number: int | None = None


class SkillsInterviewRequest(BaseModel):
    exchanges: list[dict[str, Any]] = []
    use_frontier: bool = True
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    max_turns: int = 5


class SkillsOnboardRequest(BaseModel):
    phases: list[str] | None = None
    force: bool = False
    use_frontier: bool = True
    include_agents_md: bool | None = None
    interview_exchanges: list[dict[str, Any]] | None = None
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    dry_run: bool = False
    open_pr: bool = False


class SystemAuditRunRequest(BaseModel):
    focus_components: list[str] | None = None
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    async_run: bool = True


class SystemAuditSendToRefinementRequest(BaseModel):
    finding_ids: list[str] | str = "all_high_critical"
    mode: str | None = None
    title: str | None = None


class HumanSummaryItemRequest(BaseModel):
    text: str
    kind: str = "generic"
    context: str | None = None


class HumanSummaryLookupRequest(BaseModel):
    items: list[HumanSummaryItemRequest] = []


class HumanSummaryGenerateRequest(BaseModel):
    text: str
    kind: str = "generic"
    context: str | None = None
    force: bool = False
    regenerate: bool = False


def create_app(
    runtime: FactoryRuntimeManager,
    static_dir: Path | None = None,
    sse_heartbeat_interval_seconds: float = 10.0,
    hud_service: Any | None = None,
) -> FastAPI:
    """Create the FastAPI application bound to a `FactoryRuntimeManager`."""

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        try:
            yield
        finally:
            runtime.close_sse_streams()

    app = FastAPI(
        title="VibeFab UI",
        description="Control plane and live observability dashboard for VibeFab.",
        version="0.1.0",
        lifespan=_lifespan,
    )

    # Allow Vite dev server during local UI development.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:8420",
            "http://127.0.0.1:8420",
        ],
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    app.state.runtime = runtime
    app.state.hud_service = hud_service

    # ------------------------------------------------------------------
    # Overview, GitHub App Auth, Webhooks, Repositories, Board & Issues
    # ------------------------------------------------------------------

    @app.get("/api/overview")
    def api_overview() -> dict[str, Any]:
        return runtime.get_overview()

    @app.get("/api/dashboard")
    def api_dashboard(
        scope: str = Query(default="repo"),
        days: int = Query(default=30, ge=0, le=3650),
        benchmark: str | None = Query(default=None),
        frontier_efficiency: float = Query(default=0.65, ge=0.1, le=1.0),
    ) -> dict[str, Any]:
        return runtime.get_dashboard(
            scope=scope,
            days=days,
            benchmark=benchmark,
            frontier_efficiency=frontier_efficiency,
        )

    @app.get("/api/system/stats")
    def api_system_stats(refresh: bool = Query(default=False)) -> dict[str, Any]:
        return runtime.get_system_stats(force=refresh)

    @app.get("/api/hud/status")
    def api_hud_status() -> dict[str, Any]:
        svc = app.state.hud_service
        if svc is not None:
            return dict(svc.get_status())
        cfg_hud = runtime.config.hud
        views = list(cfg_hud.jumbotron_views)
        return {
            "running": False,
            "connected": False,
            "enabled": bool(cfg_hud.enabled),
            "layout": cfg_hud.layout,
            "active_view": views[0] if cfg_hud.layout == "jumbotron" and views else cfg_hud.layout,
            "jumbotron_enabled": cfg_hud.layout == "jumbotron" and len(views) > 1,
            "jumbotron_views": views,
            "jumbotron_interval_seconds": cfg_hud.jumbotron_interval_seconds,
            "view_index": 0,
            "seconds_until_next_view": None,
            "resolution": {"width": cfg_hud.width, "height": cfg_hud.height},
            "rotate": cfg_hud.rotate,
            "fps": cfg_hud.fps,
            "frames_rendered": 0,
            "frames_sent": 0,
            "last_ack_ms": None,
            "last_error": None,
        }

    @app.post("/api/hud/view")
    async def api_hud_set_view(request: Request) -> dict[str, Any]:
        svc = app.state.hud_service
        if svc is None:
            raise HTTPException(
                status_code=409,
                detail="HUD service is not active in this process. Start `vibefab ui --hud`.",
            )
        try:
            body = await request.json()
        except Exception:
            body = {}
        action = str(body.get("action") or "").strip().lower()
        view = str(body.get("view") or "").strip().lower()
        try:
            if action == "next" or not view:
                svc.next_view()
            else:
                svc.set_view(view)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return dict(svc.get_status())

    @app.get("/api/hud/preview.png")
    def api_hud_preview(
        layout: str | None = Query(default=None),
        width: int | None = Query(default=None, ge=240, le=3840),
        height: int | None = Query(default=None, ge=240, le=3840),
        rotate: int | None = Query(default=None),
    ) -> Response:
        svc = app.state.hud_service
        try:
            if (
                svc is not None
                and layout is None
                and width is None
                and height is None
                and rotate is None
            ):
                png_bytes = svc.get_latest_png(render_if_empty=True)
            else:
                import io

                from vibefab.hud.collector import RuntimeHudCollector
                from vibefab.hud.renderer import (
                    SINGLE_VIEWS,
                    HudRenderer,
                    JumbotronIndicator,
                )

                cfg_hud = runtime.config.hud
                req_layout = (layout or cfg_hud.layout).strip().lower()
                views: list[str] = list(cfg_hud.jumbotron_views) or ["cockpit"]
                jb_ind: JumbotronIndicator | None = None
                resolved_view: str
                if req_layout == "jumbotron":
                    resolved_view = views[0]
                    if len(views) > 1:
                        jb_ind = JumbotronIndicator(
                            view_name=resolved_view,
                            view_index=0,
                            total_views=len(views),
                            progress=0.35,
                        )
                elif req_layout in SINGLE_VIEWS:
                    resolved_view = req_layout
                else:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Invalid HUD layout '{req_layout}'.",
                    )

                rot_val = cfg_hud.rotate if rotate is None else rotate
                if rot_val not in (0, 90, 180, 270):
                    raise HTTPException(
                        status_code=400,
                        detail="Invalid rotate value (expected 0, 90, 180, or 270).",
                    )
                is_portrait = rot_val in (90, 270)
                base_w = width or cfg_hud.width
                base_h = height or cfg_hud.height
                render_w = base_h if (is_portrait and width is None) else base_w
                render_h = base_w if (is_portrait and height is None) else base_h

                collector = RuntimeHudCollector(runtime)
                renderer = HudRenderer(
                    width=render_w,
                    height=render_h,
                    layout=resolved_view,
                    portrait=is_portrait or (render_h > render_w),
                )
                img = renderer.render(collector.collect(), jumbotron=jb_ind)
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                png_bytes = buf.getvalue()
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return Response(
            content=png_bytes,
            media_type="image/png",
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/profile/select")
    def api_select_profile(body: SelectProfileRequest) -> dict[str, Any]:
        try:
            return runtime.switch_profile(body.profile)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/github/auth")
    def api_github_auth(verify: bool = Query(default=False)) -> dict[str, Any]:
        return runtime.get_github_auth_status(verify=verify)

    @app.post("/api/github/app/verify")
    def api_github_app_verify() -> dict[str, Any]:
        return runtime.get_github_auth_status(verify=True)

    @app.post("/api/github/app/manifest-start")
    def api_github_app_manifest_start(
        request: Request,
        body: ManifestStartRequest | None = None,
    ) -> dict[str, Any]:
        req = body or ManifestStartRequest()
        base_url = (req.callback_base_url or str(request.base_url)).rstrip("/")
        try:
            return runtime.start_github_app_manifest(
                base_url=base_url,
                app_name=req.app_name,
                org=req.org,
                webhook_url=req.webhook_url,
                webhook_auto_run=req.webhook_auto_run,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/github/app/callback")
    def api_github_app_callback(
        code: str = Query(default=""),
        state: str = Query(default=""),
    ) -> RedirectResponse:
        if not code:
            qs = urlencode({"github_app": "error", "message": "Missing manifest code from GitHub."})
            return RedirectResponse(url=f"/?{qs}", status_code=303)
        try:
            status = runtime.complete_github_app_manifest(code=code, state=state)
            params: dict[str, str] = {"github_app": "connected"}
            if status.get("app_slug"):
                params["slug"] = str(status["app_slug"])
            if status.get("install_url"):
                params["install_url"] = str(status["install_url"])
            return RedirectResponse(url=f"/?{urlencode(params)}", status_code=303)
        except Exception as exc:  # noqa: BLE001
            qs = urlencode({"github_app": "error", "message": str(exc)})
            return RedirectResponse(url=f"/?{qs}", status_code=303)

    @app.post("/api/github/app/configure")
    def api_github_app_configure(body: ConfigureGitHubAppRequest) -> dict[str, Any]:
        try:
            return runtime.configure_github_app(
                app_id=body.app_id,
                private_key_path=body.private_key_path,
                private_key_pem=body.private_key_pem,
                installation_id=body.installation_id,
                app_slug=body.app_slug,
                webhook_secret=body.webhook_secret,
                webhook_auto_run=body.webhook_auto_run,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.delete("/api/github/app")
    def api_github_app_disconnect() -> dict[str, Any]:
        try:
            return runtime.disconnect_github_app()
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/webhooks/github")
    async def api_github_webhook(request: Request) -> dict[str, Any]:
        raw_body = await request.body()
        event_name = request.headers.get("X-GitHub-Event", "")
        delivery_id = request.headers.get("X-GitHub-Delivery", "")
        signature = request.headers.get("X-Hub-Signature-256")
        try:
            return runtime.handle_github_webhook(
                event_name=event_name,
                delivery_id=delivery_id,
                raw_body=raw_body,
                signature=signature,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
    @app.get("/api/repos")
    def api_list_repos() -> dict[str, Any]:
        return runtime.list_repos()

    @app.get("/api/repos/github")
    def api_list_github_repos() -> dict[str, Any]:
        try:
            auth_status = runtime.get_github_auth_status(verify=False)
            return {
                "repos": runtime.list_github_repos(),
                "auth_mode": auth_status.get("mode"),
                "install_url": auth_status.get("install_url"),
            }
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=502, detail=f"Failed to list GitHub repositories: {exc}"
            ) from exc

    @app.post("/api/repos/select")
    def api_select_repo(body: SelectRepoRequest) -> dict[str, Any]:
        try:
            return runtime.switch_repo(
                full_name=body.full_name,
                default_branch=body.default_branch,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/repos/settings")
    def api_repo_settings(body: RepoSettingsRequest) -> dict[str, Any]:
        try:
            return runtime.update_repos_dir(body.repos_dir)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/repos/custom")
    def api_add_custom_repo(body: CustomRepoRequest) -> dict[str, Any]:
        try:
            return runtime.add_custom_repo(
                full_name=body.full_name,
                default_branch=body.default_branch,
                activate=body.activate,
                source=body.source,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.delete("/api/repos/custom/{owner}/{repo}")
    def api_remove_custom_repo(owner: str, repo: str) -> dict[str, Any]:
        try:
            return runtime.remove_custom_repo(f"{owner}/{repo}")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/board")
    def api_board(refresh: bool = Query(default=False)) -> dict[str, Any]:
        try:
            return runtime.get_board(force_refresh=refresh)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"Failed to fetch GitHub queue: {exc}") from exc

    @app.get("/api/issues/{issue_number}")
    def api_issue_detail(issue_number: int) -> dict[str, Any]:
        try:
            return runtime.get_issue_detail(issue_number)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"Failed to load issue #{issue_number}: {exc}") from exc

    @app.get("/api/issues/{issue_number}/lifecycle")
    def api_issue_lifecycle(issue_number: int) -> dict[str, Any]:
        try:
            return runtime.get_issue_lifecycle(issue_number)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=502,
                detail=f"Failed to load lifecycle for issue #{issue_number}: {exc}",
            ) from exc

    @app.post("/api/issues/{issue_number}/mark-ready")
    def api_mark_issue_ready(issue_number: int) -> dict[str, Any]:
        try:
            return runtime.mark_issue_ready(issue_number)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(
                status_code=502,
                detail=f"Failed to mark issue #{issue_number} ready: {exc}",
            ) from exc

    # ------------------------------------------------------------------
    # Execution & Daemon Controls
    # ------------------------------------------------------------------

    @app.post("/api/actions/run-next")
    def api_run_next(body: RunNextRequest | None = None) -> dict[str, Any]:
        req = body or RunNextRequest()
        try:
            return runtime.start_run_next(profile=req.profile)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/actions/run-issue")
    def api_run_issue(body: RunIssueRequest) -> dict[str, Any]:
        try:
            return runtime.start_run_issue(
                issue_number=body.issue_number,
                force_rework=body.force_rework,
                profile=body.profile,
                allow_unready=body.allow_unready,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/actions/run-merge")
    @app.post("/api/actions/run-uat")
    def api_run_uat(body: RunUATRequest) -> dict[str, Any]:
        try:
            return runtime.start_run_uat(
                issue_number=body.issue_number,
                provider=body.provider,
                model=body.model,
                effort=body.effort,
                skill=body.skill,
                auto_merge=body.auto_merge,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/actions/resolve-block")
    def api_resolve_block(body: ResolveBlockRequest) -> dict[str, Any]:
        try:
            return runtime.start_run_resolve_block(
                issue_number=body.issue_number,
                provider=body.provider,
                model=body.model,
                effort=body.effort,
                force=body.force,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/actions/daemon/start")
    def api_daemon_start(body: DaemonStartRequest | None = None) -> dict[str, Any]:
        req = body or DaemonStartRequest()
        try:
            return runtime.start_daemon(
                interval_seconds=req.interval_seconds,
                profile=req.profile,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/actions/daemon/stop")
    def api_daemon_stop() -> dict[str, Any]:
        return runtime.stop_daemon()

    @app.get("/api/actions/pause")
    def api_get_pause_state() -> dict[str, Any]:
        return runtime.get_pause_state()

    @app.post("/api/actions/pause")
    def api_pause_factory(body: PauseFactoryRequest | None = None) -> dict[str, Any]:
        req = body or PauseFactoryRequest()
        return runtime.pause_factory(reason=req.reason)

    @app.post("/api/actions/resume")
    def api_resume_factory() -> dict[str, Any]:
        return runtime.resume_factory()

    @app.post("/api/runs/{run_id}/pause")
    def api_pause_run(run_id: str, body: PauseFactoryRequest | None = None) -> dict[str, Any]:
        req = body or PauseFactoryRequest()
        try:
            return runtime.pause_run(run_id, reason=req.reason)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/resume")
    def api_resume_run(run_id: str) -> dict[str, Any]:
        try:
            return runtime.resume_run(run_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/runs/{run_id}/cancel")
    def api_cancel_run(run_id: str) -> dict[str, Any]:
        try:
            return runtime.cancel_run(run_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/actions/refresh")
    def api_refresh() -> dict[str, Any]:
        runtime.invalidate_board_cache()
        try:
            return runtime.get_board(force_refresh=True)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"Failed to refresh board: {exc}") from exc

    @app.post("/api/demo/merge-pr/{issue_number}")
    def api_demo_merge_pr(issue_number: int) -> dict[str, Any]:
        try:
            return runtime.demo_merge_pr(issue_number)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    # ------------------------------------------------------------------
    # Audit Run History & Artifacts
    # ------------------------------------------------------------------

    def _enrich_ui_verification_payload(
        run_id: str,
        report: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        if report is None:
            return None
        enriched = dict(report)
        raw_shots = report.get("screenshots") or []
        shots_with_urls: list[dict[str, Any]] = []
        for item in raw_shots:
            if not isinstance(item, dict):
                continue
            fname = str(item.get("filename") or "").strip()
            entry = dict(item)
            if fname:
                entry["url"] = f"/api/runs/{run_id}/ui-verification/screenshots/{fname}"
            shots_with_urls.append(entry)
        enriched["screenshots"] = shots_with_urls
        return enriched

    @app.get("/api/runs")
    def api_list_runs(
        limit: int = Query(default=40, ge=1, le=200),
        scope: str = Query(default="repo"),
    ) -> dict[str, Any]:
        from vibefab.audit import (
            aggregate_provenance_summaries,
            compute_run_provenance,
        )

        target_repo = runtime.config.target_repo if scope == "repo" else None
        runs = runtime.audit.list_runs(limit=limit, target_repo=target_repo)
        run_ids = [r.run_id for r in runs]
        prov_map = runtime.audit.get_runs_provenance_map(run_ids)
        router_map = runtime.audit.get_runs_router_decisions_map(run_ids)
        items = []
        for run in runs:
            data = run.model_dump()
            data["has_diff"] = runtime.audit.has_diff_artifact(run.run_id)
            data["has_ui_verification"] = runtime.audit.has_ui_verification_artifact(run.run_id)
            data["provenance"] = prov_map.get(run.run_id, compute_run_provenance([]))
            if data.get("router_decisions") is None:
                data["router_decisions"] = router_map.get(run.run_id)
            items.append(data)
        provenance_summary = aggregate_provenance_summaries(
            [item["provenance"] for item in items]
        )
        throughput_summary = runtime.audit.aggregate_throughput(runs)
        return {
            "runs": items,
            "provenance_summary": provenance_summary,
            "throughput_summary": throughput_summary,
            "scope": scope,
            "target_repo": runtime.config.target_repo,
        }

    @app.get("/api/runs/{run_id}")
    def api_get_run(run_id: str) -> dict[str, Any]:
        from vibefab.audit import classify_role_event, compute_run_provenance

        run = runtime.audit.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
        raw_events = runtime.audit.get_role_events(run_id)
        enriched_events: list[dict[str, Any]] = []
        for ev in raw_events:
            detail = runtime.audit.get_role_event_artifact(run_id, int(ev["id"]))
            structured_output = (detail or {}).get("structured_output", {})
            summary = (
                str(structured_output.get("summary") or "")
                if isinstance(structured_output, dict)
                else ""
            )
            tier, effective_role = classify_role_event(
                str(ev["role"]),
                str(ev["model"]),
                summary=summary,
                transcript_path=str(ev.get("transcript_path") or ""),
            )
            prompt_tokens = max(0, int(ev["prompt_tokens"]))
            cached_tokens = max(0, int(ev["cached_tokens"]))
            completion_tokens = max(0, int(ev["completion_tokens"]))
            enriched_events.append(
                {
                    "id": ev["id"],
                    "run_id": ev["run_id"],
                    "role": ev["role"],
                    "effective_role": effective_role,
                    "tier": tier,
                    "model": ev["model"],
                    "iteration": ev["iteration"],
                    "decision": ev["decision"],
                    "prompt_tokens": prompt_tokens,
                    "cached_tokens": cached_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                    "uncached_tokens": max(0, prompt_tokens - cached_tokens) + completion_tokens,
                    "estimated_cost_usd": ev["estimated_cost_usd"],
                    "created_at": ev["created_at"],
                    "structured_output": structured_output,
                    "transcript_length": len((detail or {}).get("transcript", [])),
                }
            )
        provenance = compute_run_provenance(enriched_events)
        router_decisions = runtime.audit.get_router_decisions(run_id) or (
            run.router_decisions.model_dump() if run.router_decisions is not None else None
        )
        run_data = run.model_dump()
        run_data["provenance"] = provenance
        run_data["router_decisions"] = router_decisions
        ui_ver = _enrich_ui_verification_payload(
            run_id, runtime.audit.get_ui_verification_artifact(run_id)
        )
        return {
            "run": run_data,
            "provenance": provenance,
            "router_decisions": router_decisions,
            "has_diff": runtime.audit.has_diff_artifact(run_id),
            "has_ui_verification": ui_ver is not None,
            "ui_verification": ui_ver,
            "events": enriched_events,
        }

    @app.get("/api/runs/{run_id}/events/{event_id}")
    def api_get_run_event(run_id: str, event_id: int) -> dict[str, Any]:
        detail = runtime.audit.get_role_event_artifact(run_id, event_id)
        if detail is None:
            raise HTTPException(
                status_code=404, detail=f"Event {event_id} not found for run '{run_id}'"
            )
        return detail

    @app.get("/api/runs/{run_id}/diff")
    def api_get_run_diff(run_id: str) -> PlainTextResponse:
        diff = runtime.audit.get_diff_artifact(run_id)
        if diff is None:
            raise HTTPException(status_code=404, detail=f"No diff artifact found for '{run_id}'")
        return PlainTextResponse(content=diff, media_type="text/plain; charset=utf-8")

    @app.get("/api/runs/{run_id}/ui-verification")
    def api_get_run_ui_verification(run_id: str) -> dict[str, Any]:
        if "/" in run_id or "\\" in run_id or ".." in run_id or "\x00" in run_id:
            raise HTTPException(status_code=400, detail="Invalid run_id")
        report = runtime.audit.get_ui_verification_artifact(run_id)
        if report is None:
            raise HTTPException(
                status_code=404, detail=f"No UI verification artifact found for '{run_id}'"
            )
        enriched = _enrich_ui_verification_payload(run_id, report)
        assert enriched is not None
        return enriched

    @app.get("/api/runs/{run_id}/ui-verification/screenshots/{filename:path}")
    def api_get_run_ui_screenshot(run_id: str, filename: str) -> FileResponse:
        if "/" in run_id or "\\" in run_id or ".." in run_id or "\x00" in run_id:
            raise HTTPException(status_code=400, detail="Invalid run_id")
        if (
            not filename
            or "/" in filename
            or "\\" in filename
            or ".." in filename
            or "\x00" in filename
            or not filename.lower().endswith(".png")
        ):
            raise HTTPException(status_code=400, detail="Invalid screenshot filename")
        shot_path = runtime.audit.get_ui_screenshot_path(run_id, filename)
        if shot_path is None:
            raise HTTPException(
                status_code=404,
                detail=f"Screenshot '{filename}' not found for run '{run_id}'",
            )
        return FileResponse(path=shot_path, media_type="image/png", filename=shot_path.name)

    # ------------------------------------------------------------------
    # Human-Needed Notifications & Push Channel Settings
    # ------------------------------------------------------------------

    @app.get("/api/notifications")
    def api_list_notifications(
        limit: int = Query(default=50, ge=1, le=200),
        unread_only: bool = Query(default=False),
        since_id: int | None = Query(default=None, ge=0),
        scope: str = Query(default="all"),
    ) -> dict[str, Any]:
        return runtime.list_notifications(
            limit=limit,
            unread_only=unread_only,
            since_id=since_id,
            scope=scope,
        )

    @app.post("/api/notifications/{notification_id}/ack")
    def api_ack_notification(notification_id: int) -> dict[str, Any]:
        try:
            return runtime.acknowledge_notification(notification_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/notifications/ack-all")
    def api_ack_all_notifications(
        body: AckAllNotificationsRequest | None = None,
    ) -> dict[str, Any]:
        req = body or AckAllNotificationsRequest()
        return runtime.acknowledge_all_notifications(scope=req.scope)

    @app.get("/api/notifications/settings")
    def api_get_notification_settings() -> dict[str, Any]:
        return runtime.get_notification_settings()

    @app.post("/api/notifications/settings")
    async def api_update_notification_settings(request: Request) -> dict[str, Any]:
        raw = await request.json()
        if not isinstance(raw, dict):
            raise HTTPException(status_code=400, detail="Expected JSON object payload")
        try:
            return runtime.update_notification_settings(raw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/notifications/test")
    def api_send_test_notification(
        body: TestNotificationRequest | None = None,
    ) -> dict[str, Any]:
        req = body or TestNotificationRequest()
        return runtime.send_test_notification(issue_number=req.issue_number)

    # ------------------------------------------------------------------
    # Refinement Studio (Frontier Prep Workflow)
    # ------------------------------------------------------------------

    @app.get("/api/refinement/context")
    def api_refinement_context() -> dict[str, Any]:
        return runtime.get_refinement_context()

    @app.get("/api/refinement/sessions")
    def api_list_refinement_sessions(
        limit: int = Query(default=50, ge=1, le=200),
        summary: bool = Query(default=True),
    ) -> dict[str, Any]:
        return runtime.list_refinement_sessions(limit=limit, summary=summary)

    @app.post("/api/refinement/sessions")
    async def api_create_refinement_session(request: Request) -> dict[str, Any]:
        raw = await request.json()
        if not isinstance(raw, dict):
            raise HTTPException(status_code=400, detail="Expected JSON object payload")
        try:
            return runtime.create_refinement_session(raw)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/refinement/sessions/{session_id}")
    def api_get_refinement_session(session_id: str) -> dict[str, Any]:
        try:
            return runtime.get_refinement_session(session_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.patch("/api/refinement/sessions/{session_id}")
    async def api_update_refinement_session(session_id: str, request: Request) -> dict[str, Any]:
        raw = await request.json()
        if not isinstance(raw, dict):
            raise HTTPException(status_code=400, detail="Expected JSON object payload")
        try:
            return runtime.update_refinement_session(session_id, raw)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.delete("/api/refinement/sessions/{session_id}")
    def api_delete_refinement_session(session_id: str) -> dict[str, Any]:
        try:
            return runtime.delete_refinement_session(session_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/refinement/sessions/{session_id}/ground")
    def api_refinement_ground(
        session_id: str,
        async_run: bool = Query(default=False),
        grounding_mode: str | None = Query(default=None),
    ) -> dict[str, Any]:
        if grounding_mode is not None and grounding_mode not in ("deterministic", "local", "frontier"):
            raise HTTPException(
                status_code=400,
                detail="grounding_mode must be one of: deterministic, local, frontier",
            )
        try:
            return runtime.run_refinement_ground(
                session_id,
                grounding_mode=grounding_mode,
                async_run=async_run,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/refinement/sessions/{session_id}/fast-refine")
    async def api_refinement_fast_refine(
        session_id: str,
        request: Request,
        async_run: bool = Query(default=False),
        auto_publish: bool = Query(default=False),
    ) -> dict[str, Any]:
        raw: dict[str, Any] = {}
        body_bytes = await request.body()
        if body_bytes.strip():
            try:
                parsed = json.loads(body_bytes)
                if isinstance(parsed, dict):
                    raw = parsed
            except json.JSONDecodeError as exc:
                raise HTTPException(status_code=400, detail=f"Invalid JSON payload: {exc}") from exc
        eff_auto_publish = bool(raw.get("auto_publish", auto_publish))
        eff_async_run = bool(raw.get("async_run", async_run))
        raw_ground = raw.get("grounding_mode")
        if raw_ground is not None and raw_ground not in ("deterministic", "local"):
            raise HTTPException(
                status_code=400,
                detail="fast-refine grounding_mode must be 'deterministic' or 'local'",
            )
        try:
            return await asyncio.to_thread(
                runtime.run_refinement_fast_refine,
                session_id,
                async_run=eff_async_run,
                auto_publish=eff_auto_publish,
                queue_label=raw.get("queue_label"),
                grounding_mode=raw_ground,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/refinement/sessions/{session_id}/clarify")
    def api_refinement_clarify(
        session_id: str,
        async_run: bool = Query(default=False),
    ) -> dict[str, Any]:
        try:
            return runtime.run_refinement_clarify(session_id, async_run=async_run)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/refinement/sessions/{session_id}/grill/answer")
    async def api_refinement_grill_answer(
        session_id: str,
        request: Request,
        async_run: bool = Query(default=False),
    ) -> dict[str, Any]:
        raw = await request.json()
        if not isinstance(raw, dict):
            raise HTTPException(status_code=400, detail="Expected JSON object payload")
        sel = raw.get("selected_option_id")
        try:
            return await asyncio.to_thread(
                runtime.answer_refinement_grill,
                session_id,
                selected_option_id=str(sel) if sel is not None else None,
                custom_answer=str(raw.get("custom_answer") or ""),
                finish_early=bool(raw.get("finish_early", False)),
                async_run=async_run,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/refinement/sessions/{session_id}/decisions")
    async def api_refinement_decisions(session_id: str, request: Request) -> dict[str, Any]:
        raw = await request.json()
        if not isinstance(raw, dict):
            raise HTTPException(status_code=400, detail="Expected JSON object payload")
        try:
            return await asyncio.to_thread(
                runtime.submit_refinement_decisions,
                session_id,
                selections=dict(raw.get("selections") or {}),
                custom_answers=dict(raw.get("custom_answers") or {}),
                adr_mode_selected=raw.get("adr_mode_selected"),
                adr_markdown=raw.get("adr_markdown"),
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/refinement/sessions/{session_id}/slice")
    def api_refinement_slice(
        session_id: str,
        async_run: bool = Query(default=False),
    ) -> dict[str, Any]:
        try:
            return runtime.run_refinement_slice(session_id, async_run=async_run)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/refinement/sessions/{session_id}/stories/{story_key}/refine")
    async def api_refinement_refine_story(
        session_id: str,
        story_key: str,
        request: Request,
        async_run: bool = Query(default=False),
    ) -> dict[str, Any]:
        raw = await request.json()
        if not isinstance(raw, dict):
            raise HTTPException(status_code=400, detail="Expected JSON object payload")
        try:
            return await asyncio.to_thread(
                runtime.refine_session_story,
                session_id,
                story_key,
                action=str(raw.get("action") or "custom"),
                instruction=str(raw.get("instruction") or ""),
                async_run=async_run,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/refinement/sessions/{session_id}/dor-audit")
    def api_refinement_dor_audit(
        session_id: str,
        async_run: bool = Query(default=False),
    ) -> dict[str, Any]:
        try:
            return runtime.run_refinement_dor_audit(session_id, async_run=async_run)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/refinement/sessions/{session_id}/auto-fix")
    def api_refinement_auto_fix(
        session_id: str,
        async_run: bool = Query(default=False),
    ) -> dict[str, Any]:
        try:
            return runtime.run_refinement_auto_fix(session_id, async_run=async_run)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/api/refinement/sessions/{session_id}/publish")
    async def api_refinement_publish(session_id: str, request: Request) -> dict[str, Any]:
        raw: dict[str, Any] = {}
        body_bytes = await request.body()
        if body_bytes.strip():
            parsed = json.loads(body_bytes)
            if isinstance(parsed, dict):
                raw = parsed
        try:
            return await asyncio.to_thread(
                runtime.publish_refinement_session,
                session_id,
                queue_label=raw.get("queue_label"),
                adr_mode=raw.get("adr_mode"),
                dry_run=bool(raw.get("dry_run", False)),
                allow_dor_override=bool(raw.get("allow_dor_override", False)),
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/refinement/sessions/{session_id}/cancel")
    def api_refinement_cancel(session_id: str) -> dict[str, Any]:
        return runtime.cancel_refinement_session(session_id)

    @app.get("/api/refinement/lessons")
    def api_list_refinement_lessons() -> dict[str, Any]:
        return runtime.list_refinement_lessons()

    @app.post("/api/refinement/lessons/harvest")
    def api_harvest_refinement_lessons() -> dict[str, Any]:
        return runtime.harvest_refinement_lessons()

    @app.post("/api/refinement/lessons/{lesson_id}/promote")
    async def api_promote_refinement_lesson(lesson_id: str, request: Request) -> dict[str, Any]:
        raw: dict[str, Any] = {}
        body_bytes = await request.body()
        if body_bytes.strip():
            parsed = json.loads(body_bytes)
            if isinstance(parsed, dict):
                raw = parsed
        try:
            return await asyncio.to_thread(
                runtime.promote_refinement_lesson,
                lesson_id,
                open_pr=bool(raw.get("open_pr", True)),
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/refinement/lessons/{lesson_id}/dismiss")
    def api_dismiss_refinement_lesson(lesson_id: str) -> dict[str, Any]:
        try:
            return runtime.dismiss_refinement_lesson(lesson_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/refinement/scaffold-overlay")
    async def api_scaffold_refinement_overlay(request: Request) -> dict[str, Any]:
        raw: dict[str, Any] = {}
        body_bytes = await request.body()
        if body_bytes.strip():
            parsed = json.loads(body_bytes)
            if isinstance(parsed, dict):
                raw = parsed
        return await asyncio.to_thread(
            runtime.scaffold_refinement_overlay,
            open_pr=bool(raw.get("open_pr", False)),
        )

    # ------------------------------------------------------------------
    # Phase Skill Interface Readiness & Interactive Onboarding Wizard
    # ------------------------------------------------------------------

    @app.get("/api/skills/status")
    async def api_skills_status() -> dict[str, Any]:
        return await asyncio.to_thread(runtime.get_skills_status)

    @app.post("/api/skills/interview")
    async def api_skills_interview(body: SkillsInterviewRequest | None = None) -> dict[str, Any]:
        req = body or SkillsInterviewRequest()
        try:
            return await asyncio.to_thread(
                runtime.run_skills_interview_turn,
                exchanges=req.exchanges,
                use_frontier=req.use_frontier,
                provider=req.provider,
                model=req.model,
                effort=req.effort,
                max_turns=req.max_turns,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/skills/onboard")
    async def api_skills_onboard(body: SkillsOnboardRequest | None = None) -> dict[str, Any]:
        req = body or SkillsOnboardRequest()
        try:
            return await asyncio.to_thread(
                runtime.onboard_skills,
                phases=req.phases,
                force=req.force,
                use_frontier=req.use_frontier,
                include_agents_md=req.include_agents_md,
                interview_exchanges=req.interview_exchanges,
                provider=req.provider,
                model=req.model,
                effort=req.effort,
                dry_run=req.dry_run,
                open_pr=req.open_pr,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    # ------------------------------------------------------------------
    # Holistic Whole-Repository System Audits
    # ------------------------------------------------------------------

    @app.get("/api/system-audits")
    async def api_list_system_audits(
        limit: int = Query(default=50, ge=1, le=200),
        scope: str = Query(default="repo"),
    ) -> dict[str, Any]:
        return await asyncio.to_thread(runtime.list_system_audits, limit=limit, scope=scope)

    @app.post("/api/system-audits/run")
    async def api_run_system_audit(body: SystemAuditRunRequest | None = None) -> dict[str, Any]:
        req = body or SystemAuditRunRequest()
        try:
            return await asyncio.to_thread(
                runtime.run_system_audit,
                focus_components=req.focus_components,
                provider=req.provider,
                model=req.model,
                effort=req.effort,
                async_run=req.async_run,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.get("/api/system-audits/{audit_id}")
    async def api_get_system_audit(audit_id: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(runtime.get_system_audit, audit_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/system-audits/{audit_id}/cancel")
    def api_cancel_system_audit(audit_id: str) -> dict[str, Any]:
        return runtime.cancel_system_audit(audit_id)

    @app.post("/api/system-audits/{audit_id}/send-to-refinement")
    async def api_system_audit_send_to_refinement(
        audit_id: str,
        body: SystemAuditSendToRefinementRequest | None = None,
    ) -> dict[str, Any]:
        req = body or SystemAuditSendToRefinementRequest()
        try:
            return await asyncio.to_thread(
                runtime.send_system_audit_to_refinement,
                audit_id,
                finding_ids=req.finding_ids,
                mode=req.mode,
                title=req.title,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/system-audits/{audit_id}/auto-remediate")
    async def api_system_audit_auto_remediate(
        audit_id: str,
        async_run: bool = Query(default=False),
    ) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                runtime.auto_remediate_system_audit,
                audit_id,
                async_run=async_run,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=str(exc)) from exc

    @app.post("/api/factory-health/dismiss")
    def api_dismiss_factory_health(
        body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        raw_id = body.get("alert_id") if isinstance(body, dict) else None
        alert_id = str(raw_id).strip() if isinstance(raw_id, str) and raw_id.strip() else None
        return runtime.dismiss_factory_health_alerts(alert_id=alert_id)

    # ------------------------------------------------------------------
    # Local Plain-English UI Summaries
    # ------------------------------------------------------------------

    @app.post("/api/summaries/lookup")
    def api_lookup_summaries(body: HumanSummaryLookupRequest) -> dict[str, Any]:
        items = [item.model_dump() for item in body.items]
        return runtime.lookup_human_summaries(items)

    @app.post("/api/summaries/summarize")
    async def api_summarize_text(body: HumanSummaryGenerateRequest) -> dict[str, Any]:
        return await asyncio.to_thread(
            runtime.summarize_human_text,
            text=body.text,
            kind=body.kind,
            context=body.context,
            force=body.force,
            regenerate=body.regenerate,
        )

    # ------------------------------------------------------------------
    # Real-Time Server-Sent Events (SSE) Stream
    # ------------------------------------------------------------------

    @app.get("/api/stream")
    async def api_stream(request: Request) -> StreamingResponse:
        async def _event_gen() -> AsyncGenerator[str, None]:
            if runtime.is_sse_closing or await request.is_disconnected():
                return
            sub = runtime.subscribe()
            _, queue = sub
            try:
                # Advise SSE clients on reconnect delay if they rely on native retry.
                yield "retry: 2000\n\n"
                # Immediately push full runtime state and host telemetry snapshot upon connect.
                initial_stats = await asyncio.to_thread(runtime.get_system_stats)
                if runtime.is_sse_closing or await request.is_disconnected():
                    return
                init_payload = {
                    "type": "snapshot",
                    "runtime": runtime.get_runtime_state(),
                    "system_stats": initial_stats,
                }
                yield f"data: {json.dumps(init_payload)}\n\n"
                while not runtime.is_sse_closing:
                    if await request.is_disconnected():
                        break
                    try:
                        event = await asyncio.wait_for(
                            queue.get(),
                            timeout=sse_heartbeat_interval_seconds,
                        )
                        if event.get("type") == "_shutdown":
                            break
                        if runtime.consume_subscriber_overflow(sub):
                            saw_shutdown = False
                            while True:
                                try:
                                    drained = queue.get_nowait()
                                except asyncio.QueueEmpty:
                                    break
                                if drained.get("type") == "_shutdown":
                                    saw_shutdown = True
                                    break
                            if saw_shutdown or runtime.is_sse_closing:
                                break
                            resync_stats = await asyncio.to_thread(runtime.get_system_stats)
                            if runtime.is_sse_closing or await request.is_disconnected():
                                break
                            resync_payload = {
                                "type": "snapshot",
                                "runtime": runtime.get_runtime_state(),
                                "system_stats": resync_stats,
                                "resync": True,
                            }
                            yield f"data: {json.dumps(resync_payload)}\n\n"
                            continue
                        yield f"data: {json.dumps(event)}\n\n"
                    except TimeoutError:
                        if runtime.is_sse_closing or await request.is_disconnected():
                            break
                        heartbeat_payload = {
                            "type": "heartbeat",
                            "timestamp": datetime.now(UTC).isoformat(),
                            "active_run_ids": runtime.get_active_run_ids(),
                        }
                        yield f"data: {json.dumps(heartbeat_payload)}\n\n"
            finally:
                runtime.unsubscribe(sub)

        return StreamingResponse(
            _event_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache, no-transform",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    # ------------------------------------------------------------------
    # Static Bundled SPA Serving
    # ------------------------------------------------------------------

    resolved_static = static_dir or STATIC_DIR
    assets_dir = resolved_static / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="ui-assets")

    @app.get("/", include_in_schema=False)
    @app.get("/{full_path:path}", include_in_schema=False)
    def serve_spa(full_path: str = "") -> Any:
        if full_path.startswith("api/"):
            raise HTTPException(status_code=404, detail="API endpoint not found")
        if resolved_static.is_dir():
            candidate = (resolved_static / full_path).resolve()
            if (
                full_path
                and candidate.is_file()
                and resolved_static.resolve() in candidate.parents
            ):
                return FileResponse(str(candidate))
            index_file = resolved_static / "index.html"
            if index_file.is_file():
                return FileResponse(
                    str(index_file),
                    headers={"Cache-Control": "no-cache"},
                )
        return HTMLResponse(
            content=(
                "<html><body style='font-family:system-ui;padding:2rem'>"
                "<h1>VibeFab UI bundle not built yet</h1>"
                "<p>Run <code>cd ui && npm install && npm run build</code> to generate static assets.</p>"
                "</body></html>"
            ),
            status_code=200,
        )

    return app
