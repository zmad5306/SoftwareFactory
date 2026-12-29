"""Headless UI verification runner for web (Playwright) and desktop (Xvfb) applications."""

from __future__ import annotations

import json
import logging
import re
import shutil
import time
from collections.abc import Sequence
from pathlib import Path
from urllib.parse import urljoin

from software_factory.audit import AuditStore
from software_factory.config import ResolvedSandboxConfig, UIVerificationConfig
from software_factory.models import (
    CommandEvidence,
    UIRouteProbeResult,
    UIVerificationReport,
    UIVerificationScreenshot,
)
from software_factory.routing import _is_ui_file, _normalize_rel_path
from software_factory.workspace.base import WorkspaceHandle, WorkspaceRunner

logger = logging.getLogger(__name__)

_DESKTOP_PATH_KEYWORDS = (
    "desktop",
    "tauri",
    "electron",
    "webview",
    "egui",
    "gtk",
    "qt",
    "verify-ui",
)

_SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")

_PLAYWRIGHT_PROBE_MJS = r"""
import fs from 'node:fs';
import path from 'node:path';

const configPath = process.argv[2];
const cfg = JSON.parse(fs.readFileSync(configPath, 'utf8'));

let playwright;
try {
  playwright = await import('playwright');
} catch {
  try {
    playwright = await import('playwright-core');
  } catch (err) {
    fs.writeFileSync(
      cfg.reportPath,
      JSON.stringify({
        ok: false,
        fatal_error: `Playwright Node module not installed: ${err.message}`,
        routes: [],
      }, null, 2),
    );
    process.exit(2);
  }
}

const chromium = playwright.chromium || (playwright.default && playwright.default.chromium);
if (!chromium) {
  fs.writeFileSync(
    cfg.reportPath,
    JSON.stringify({
      ok: false,
      fatal_error: 'Playwright chromium launcher not available',
      routes: [],
    }, null, 2),
  );
  process.exit(2);
}

const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
const routes = [];
let fatalError = '';

try {
  for (const route of cfg.routes) {
    for (const vp of cfg.viewports) {
      const context = await browser.newContext({
        viewport: { width: vp.width, height: vp.height },
      });
      const page = await context.newPage();
      const consoleErrors = [];
      const pageErrors = [];

      page.on('console', (msg) => {
        if (msg.type() === 'error') {
          consoleErrors.push(msg.text());
        }
      });
      page.on('pageerror', (err) => {
        pageErrors.push(String(err && err.message ? err.message : err));
      });

      const targetUrl = new URL(route, cfg.baseUrl).toString();
      const entry = {
        route,
        url: targetUrl,
        viewport: vp.label,
        width: vp.width,
        height: vp.height,
        http_status: null,
        title: '',
        console_errors: consoleErrors,
        page_errors: pageErrors,
        broken_images: [],
        has_horizontal_overflow: false,
        screenshot: null,
        passed: true,
        error: '',
      };

      try {
        let response = null;
        try {
          response = await page.goto(targetUrl, { waitUntil: 'networkidle', timeout: 20000 });
        } catch {
          response = await page.goto(targetUrl, { waitUntil: 'load', timeout: 20000 });
        }
        entry.http_status = response ? response.status() : null;
        entry.title = await page.title();

        const domMeta = await page.evaluate(() => {
          const broken = [];
          for (const img of Array.from(document.querySelectorAll('img'))) {
            if (!img.complete || img.naturalWidth === 0) {
              broken.push(img.getAttribute('src') || img.alt || '<img without src>');
            }
          }
          const overflow = document.documentElement.scrollWidth > window.innerWidth + 1;
          return { broken, overflow };
        });
        entry.broken_images = domMeta.broken;
        entry.has_horizontal_overflow = Boolean(domMeta.overflow);

        if (cfg.captureScreenshots) {
          const safeRoute = route.replace(/[^a-zA-Z0-9]+/g, '_').replace(/^_+|_+$/g, '') || 'root';
          const safeVp = vp.label.replace(/[^a-zA-Z0-9]+/g, '_');
          const filename = `${safeRoute}_${safeVp}.png`;
          const fullPath = path.join(cfg.artifactsDir, filename);
          await page.screenshot({ path: fullPath, fullPage: true });
          entry.screenshot = filename;
        }
      } catch (err) {
        entry.passed = false;
        entry.error = String(err && err.message ? err.message : err);
      } finally {
        await context.close();
      }

      if (entry.http_status !== null && entry.http_status >= 400) {
        entry.passed = false;
        if (!entry.error) entry.error = `HTTP ${entry.http_status}`;
      }
      if (cfg.failOnConsoleError && entry.console_errors.length > 0) {
        entry.passed = false;
      }
      if (cfg.failOnPageError && entry.page_errors.length > 0) {
        entry.passed = false;
      }

      routes.push(entry);
    }
  }
} catch (err) {
  fatalError = String(err && err.message ? err.message : err);
} finally {
  await browser.close();
}

const ok = !fatalError && routes.every((r) => r.passed);
fs.writeFileSync(
  cfg.reportPath,
  JSON.stringify({ ok, fatal_error: fatalError, routes }, null, 2),
);
process.exit(ok ? 0 : 1);
"""

