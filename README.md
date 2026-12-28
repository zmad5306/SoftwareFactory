# SoftwareFactory

An autonomous, GitHub-driven **6-role software factory** built with **Python**, **LangGraph**, and **LiteLLM**.

Hand it structured GitHub Issues (planned by a frontier model or human), and SoftwareFactory schedules work by priority and dependency order, implements and tests changes in isolated git worktrees, runs fresh-context internal reviews and UAT, and opens Pull Requests ready for out-of-band acceptance—automatically reworking feedback and resolving merge conflicts without human intervention.

## Key Highlights

- **Two-Tier Model Architecture:** Designed for frontier planning & out-of-band review paired with a **local AI server** (any OpenAI-compatible endpoint via LiteLLM) for autonomous execution and verification.
- **Pre-Review QA Gate + Conditional Specialist Reviewers:** Runs deterministic `.factory.yml` build/lint/test checks *before* invoking LLM reviewers (never wasting review tokens on broken builds), then runs **Code Quality Review** plus conditional **Security** and **UX/UI** reviewers based on touched files, `protected_paths`, and Architect risk flags.
- **Repo-Aware Engineering Context:** Automatically ingests target-repo `AGENTS.md` (or `CLAUDE.md`) instructions into Architect and Developer, and flags `protected_paths` with a prominent PR warning banner for out-of-band UAT.
- **GitHub Control Plane & Autonomous Rework:** Deterministic DAG & priority scheduler using GitHub Labels (`status:ready`, `status:changes-requested`, `status:blocked`, `status:ready-for-uat`, `status:needs-human`) and PRs—never auto-merging to `main`, and resolving merge conflicts autonomously on rework.

## How It Works

```mermaid
flowchart TD
    subgraph UP["1. Upstream Planning (Human / Frontier Model)"]
        PLAN["Requirements & Architecture"] --> ISSUES["GitHub Issues (status:ready, priority:P0..P3, depends_on)"]
    end

    subgraph FACTORY["2. SoftwareFactory Pipeline (LangGraph + LiteLLM: Local AI Server)"]
        SCHED["Deterministic DAG Scheduler (changes-requested preempts ready; skips unmet deps)"]
        WT["Isolated Git Worktree + Load .factory.yml & AGENTS.md (rework merges main + captures conflicts)"]

        PO["1. Product Owner (validate scope & AC)"]
        ARCH["2. Architect (inspect repo, flag risk surfaces, plan edits & conflicts)"]
        DEV["3. Developer (implement, resolve conflicts, write tests)"]
        QA["4. Pre-Review QA Gate (run .factory.yml build/lint/tests; short-circuit on fail)"]
        REV["5. Specialist Reviewers (Code always + Security on protected/auth + UX/UI on UI)"]
        UAT["6. Internal UAT (verify every AC vs diff, reviews & QA evidence)"]

        RETRY{"Rework cycles <= 3 & within budget?"}
        BLK["Label status:blocked & move to next issue"]
        HUM["Label status:needs-human with diagnostic report"]
        PR["Push branch, open/update PR (+ protected-path warning if hit) & label status:ready-for-uat"]

        SCHED --> WT
        WT -->|"New status:ready"| PO
        WT -->|"Rework status:changes-requested"| ARCH

        PO -->|"Missing prereq"| BLK
        PO -->|"Proceed"| ARCH

        ARCH -->|"Out-of-order / missing code"| BLK
        ARCH -->|"Plan ready"| DEV

        DEV --> QA
        QA -->|"Pass"| REV
        QA -->|"Fail (skip LLM review)"| RETRY

        REV -->|"All Approve"| UAT
        REV -->|"Any Reject"| RETRY

        UAT -->|"Accept"| PR
        UAT -->|"Reject"| RETRY

        RETRY -->|"Yes: structured critique"| DEV
        RETRY -->|"No"| HUM
    end

    subgraph OOB["3. Out-of-Band UAT (Human / Frontier Model)"]
        REVIEW["Review PR Diff, Protected-Path Alerts, Specialist Reviews & QA Logs"]
        DONE["Merge PR -> Issue Closed (unblocks dependent issues)"]
        REWORK["Comment feedback + label status:changes-requested"]

        REVIEW -->|"Approve"| DONE
        REVIEW -->|"Request changes"| REWORK
    end

    ISSUES --> SCHED
    PR --> REVIEW
    REWORK --> SCHED
```

