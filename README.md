# VibeFab

An autonomous, GitHub-driven **8-phase software factory** (`Spec → Plan → Build → Test → Review → Accept → Publish → Merge`) built with **Python**, **LangGraph**, and **LiteLLM**.

Hand it structured GitHub Issues (planned by a frontier model or human), and VibeFab schedules work by priority and dependency order, specs and plans changes, builds and tests them in isolated git worktrees, runs fresh-context internal reviews and acceptance checks, publishes Pull Requests (`status:ready-for-merge`), and executes the final Merge gate—automatically reworking feedback and resolving merge conflicts without human intervention.

## Guiding Principle: Writing Software in English

Computing has climbed a steady ladder of abstraction:

`Machine code → Assembly → C → High-level languages → Natural language + Specs`

VibeFab is built around the premise that **English is the next source language—and a software factory is its compiler**.

Unlike traditional compilers, however, LLMs are probabilistic and natural language is inherently ambiguous. An individual AI agent is just a *worker*; **VibeFab is the deterministic assembly line and verification harness around those workers** that turns English intent into verified, shippable software:

- **Structured specs, Acceptance Criteria, and `AGENTS.md` invariants** act as the **syntax and type system**, removing ambiguity before code is written.
- **Deterministic checks** (`.vibefab.yml` builds, linters, tests, and security audits) act as **compiler errors**, forcing probabilistic generation to converge on a deterministic artifact.
- **Fresh-context Review, Accept, and Merge gates** act as **intent verification**, confirming the compiled code faithfully satisfies the original specification.

### Core Design Paradigm: Deterministic State Machine + Stateless Local Workers