_PLAYWRIGHT_PROBE_PY = r"""
import json
import os
import re
import sys
from urllib.parse import urljoin

config_path = sys.argv[1]
with open(config_path, "r", encoding="utf-8") as fh:
    cfg = json.load(fh)

try:
    from playwright.sync_api import sync_playwright
except Exception as exc:
    with open(cfg["reportPath"], "w", encoding="utf-8") as fh:
        json.dump(
            {"ok": False, "fatal_error": f"Playwright Python module not installed: {exc}", "routes": []},
            fh,
            indent=2,
        )
    sys.exit(2)

routes = []
fatal_error = ""
try:
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
        try:
            for route in cfg["routes"]:
                for vp in cfg["viewports"]:
                    context = browser.new_context(viewport={"width": vp["width"], "height": vp["height"]})
                    page = context.new_page()
                    console_errors = []
                    page_errors = []
                    page.on("console", lambda msg, errs=console_errors: errs.append(msg.text) if msg.type == "error" else None)
                    page.on("pageerror", lambda err, errs=page_errors: errs.append(str(err)))

                    target_url = urljoin(cfg["baseUrl"].rstrip("/") + "/", route.lstrip("/"))
                    entry = {
                        "route": route,
                        "url": target_url,
                        "viewport": vp["label"],
                        "width": vp["width"],
                        "height": vp["height"],
                        "http_status": None,
                        "title": "",
                        "console_errors": console_errors,
                        "page_errors": page_errors,
                        "broken_images": [],
                        "has_horizontal_overflow": False,
                        "screenshot": None,
                        "passed": True,
                        "error": "",
                    }
                    try:
                        try:
                            resp = page.goto(target_url, wait_until="networkidle", timeout=20000)
                        except Exception:
                            resp = page.goto(target_url, wait_until="load", timeout=20000)
                        entry["http_status"] = resp.status if resp is not None else None
                        entry["title"] = page.title()
                        dom_meta = page.evaluate(
                            "() => {"
                            " const broken = [];"
                            " for (const img of Array.from(document.querySelectorAll('img'))) {"
                            "   if (!img.complete || img.naturalWidth === 0) {"
                            "     broken.push(img.getAttribute('src') || img.alt || '<img without src>');"
                            "   }"
                            " }"
                            " const overflow = document.documentElement.scrollWidth > window.innerWidth + 1;"
                            " return { broken, overflow };"
                            "}"
                        )
                        entry["broken_images"] = dom_meta.get("broken", [])
                        entry["has_horizontal_overflow"] = bool(dom_meta.get("overflow", False))

                        if cfg.get("captureScreenshots", True):
                            safe_route = re.sub(r"[^a-zA-Z0-9]+", "_", route).strip("_") or "root"
                            safe_vp = re.sub(r"[^a-zA-Z0-9]+", "_", vp["label"])
                            filename = f"{safe_route}_{safe_vp}.png"
                            full_path = os.path.join(cfg["artifactsDir"], filename)
                            page.screenshot(path=full_path, full_page=True)
                            entry["screenshot"] = filename
                    except Exception as exc:
                        entry["passed"] = False
                        entry["error"] = str(exc)
                    finally:
                        context.close()

                    if entry["http_status"] is not None and entry["http_status"] >= 400:
                        entry["passed"] = False
                        if not entry["error"]:
                            entry["error"] = f"HTTP {entry['http_status']}"
                    if cfg.get("failOnConsoleError", True) and entry["console_errors"]:
                        entry["passed"] = False
                    if cfg.get("failOnPageError", True) and entry["page_errors"]:
                        entry["passed"] = False
                    routes.append(entry)
        finally:
            browser.close()
except Exception as exc:
    fatal_error = str(exc)

ok = not fatal_error and all(r["passed"] for r in routes)
with open(cfg["reportPath"], "w", encoding="utf-8") as fh:
    json.dump({"ok": ok, "fatal_error": fatal_error, "routes": routes}, fh, indent=2)
sys.exit(0 if ok else 1)
"""