## Quickstart

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

cp factory.example.yml factory.yml
# Edit factory.yml with your target_repo ("owner/repo") and local AI server URL/model

# Recommended: create & connect a least-privilege GitHub App (one-click Manifest flow)
factory github-app setup --config factory.yml
# Install the App on your repository using the link printed above, then verify:
factory github-app status --config factory.yml

# (Alternative fallback: personal token via `export GITHUB_TOKEN="ghp_..."` or `gh auth login`)
export LOCAL_AI_API_KEY="optional"   # only needed if your local AI server requires a bearer key

# Initialize required status:* and priority:P0..P3 labels on the target repo
factory init-labels --config factory.yml

# Inspect the scheduled queue
factory status --config factory.yml

# Run the next highest-priority eligible issue (or a specific --issue N)
factory run --config factory.yml

# Run automated external UAT acceptance review on an open PR (defaults to Antigravity Neon High)
factory uat --config factory.yml --issue 42
factory uat --list-providers

# Or run continuously as a polling daemon (also picks up status:ready-for-uat when external_uat.enabled=true)
factory daemon --config factory.yml

# Inspect local SQLite audit trail & token/USD cost breakdown
factory audit --config factory.yml

# Launch the local Web UI dashboard (or add --demo to explore with zero API keys)
factory ui --config factory.yml
factory ui --demo
```

## Automated External UAT (Antigravity CLI + Extensible Providers)

Enable `external_uat.enabled: true` in `factory.yml` (or `uat.enabled: true` in a target repo's `.factory.yml`) to automate final PR acceptance:

- **Extensible CLI Provider Framework:** Ships with **Antigravity CLI (`agy`)** out of the box (smart default: **Gemini Neon** `gemini-4-neon` at **`high`** effort), plus a config-driven `command` provider for plugging in any local CLI tool and a Python `UATProviderRegistry` for custom integrations.
- **Convention or Config Repo Skills:** Target repositories define their UAT acceptance skill at `.agents/skills/factory-uat/SKILL.md` (auto-discovered by convention) or configure `uat.skill` in `.factory.yml`. See this repo's template [`.agents/skills/factory-uat/SKILL.md`](./.agents/skills/factory-uat/SKILL.md) and [`prompts/upstream/uat_skill_contract.md`](./prompts/upstream/uat_skill_contract.md).
- **Per-Issue Model & Effort Overrides:** Specify `uat: { provider, model, effort, skill }` inside `<!-- factory-meta ... -->` or via `uat-model:*` / `uat-effort:*` GitHub labels.
- **Deterministic Merge / Rework Contract:** On `approve`, SoftwareFactory posts the UAT report, merges the PR, and closes the issue (unblocking dependents). On `request_changes`, SoftwareFactory posts actionable findings and transitions the issue to `status:changes-requested` for autonomous rework.

## GitHub App Integration

SoftwareFactory prefers authenticating via a **private, self-owned GitHub App** created inside your own personal GitHub account or organization (`public: false` — never a shared, globally owned multi-tenant app). It automatically falls back to `GITHUB_TOKEN` / `gh auth token` when no App is configured, unless `github.auth_mode: "app"` is set:

- **Per-Account / Per-Org Isolation:** Each personal account or GitHub organization creates and owns its own private GitHub App (`--org my-org` for orgs, or omit for your personal account), keeping access management and repository permissions strictly scoped to that account or org.
- **Short-Lived Installation Tokens:** Mints RS256 App JWTs and auto-refreshes 1-hour installation access tokens per target repository for both REST API calls and `git clone`/`fetch`/`push` (passed transiently via `GIT_CONFIG_*` env headers so tokens are never written to `.git/config`).
- **Dedicated Bot Identity:** Commits, PRs, and comments are authored by `<app-slug>[bot]` (`<bot-id>+<app-slug>[bot]@users.noreply.github.com`), keeping bot activity cleanly separated from your personal GitHub account so you can review and approve SoftwareFactory PRs directly.
- **One-Click Manifest Setup (CLI & Web UI):** Run `factory github-app setup` (add `--org <org>` for an organization) or click the GitHub Auth badge in `factory ui` to register a private App with exact least-privilege permissions (`contents: write`, `issues: write`, `pull_requests: write`, `metadata: read`) and save credentials locally into `.factory-state/` (`0600`).
- **Environment & YAML Config:** You can also configure an existing private App via `github:` in `factory.yml` or `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY` / `GITHUB_APP_PRIVATE_KEY_PATH`, and optional `GITHUB_APP_INSTALLATION_ID`.
- **Optional Webhook Receiver (`POST /api/webhooks/github`):** Polling works out of the box with zero port forwarding. If you expose `factory ui` behind a tunnel/proxy and configure `GITHUB_WEBHOOK_SECRET`, verified (`X-Hub-Signature-256`) GitHub webhooks immediately refresh the UI board, wake the polling daemon, and (when `github.webhook_auto_run: true`) trigger idle runs.

### Setup & Server Wiring Guide

1. **Create your private GitHub App** (choose Option A or Option B):
   - **Option A — One-Click Manifest Flow (Web UI or CLI):**
     - Open `factory ui` in your browser → click the **`Token Auth` / `Connect GitHub App`** button in the top bar → enter a globally unique App Name (leave **GitHub Organization** blank for your personal account, or enter your org slug) → click **Create GitHub App on GitHub**. GitHub pre-fills least-privilege permissions, locks visibility to **Only on this account**, and redirects back to save `.factory-state/github_app.json` and `.factory-state/github-app.pem` (`0600`) automatically.
     - Or run via CLI on a machine with a browser: `factory github-app setup --config factory.yml` (add `--org <org>` for an org).
   - **Option B — Manual Creation on GitHub (for headless servers):**
     1. Open `https://github.com/settings/apps/new` (personal) or `https://github.com/organizations/<ORG>/settings/apps/new` (org).
     2. Set a unique **GitHub App name** (e.g. `my-software-factory`), **Homepage URL** (`https://github.com/zmad5306/SoftwareFactory`), and uncheck **Webhook → Active** (unless exposing `/api/webhooks/github`).
     3. Under **Repository permissions**, grant:
        - **Contents:** Read and write
        - **Issues:** Read and write
        - **Pull requests:** Read and write
        - **Metadata:** Read-only (auto-selected)
     4. Under **Where can this GitHub App be installed?**, select **Only on this account** and click **Create GitHub App**.
     5. Copy the numeric **App ID**, scroll to **Private keys**, and click **Generate a private key** (downloads a `.pem` file).

