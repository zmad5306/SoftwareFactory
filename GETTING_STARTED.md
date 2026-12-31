# Getting Started with VibeFab

This guide walks through **everything** required to connect a new or existing GitHub repository to **VibeFab**, configure its repository contract (`AGENTS.md`, `.vibefab.yml`, and Phase Skills), prepare a Definition-of-Ready (DoR) backlog, and run your first autonomous end-to-end issue.

---

## End-to-End Setup Checklist

| Stage | What You Set Up | Where It Lives |
|---|---|---|
| **1. Host & CLI** | Install VibeFab (Python 3.12+), start your local AI server, and optionally verify a frontier CLI (`agy`, `claude`, or `codex`) | Your VibeFab host |
| **2. VibeFab Config & GitHub** | Create `vibefab.yml`, connect a private GitHub App (installed on your target repo), and initialize `status:*` / `priority:*` labels | VibeFab host + GitHub repo settings |
| **3. Repo Contract & Skills** | Commit `AGENTS.md`, `.vibefab.yml`, required `.agents/skills/vibefab-<phase>/SKILL.md` phase skills, and optional refinement/rescope overlays | Inside your target repository |
| **4. Backlog Preparation** | Refine ideas or raw issues into atomic, DAG-ordered, 10-point DoR-verified GitHub Issues (`status:ready`) | Target repository GitHub Issues |
| **5. Preflight & Launch** | Validate skills, sandbox, and queue order, run one issue end-to-end, then start `vibefab daemon` / `vibefab ui` | Your VibeFab host |

---

## 1. Prerequisites & Installing VibeFab

### Requirements

- **Python 3.12+**, **`git`**, and network access to GitHub.
- **Local AI server** exposing an OpenAI-compatible `/v1` endpoint (e.g., Ollama, vLLM, llama.cpp, or `qwen4`) for the core local loop (`Spec → Plan → Build → Test → Review → Accept`).
- **Frontier CLI agent** *(recommended)* — install and authenticate at least one for **Repo Onboarding**, **Refinement Studio**, **Automated Rescoper**, **Fallback Unblock**, and the **Automated Merge Gate**:
  - **Antigravity CLI (`agy`)** *(default)*
  - **Claude Code CLI (`claude`)**
  - **OpenAI Codex CLI (`codex`)**
  - Or any custom CLI via the `command` provider.
- **Docker or Podman** *(optional)* — only needed if you want containerized test sandboxes or headless Playwright / Xvfb UI verification.

### Install VibeFab

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

Verify the CLI and any installed frontier providers:

```bash
vibefab --help
vibefab refine --list-providers
vibefab merge --list-providers
```

---

## 2. Configure VibeFab & Connect Your GitHub Repo

### 2.1 Create `vibefab.yml`

Copy the annotated template and point it at your target repository and local AI server:

```bash
cp vibefab.example.yml vibefab.yml
```

Minimal fields to edit in `vibefab.yml`:

```yaml
target_repo: "owner/your-repo"
default_branch: "main"
state_dir: ".vibefab-state"

# Optional: root folder scanned by `vibefab ui` for switching between local repos
repos_dir: "~/repos"

active_profile: "local"
profiles:
  local:
    default:
      model: "openai/your-local-model"
      api_base: "http://localhost:11434/v1"
      api_key_env: "LOCAL_AI_API_KEY"

# Recommended frontier touchpoints (provider: antigravity | claude | codex | command)
skills:
  gate_mode: "auto_onboard"   # auto_onboard | warn | strict
  onboard_provider: "antigravity"
  auto_onboard_open_pr: true

refinement:
  enabled: true
  provider: "antigravity"

rescope:
  enabled: true
  provider: "antigravity"
  plan_max_files: 8           # Auto-split oversized plans before Build burns tokens

fallback:
  enabled: true
  provider: "antigravity"
  trigger_after_build_retries: 3

merge:
  enabled: true               # Set false (or auto_merge: false) while testing a new repo
  provider: "antigravity"
  auto_merge: false           # Flip to true once you trust the Merge gate skill
```