def is_ui_or_desktop_path(rel_path: str) -> bool:
    """Return True if `rel_path` touches frontend, web UI, or desktop GUI files."""
    if _is_ui_file(rel_path):
        return True
    norm = _normalize_rel_path(rel_path).lower()
    return any(keyword in norm for keyword in _DESKTOP_PATH_KEYWORDS)


def should_run_ui_verification(
    ui_cfg: UIVerificationConfig,
    changed_files: list[str],
    risk_surfaces: Sequence[str] | None = None,
    *,
    force: bool = False,
) -> tuple[bool, str]:
    """Determine whether headless UI verification should execute for the current change."""
    if not ui_cfg.enabled:
        return False, "UI verification is disabled."
    if force:
        return True, "Forced execution (sandbox smoke)."
    if ui_cfg.trigger == "always":
        return True, "Configured with ui_verification.trigger='always'."
    risks = {r.strip().lower() for r in (risk_surfaces or [])}
    if "ui" in risks:
        return True, "Plan flagged 'ui' risk surface."
    ui_hits = [f for f in changed_files if is_ui_or_desktop_path(f)]
    if ui_hits:
        preview = ", ".join(ui_hits[:4])
        return True, f"UI/desktop files changed ({preview})."
    return False, "No UI, frontend, or desktop files changed."


def _safe_screenshot_name(raw_name: str) -> str:
    base = Path(raw_name).name
    stem = _SAFE_SLUG_RE.sub("_", Path(base).stem).strip("._-") or "screenshot"
    return f"{stem}.png"