2. **Grant access to your target repository:**
   - Click **Install on Repos** in the Web UI modal (or go to your App's GitHub settings → **Install App** → **Install**).
   - Select **Only select repositories**, pick the repo(s) you want SoftwareFactory to work on, and click **Install**.
   - To add or revoke repos later, update that installation on GitHub—no keys or tokens need to be rotated.

3. **Wire the App into your server install:**
   - **If you used Option A:** Already wired automatically via `.factory-state/github_app.json` and `.factory-state/github-app.pem` (`0600`).
   - **If you used Option B**, configure via any of these three options:
     - **Web UI:** Click the GitHub Auth button → **Manual App Config** → enter **App ID** + paste the `.pem` key (or server `.pem` file path), leave **Installation ID** blank (auto-discovered per repo), and save.
     - **`factory.yml`:** Copy the `.pem` file to your server (`chmod 600 ~/.config/software-factory/app.pem`) and add:
       ```yaml
       github:
         auth_mode: "app"   # use "app" to disallow token fallback, or "auto"
         app_id: 123456
         private_key_path: "~/.config/software-factory/app.pem"
       ```
     - **Environment variables (systemd / Docker):**
       ```bash
       export GITHUB_APP_ID="123456"
       export GITHUB_APP_PRIVATE_KEY_PATH="/path/to/app.pem"
       # Or inline/base64 PEM via GITHUB_APP_PRIVATE_KEY
       ```

4. **Verify your server connection:**
   ```bash
   factory github-app status --config factory.yml
   ```
   Confirm **Active Mode** is `app`, **Owner (Account/Org)** matches your account/org, **Git Commit Author** shows `<app-slug>[bot]`, and **Target Repo** shows `Installed (id=...)`. You can also click **Verify** in the Web UI modal and check **Repositories → Add / Browse GitHub**.

## Web Dashboard (`factory ui`)

SoftwareFactory ships with a bundled local web dashboard (FastAPI + React/Vite SPA) served directly from the Python package:

- **GitHub App Manager:** Click the GitHub Auth badge in the top bar to create/connect a GitHub App via GitHub's Manifest flow, configure an existing App ID + `.pem` key, verify installation access, and inspect webhook settings.
- **Repository Switcher & Local Root Scanner:** Click the repository pill in the top bar to switch target repositories on the fly—either auto-discovered from a configurable local `repos_dir` (scanning 1–2 levels deep for GitHub checkouts) or browsed from your **GitHub App installations** (or personal token fallback). Selections persist in `.factory-state/ui_settings.json` without mutating `factory.yml`.
- **Queue & Pipeline Board:** Priority-ordered Kanban view showing `status:changes-requested` preemption, eligible `status:ready` queue order, issues waiting on dependencies, blockers/escalations, and open PRs ready for UAT.
- **Dependency & Blocker DAG:** Interactive pan/zoom dependency graph highlighting upstream blockers, unmet `depends_on` edges, and downstream issues unblocked by each task.
- **Live Pipeline Monitor:** Real-time Server-Sent Events (SSE) progress across all 6 roles, live intra-stage step/tool progress & heartbeat status, rework cycle tracking, live token/cost budget gauges, streaming logs, and Run Next / Run Issue / Polling Daemon controls.
- **Run History & Artifact Inspector:** Browse SQLite audit runs (scoped to the active repo or across all repos) with expandable per-role transcripts, deterministic QA command logs, specialist review findings, Internal UAT checklists, and syntax-colored unified diffs.

Try it immediately without a GitHub App, token, or local LLM:

```bash
factory ui --demo
```

To iterate on the frontend source in `ui/`:

```bash
cd ui && npm install && npm run build
```

## Android App (`android/`)

Use the full SoftwareFactory dashboard on Android phones and tablets via the native Kotlin WebView app in [`android/`](./android/README.md):

- **Server Manager & Live Health Check:** Connect to any LAN, Tailscale, emulator (`10.0.2.2:8420`), ADB-forwarded (`127.0.0.1:8420`), or HTTPS `factory ui` instance.
- **Native Polish:** Edge-to-edge layout synced with Light/Dark themes, touch pan/pinch on the Dependency DAG, gesture-safe pull-to-refresh, smart Back navigation, Chrome Custom Tabs for GitHub PR/issue links, and optional Keep Screen Awake mode.
- **Automated GitHub Releases:** Pushing changes in `android/` to `main` automatically runs Android unit tests, builds a signed release APK, and publishes it as a GitHub Release via [`.github/workflows/android-release.yml`](./.github/workflows/android-release.yml).

Expose the dashboard on your local network so your Android device can connect:

```bash
factory ui --host 0.0.0.0 --port 8420
# or demo mode with zero API keys:
factory ui --demo --host 0.0.0.0
```

## Sandbox End-to-End Verification (No API Key Required)

Run the disposable local git repository harness to watch the full 6-role LangGraph loop—including priority scheduling, dependency blocking, out-of-order detection, self-review rework, and autonomous merge conflict resolution—execute locally:

```bash
python scripts/run_sandbox_e2e.py
```

## Documentation & Prompts

- Full v1 engineering specification: [`ARCHITECTURE.md`](./ARCHITECTURE.md)
- Upstream Prompt Kit (issue planner & out-of-band UAT reviewer): [`prompts/upstream/README.md`](./prompts/upstream/README.md)
