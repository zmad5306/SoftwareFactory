"""FastAPI application serving the SoftwareFactory REST API, live SSE stream, and bundled SPA."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from software_factory.ui.runtime import FactoryRuntimeManager

STATIC_DIR = Path(__file__).resolve().parent / "static"


class RunNextRequest(BaseModel):
    profile: str | None = None


class RunIssueRequest(BaseModel):
    issue_number: int
    force_rework: bool = False
    profile: str | None = None


class RunUATRequest(BaseModel):
    issue_number: int
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    skill: str | None = None
    auto_merge: bool | None = None


class DaemonStartRequest(BaseModel):
    interval_seconds: int | None = None
    profile: str | None = None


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


def create_app(
    runtime: FactoryRuntimeManager,
    static_dir: Path | None = None,
) -> FastAPI:
    """Create the FastAPI application bound to a `FactoryRuntimeManager`."""
    app = FastAPI(
        title="SoftwareFactory UI",
        description="Control plane and live observability dashboard for SoftwareFactory.",
        version="0.1.0",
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

    # ------------------------------------------------------------------
    # Overview, Repositories, Board & Issues
    # ------------------------------------------------------------------

    @app.get("/api/overview")
    def api_overview() -> dict[str, Any]:
        return runtime.get_overview()

    @app.post("/api/profile/select")
    def api_select_profile(body: SelectProfileRequest) -> dict[str, Any]:
        try:
            return runtime.switch_profile(body.profile)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/api/repos")
    def api_list_repos() -> dict[str, Any]:
        return runtime.list_repos()

    @app.get("/api/repos/github")
    def api_list_github_repos() -> dict[str, Any]:
        try:
            return {"repos": runtime.list_github_repos()}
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
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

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

    @app.post("/api/actions/daemon/stop")
    def api_daemon_stop() -> dict[str, Any]:
        return runtime.stop_daemon()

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

    @app.get("/api/runs")
    def api_list_runs(
        limit: int = Query(default=40, ge=1, le=200),
        scope: str = Query(default="repo"),
    ) -> dict[str, Any]:
        target_repo = runtime.config.target_repo if scope == "repo" else None
        runs = runtime.audit.list_runs(limit=limit, target_repo=target_repo)
        items = []
        for run in runs:
            data = run.model_dump()
            data["has_diff"] = runtime.audit.has_diff_artifact(run.run_id)
            items.append(data)
        return {"runs": items, "scope": scope, "target_repo": runtime.config.target_repo}

    @app.get("/api/runs/{run_id}")
    def api_get_run(run_id: str) -> dict[str, Any]:
        run = runtime.audit.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail=f"Run '{run_id}' not found")
        raw_events = runtime.audit.get_role_events(run_id)
        enriched_events: list[dict[str, Any]] = []
        for ev in raw_events:
            detail = runtime.audit.get_role_event_artifact(run_id, int(ev["id"]))
            enriched_events.append(
                {
                    "id": ev["id"],
                    "run_id": ev["run_id"],
                    "role": ev["role"],
                    "model": ev["model"],
                    "iteration": ev["iteration"],
                    "decision": ev["decision"],
                    "prompt_tokens": ev["prompt_tokens"],
                    "cached_tokens": ev["cached_tokens"],
                    "completion_tokens": ev["completion_tokens"],
                    "total_tokens": ev["prompt_tokens"] + ev["completion_tokens"],
                    "estimated_cost_usd": ev["estimated_cost_usd"],
                    "created_at": ev["created_at"],
                    "structured_output": (detail or {}).get("structured_output", {}),
                    "transcript_length": len((detail or {}).get("transcript", [])),
                }
            )
        return {
            "run": run.model_dump(),
            "has_diff": runtime.audit.has_diff_artifact(run_id),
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

    # ------------------------------------------------------------------
    # Real-Time Server-Sent Events (SSE) Stream
    # ------------------------------------------------------------------

    @app.get("/api/stream")
    async def api_stream() -> StreamingResponse:
        sub = runtime.subscribe()
        _, queue = sub

        async def _event_gen() -> AsyncGenerator[str, None]:
            try:
                # Immediately push full runtime state snapshot upon connect.
                init_payload = {
                    "type": "snapshot",
                    "runtime": runtime.get_runtime_state(),
                }
                yield f"data: {json.dumps(init_payload)}\n\n"
                while True:
                    try:
                        event = await asyncio.wait_for(queue.get(), timeout=15.0)
                        yield f"data: {json.dumps(event)}\n\n"
                    except TimeoutError:
                        yield ": keep-alive\n\n"
            finally:
                runtime.unsubscribe(sub)

        return StreamingResponse(
            _event_gen(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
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
                return FileResponse(str(index_file))
        return HTMLResponse(
            content=(
                "<html><body style='font-family:system-ui;padding:2rem'>"
                "<h1>SoftwareFactory UI bundle not built yet</h1>"
                "<p>Run <code>cd ui && npm install && npm run build</code> to generate static assets.</p>"
                "</body></html>"
            ),
            status_code=200,
        )

    return app