def _build_web_runner_script(
    *,
    ui_cfg: UIVerificationConfig,
    artifacts_rel: str,
) -> str:
    """Generate a POSIX shell script that starts the web server, waits for readiness, runs E2E/probe, and tears down cleanly."""
    url = ui_cfg.url.strip()
    start_cmd = ui_cfg.start_command.strip()
    test_cmd = ui_cfg.test_command.strip()
    ready_timeout = ui_cfg.ready_timeout_seconds

    lines = [
        "#!/usr/bin/env bash",
        "set -uo pipefail",
        f'ARTIFACTS_DIR="{artifacts_rel}"',
        'export SF_UI_ARTIFACTS_DIR="$ARTIFACTS_DIR"',
        'SERVER_PID=""',
        "cleanup() {",
        '  if [ -n "$SERVER_PID" ] && kill -0 "$SERVER_PID" 2>/dev/null; then',
        '    kill -TERM "$SERVER_PID" 2>/dev/null || true',
        "    sleep 1",
        '    kill -KILL "$SERVER_PID" 2>/dev/null || true',
        '    wait "$SERVER_PID" 2>/dev/null || true',
        "  fi",
        "}",
        "trap cleanup EXIT INT TERM",
    ]

    if start_cmd:
        lines.extend(
            [
                f"({start_cmd}) >\"$ARTIFACTS_DIR/server.log\" 2>&1 &",
                "SERVER_PID=$!",
            ]
        )

    if url:
        lines.extend(
            [
                f'TARGET_URL="{url}"',
                f"READY_TIMEOUT={ready_timeout}",
                "READY=0",
                "ELAPSED=0",
                'while [ "$ELAPSED" -lt "$READY_TIMEOUT" ]; do',
                '  if [ -n "$SERVER_PID" ] && ! kill -0 "$SERVER_PID" 2>/dev/null; then',
                '    echo "UI_SERVER_EXITED_EARLY" >&2',
                '    cat "$ARTIFACTS_DIR/server.log" >&2 || true',
                "    exit 10",
                "  fi",
                "  if command -v curl >/dev/null 2>&1; then",
                '    if curl -fsS -o /dev/null --max-time 2 "$TARGET_URL" 2>/dev/null; then READY=1; break; fi',
                "  elif command -v node >/dev/null 2>&1; then",
                '    if node -e "fetch(process.argv[1]).then(r=>process.exit(r.status>=200&&r.status<400?0:1)).catch(()=>process.exit(1))" "$TARGET_URL" 2>/dev/null; then READY=1; break; fi',
                "  elif command -v python3 >/dev/null 2>&1; then",
                '    if python3 -c "import sys,urllib.request; r=urllib.request.urlopen(sys.argv[1],timeout=2); sys.exit(0 if 200<=r.status<400 else 1)" "$TARGET_URL" 2>/dev/null; then READY=1; break; fi',
                "  fi",
                "  sleep 1",
                "  ELAPSED=$((ELAPSED + 1))",
                "done",
                'if [ "$READY" -ne 1 ]; then',
                '  echo "UI_SERVER_NOT_READY: timed out after ${READY_TIMEOUT}s waiting for $TARGET_URL" >&2',
                '  cat "$ARTIFACTS_DIR/server.log" >&2 || true',
                "  exit 11",
                "fi",
            ]
        )

    lines.append("OVERALL_EXIT=0")

    if test_cmd:
        lines.extend(
            [
                "set +e",
                f"({test_cmd})",
                "TEST_CMD_EXIT=$?",
                "set -e",
                'echo "$TEST_CMD_EXIT" > "$ARTIFACTS_DIR/test_command_exit.txt"',
                'if [ "$TEST_CMD_EXIT" -ne 0 ]; then OVERALL_EXIT=1; fi',
            ]
        )

    if url:
        lines.extend(
            [
                "PROBE_EXIT=0",
                "set +e",
                "if command -v node >/dev/null 2>&1; then",
                '  node "$ARTIFACTS_DIR/_sf_playwright_probe.mjs" "$ARTIFACTS_DIR/_sf_probe_config.json"',
                "  PROBE_EXIT=$?",
                "  if [ \"$PROBE_EXIT\" -eq 2 ] && command -v python3 >/dev/null 2>&1; then",
                '    python3 "$ARTIFACTS_DIR/_sf_playwright_probe.py" "$ARTIFACTS_DIR/_sf_probe_config.json"',
                "    PROBE_EXIT=$?",
                "  fi",
                "elif command -v python3 >/dev/null 2>&1; then",
                '  python3 "$ARTIFACTS_DIR/_sf_playwright_probe.py" "$ARTIFACTS_DIR/_sf_probe_config.json"',
                "  PROBE_EXIT=$?",
                "else",
                '  echo "Neither node nor python3 is available in sandbox for Playwright probe" >&2',
                "  PROBE_EXIT=2",
                "fi",
                "set -e",
                'echo "$PROBE_EXIT" > "$ARTIFACTS_DIR/probe_exit.txt"',
                'if [ "$PROBE_EXIT" -ne 0 ]; then OVERALL_EXIT=1; fi',
            ]
        )

    lines.append('exit "$OVERALL_EXIT"')
    return "\n".join(lines) + "\n"


def _persist_artifacts(
    *,
    report: UIVerificationReport,
    source_screenshots: list[tuple[Path, UIVerificationScreenshot]],
    audit: AuditStore | None = None,
    run_id: str | None = None,
    output_dir: Path | None = None,
) -> None:
    """Persist `ui_verification.json` and PNG screenshots to AuditStore and/or an explicit directory."""
    saved_screenshots: list[UIVerificationScreenshot] = []
    seen_names: set[str] = set()
    dest_pairs: list[tuple[Path, str]] = []

    for src_path, meta in source_screenshots:
        if not src_path.is_file():
            continue
        safe_name = _safe_screenshot_name(meta.filename or src_path.name)
        candidate = safe_name
        idx = 2
        while candidate in seen_names:
            candidate = f"{Path(safe_name).stem}_{idx}.png"
            idx += 1
        seen_names.add(candidate)
        dest_pairs.append((src_path, candidate))
        saved_screenshots.append(
            meta.model_copy(
                update={
                    "filename": candidate,
                    "relative_path": f"ui_verification/{candidate}",
                }
            )
        )

    report.screenshots = saved_screenshots

    if audit is not None and run_id:
        audit.save_ui_verification_artifact(
            run_id=run_id,
            report=report.model_dump(),
            screenshots=dest_pairs,
        )

    if output_dir is not None:
        output_dir.mkdir(parents=True, exist_ok=True)
        shots_dir = output_dir / "screenshots"
        if dest_pairs:
            shots_dir.mkdir(parents=True, exist_ok=True)
            for src_path, filename in dest_pairs:
                shutil.copy2(src_path, shots_dir / filename)
        (output_dir / "ui_verification.json").write_text(
            json.dumps(report.model_dump(), indent=2),
            encoding="utf-8",
        )