> **Switching frontier providers:** Set `provider: "claude"` or `provider: "codex"` (and omit `model:` to use each provider's default: `gemini-4-neon` for `antigravity`, `opus` for `claude`, or Codex's configured default).
>
> **Headless Linux (`systemd --user`) with `agy`:** See the [Headless Linux / `systemd` Setup for Antigravity CLI](./README.md#headless-linux--systemd-setup-for-antigravity-cli-agy) section in `README.md` for `SSH_CONNECTION` and `dangerously_skip_permissions: true`.

### 2.2 Connect GitHub Authentication (Private GitHub App Recommended)

VibeFab strongly prefers a **private, self-owned GitHub App** so commits, PRs, and reviews are authored by `<app-slug>[bot]` (allowing you to review/approve VibeFab PRs from your personal account) with short-lived installation tokens:

```bash
# Personal account (add `--org my-org` for a GitHub organization)
vibefab github-app setup --config vibefab.yml
```

1. Complete the browser prompt to register your private App with least-privilege permissions (`contents: write`, `issues: write`, `pull_requests: write`, `metadata: read`).
2. Follow the printed **Install App** URL and grant access to **`owner/your-repo`** (under *Only select repositories*).
3. Verify the connection:

```bash
vibefab github-app status --config vibefab.yml
```

Confirm **Active Mode** is `app` and **Target Repo (`owner/your-repo`)** reports `Installed (id=...)`.

> **Alternative:** You can also connect the GitHub App from the Web UI (`vibefab ui --config vibefab.yml` → click the GitHub Auth badge in the top bar), or fall back to a personal token via `export GITHUB_TOKEN="ghp_..."` / `gh auth login`.
>
> **Adding more repos later:** You do not need a new GitHub App. Install your existing App on the new repository in GitHub settings, then switch `target_repo` in `vibefab.yml` or select the new repo in the `vibefab ui` top-bar repository switcher.

### 2.3 Initialize Required GitHub Labels

Create all VibeFab queue and priority labels on the target repository:

```bash
vibefab init-labels --config vibefab.yml
```

This creates 12 labels if they do not already exist:

| Category | Labels Created | Purpose |
|---|---|---|
| **Queue Status** | `status:ready`, `status:in-progress`, `status:ready-for-merge`, `status:changes-requested`, `status:blocked`, `status:needs-rescope`, `status:needs-human`, `status:done` | Drives the deterministic DAG scheduler and pipeline state machine |
| **Priority** | `priority:P0`, `priority:P1`, `priority:P2`, `priority:P3` | Scheduling priority (`P0` highest, default `P2` if omitted) |

*(Refinement Studio also automatically creates `epic`, `story`, `status:backlog`, and any custom `area:*` / `platform:*` labels defined in your repo's `.vibefab.yml` when publishing.)*

---

## 3. Target Repository Layout (Everything That Lives in Your Repo)

VibeFab compiles English specs into verified PRs by combining your repository's standing rules, deterministic verification contract, and phase-specific skills. A fully configured repository contains:

```text
your-repo/
├── AGENTS.md                                       # Standing rules, architecture map, conventions (max 6,000 chars loaded)
├── ARCHITECTURE.md                                 # Recommended for greenfield / multi-module repos
├── .vibefab.yml                                    # Deterministic commands, protected paths, sandbox, merge & refinement policy
├── .factory/
│   └── Dockerfile.sandbox                          # Optional custom sandbox Dockerfile (only if containerized custom toolchain needed)
└── .agents/
    └── skills/
        ├── vibefab-spec/SKILL.md                   # Core (required) — scope & AC standards
        ├── vibefab-plan/SKILL.md                   # Core (required) — architecture, risk tags & build_brief rules
        ├── vibefab-build/SKILL.md                  # Core (required) — compact micro-skill (<= 2,500 chars)
        ├── vibefab-test/SKILL.md                   # Core (required) — deterministic verification & edge-case bar
        ├── vibefab-code-review/SKILL.md            # Core (required) — engineering quality & diff minimality
        ├── vibefab-accept/SKILL.md                 # Core (required) — pre-PR acceptance evidence standards
        ├── vibefab-security-review/SKILL.md        # Conditional — required when `protected_paths` is non-empty
        ├── vibefab-ux-ui-review/SKILL.md           # Conditional — required when UI/desktop surfaces are detected
        ├── vibefab-merge/SKILL.md                  # Conditional — required when `merge.enabled` is true
        ├── vibefab-refinement/                       # Optional — repo-specific Refinement Studio policy overlay
        │   ├── SKILL.md
        │   └── references/
        │       └── learned-invariants.md           # Auto-updated when you promote harvested lessons (Stage 7)
        └── vibefab-issue-planner/SKILL.md          # Optional — repo-specific automated rescope / split rules
```

> **Legacy filename compatibility:** `.factory.yml` is accepted as a fallback for `.vibefab.yml`, `CLAUDE.md` (and `GEMINI.md` in Refinement Studio) as fallbacks for `AGENTS.md`, and `.agents/skills/factory-<phase>/SKILL.md` as fallbacks for `.agents/skills/vibefab-<phase>/SKILL.md`. For new repositories, prefer the canonical `AGENTS.md`, `.vibefab.yml`, and `.agents/skills/vibefab-*/SKILL.md` paths.

---

## 4. Fastest Path: Automated Repo Onboarding (`AGENTS.md` + All Phase Skills)

You do **not** have to hand-write all phase skills from scratch. VibeFab ships with a built-in **Repo Onboarding** workflow (CLI and Web UI) that inspects your repository, optionally runs a short **Grill Me** interview (ideal for greenfield repos or capturing non-obvious invariants), and generates `AGENTS.md` (if missing) plus every required `contract_version: "1.0"` phase skill.

### Option A — Interactive CLI Onboarding (Recommended)

First, inspect what your repo is missing:

```bash
vibefab skills check --config vibefab.yml --repo-path /path/to/your-repo
```

Then run interactive Grill Me + Frontier onboarding:

```bash
# Write AGENTS.md + required phase skills directly into your local checkout:
vibefab skills onboard \
  --config vibefab.yml \
  --repo-path /path/to/your-repo \
  --interactive

# Or have VibeFab push a branch (`vibefab/onboard-phase-skills`) and open a PR automatically:
vibefab skills onboard \
  --config vibefab.yml \
  --repo-path /path/to/your-repo \
  --interactive \
  --open-pr
```

Useful flags for `vibefab skills onboard`:
- `--provider claude` / `--provider codex` / `--provider antigravity` — choose which frontier CLI authors the skills.
- `--dry-run` — preview generated files and character counts without writing anything.
- `--no-frontier` — generate deterministic offline starter templates (no frontier CLI required).
- `--phase plan --phase build` — regenerate only specific phase skills.
- `--force` — regenerate skills that already exist and pass validation.
- `--include-agents-md` / `--no-agents-md` — explicitly control `AGENTS.md` generation.

### Option B — Web UI Onboarding Wizard (`vibefab ui`)

1. Start the dashboard:
   ```bash
   vibefab ui --config vibefab.yml
   ```
2. Select your repository in the top-bar repository switcher.
3. Click the **`Onboard (...)` / `Repo Skills`** button in the top bar to open **Repository Onboarding & Phase Skills**.
4. Review **`1. Check Skills`** (shows stack detection, `AGENTS.md` status, UI/security surface detection, and missing/invalid skills).
5. Choose either **Grill Me Interview** (recommended for new repos) or **Quick Onboard with Frontier**, preview the generated files with **Preview Skills**, and click **Generate & Open PR** (or **Generate & Save Skills**).

### Option C — Runtime Skill Gate Modes (`skills.gate_mode`)

In `vibefab.yml`, `skills.gate_mode` controls what happens if VibeFab picks up an issue on a repo that still has missing/invalid phase skills:

| `skills.gate_mode` | Runtime Behavior |
|---|---|
| `auto_onboard` *(recommended in `vibefab.example.yml`)* | Generates missing skills (and `AGENTS.md` if absent) in memory for the current run, and—when `auto_onboard_open_pr: true`—opens a PR on `vibefab/onboard-phase-skills` to commit them permanently. |
| `warn` *(schema default)* | Logs a warning and falls back to VibeFab's built-in generic phase prompts. |
| `strict` | Fails closed (`SkillGateError`) before starting the pipeline until every required phase skill passes `vibefab skills check`. |

---

## 5. Authoring & Customizing Each Repo File (Reference)

Whether you generated files via `vibefab skills onboard` or are authoring them by hand, review and tailor each file below so your repository's rules are crisp and unambiguous.

### 5.1 `AGENTS.md` (Standing Repository Instructions)

VibeFab automatically injects `AGENTS.md` (or `CLAUDE.md` fallback) into pipeline roles and Refinement Studio (which also reads `GEMINI.md` and `.agents/rules/*.md`).

> **Keep it concise:** Pipeline roles load up to **6,000 characters** of `AGENTS.md`. Put high-signal, always-true rules here, and put phase-specific checklists in `.agents/skills/vibefab-<phase>/SKILL.md`.

Recommended structure for `AGENTS.md`:

```markdown
# Agent Guidelines for <Your Repo>

## Architecture & Directory Map
- `src/api/` — HTTP handlers and route wiring
- `src/domain/` — Core business logic (must have zero I/O dependencies)
- `src/db/` — Database schema & sequential migrations (`migrations/NNNN_*.sql`)
- `ui/` — React/Vite frontend

## Mandatory Verification Commands
- Lint: `ruff check .`
- Typecheck: `mypy src/`
- Tests: `pytest -q`
- Frontend: `cd ui && npm run lint && npm run build`

## Standing Invariants
- Keep diffs minimal, issue-scoped, and fail-closed.
- Never log raw credentials, tokens, or secrets; redact sensitive fields in debug output.
- Zero external HTTP calls inside database transactions.

## Frozen Boundaries (Do Not Modify Unless Explicitly Authorized by the Issue)
- `.github/workflows/**`
- `pyproject.toml` / dependency lockfiles
- Auth middleware and migration runner infrastructure
```

### 5.2 `.vibefab.yml` (Repository Contract)

If `.vibefab.yml` is omitted, VibeFab auto-detects basic commands for **Python** (`pyproject.toml` / `pytest.ini`), **Node/TS** (`package.json`), **Rust** (`Cargo.toml`), or **Go** (`go.mod`). Committing an explicit `.vibefab.yml` gives you full control over verification commands, protected paths, conditional skills, isolated sandboxes, Merge gate defaults, and Refinement Studio policy.

Deterministic verification steps always execute in the order **`lint → typecheck → test → build`** (skipping any blank command).

```yaml
# .vibefab.yml — VibeFab repository contract
stack: python   # python | node | rust | go | generic

commands:
  install: ""                       # Optional setup command
  lint: "ruff check ."
  typecheck: "mypy src/"
  test: "pytest -q"
  build: ""                         # Optional build step (e.g. "npm run build" or "cargo build")

timeouts:
  command_seconds: 180

# Touching any glob here automatically triggers Security Review + Merge security focus.
# (If omitted, VibeFab defaults to workflows, auth, security, migrations, billing, payments, deploy, Dockerfiles.)
protected_paths:
  - ".github/workflows/**"
  - "src/auth/**"
  - "src/migrations/**"
  - "pyproject.toml"

# Optional: override phase skill locations or disable conditional phases (e.g. backend-only repos)
skills:
  phases:
    # ux_ui_review: "disabled"      # Disable if your repo has no UI/desktop surfaces
    # security_review: "disabled"   # Disable only for non-security toy repos
    # plan: ".agents/skills/my-custom-plan/SKILL.md"

# Optional: per-repo Automated Merge Gate defaults
merge:
  enabled: true
  skill: "vibefab-merge"            # Auto-discovered from .agents/skills/vibefab-merge/SKILL.md
  provider: "antigravity"           # antigravity | claude | codex | command
  model: "gemini-4-neon"
  effort: "high"
  auto_merge: true
  merge_method: "squash"            # squash | merge | rebase
  timeout_seconds: 900

# Optional: Refinement Studio policy (read automatically by `vibefab refine` and Web UI Refinement Studio)
refinement:
  skill: "vibefab-refinement"
  adr_dir: "docs/adr"
  adr_triggers:
    min_subsystems: 3
    keywords:
      - "authentication"
      - "schema migration"
      - "wire protocol"
      - "trust boundary"
  layer_order:                      # Preferred foundation-to-surface dependency ordering
    - "src/domain/**"
    - "src/db/**"
    - "src/api/**"
    - "ui/**"
    - ".github/workflows/**"
  collision_hotspots:               # Tracked by Refinement Studio's Collision Radar against open PRs
    - path: "src/db/migrations/**"
      kind: "sequential_migration"  # sequential_migration | central_router | schema_contract | shared_state | other
      pattern: "^(\\d{4})_.*\\.sql$"
      note: "Contiguous 4-digit migration numbering"
    - path: "src/api/router.py"
      kind: "central_router"
  frozen_boundaries:
    - ".github/workflows/**"
    - "pyproject.toml"
  label_taxonomy:
    types: ["epic", "story"]
    areas: ["area:api", "area:db", "area:auth", "area:ui", "area:ci"]
    platforms: []
    phases: ["phase-1", "phase-2"]
  standing_invariants:
    - "All new endpoints require unit tests covering 2xx, 400, and 401/403 responses."
    - "Zero network I/O inside DB transactions."

# Optional: Verification hygiene & slow-test guardrails (overrides `guardrails:` in vibefab.yml)
# max_single_test_seconds: 15.0     # Flag individual tests slower than N seconds (0 disables)
# strict_verification_hygiene: false # true fails local checks & Test on silent skips or slow tests
# fail_on_silent_skip_patterns:
#   - "valgrind not found"
#   - "skipping.*missing"
#   - "command not found.*skip"
#   - "SKIPPED \\(missing tool\\)"

# Optional: Isolated Testing Sandbox (bounded by server ceilings in `vibefab.yml`)
# sandbox:
#   backend: "docker"               # worktree | docker | podman
#   image: "python"                 # Preset aliases: playwright | rust-desktop | node | python | or any image tag
#   # dockerfile: ".factory/Dockerfile.sandbox"  # Requires `sandbox.allow_custom_dockerfile: true` in vibefab.yml
#   network: "bridge"               # bridge | none (when `services` is set, VibeFab uses a per-run `--internal` bridge with zero outbound internet)
#   xvfb: false                     # Set true for headless desktop/GUI tests
#   cpus: 2
#   memory: "4g"
#   pids_limit: 512
#   mount_caches: ["pip"]           # Opt-in named volumes: cargo | npm | pip
#   # Ephemeral protocol-conformance sidecar containers (eliminates self-authored mock-echo bugs):
#   services:
#     postgres:
#       image: "postgres:16-alpine"
#       env:
#         POSTGRES_USER: "postgres"
#         POSTGRES_PASSWORD: "test"
#         POSTGRES_DB: "test"
#       ports: [5432]
#       healthcheck_cmd: ["pg_isready", "-U", "postgres", "-d", "test"]
#       startup_timeout_seconds: 30
#       expose_env:
#         DATABASE_URL: "postgres://postgres:test@postgres:5432/test"
#     minio:
#       image: "minio/minio:latest"
#       cmd: ["server", "/data", "--address", ":9000"]
#       env:
#         MINIO_ROOT_USER: "minioadmin"
#         MINIO_ROOT_PASSWORD: "minioadmin"
#       ports: [9000]
#       startup_timeout_seconds: 30
#       expose_env:
#         S3_ENDPOINT: "http://minio:9000"
#         AWS_ACCESS_KEY_ID: "minioadmin"
#         AWS_SECRET_ACCESS_KEY: "minioadmin"
#     webdav:
#       image: "bytemark/webdav:latest"
#       env:
#         AUTH_TYPE: "Basic"
#         USERNAME: "davuser"
#         PASSWORD: "davpassword"
#       ports: [80]
#       startup_timeout_seconds: 20
#       expose_env:
#         WEBDAV_ENDPOINT: "http://webdav:80"
#   ui_verification:
#     enabled: false
#     mode: "web"                   # web | desktop
#     trigger: "ui_changes"         # ui_changes | always
#     start_command: "npm run preview -- --host 127.0.0.1 --port 4173"
#     url: "http://127.0.0.1:4173"
#     routes: ["/", "/settings"]
#     test_command: "npx playwright test"
#     fail_on_console_error: true
#     fail_on_page_error: true
#     capture_screenshots: true
```

### 5.3 Phase Skills (`contract_version: "1.0"`)

Every phase skill is a Markdown file with YAML frontmatter declaring `vibefab_phase` and `contract_version: "1.0"`. Run `vibefab skills contract` at any time to inspect the full contract table:

| Phase | Requirement | Default Path | Mode | Max Chars | Expected Sections |
|---|---|---|---|---:|---|
| `spec` | **Core** *(required)* | `.agents/skills/vibefab-spec/SKILL.md` | read-only | `4,000` | Scope Boundaries, Acceptance Criteria Standards, Blockers |
| `plan` | **Core** *(required)* | `.agents/skills/vibefab-plan/SKILL.md` | read-only | `5,000` | Architecture & Boundaries, Risk Surface Tagging, Compiling the Build Brief |
| `build` | **Core** *(required)* | `.agents/skills/vibefab-build/SKILL.md` | write/exec | `2,500` | Fast Iteration Loop, Pre-Handoff Verification, Implementation Guardrails |
| `test` | **Core** *(required)* | `.agents/skills/vibefab-test/SKILL.md` | write/exec | `4,000` | Verification Commands, Coverage & Edge-Case Bar |
| `code_review` | **Core** *(required)* | `.agents/skills/vibefab-code-review/SKILL.md` | read-only | `4,000` | Code Quality Checklist, Automatic Rejection Criteria |
| `accept` | **Core** *(required)* | `.agents/skills/vibefab-accept/SKILL.md` | read-only | `4,000` | Acceptance Checklist, Evidence Standards |
| `security_review` | **Conditional** *(required when `protected_paths` is non-empty)* | `.agents/skills/vibefab-security-review/SKILL.md` | read-only | `4,500` | Security Invariants, Protected Path Checks |
| `ux_ui_review` | **Conditional** *(required when UI/desktop files or `ui_verification` detected)* | `.agents/skills/vibefab-ux-ui-review/SKILL.md` | read-only | `4,000` | UX & Copy Rules, Layout & Accessibility Checks |
| `merge` | **Conditional** *(required when `merge.enabled: true`)* | `.agents/skills/vibefab-merge/SKILL.md` | read-only | `12,000` | Verification Gates, Final Audit Checklist, Verdict Rules |

**Important design notes:**
- **Keep `vibefab-build` compact (`<= 2,500` chars):** `vibefab-build` is intentionally a micro-skill for fixed build mechanics only (fast inner-loop commands, pre-handoff verification, test harness idioms). Issue-specific implementation guidance is synthesized dynamically by **Plan** into `build_brief`.
- **Frontmatter format:** Every phase skill must start with valid YAML frontmatter:

```markdown
---
name: vibefab-plan
description: Repository Plan phase skill defining module boundaries, risk tagging, and build_brief rules.
vibefab_phase: plan
contract_version: "1.0"
---

# <Your Repo> — Plan Phase Skill

## Architecture & Boundaries
- Keep domain logic in `src/domain/` free of HTTP or database imports.
- Never plan edits to `.github/workflows/**` or `pyproject.toml` unless authorized by the issue.

## Risk Surface Tagging
- Tag `security` whenever touching `src/auth/**`, `src/migrations/**`, or any `protected_paths`.
- Tag `ui` whenever modifying `ui/**`.

## Compiling the Build Brief
Always populate `build_brief` with 3-6 concise, issue-specific directives:
- Exact targeted test command for fast inner-loop iteration (e.g. `pytest tests/test_auth.py -q`).
- Existing helpers, fixtures, or error types to reuse in the touched module.
- Only the invariants relevant to the files being modified.
```

- **Merge gate skill (`vibefab-merge`):** Include `vibefab_role: merge` alongside `vibefab_phase: merge` and ensure your Merge skill instructs the frontier reviewer to return the structured `approve` / `request_changes` JSON verdict described in [`prompts/upstream/uat_skill_contract.md`](./prompts/upstream/uat_skill_contract.md).

Validate all skills after editing:

```bash
vibefab skills check --config vibefab.yml --repo-path /path/to/your-repo
```

### 5.4 Optional Refinement Overlay & Issue Planner Skills

In addition to the pipeline phase skills, you can add two optional upstream skills inside your repo:

1. **Refinement Policy Overlay (`.agents/skills/vibefab-refinement/SKILL.md`):**
   Encodes repo-specific slicing rules, migration/router collision checks, and domain invariants used by **Refinement Studio**. Scaffold it automatically from your repo context:

   ```bash
   # Write directly into your local checkout:
   vibefab refine scaffold-overlay --write --config vibefab.yml --repo-path /path/to/your-repo

   # Or open a PR directly on GitHub:
   vibefab refine scaffold-overlay --open-pr --config vibefab.yml
   ```

   When you harvest and promote lessons later (`vibefab refine lessons promote`), VibeFab appends them to `.agents/skills/vibefab-refinement/references/learned-invariants.md`, which is automatically loaded into every future refinement session.

2. **Issue Planner / Rescope Skill (`.agents/skills/vibefab-issue-planner/SKILL.md`):**
   Auto-discovered by `vibefab rescope` when splitting oversized issues. Copy and tailor [`.agents/skills/vibefab-issue-planner/SKILL.md`](./.agents/skills/vibefab-issue-planner/SKILL.md) if your repo has specialized sizing rules (for example, crate/service boundaries or FFI isolation).

---

## 6. Getting Your Backlog Ready

VibeFab's scheduler only picks up open GitHub Issues labeled **`status:ready`** (or **`status:changes-requested`**, which preempts new work) whose `depends_on` prerequisites are already closed.

There are two ways to build a VibeFab-ready backlog:

### Method 1 (Recommended): VibeFab Refinement Studio (`vibefab refine` or `vibefab ui`)

Refinement Studio turns raw product ideas, design docs, bug reports, security findings, or rough existing issues into repo-grounded, **10-point DoR-verified** GitHub Epics and atomic Stories—complete with `depends_on` DAG links, labels, sub-issue links, and optional Design-Only ADR PRs.

#### Check that Refinement Studio sees your repo context

```bash
vibefab refine context --config vibefab.yml --repo-path /path/to/your-repo
```

Confirm it discovers your `AGENTS.md`, `.vibefab.yml`, verification commands, frozen boundaries, and optional `vibefab-refinement` overlay.

#### Refine a brand-new idea or spec document end-to-end

```bash
# Interactive end-to-end session (Ground -> Grill Me -> Slice -> 10-Point DoR Audit):
vibefab refine "Add OAuth2 PKCE authentication with session refresh" \
  --config vibefab.yml \
  --repo-path /path/to/your-repo \
  --auto-fix

# Or feed a longer PRD / spec file (or `-` for stdin):
vibefab refine --input-file docs/feature-spec.md --config vibefab.yml --auto-fix
```

What happens across the 6 stages:
1. **Intake** — Creates a tracked session (`mode`: `idea`, `bug`, `security`, `existing_issue`, or `refactor`).
2. **Repo Grounding (`vibefab-repo-scout`)** — Inspects `origin/main`, detects stack & real file paths, checks active open PRs for path collisions, scans sequence counters (e.g. migration numbers), and decides whether an ADR is warranted.
3. **Interactive Refinement (`Grill Me` / Decision Cards / ADR)** — Walks through ambiguous architectural branches one decision at a time and drafts an ADR if needed.
4. **Atomic Story Slicing (`vibefab-story-slicer`)** — Breaks the initiative into small, 1-PR stories ordered along your `layer_order` with explicit `depends_on` edges, non-goals, frozen boundaries, and >= 3 concrete adversarial failure modes.
5. **Cold-Context 10-Point DoR Audit (`vibefab-dor-auditor`)** — Independently audits every story against all 10 gates (and `--auto-fix` or `vibefab refine fix <session-id>` automatically repairs any failing gates and re-audits):
   1. **PR Size** — Single reviewable, mergeable PR.
   2. **DAG Deps** — Explicit, acyclic `depends_on`; sequence numbers match dependency order.
   3. **No Ambiguity** — Contracts, error codes, and concurrency/lock rules specified.
   4. **Real Paths** — Target modules grounded against `origin/main`.
   5. **Frozen** — Non-Goals and Frozen Boundaries explicitly stated.
   6. **Adversarial** — At least 3 concrete negative/adversarial failure modes listed.
   7. **Objective AC** — Machine-verifiable Acceptance Criteria (zero vague prose).
   8. **PR Collisions** — No hidden overlap with active open PRs.
   9. **Verify Cmds** — Exact repo lint/typecheck/test/build commands stated.
   10. **Meta/Sanitize** — Labels, Epic link, `[Story]` title prefix, and clean-room sanitization pass.
6. **Review, Preview & Publish to GitHub:**

```bash
# Inspect drafted stories, DoR gate results, or full rendered Markdown:
vibefab refine list --config vibefab.yml
vibefab refine show <session-id> --markdown --config vibefab.yml

# Optional: refine/split a story or edit in $EDITOR:
vibefab refine story <session-id> S1 --action split --config vibefab.yml
vibefab refine edit <session-id> --story S1 --config vibefab.yml

# Preview exact GitHub mutations before writing anything:
vibefab refine publish <session-id> --dry-run --config vibefab.yml

# Publish to GitHub ready for autonomous pickup (`status:ready`):
vibefab refine publish <session-id> --config vibefab.yml

# Or stage issues in the backlog first (`status:backlog`) and flip to `status:ready` later:
vibefab refine publish <session-id> --queue-label status:backlog --config vibefab.yml
```

> **Web UI equivalent:** Open `vibefab ui --config vibefab.yml` and switch to the **Refinement Studio** tab for the same 6-stage workflow with interactive Decision Cards, Grill Me chat, Story DAG preview, 10-point DoR badges, and one-click GitHub publish.

#### Refining or Rescoping Existing Rough Issues

If your repo already has rough or oversized GitHub issues:

```bash
# Run full Refinement Studio analysis & re-slicing on an existing issue:
vibefab refine --issue 12 --config vibefab.yml --auto-fix

# Or run the lightweight Automated Rescoper to split an oversized issue into atomic children:
vibefab rescope --issue 12 --dry-run --config vibefab.yml
vibefab rescope --issue 12 --apply --config vibefab.yml
```

### Method 2: Manual Issues or External Frontier Model (`prompts/upstream/issue_planner.md`)

You can also create VibeFab-ready issues directly via `gh issue create`, the GitHub UI, or by pasting [`prompts/upstream/issue_planner.md`](./prompts/upstream/issue_planner.md) into any frontier model.

#### Required Issue Anatomy

Every issue intended for VibeFab pickup should have:

- **Labels:** `status:ready` + one priority label (`priority:P0`, `priority:P1`, `priority:P2`, or `priority:P3`).
- **Scope:** 1 cohesive capability, **~150–400 LOC**, **2–5 focused files** (stay under `rescope.plan_max_files`, default `8`), and **2–5 verifiable Acceptance Criteria**. Never bundle unrelated subsystems into one issue; chain sequential issues with `depends_on` instead.
- **Body template:**

```markdown
<!-- vibefab-meta
depends_on: [#1, #2]
priority: P1
# Optional per-issue Merge gate override:
# merge:
#   provider: claude
#   model: opus
#   effort: high
#   skill: vibefab-merge
-->

## Summary
Implement <single cohesive capability> in `src/path/to/module.py` so that <concrete outcome>.

## Acceptance Criteria
- [ ] <Observable, automated-test-verifiable criterion 1>
- [ ] <Observable, automated-test-verifiable criterion 2>
- [ ] Negative/edge cases covered: <failure mode 1>, <failure mode 2>, <failure mode 3>.
- [ ] All verification commands pass (`ruff check .`, `mypy src/`, `pytest -q`).

## Technical Notes & Scope Boundaries
- Target files: `src/path/to/module.py`, `tests/test_module.py`.
- Reference: `ARCHITECTURE.md` §<section>.
- **Out of scope / Frozen boundaries:** Do not modify `.github/workflows/**` or `pyproject.toml`.
```

> **Tip:** VibeFab's issue parser also recognizes plain markdown lines like `Depends on: #1, #2` or `Blocked by: #1`, as well as per-issue GitHub labels like `merge-model:opus` or `merge-effort:high`.

---

## 7. Preflight, First Run & Continuous Operation

Before turning on the autonomous daemon on a brand-new repository, run these four preflight checks:

```bash
# 1. Confirm GitHub App auth and installation on your target repo
vibefab github-app status --config vibefab.yml

# 2. Confirm AGENTS.md and all required Phase Skills pass validation
vibefab skills check --config vibefab.yml --repo-path /path/to/your-repo

# 3. Verify host toolchain or Docker/Podman sandbox + run a clean smoke test
vibefab sandbox check --config vibefab.yml --repo-path /path/to/your-repo
vibefab sandbox smoke --config vibefab.yml --repo-path /path/to/your-repo

# 4. Inspect the prioritized DAG queue and verify eligible `status:ready` issues
vibefab status --config vibefab.yml
```

### Run Your First Issue End-to-End

Start with a single small, foundational (`P0`/`P1`) issue with `merge.auto_merge: false` in `vibefab.yml` so you can inspect the first PR before enabling hands-off merging:

```bash
# Execute the highest-priority eligible issue (or pass `--issue N` for a specific one):
vibefab run --config vibefab.yml

# Inspect token usage, local-vs-frontier split, and per-phase outcomes:
vibefab audit --config vibefab.yml

# Test the Automated Merge Gate in comment-only mode (no auto-merge):
vibefab merge --config vibefab.yml --issue <N> --no-merge
```

### Go Autonomous

Once your first PR looks clean:

1. Optionally set `merge.auto_merge: true` in `vibefab.yml` (or `.vibefab.yml`).
2. Start the continuous polling daemon and/or live Web Dashboard:

```bash
# Continuous polling daemon (processes changes-requested > merge > rescope > ready):
vibefab daemon --config vibefab.yml

# Live Web Dashboard (Kanban board, Dependency DAG, Live Monitor, Refinement Studio):
vibefab ui --config vibefab.yml
```

3. *(Optional)* Configure mobile/chat escalation alerts (`notifications.ntfy`, `notifications.pushover`, or Slack/Discord webhooks in `vibefab.yml` or `vibefab ui` → **Alerts**) and test them:

```bash
vibefab notify-test --config vibefab.yml
```

4. **Continuous Learning Loop (Stage 7):** Periodically harvest recurring Merge gate rejections or `status:needs-human` findings into permanent refinement invariants:

```bash
vibefab refine lessons harvest --config vibefab.yml
vibefab refine lessons list --config vibefab.yml
vibefab refine lessons promote <lesson-id> --config vibefab.yml
```

---

## 8. Troubleshooting Common Setup Issues

| Symptom | Likely Cause | Fix |
|---|---|---|
| `vibefab status` shows an empty queue | Issues are missing `status:ready`, or all `status:ready` issues have open `depends_on` blockers | Run `vibefab init-labels`, label leaf issues `status:ready`, and confirm prerequisite issue numbers are closed. |
| `SkillGateError` before pipeline starts | `skills.gate_mode: "strict"` and one or more required skills are missing, exceed `max_chars`, or lack `contract_version: "1.0"` | Run `vibefab skills check --config vibefab.yml --repo-path <path>` to see exact errors, then run `vibefab skills onboard --interactive` (or fix the frontmatter/length). |
| Issues keep routing to `status:needs-rescope` | Story is too broad or initial Plan touches more than `rescope.plan_max_files` (default `8`) | Enable `rescope.enabled: true`, or refine the initiative via `vibefab refine` so stories stay at 2–5 files and 1 cohesive capability. |
| `Custom sandbox Dockerfile ... is disallowed by server policy` | Target repo `.vibefab.yml` sets `sandbox.dockerfile`, but server `vibefab.yml` has `sandbox.allow_custom_dockerfile: false` | For trusted repos, set `sandbox.allow_custom_dockerfile: true` in `vibefab.yml` and re-run `vibefab sandbox check`. |
| `agy` hangs or denies Bash tool calls on headless Linux | Missing `SSH_CONNECTION` under `systemd` or Ubuntu 24.04 AppArmor `userns` restriction | Add `SSH_CONNECTION: "127.0.0.1 0 127.0.0.1 22"` and `dangerously_skip_permissions: true` under `providers.antigravity` in `vibefab.yml` (see [`README.md`](./README.md#headless-linux--systemd-setup-for-antigravity-cli-agy)). |
| Leftover worktrees consuming disk space | Cancelled or escalated runs left worktrees/branches under `.vibefab-state/workspaces` | Run `vibefab cleanup --config vibefab.yml` (add `--include-wip` to also prune preserved escalation WIP branches). |

---

## Further Reading

- Overview, architecture diagram, and GitHub App details: [`README.md`](./README.md)
- Full v1 engineering specification: [`ARCHITECTURE.md`](./ARCHITECTURE.md)
- Annotated host configuration reference: [`vibefab.example.yml`](./vibefab.example.yml)
- Upstream frontier prompts & Merge Gate Skill Contract: [`prompts/upstream/README.md`](./prompts/upstream/README.md)