VibeFab is built as a **durable state machine** around **stateless, narrow local-model workers** (see [`ARCHITECTURE.md` §1.2](./ARCHITECTURE.md#12-core-design-paradigm-deterministic-state-machine--stateless-local-workers)):

- **Never lose state — states are tracked as git commits:** Persisted Plans (no moving targets across retries) plus real git checkpoint commits (`wip(step-...)`, `wip(retry): ...`, `wip: checkpoint ...`) pushed to `origin/vibefab/issue-N-...` after every forward transition, squashed cleanly via `--force-with-lease` on `Publish`.
- **Roll back to a known-good commit when off the rails:** Every retry is scored deterministically (compile status + pass/fail test counts); regressions automatically `git reset --hard <last-good-commit>` (preserving build caches) instead of letting broken edits snowball.
- **Local models execute narrow transitions:** One focused `BuildStep` or compact **Targeted Verification Repair** prompt at a time, actively steered by reconnaissance caps, repeating post-edit Focus Guards, and loop/truncation recovery.
- **Frontier models sit at boundaries:** Complex upfront planning, rare unblocks, scoped child-PR Merge checks (`standard`), and final User Story Parent Acceptance (`deep`).

## Key Highlights

- **Clean Division of Responsibilities:**
  - **Intake / Refine (Optional):** Turn raw ideas, bugs, or audit findings into concise, human-recognizable GitHub Stories via **Quick Draft (1-Shot)** (deterministic grounding + 1 Frontier pass + deterministic checks) or optional **Guided Spec (Grill Me)** — or write normal GitHub issues directly yourself!
  - **Execution Pipeline:** **Frontier `Plan`** (when needed for larger cohesive stories) → **Multi-Step Fresh-Context Local `Build`** on a single branch → **Sandbox / Sidecar `Test`** → **Router Merge** → **Periodic Holistic Audit**.
- **Hybrid Local + Frontier Architecture:** Local AI server (`qwen4`, Ollama, vLLM, or any OpenAI-compatible endpoint via LiteLLM) executes 90% of the heavy lifting (`Spec → Plan → Multi-Step Build → Test → Review → Accept`) at `$0.00`, while a frontier CLI agent (**Antigravity CLI `agy`**, **Claude Code CLI `claude`**, **OpenAI Codex CLI `codex`**, or any custom CLI) handles targeted high-leverage touchpoints: **Backlog Intake**, **Frontier Plan / Rescoper**, **Fallback Unblock**, **Router Merge Gate**, and **Holistic System Audit**.
- **Fallback Unblock Before Human Escalation:** When local **Build** stalls or hits `fallback.trigger_after_build_retries` (default `3`), VibeFab hands the live worktree WIP and failure logs to the frontier CLI for **one** targeted unblock pass, re-verifies deterministically, and resumes directly into `Test → Review → Accept → Publish → Merge`—escalating to `status:needs-human` (with WIP checkpointed) only if the unblock pass also fails.
- **Test Gate Before Review + Conditional Specialists:** Runs deterministic `.vibefab.yml` build/lint/test checks (plus optional Docker sidecars) in the **Test** phase *before* invoking LLM reviewers (never wasting review tokens on broken builds), then runs **Code Review** plus conditional **Security Review** and **UX/UI Review** based on touched files, `protected_paths`, and Plan risk flags.
- **Local-Model Harness Resilience:** Built-in rolling tool-output compaction (triggers at 65% of `num_ctx` to preserve KV-cache hits while avoiding context exhaustion), empty/truncated thinking-turn recovery, low-effort JSON repair, read-only local dependency cache inspection (`~/.cargo/registry/src`, `~/.cargo/git/checkouts`, `$GOMODCACHE`), and POSIX process-group (`killpg`) timeout cleanup so hanging tests never leak lock-holding orphans.
- **GitHub Control Plane, Backlog Intake & Mobile Alerts:** Deterministic DAG & priority scheduler using GitHub Labels (`status:ready`, `status:in-progress`, `status:ready-for-merge`, `status:changes-requested`, `status:needs-rescope`, `status:blocked`, `status:needs-human`, `status:done`), streamlined 3-step **Intake** tab in `vibefab ui`, and human-needed notifications (Web UI, Android, `ntfy`, Pushover, Slack/Discord webhooks).

## How It Works

```mermaid
flowchart TD
    subgraph UP["1. Optional Backlog Intake (Human Issues or 2-Path Intake)"]
        REFINE["Backlog Intake (Quick Draft 1-Shot / Guided Spec Grill Me)"] --> ISSUES["Human-Sized GitHub Stories (status:ready, priority:P0..P3, depends_on)"]
    end

    subgraph FACTORY["2. Execution Pipeline (LangGraph + LiteLLM: Local AI Server)"]
        SCHED["Deterministic DAG Scheduler (changes-requested > merge > rescope > ready)"]
        WT["Isolated Git Worktree + Load .vibefab.yml & AGENTS.md (rework merges main + captures conflicts)"]

        SPEC["1. Spec (Scope Check & AC)"]
        P_PLAN["2. Plan (Local or Frontier Plan -> seam-aligned build_steps)"]
        BUILD["3. Multi-Step Fresh-Context Local Build (1 branch, checkpoint commits)"]
        TEST["4. Test (deterministic .vibefab.yml + sandbox/sidecars)"]
        REV["5. Review (Code always + Security on protected/auth + UX/UI on UI)"]
        ACC["6. Accept (verify every AC vs diff, reviews & test evidence)"]

        RETRY{"Progressing within budget?"}
        RESCOPE["Automated Rescoper (truly multi-feature/epic issues only)"]
        UNBLOCK["Fallback Unblock (Frontier 1x pass on live WIP + deterministic verify)"]
        BLK["Label status:blocked & move to next issue"]
        HUM["Checkpoint WIP + label status:needs-human + notify"]
        PUB["7. Publish (push branch, open/update PR & label status:ready-for-merge)"]

        SCHED --> WT
        WT -->|"New status:ready"| SPEC
        WT -->|"Rework status:changes-requested"| P_PLAN

        SPEC -->|"Missing prereq"| BLK
        SPEC -->|"Multi-epic oversized"| RESCOPE
        SPEC -->|"Proceed"| P_PLAN

        P_PLAN -->|"Out-of-order / missing code"| BLK
        P_PLAN -->|"Multi-epic / unsplit"| RESCOPE
        P_PLAN -->|"Plan ready"| BUILD

        BUILD -->|"Local checks pass"| TEST
        BUILD -->|"Local checks fail"| RETRY
        TEST -->|"Pass"| REV
        TEST -->|"Fail (skip LLM review)"| RETRY

        REV -->|"All Approve"| ACC
        REV -->|"Any Reject"| RETRY

        ACC -->|"Accept"| PUB
        ACC -->|"Reject"| RETRY

        RETRY -->|"Retry local Build"| BUILD
        RETRY -->|"Stalled / >= N Build retries (fallback.enabled)"| UNBLOCK
        RETRY -->|"Budget exhausted or fallback off"| HUM

        UNBLOCK -->|"Deterministic checks pass"| TEST
        UNBLOCK -->|"Still failing / error"| HUM
    end

    subgraph MERGE["3. Merge & Continuous Audit"]
        M_REV["8. Router Merge Gate (Local auto-merge or Frontier Merge)"]
        DONE["Merge PR -> Issue Closed (status:done, unblocks dependents)"]
        REWORK["Comment feedback + label status:changes-requested"]
        AUDIT["Periodic Holistic System Audit -> new Intake / GitHub Stories"]

        M_REV -->|"Approve"| DONE
        M_REV -->|"Request changes"| REWORK
        DONE -.->|"Periodic"| AUDIT
    end

    ISSUES --> SCHED
    RESCOPE -->|"Cohesive child stories (status:ready)"| SCHED
    PUB --> M_REV
    REWORK --> SCHED
```

## Quickstart

> **Setting up a new repository?** Follow the step-by-step **[Getting Started Guide (`GETTING_STARTED.md`)](./GETTING_STARTED.md)** for complete instructions on wiring GitHub, authoring/onboarding `AGENTS.md`, `.vibefab.yml`, and Phase Skills, and queuing your first human-sized GitHub Stories.

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

cp vibefab.example.yml vibefab.yml
# Edit vibefab.yml with your target_repo ("owner/repo") and local AI server URL/model

# Recommended: create & connect a least-privilege GitHub App (one-click Manifest flow)
vibefab github-app setup --config vibefab.yml
# Install the App on your repository using the link printed above, then verify:
vibefab github-app status --config vibefab.yml

# (Alternative fallback: personal token via `export GITHUB_TOKEN="ghp_..."` or `gh auth login`)
export LOCAL_AI_API_KEY="optional"   # only needed if your local AI server requires a bearer key

# Initialize required status:* and priority:P0..P3 labels on the target repo
vibefab init-labels --config vibefab.yml

# Inspect the scheduled queue
vibefab status --config vibefab.yml

# Run the next highest-priority eligible issue (or a specific --issue N)
vibefab run --config vibefab.yml

# Run the automated Merge gate on an open PR (defaults to Antigravity Neon High)
vibefab merge --config vibefab.yml --issue 42
vibefab merge --list-providers

# Decompose a genuinely multi-feature/epic issue into child stories (defaults to Antigravity Neon High)
vibefab rescope --config vibefab.yml --issue 11
vibefab rescope --config vibefab.yml --issue 11 --dry-run
vibefab rescope --list-providers

# Or run continuously as a polling daemon (also picks up status:ready-for-merge when merge.enabled=true)
vibefab daemon --config vibefab.yml

# Inspect local SQLite audit trail & token/USD cost breakdown
vibefab audit --config vibefab.yml

# Optional Backlog Intake CLI: turn raw ideas, bugs, or audit findings into human-sized Stories
vibefab refine context --config vibefab.yml
vibefab refine "Add OAuth2 PKCE login" --depth fast --config vibefab.yml   # Quick Draft (1-Shot)
vibefab refine "Design sync engine" --depth guided --config vibefab.yml    # Guided Spec (Grill Me + optional ADR)
vibefab refine list --config vibefab.yml                                   # list saved intake drafts
vibefab refine show <session-id> --markdown --config vibefab.yml           # inspect drafted stories or Markdown
vibefab refine edit <session-id> --story S1 --config vibefab.yml           # edit story JSON or --adr in $EDITOR
vibefab refine publish <session-id> --dry-run --config vibefab.yml         # preview GitHub mutations before publishing
vibefab refine publish <session-id> --config vibefab.yml                   # publish to GitHub (deterministic checks only)

# Launch the local Web UI dashboard (or add --demo to explore with zero API keys)
vibefab ui --config vibefab.yml
vibefab ui --demo
```

## Hybrid Local + Frontier Delegation (`agy`, `claude`, `codex` + Extensible CLI Providers)

VibeFab keeps everyday coding, testing, and internal review on your **local AI server** (`$0.00`), while letting you plug any first-class **frontier CLI agent** into targeted decision/recovery points in `vibefab.yml`:

| Provider | CLI Binary | Default Model | Highlights |
|---|---|---|---|
| `antigravity` *(default)* | `agy` | `gemini-4-neon` | Native `--resume`, `--json-schema`, `stream-json` telemetry, `.agents/skills/` |
| `claude` (`claude-code`) | `claude` | `opus` | Native `-p`, `--resume`, inline `--json-schema`, `stream-json --verbose`, `total_cost_usd` & cache token tracking, `CLAUDE.md` |
| `codex` (`codex-cli`) | `codex` | `default` *(CLI config)* | Native `codex exec` / `exec resume`, `--output-schema`, `-o`, `--json` JSONL telemetry, `-c model_reasoning_effort=...`, `--sandbox` |
| `command` | *(any CLI)* | `default` | Config-driven command template (`{prompt}`, `{schema_file}`, `{session_id}`, etc.) |

| Touchpoint | Config Key | When It Runs | What It Does |
|---|---|---|---|
| **Backlog Intake (Optional)** | `refinement:` | Interactive in `vibefab ui` (**Intake** tab) or `vibefab refine` | **Quick Draft (1-Shot)** (deterministic grounding + 1 Frontier call + deterministic checks) or optional **Guided Spec (Grill Me)** turning ideas, bugs, or audit findings into concise human-sized GitHub Stories. |
| **Frontier Plan & Rescoper** | `router:` / `rescope:` | Larger human stories (auto-routed to Frontier Plan) or genuinely multi-epic issues | Produces seam-aligned `build_steps` for Multi-Step Fresh-Context Local Build on 1 branch, or splits truly multi-feature epics into independent child stories. |
| **Fallback Unblock** | `fallback:` | Local Build fails `trigger_after_build_retries` (default `3`) consecutive retries or stalls on stagnation (capped at `max_attempts_per_issue: 1`) | Hands the live worktree WIP + exact error/review logs to the frontier CLI for one targeted unblock pass, then runs deterministic `.vibefab.yml` checks. If green, resumes straight into `Test → Review → Accept → Publish → Merge`; if still failing, escalates to `status:needs-human` with WIP checkpointed. |
| **Router Merge Gate** | `merge:` / `router:` | After Publish opens/updates a PR (`status:ready-for-merge`) | Auto-merges small low-risk PRs locally or runs the target repo's `.agents/skills/vibefab-merge/SKILL.md` Frontier audit. On `approve`, merges the PR (`status:done`); on `request_changes`, posts findings and sets `status:changes-requested`. |
| **Periodic Holistic Audit** | `system_audit:` | Scheduled / on-demand across live `main` | Scans the whole repository across architecture, parity, security, protocol, and test-hygiene lenses to surface system-level drift that PR-scoped reviews miss. |

### Switching Between `antigravity`, `claude`, and `codex`

Set `provider: "claude"` or `provider: "codex"` under any of `merge:`, `rescope:`, `fallback:`, or `refinement:` (or pass `--provider claude` / `--provider codex` on the CLI). When `model` is omitted, each provider automatically uses its own default (`gemini-4-neon`, `opus`, or Codex's configured default):

```yaml
merge:
  enabled: true
  provider: "claude"       # or "codex" or "antigravity"
  effort: "high"

fallback:
  enabled: true
  provider: "codex"
  effort: "high"
```

Run `vibefab merge --list-providers`, `vibefab rescope --list-providers`, or `vibefab refine --list-providers` to inspect installed CLI availability on your host.

### Headless Linux / `systemd` Setup for Antigravity CLI (`agy`)

When running `vibefab ui` or `vibefab daemon` as a headless `systemd --user` service on Linux (for example Ubuntu 24.04 without `gnome-keyring` / `org.freedesktop.secrets`):

1. **Authenticate once over SSH:** Run `agy login --no-browser` (or `agy login`) over SSH on the server. `agy` stores the OAuth token in its file-based token store (`~/.gemini/antigravity-cli/antigravity-oauth-token-unified`).
2. **Pass `SSH_CONNECTION` & `dangerously_skip_permissions` in `vibefab.yml`:**
   - Under `systemd --user`, `SSH_CONNECTION` is unset, so `agy` tries D-Bus `org.freedesktop.secrets` and times out after 60s unless `SSH_CONNECTION` is provided in `providers.antigravity.env`.
   - On Ubuntu 24.04 where `kernel.apparmor_restrict_unprivileged_userns = 1`, `agy --mode auto` falls back to `default` mode and denies Bash tool calls unless either `dangerously_skip_permissions: true` is set or an AppArmor profile granting `userns` is added for `agy`.

```yaml
# Example headless Linux provider block (reuse under merge:, rescope:, fallback:, refinement:)
providers:
  antigravity:
    binary: "agy"
    mode: "auto"
    sandbox: false
    dangerously_skip_permissions: true
    extra_args: []
    env:
      SSH_CONNECTION: "127.0.0.1 0 127.0.0.1 22"
```

Verify the server's `systemd` unit includes `~/.local/bin` (where `agy` lives) in `Environment=PATH=...` and run `vibefab merge --config vibefab.yml --list-providers` and `vibefab rescope --config vibefab.yml --list-providers` to confirm `antigravity` reports `available`.

For ready-to-install server `systemd` units (`vibefab-ui.service`, `ollama.service.d/override.conf`, and the weekly drain/upgrade/reboot maintenance timer), see [`deploy/systemd/README.md`](./deploy/systemd/README.md).

### Automated Merge Gate Details

Enable `merge.enabled: true` in `vibefab.yml` (or `merge.enabled: true` in a target repo's `.vibefab.yml`; legacy `external_uat:` / `uat:` keys remain supported):

- **Built-in & Extensible CLI Providers:** Ships with **Antigravity CLI (`agy`)**, **Claude Code CLI (`claude`)**, and **OpenAI Codex CLI (`codex`)** out of the box, plus a config-driven `command` provider for plugging in any other local CLI tool and a Python `UATProviderRegistry` for custom integrations.
- **Convention or Config Repo Skills:** Target repositories define their Merge gate skill at `.agents/skills/vibefab-merge/SKILL.md` (or legacy `.agents/skills/factory-merge/SKILL.md` / `.agents/skills/factory-uat/SKILL.md`, auto-discovered by convention) or configure `merge.skill` in `.vibefab.yml` (legacy `.factory.yml` also supported). See [`prompts/upstream/uat_skill_contract.md`](./prompts/upstream/uat_skill_contract.md).
- **Per-Issue Model & Effort Overrides:** Specify `merge: { provider, model, effort, skill }` inside `<!-- vibefab-meta ... -->` or via `merge-model:*` / `merge-effort:*` GitHub labels (legacy `uat-*` labels remain supported).

## GitHub App Integration

VibeFab prefers authenticating via a **private, self-owned GitHub App** created inside your own personal GitHub account or organization (`public: false` — never a shared, globally owned multi-tenant app). It automatically falls back to `GITHUB_TOKEN` / `gh auth token` when no App is configured, unless `github.auth_mode: "app"` is set:

- **Per-Account / Per-Org Isolation:** Each personal account or GitHub organization creates and owns its own private GitHub App (`--org my-org` for orgs, or omit for your personal account), keeping access management and repository permissions strictly scoped to that account or org.
- **Short-Lived Installation Tokens:** Mints RS256 App JWTs and auto-refreshes 1-hour installation access tokens per target repository for both REST API calls and `git clone`/`fetch`/`push` (passed transiently via `GIT_CONFIG_*` env headers so tokens are never written to `.git/config`).
- **Dedicated Bot Identity:** Commits, PRs, and comments are authored by `<app-slug>[bot]` (`<bot-id>+<app-slug>[bot]@users.noreply.github.com`), keeping bot activity cleanly separated from your personal GitHub account so you can review and approve VibeFab PRs directly.
- **One-Click Manifest Setup (CLI & Web UI):** Run `vibefab github-app setup` (add `--org <org>` for an organization) or click the GitHub Auth badge in `vibefab ui` to register a private App with exact least-privilege permissions (`contents: write`, `issues: write`, `pull_requests: write`, `metadata: read`) and save credentials locally into `.vibefab-state/` (`0600`).
- **Environment & YAML Config:** You can also configure an existing private App via `github:` in `vibefab.yml` or `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY` / `GITHUB_APP_PRIVATE_KEY_PATH`, and optional `GITHUB_APP_INSTALLATION_ID`.
- **Optional Webhook Receiver (`POST /api/webhooks/github`):** Polling works out of the box with zero port forwarding. If you expose `vibefab ui` behind a tunnel/proxy and configure `GITHUB_WEBHOOK_SECRET`, verified (`X-Hub-Signature-256`) GitHub webhooks immediately refresh the UI board, wake the polling daemon, and (when `github.webhook_auto_run: true`) trigger idle runs.

### Setup & Server Wiring Guide

1. **Create your private GitHub App** (choose Option A or Option B):
   - **Option A — One-Click Manifest Flow (Web UI or CLI):**
     - Open `vibefab ui` in your browser → click the **`Token Auth` / `Connect GitHub App`** button in the top bar → enter a globally unique App Name (leave **GitHub Organization** blank for your personal account, or enter your org slug) → click **Create GitHub App on GitHub**. GitHub pre-fills least-privilege permissions, locks visibility to **Only on this account**, and redirects back to save `.vibefab-state/github_app.json` and `.vibefab-state/github-app.pem` (`0600`) automatically.
     - Or run via CLI on a machine with a browser: `vibefab github-app setup --config vibefab.yml` (add `--org <org>` for an org).
   - **Option B — Manual Creation on GitHub (for headless servers):**
     1. Open `https://github.com/settings/apps/new` (personal) or `https://github.com/organizations/<ORG>/settings/apps/new` (org).
     2. Set a unique **GitHub App name** (e.g. `my-vibefab`), **Homepage URL** (`https://github.com/zmad5306/SoftwareFactory`), and uncheck **Webhook → Active** (unless exposing `/api/webhooks/github`).
     3. Under **Repository permissions**, grant:
        - **Contents:** Read and write
        - **Issues:** Read and write
        - **Pull requests:** Read and write
        - **Metadata:** Read-only (auto-selected)
     4. Under **Where can this GitHub App be installed?**, select **Only on this account** and click **Create GitHub App**.
     5. Copy the numeric **App ID**, scroll to **Private keys**, and click **Generate a private key** (downloads a `.pem` file).

2. **Grant access to your target repository:**
   - Click **Install on Repos** in the Web UI modal (or go to your App's GitHub settings → **Install App** → **Install**).
   - Select **Only select repositories**, pick the repo(s) you want VibeFab to work on, and click **Install**.
   - To add or revoke repos later, update that installation on GitHub—no keys or tokens need to be rotated.

3. **Wire the App into your server install:**
   - **If you used Option A:** Already wired automatically via `.vibefab-state/github_app.json` and `.vibefab-state/github-app.pem` (`0600`).
   - **If you used Option B**, configure via any of these three options:
     - **Web UI:** Click the GitHub Auth button → **Manual App Config** → enter **App ID** + paste the `.pem` key (or server `.pem` file path), leave **Installation ID** blank (auto-discovered per repo), and save.
     - **`vibefab.yml`:** Copy the `.pem` file to your server (`chmod 600 ~/.config/vibefab/app.pem`) and add:
       ```yaml
       github:
         auth_mode: "app"   # use "app" to disallow token fallback, or "auto"
         app_id: 123456
         private_key_path: "~/.config/vibefab/app.pem"
       ```
     - **Environment variables (systemd / Docker):**
       ```bash
       export GITHUB_APP_ID="123456"
       export GITHUB_APP_PRIVATE_KEY_PATH="/path/to/app.pem"
       # Or inline/base64 PEM via GITHUB_APP_PRIVATE_KEY
       ```

4. **Verify your server connection:**
   ```bash
   vibefab github-app status --config vibefab.yml
   ```
   Confirm **Active Mode** is `app`, **Owner (Account/Org)** matches your account/org, **Git Commit Author** shows `<app-slug>[bot]`, and **Target Repo** shows `Installed (id=...)`. You can also click **Verify** in the Web UI modal and check **Repositories → Add / Browse GitHub**.

## Web Dashboard (`vibefab ui`)

VibeFab ships with a bundled local web dashboard (FastAPI + React/Vite SPA) served directly from the Python package:

- **GitHub App Manager:** Click the GitHub Auth badge in the top bar to create/connect a GitHub App via GitHub's Manifest flow, configure an existing App ID + `.pem` key, verify installation access, and inspect webhook settings.
- **Repository Switcher & Local Root Scanner:** Click the repository pill in the top bar to switch target repositories on the fly—either auto-discovered from a configurable local `repos_dir` (scanning 1–2 levels deep for GitHub checkouts) or browsed from your **GitHub App installations** (or personal token fallback). Selections persist in `.vibefab-state/ui_settings.json` without mutating `vibefab.yml`.
- **Queue & Pipeline Board:** Priority-ordered Kanban view showing `status:changes-requested` preemption, eligible `status:ready` queue order, issues waiting on dependencies, blockers/escalations, and open PRs ready for UAT.
- **Dependency & Blocker DAG:** Interactive pan/zoom dependency graph highlighting upstream blockers, unmet `depends_on` edges, and downstream issues unblocked by each task.
- **Live Pipeline Monitor:** Real-time Server-Sent Events (SSE) progress across all 6 roles, live intra-stage step/tool progress & heartbeat status, rework cycle tracking, live token/cost budget gauges, streaming logs, and Run Next / Run Issue / Polling Daemon controls.
- **Run History & Artifact Inspector:** Browse SQLite audit runs (scoped to the active repo or across all repos) with expandable per-role transcripts, deterministic QA command logs, specialist review findings, Internal UAT checklists, and syntax-colored unified diffs.

Try it immediately without a GitHub App, token, or local LLM:

```bash
vibefab ui --demo
```

To iterate on the frontend source in `ui/`:

```bash
cd ui && npm install && npm run build
```

## Android App (`android/`)

Use the full VibeFab dashboard on Android phones and tablets via the native Kotlin WebView app in [`android/`](./android/README.md):

- **Server Manager & Live Health Check:** Connect to any LAN, Tailscale, emulator (`10.0.2.2:8420`), ADB-forwarded (`127.0.0.1:8420`), or HTTPS `vibefab ui` instance.
- **Native Polish:** Edge-to-edge layout synced with Light/Dark themes, touch pan/pinch on the Dependency DAG, gesture-safe pull-to-refresh, smart Back navigation, Chrome Custom Tabs for GitHub PR/issue links, and optional Keep Screen Awake mode.
- **Automated GitHub Releases:** Pushing changes in `android/` to `main` automatically runs Android unit tests, builds a signed release APK, and publishes it as a GitHub Release via [`.github/workflows/android-release.yml`](./.github/workflows/android-release.yml).

Expose the dashboard on your local network so your Android device can connect:

```bash
vibefab ui --host 0.0.0.0 --port 8420
# or demo mode with zero API keys:
vibefab ui --demo --host 0.0.0.0
```

## Headless USB LCD HUD — Thermalright Trofeo Vision 9.16" (Ubuntu Server)

Mount a **Thermalright Trofeo Vision 9.16" USB LCD** (`0416:5408` / `0416:5409`, native `1920×462` LY bulk protocol) on your Ubuntu Server chassis to run a live **SoftwareFactory Jumbotron HUD** with **zero desktop environment** (no X11, Wayland, Qt, or browser required).

By default, **`jumbotron` mode** cycles smoothly every 12 seconds through dedicated ultrawide views (with a live header slide pager and progress bar), or you can pin any single view (`cockpit`, `pipeline`, `queue`, `thermals`, `compact`):

```bash
# 1. Install system USB library & crisp server fonts (Ubuntu Server)
sudo apt-get update && sudo apt-get install -y libusb-1.0-0 fonts-dejavu-core

# 2. Install VibeFab with optional HUD dependencies (Pillow + PyUSB)
pip install -e ".[hud]"

# 3. Install udev rules (non-root USB access) and optional systemd boot service
sudo vibefab hud setup-linux --install --systemd
# Unplug and replug the Trofeo Vision USB cable, then verify handshake:
vibefab hud probe

# 4a. Run embedded inside `vibefab ui` (also exposes /api/hud/preview.png and POST /api/hud/view):
vibefab ui --host 0.0.0.0 --no-open --hud

# 4b. Or run standalone (or via systemd) polling a running `vibefab ui` instance:
vibefab hud run --api-url http://127.0.0.1:8420
# Customize jumbotron rotation or pin a single view:
#   --views cockpit,pipeline,queue,thermals,compact --cycle-seconds 10
#   --layout thermals --rotate 180 --brightness 0.85

# Render a preview image of any slide without plugging in the screen:
vibefab hud preview --demo --layout jumbotron --out hud-preview.png
```

## Sandbox End-to-End Verification (No API Key Required)

Run the disposable local git repository harness to watch the full 6-role LangGraph loop—including priority scheduling, dependency blocking, out-of-order detection, self-review rework, and autonomous merge conflict resolution—execute locally:

```bash
python scripts/run_sandbox_e2e.py
```

## Documentation & Prompts

- New repository onboarding, skills, `AGENTS.md`, `.vibefab.yml`, and backlog setup: [`GETTING_STARTED.md`](./GETTING_STARTED.md)
- Headless Linux server `systemd` services & weekly maintenance: [`deploy/systemd/README.md`](./deploy/systemd/README.md)
- Full v1 engineering specification: [`ARCHITECTURE.md`](./ARCHITECTURE.md)
- Upstream Prompt Kit (issue planner & out-of-band UAT reviewer): [`prompts/upstream/README.md`](./prompts/upstream/README.md)