def _run_web_ui_verification(
    *,
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    ui_cfg: UIVerificationConfig,
    backend: str,
    timeout_seconds: int,
    audit: AuditStore | None,
    run_id: str | None,
    output_dir: Path | None,
) -> UIVerificationReport:
    started = time.monotonic()
    artifacts_rel = ui_cfg.artifacts_dir
    artifacts_host_dir = handle.worktree_path / artifacts_rel
    shutil.rmtree(artifacts_host_dir, ignore_errors=True)
    artifacts_host_dir.mkdir(parents=True, exist_ok=True)

    try:
        probe_config = {
            "baseUrl": ui_cfg.url,
            "routes": ui_cfg.routes,
            "viewports": [
                {"label": vp.label, "width": vp.width, "height": vp.height}
                for vp in ui_cfg.viewports
            ],
            "failOnConsoleError": ui_cfg.fail_on_console_error,
            "failOnPageError": ui_cfg.fail_on_page_error,
            "captureScreenshots": ui_cfg.capture_screenshots,
            "artifactsDir": artifacts_rel,
            "reportPath": f"{artifacts_rel}/probe_report.json",
        }
        (artifacts_host_dir / "_sf_probe_config.json").write_text(
            json.dumps(probe_config, indent=2), encoding="utf-8"
        )
        (artifacts_host_dir / "_sf_playwright_probe.mjs").write_text(
            _PLAYWRIGHT_PROBE_MJS, encoding="utf-8"
        )
        (artifacts_host_dir / "_sf_playwright_probe.py").write_text(
            _PLAYWRIGHT_PROBE_PY, encoding="utf-8"
        )
        runner_script = _build_web_runner_script(ui_cfg=ui_cfg, artifacts_rel=artifacts_rel)
        runner_path = artifacts_host_dir / "_sf_runner.sh"
        runner_path.write_text(runner_script, encoding="utf-8")

        effective_timeout = max(timeout_seconds, ui_cfg.ready_timeout_seconds + 60)
        ev = workspace.run_command(
            handle,
            command=f"bash {artifacts_rel}/_sf_runner.sh",
            name="ui_verification",
            timeout_seconds=effective_timeout,
        )

        failures: list[str] = []
        routes_checked: list[UIRouteProbeResult] = []
        all_console_errors: list[str] = []
        all_page_errors: list[str] = []
        source_screenshots: list[tuple[Path, UIVerificationScreenshot]] = []

        test_exit_file = artifacts_host_dir / "test_command_exit.txt"
        if test_exit_file.is_file():
            raw_exit = test_exit_file.read_text(encoding="utf-8", errors="replace").strip()
            if raw_exit and raw_exit != "0":
                failures.append(
                    f"UI test_command (`{ui_cfg.test_command}`) exited with code {raw_exit}."
                )

        probe_report_path = artifacts_host_dir / "probe_report.json"
        if probe_report_path.is_file():
            try:
                probe_data = json.loads(probe_report_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                probe_data = {"ok": False, "fatal_error": f"Invalid probe_report.json: {exc}", "routes": []}

            fatal_err = str(probe_data.get("fatal_error") or "").strip()
            if fatal_err:
                failures.append(f"Playwright probe error: {fatal_err}")

            for raw_route in probe_data.get("routes") or []:
                if not isinstance(raw_route, dict):
                    continue
                route_res = UIRouteProbeResult.model_validate(raw_route)
                # Enforce error gating deterministically in Python too.
                if route_res.http_status is not None and route_res.http_status >= 400:
                    route_res.passed = False
                    failures.append(
                        f"Route `{route_res.route}` ({route_res.viewport}) returned HTTP {route_res.http_status}."
                    )
                if route_res.error and route_res.passed:
                    route_res.passed = False
                if route_res.error and not any(route_res.error in f for f in failures):
                    failures.append(
                        f"Route `{route_res.route}` ({route_res.viewport}) failed: {route_res.error}"
                    )
                for cerr in route_res.console_errors:
                    entry = f"[{route_res.route} @ {route_res.viewport}] {cerr}"
                    all_console_errors.append(entry)
                for perr in route_res.page_errors:
                    entry = f"[{route_res.route} @ {route_res.viewport}] {perr}"
                    all_page_errors.append(entry)
                if ui_cfg.fail_on_console_error and route_res.console_errors:
                    route_res.passed = False
                    failures.append(
                        f"Route `{route_res.route}` ({route_res.viewport}) emitted "
                        f"{len(route_res.console_errors)} console.error(s)."
                    )
                if ui_cfg.fail_on_page_error and route_res.page_errors:
                    route_res.passed = False
                    failures.append(
                        f"Route `{route_res.route}` ({route_res.viewport}) threw "
                        f"{len(route_res.page_errors)} uncaught pageerror(s)."
                    )

                if route_res.screenshot:
                    shot_path = artifacts_host_dir / Path(route_res.screenshot).name
                    if shot_path.is_file():
                        source_screenshots.append(
                            (
                                shot_path,
                                UIVerificationScreenshot(
                                    filename=shot_path.name,
                                    label=f"{route_res.route} ({route_res.viewport})",
                                    route=route_res.route,
                                    viewport=route_res.viewport,
                                    width=route_res.width,
                                    height=route_res.height,
                                ),
                            )
                        )
                routes_checked.append(route_res)
        elif not ev.passed:
            detail = (ev.stderr or ev.stdout).strip()[-400:]
            failures.append(
                f"Web UI verification command failed (exit {ev.exit_code})"
                + (f": {detail}" if detail else ".")
            )

        # Also pick up any extra screenshots dropped by test_command.
        already_collected = {p.resolve() for p, _ in source_screenshots}
        if ui_cfg.capture_screenshots:
            for png in sorted(artifacts_host_dir.glob("*.png")):
                if png.resolve() not in already_collected:
                    source_screenshots.append(
                        (
                            png,
                            UIVerificationScreenshot(
                                filename=png.name,
                                label=png.stem.replace("_", " "),
                            ),
                        )
                    )

        passed = ev.passed and not failures and all(r.passed for r in routes_checked)
        if not ev.passed and not failures:
            failures.append(f"Web UI verification exited with code {ev.exit_code}.")

        elapsed = round(time.monotonic() - started, 3)
        summary = (
            f"Web UI verification PASSED ({len(routes_checked)} route/viewport check(s), "
            f"{len(source_screenshots)} screenshot(s))."
            if passed
            else f"Web UI verification FAILED ({len(failures)} failure(s), "
            f"{len(all_console_errors)} console error(s), {len(all_page_errors)} page error(s))."
        )
        report = UIVerificationReport(
            enabled=True,
            executed=True,
            mode="web",
            backend=backend,
            passed=passed,
            summary=summary,
            url=ui_cfg.url,
            routes_checked=routes_checked,
            console_errors=all_console_errors,
            page_errors=all_page_errors,
            failures=failures,
            command_evidence=[ev],
            duration_seconds=elapsed,
        )
        _persist_artifacts(
            report=report,
            source_screenshots=source_screenshots,
            audit=audit,
            run_id=run_id,
            output_dir=output_dir,
        )
        return report
    finally:
        shutil.rmtree(artifacts_host_dir, ignore_errors=True)


def _run_desktop_ui_verification(
    *,
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    ui_cfg: UIVerificationConfig,
    backend: str,
    timeout_seconds: int,
    audit: AuditStore | None,
    run_id: str | None,
    output_dir: Path | None,
) -> UIVerificationReport:
    started = time.monotonic()
    artifacts_rel = ui_cfg.artifacts_dir
    artifacts_host_dir = handle.worktree_path / artifacts_rel
    shutil.rmtree(artifacts_host_dir, ignore_errors=True)
    artifacts_host_dir.mkdir(parents=True, exist_ok=True)

    try:
        evidence: list[CommandEvidence] = []
        failures: list[str] = []
        console_errors: list[str] = []
        page_errors: list[str] = []

        steps: list[tuple[str, str]] = []
        if ui_cfg.start_command.strip():
            steps.append(("desktop_start", ui_cfg.start_command.strip()))
        if ui_cfg.test_command.strip():
            steps.append(("desktop_test", ui_cfg.test_command.strip()))

        if not steps:
            failures.append(
                "Desktop UI verification is enabled but neither `test_command` nor `start_command` is configured."
            )

        is_containerized = bool(getattr(workspace, "is_containerized", False))
        for step_name, raw_cmd in steps:
            cmd_with_env = f"SF_UI_ARTIFACTS_DIR={artifacts_rel} {raw_cmd}"
            if is_containerized:
                ev = workspace.run_command(
                    handle,
                    command=cmd_with_env,
                    name=step_name,
                    timeout_seconds=timeout_seconds,
                    wrap_xvfb=True,  # type: ignore[call-arg]
                )
            else:
                if shutil.which("xvfb-run") is not None and not raw_cmd.startswith("xvfb-run "):
                    run_cmd = f'xvfb-run -a --server-args="-screen 0 1280x800x24" bash -o pipefail -c {json.dumps(cmd_with_env)}'
                else:
                    run_cmd = cmd_with_env
                ev = workspace.run_command(
                    handle,
                    command=run_cmd,
                    name=step_name,
                    timeout_seconds=timeout_seconds,
                )
            evidence.append(ev)
            if not ev.passed:
                detail = (ev.stderr or ev.stdout).strip()[-400:]
                failures.append(
                    f"Desktop UI check `{step_name}` (`{raw_cmd}`) failed (exit {ev.exit_code})"
                    + (f": {detail}" if detail else ".")
                )

        # Optional structured metadata emitted by desktop verification script.
        for meta_name in ("desktop_verification.json", "report.json"):
            meta_path = artifacts_host_dir / meta_name
            if meta_path.is_file():
                try:
                    meta = json.loads(meta_path.read_text(encoding="utf-8"))
                    if isinstance(meta, dict):
                        for err in meta.get("console_errors") or []:
                            console_errors.append(str(err))
                        for err in meta.get("page_errors") or []:
                            page_errors.append(str(err))
                        if meta.get("passed") is False:
                            reason = str(meta.get("summary") or meta.get("error") or "Desktop report marked failed")
                            failures.append(reason)
                except (OSError, json.JSONDecodeError):
                    pass
                break

        if ui_cfg.fail_on_console_error and console_errors:
            failures.append(f"Desktop UI verification reported {len(console_errors)} console error(s).")
        if ui_cfg.fail_on_page_error and page_errors:
            failures.append(f"Desktop UI verification reported {len(page_errors)} page error(s).")

        source_screenshots: list[tuple[Path, UIVerificationScreenshot]] = []
        if ui_cfg.capture_screenshots:
            for png in sorted(artifacts_host_dir.rglob("*.png")):
                source_screenshots.append(
                    (
                        png,
                        UIVerificationScreenshot(
                            filename=png.name,
                            label=png.stem.replace("_", " ").replace("-", " "),
                            viewport="desktop",
                        ),
                    )
                )

        passed = not failures and bool(evidence) and all(ev.passed for ev in evidence)
        elapsed = round(time.monotonic() - started, 3)
        summary = (
            f"Desktop UI verification PASSED ({len(evidence)} command(s), "
            f"{len(source_screenshots)} screenshot(s))."
            if passed
            else f"Desktop UI verification FAILED ({len(failures)} failure(s))."
        )
        report = UIVerificationReport(
            enabled=True,
            executed=True,
            mode="desktop",
            backend=backend,
            passed=passed,
            summary=summary,
            console_errors=console_errors,
            page_errors=page_errors,
            failures=failures,
            command_evidence=evidence,
            duration_seconds=elapsed,
        )
        _persist_artifacts(
            report=report,
            source_screenshots=source_screenshots,
            audit=audit,
            run_id=run_id,
            output_dir=output_dir,
        )
        return report
    finally:
        shutil.rmtree(artifacts_host_dir, ignore_errors=True)


def run_ui_verification(
    *,
    workspace: WorkspaceRunner,
    handle: WorkspaceHandle,
    sandbox_config: ResolvedSandboxConfig,
    changed_files: list[str] | None = None,
    risk_surfaces: Sequence[str] | None = None,
    timeout_seconds: int = 120,
    audit: AuditStore | None = None,
    run_id: str | None = None,
    output_dir: Path | None = None,
    force: bool = False,
) -> UIVerificationReport | None:
    """Execute headless UI verification when enabled and triggered, persisting report & screenshots."""
    ui_cfg = sandbox_config.ui_verification
    if not ui_cfg.enabled:
        return None

    should_run, reason = should_run_ui_verification(
        ui_cfg,
        changed_files=changed_files or [],
        risk_surfaces=risk_surfaces,
        force=force,
    )
    if not should_run:
        return UIVerificationReport(
            enabled=True,
            executed=False,
            skipped_reason=reason,
            mode=ui_cfg.mode,
            backend=sandbox_config.backend,
            passed=True,
            summary=f"UI verification skipped: {reason}",
        )

    if ui_cfg.mode == "desktop":
        return _run_desktop_ui_verification(
            workspace=workspace,
            handle=handle,
            ui_cfg=ui_cfg,
            backend=sandbox_config.backend,
            timeout_seconds=timeout_seconds,
            audit=audit,
            run_id=run_id,
            output_dir=output_dir,
        )
    return _run_web_ui_verification(
        workspace=workspace,
        handle=handle,
        ui_cfg=ui_cfg,
        backend=sandbox_config.backend,
        timeout_seconds=timeout_seconds,
        audit=audit,
        run_id=run_id,
        output_dir=output_dir,
    )


def format_ui_verification_summary(report: UIVerificationReport | None) -> str:
    """Format a compact, prompt-ready summary of headless UI verification evidence."""
    if report is None:
        return ""
    if not report.executed:
        return f"UI Verification ({report.mode}, backend={report.backend}): SKIPPED ({report.skipped_reason})"

    status = "PASS" if report.passed else "FAIL"
    lines = [
        f"UI Verification ({report.mode}, backend={report.backend}): **{status}** ({report.duration_seconds}s)",
        f"Summary: {report.summary}",
    ]
    if report.url:
        lines.append(f"Target URL: {report.url}")
    if report.routes_checked:
        lines.append("Routes Checked:")
        for r in report.routes_checked:
            badge = "PASS" if r.passed else "FAIL"
            extras: list[str] = []
            if r.http_status is not None:
                extras.append(f"HTTP {r.http_status}")
            if r.title:
                extras.append(f'title="{r.title[:60]}"')
            if r.broken_images:
                extras.append(f"broken_images={len(r.broken_images)}")
            if r.has_horizontal_overflow:
                extras.append("horizontal_overflow=true")
            if r.console_errors:
                extras.append(f"console_errors={len(r.console_errors)}")
            if r.page_errors:
                extras.append(f"page_errors={len(r.page_errors)}")
            if r.error:
                extras.append(f"error={r.error}")
            lines.append(f"- `{r.route}` ({r.viewport}): {badge}" + (f" [{', '.join(extras)}]" if extras else ""))
    if report.console_errors:
        lines.append("Console Errors:")
        lines.extend(f"- {err[:240]}" for err in report.console_errors[:10])
    if report.page_errors:
        lines.append("Page Errors:")
        lines.extend(f"- {err[:240]}" for err in report.page_errors[:10])
    if report.failures:
        lines.append("Failures:")
        lines.extend(f"- {f[:300]}" for f in report.failures[:10])
    if report.screenshots:
        lines.append(
            "Screenshots Captured: "
            + ", ".join(f"`{s.relative_path or s.filename}`" for s in report.screenshots[:12])
        )
    return "\n".join(lines)


__all__ = [
    "format_ui_verification_summary",
    "is_ui_or_desktop_path",
    "run_ui_verification",
    "should_run_ui_verification",
    "urljoin",
]
