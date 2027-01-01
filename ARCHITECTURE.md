# VibeFab — v1 Architecture & Specification

> **Status:** Agreed v1 Design Specification
> **Scope:** Standalone autonomous software factory driven by GitHub Issues and Pull Requests, powered by Python + LangGraph + LiteLLM against a local AI server (OpenAI-compatible endpoint).

---

## 1. Guiding Principle & Hybrid Local + Frontier Model Strategy

### 1.1 Guiding Principle: English as Source Code

Software engineering has moved up successive layers of abstraction—from machine code and assembly to high-level languages, and now to **natural language specifications**. VibeFab treats this shift as its core architectural principle:

> **An AI agent is a worker; a software factory is the deterministic compiler and assembly line that turns probabilistic agent output into verified software.**

Because natural language is inherently ambiguous and LLMs are probabilistic, VibeFab never relies on an unconstrained agent loop alone. Instead, every part of the architecture maps onto a disciplined compilation model:

| Compilation Concept | VibeFab Equivalent | Role |
|---|---|---|
| **Source Code** | Raw feature requests, bug reports, audit findings, or human-written GitHub Stories | Captures human intent in plain English. |
| **Syntax & Type System** | Optional Backlog Intake (Quick Draft / Guided Spec), deterministic structural checks, `depends_on` DAGs, and `AGENTS.md` invariants | Produces concise human-sized Story contracts before implementation begins. |
| **Compiler Errors** | Deterministic `.vibefab.yml` build, lint, test, sandbox/sidecar, and audit gates + scope/budget guardrails | Forces probabilistic local/frontier workers to converge on a valid, green artifact. |
| **Verification & Sign-off** | Fresh-context **Review** (Code / Security / UX), **Accept**, **Router Merge** gates, and **Periodic Holistic Audit** | Verifies that the compiled diff actually fulfills the stated English intent and prevents system-level drift. |

### 1.2 Core Design Paradigm: Deterministic State Machine + Stateless Local Workers

VibeFab is **not** an open-ended autonomous chat agent — it is a **durable, deterministic state machine** that drives **stateless, narrow local-model workers** from an initial issue to a verified, merged Pull Request.

Local models are fast and free, but they are **stateless and limited in working memory and discipline**: they cannot reliably hold whole-story state, track multi-step progress across restarts, avoid drifting into aimless re-reads, or refrain from breaking passing code while fixing a single test. **VibeFab's job is to own 100% of that state outside the model and actively steer the model through small, verified state transitions toward a finished state.**

#### Non-Negotiable State Machine Invariants

1. **We cannot lose state.** Every forward state transition (Plans, passing build steps, improving verification baselines, Frontier unblocks, and escalation WIPs) is persisted durably to disk and pushed to the remote feature branch (`origin/vibefab/issue-N-...`) — never held only in LLM context, memory, or ephemeral local state that vanishes on a crash, reboot, or restart.
2. **States are tracked as commits.** Every known-good code state is recorded as a **real git commit** on the issue's feature branch (`wip(step-i/N): ...`, `wip(retry): checkpoint state (...)`, `wip: checkpoint ...`) and pushed to `origin` (`guardrails.push_checkpoints_to_remote`). `Publish` squashes trailing WIP state commits into a single clean `feat:` / `fix:` commit and updates the remote branch safely via `git push --force-with-lease`.
3. **Roll back to a known-good state when things go off the rails.** Every transition is scored deterministically (compile status + pass/fail test counts). Forward progress commits and advances the known-good state; regressions (broken compilation or fewer passing tests) **automatically roll back via `git reset --hard <last-good-commit>`** (preserving build caches like `target/`, `node_modules/`, `.venv/`) and inject a brief `[Regression Reverted]` note so bad edits never compound across retries.

| Responsibility | Owned By | Concrete Mechanism |
|---|---|---|
| **Durable State & Plan Stability** | **VibeFab (State Machine)** | Content-addressed `plan-cache` reused across retries/restarts (`0` tokens, stable `build_steps` IDs — never a moving target), LangGraph SQLite checkpoints, and GitHub Issue/PR labels. |
| **Commit-Backed Code States** | **VibeFab (Git + Remote)** | Every known-good state — passing multi-step Build steps, improving retry baselines, Frontier unblocks, and escalation WIPs — is **committed as a real git commit and pushed** to `origin/vibefab/issue-N-...`. |
| **Known-Good Rollback Ratchet** | **VibeFab (Git + Deterministic Checks)** | Language-generic compile/test scoring compares each retry against the last known-good commit. Forward progress commits and pushes; regressions trigger `git reset --hard <known-good-commit>` with a `[Regression Reverted]` lesson note. |
| **Focused, Minimal-Context Transitions** | **VibeFab (Prompting & Scope)** | Hands the local worker **one** narrow transition at a time: a single seam-aligned `BuildStep` with a file write allowlist, or a compact **Targeted Verification Repair** prompt (~5 KB) placing the exact failing check at the very top while omitting bulky greenfield plan boilerplate and stale resolved errors. |
| **Active Anti-Drift Guardrails** | **VibeFab (Tool Loop)** | Initial reconnaissance cap, repeating post-edit **Focus Guard** (caps consecutive read/search streaks even after edit #1), duplicate-call loop detector, per-step zero-edit guards, and in-context truncated/narration turn recovery actively steer the model into concrete edits. |
| **Stateless Code/Review Execution** | **Local Model (`qwen4`, etc.)** | Executes one bounded, focused transition at a time — never trusted to hold long-horizon state or self-police without deterministic verification. |
| **Boundary Oversight** | **Frontier Model (Helium / Neon)** | High-leverage boundaries only: complex upfront `Plan`, rare `fallback_unblock` on true stalls, scoped `standard`-tier child PR Merge checks (`router.child_pr_max_merge_tier`), and `deep`-tier final User Story Parent Acceptance & Holistic Audits. |

> **Architectural Litmus Test:** Whenever designing a VibeFab feature or diagnosing a failure, ask: *"Is VibeFab storing and enforcing this state deterministically as durable git/disk state, or are we hoping the local model keeps it in its head?"* **Always move state out of the model and into the state machine.**

### 1.3 Hybrid Local + Frontier Model Strategy

VibeFab separates **high-leverage reasoning, decomposition, unblocking & merge sign-off** from **autonomous local implementation & verification**:

1. **Frontier Agent Layer (Human / Antigravity `agy`, Claude Code `claude`, OpenAI Codex `codex`, or Custom CLI):**
   - **Backlog Intake (`refinement:`, optional):** Two crisp paths — **Quick Draft (1-Shot)** (deterministic grounding + 1 Frontier pass + deterministic checks) and **Guided Spec (Grill Me)** — turning ideas or audit findings into concise, human-sized GitHub Stories.
   - **Frontier Plan & Rescoper (`router:` / `rescope:`):** Produces seam-aligned `build_steps` for larger human stories (executed step-by-step on a single branch by local Build), reserving GitHub issue splitting for genuinely multi-feature/epic issues.
   - **Fallback Unblock (`fallback:`):** When local **Build** stalls or exceeds `trigger_after_build_retries`, performs a single targeted unblock pass inside the live worktree (preserving local WIP), verified deterministically before handing back to the local pipeline.
   - **Merge Gate (`merge:`) & Holistic Audit (`system_audit:`):** Performs independent final acceptance review on complex/large PRs and periodic whole-repository audits across `main`.
2. **Execution Factory (Local AI Server):**
   - Connects to a **local AI server** exposing an OpenAI-compatible `/v1/chat/completions` endpoint (such as Ollama, vLLM, or `llama-server`) routed via LiteLLM.
   - Handles ~90% of engineering work (`Spec → Plan → Multi-Step Build → Test → Review → Accept`) at `$0.00`, supporting either a single resident model across all roles or per-role overrides via `vibefab.yml`.

---

## 2. Core Stack & Runtime Topology

| Layer | v1 Choice | Rationale / Future Path |
|---|---|---|
| **Language** | Python 3.12+ | First-class LangGraph and LiteLLM ecosystem. |
| **Orchestrator** | **LangGraph** + SQLite checkpointer | Native stateful directed graphs with cycles, durable pause/resume, and deterministic control flow around LLM calls. |
| **Model Gateway** | **LiteLLM** (OpenAI-compatible) | Uniform per-role routing to a local AI server (and any other OpenAI-compatible provider via YAML config). |
| **Trigger Mode** | **Local CLI + GitHub Polling Daemon** | Supports single-issue CLI runs (`vibefab run --issue 42`) and continuous polling (`vibefab daemon`). No inbound webhooks or public tunnels needed. |
| **Repo Topology** | **Standalone Orchestrator** | `VibeFab` lives in its own repository and targets **one configured external GitHub repository at a time** (single-worker sequential queue). |
| **Execution Workspace** | **Local Git Worktrees** behind a `WorkspaceRunner` interface | Fast, zero-overhead setup in v1; cleanly abstracted so a `DockerWorkspaceRunner` plugs in for full container isolation in v2. |
| **GitHub Integration** | GitHub REST API (`GITHUB_TOKEN` or `gh auth token` fallback) + `git` CLI | Clean, inspectable state machine using standard Issues, Labels, PRs, and Comments. |

---

## 3. GitHub Control Plane & State Machine

GitHub Issues, Labels, and Pull Requests serve as the single source of truth.

### 3.1 Label State Machine

| Label | Meaning | Owned / Applied By |
|---|---|---|
| `status:ready` | Queued and eligible for factory pickup once dependencies are closed. | Upstream (Human / Frontier Model) |
| `status:in-progress` | Actively being worked by the factory pipeline. | Factory |
| `status:ready-for-merge` | PR is published and internal gates (Test, Review, Accept) passed. Awaiting Merge gate / human review. | Factory |
| `status:changes-requested` | Merge gate or human review left feedback; preempts new work and re-enters Plan on the existing PR branch. | Merge Gate / Human |
| `status:needs-rescope` | Spec Scope Check or Plan `plan_max_files` tripwire flagged the issue as oversized; queued for automated Rescoper decomposition. | Factory / Rescoper |
| `status:blocked` | Out-of-order issue or missing prerequisite detected in Spec or Plan; factory skips it and moves to the next ready issue. | Factory |
| `status:needs-human` | Factory exhausted its stagnation/rework/budget caps (and any configured Fallback Unblock pass) or hit an unrecoverable toolchain error; requires human triage (WIP preserved). | Factory |
| `status:done` | PR approved and merged via Merge gate (issue closed), or parent closed after atomic rescope split. | Merge Gate / Factory |

```mermaid
stateDiagram-v2
    [*] --> Ready: Issue created (status:ready)
    Ready --> InProgress: Scheduler picks issue
    InProgress --> NeedsRescope: Spec Scope Check or Plan > plan_max_files
    NeedsRescope --> Done: Rescoper splits into atomic child stories & closes parent
    InProgress --> Blocked: Spec/Plan detects missing prereq
    Blocked --> Ready: Blocker resolved & relabeled
    InProgress --> NeedsHuman: Stagnation, budget cap, or failed Fallback Unblock (WIP checkpointed)
    InProgress --> ReadyForMerge: Accept passes & Publish opens/updates PR
    ReadyForMerge --> Done: Merge gate or human approves & merges PR
    ReadyForMerge --> ChangesRequested: Merge gate or human comments + status:changes-requested
    ChangesRequested --> InProgress: Preempts queue, syncs main & re-enters Plan
    Done --> [*]
```

### 3.2 Merge Authority & Merge Gate Contract
- **Internal pipeline phases never merge to `main`.** They create or update `vibefab/issue-<number>-<slug>` and publish a Pull Request referencing `Closes #<number>`.
- Merging the PR (promoting the issue to **Done**) is controlled strictly by the **Merge** phase — either a human reviewer or an automated CLI agent (default: **Antigravity CLI `agy`** running **Gemini Neon** at **`high`** effort) executing the target repository's Merge skill (`.agents/skills/vibefab-merge/SKILL.md` or legacy `vibefab-merge`) under the v1.0 JSON verdict contract (`approve` → merge PR; `request_changes` → comment feedback + `status:changes-requested`).

### 3.3 Hybrid Issue Contract
Upstream issues combine standard GitHub labels with lightweight, human-readable body metadata:

- **Priority Labels:** `priority:P0` (highest), `priority:P1`, `priority:P2`, `priority:P3` (default if omitted: `P2`).
- **Optional Merge Gate Labels:** `merge-provider:<name>`, `merge-model:<model>`, `merge-effort:<effort>`, `merge-skill:<skill>` (legacy `uat-*` labels also supported).
- **Issue Body Metadata:** Lightweight dependency declaration, optional per-issue Merge gate settings, and explicit Acceptance Criteria:

```markdown
<!-- vibefab-meta
depends_on: [#12, #15]
merge:
  provider: antigravity
  model: neon
  effort: high
-->

## Summary
Implement JWT authentication middleware for protected API routes.

## Acceptance Criteria
- [ ] Requests without a valid `Authorization: Bearer <token>` header return HTTP 401.
- [ ] Valid tokens attach decoded user claims to request context.
- [ ] Expired or malformed tokens return HTTP 401 with a consistent JSON error payload.
- [ ] Unit and integration tests cover valid, missing, malformed, and expired tokens.

## Notes / Architecture Context
See `ARCHITECTURE.md` §Auth. Depends on #12 (User model) and #15 (Token signing utility).
```

*(The parser also recognizes plain markdown `Depends on: #12, #15` / `Blocked by #12` and `Merge Model:` / `Merge Effort:` lines as fallbacks so hand-written issues work seamlessly.)*

---

## 4. Scheduler, Priority & Autonomous Merge Conflict Resolution

The scheduler runs deterministically before invoking any LLM:

1. **Preemption Order (`run_next` / Polling Daemon):**
   - **Bucket 1 (Highest):** Open issues labeled `status:changes-requested` (sorted by `priority:P0` → `P3`, then lowest issue number). Finishing open PRs always takes precedence over starting new work.
   - **Bucket 2:** Open issues labeled `status:ready-for-merge` with an open PR (when `merge.enabled` & `merge.run_in_daemon` are true).
   - **Bucket 3:** Open issues labeled `status:needs-rescope` (when `rescope.enabled` & `rescope.run_in_daemon` are true).
   - **Bucket 4:** Open issues labeled `status:ready` whose `depends_on` issues are **all closed/merged** (sorted by `priority:P0` → `P3`, then lowest issue number).
   - Issues with open dependencies are silently skipped until their dependencies close.
2. **Branch Sync & Autonomous Merge Conflict Resolution (No Human Conflict Sorting):**
   - When picking up a `status:changes-requested` issue on an existing PR branch, the factory fetches and runs `git merge origin/main` inside the issue's git worktree (preferring `merge` over `rebase` to preserve PR review comment history and avoid force-pushes).
   - **If merge conflicts occur, the factory does NOT punt to a human.** Instead, it captures the conflict context (conflicting file list, conflict markers, recent `main` commit summary, and the original issue/PR context) and feeds it directly into the **Plan → Build** phases to resolve autonomously, verify against the full test suite, and pass through **Test → Review → Accept**.
   - Escalation to `status:needs-human` occurs only if the factory exhausts its stagnation/rework/cost budget and still cannot produce a green, verified branch.

---

## 5. The 8-Phase LangGraph Pipeline (`Spec → Plan → Build → Test → Review → Accept → Publish → Merge`)

Every phase executes in a **fresh context window** fed structured handoff artifacts from prior phases (never one unbounded chat transcript). Crucially, the deterministic **Test** gate runs immediately after **Build** so broken builds or failing tests short-circuit back to **Build** without wasting local AI server inference on LLM reviews.

```mermaid
flowchart TD
    S["Scheduler (Deterministic)"] -->|"New status:ready"| SPEC["1. Spec"]
    S -->|"Rework status:changes-requested\n(+ git merge main)"| PLAN["2. Plan"]

    SPEC -->|"Missing prereq / unclear"| BLK["Label status:blocked\n& move to next issue"]
    SPEC -->|"Oversized (Scope Check)"| RESC["Automated Rescoper\n(split into atomic DAG children)"]
    SPEC -->|"Structured AC"| PLAN

    PLAN -->|"Out-of-order / missing code prereq"| BLK
    PLAN -->|"files > rescope.plan_max_files"| RESC
    PLAN -->|"Implementation & Test Plan\n(+ risk_surfaces & conflict plan)"| BUILD["3. Build"]

    BUILD -->|"Local checks fail"| BUDGET{"Progressing within\nbudget & retries?"}
    BUILD -->|"Local checks pass"| TEST["4. Test\n(deterministic checks -> Test verification)"]
    TEST -->|"Checks/tests failed\n(skip LLM reviewers)"| BUDGET
    TEST -->|"All checks passed + evidence"| REV["5. Review\n(Code + conditional Security & UX/UI)"]

    REV -->|"Any reviewer rejects"| BUDGET
    REV -->|"All approve"| ACC["6. Accept"]

    ACC -->|"AC gap found"| BUDGET
    ACC -->|"All AC verified"| PUB["7. Publish\nOpen/Update PR (+ protected-path banner)\nLabel status:ready-for-merge"]

    PUB -->|"Merge gate enabled"| MERGE["8. Merge\n(CLI agent or human verdict)"]

    BUDGET -->|"Yes: route structured feedback"| BUILD
    BUDGET -->|"Stalled / >= N Build retries\n(fallback.enabled)"| UNBLK["Fallback Unblock\n(1x frontier CLI pass on live WIP\n+ deterministic verify)"]
    BUDGET -->|"Budget exhausted / fallback off"| HUM["Checkpoint WIP + label\nstatus:needs-human + notify"]

    UNBLK -->|"Deterministic checks pass"| TEST
    UNBLK -->|"Still failing / error"| HUM
```

### 5.1 Phase Responsibilities & Specialist Review Routing

All models are configurable per phase in YAML (`vibefab.yml`), targeting a single resident local AI server model by default (with optional per-phase overrides via `profile: local-split`):

| Phase | Key | Focus | Tool Access | Inputs | Outputs / Gate |
|---|---|---|---|---|---|
| 1 | **`spec`** | Requirements & scope | Read-only (issue + repo docs) | GitHub Issue, comments, repo `ARCHITECTURE.md` | Normalized Acceptance Criteria, scope boundaries, or `BLOCKED` if requirements/feature prereqs are missing. |
| 2 | **`plan`** | Design, risk tagging & out-of-order check | Read-only (`list_files`, `search_code`, `read_file`, `git_log`) | Issue + Spec + `AGENTS.md` + current repo state (+ review feedback & conflict state on rework) | Concrete file-level implementation & test plan, `risk_surfaces` (`security`, `ui`), or `BLOCKED` if required codebase prerequisites do not exist yet. |
| 3 | **`build`** | Code, tests & conflict resolution | Read/Write/Exec in worktree (`read_file`, `edit_file`, `write_file`, `search_code`, `list_files`, `run_command`, `git_status/diff`) | Plan + `AGENTS.md` + any prior Test/Review/Accept feedback or merge conflicts | Code changes, unit/integration tests, resolved conflicts, passing local build/test run. |
| 4 | **`test`** | Deterministic build, lint & test verification | Read/Write tests + Exec (`run_command`, `read_file`, `edit_file`) | Issue + Acceptance Criteria + `.vibefab.yml` commands | Runs deterministic checks first and **short-circuits directly to rework on failure** (0 LLM tokens wasted); once green, verifies test coverage and emits `PASS`/`FAIL` + command logs. |
| 5a | **`code_review`** _(always)_ | Cold-context engineering quality review | Read-only (`git_diff`, `read_file`, `search_code`) | Issue + Spec + Plan + `git diff` (cold context) | `APPROVE` or `REJECT` with file/line-referenced findings. |
| 5b | **`security_review`** _(conditional)_ | Vulnerabilities, auth, secrets & protected paths | Read-only (`git_diff`, `read_file`, `search_code`) | Triggered when diff touches `protected_paths`, auth/security/migration/billing paths, or Plan flags `"security"` | `APPROVE` or `REJECT` with security findings & mitigations. |
| 5c | **`ux_ui_review`** _(conditional)_ | User flow, accessibility, states & visual consistency | Read-only (`git_diff`, `read_file`, `search_code`) | Triggered when diff touches UI/frontend paths (`*.tsx`, `*.vue`, `*.css`, `components/`, etc.) or Plan flags `"ui"` | `APPROVE` or `REJECT` with UX/UI findings. |
| 6 | **`accept`** | Pre-PR acceptance criteria gate | Read-only (`git_diff`, `read_file`) | Original Issue + Acceptance Criteria + `git diff` + Review & Test evidence | Criterion-by-criterion checklist verdict (`ACCEPT` → Publish PR & `status:ready-for-merge`, or `REJECT` → back to Build). |
| 7 | **`publish`** | Push branch & open/update Pull Request | Git + GitHub API | Verified worktree branch + phase handoff reports | Pushes branch, opens/updates PR with Test/Review/Accept summary, and sets `status:ready-for-merge`. |
| 8 | **`merge`** | Final external acceptance gate & merge | Isolated worktree + CLI agent / human | Published PR, diff, repo `.agents/skills/vibefab-merge/SKILL.md` | `approve` → merges PR & sets `status:done`; `request_changes` → comments feedback & sets `status:changes-requested`. |

### 5.2 Rework, Rescope & Fallback Unblock Rules
- **Two-Layer Scope Guard (`Spec` + `Plan`):**
  - **Spec** checks for bundled subsystems, mixed risk surfaces, or compound Acceptance Criteria and returns `decision="needs_rescope"`.
  - **Plan** enforces `rescope.plan_max_files` (default `8`; `0` = off) on initial non-rework runs: if the concrete file plan exceeds `plan_max_files`, the graph routes straight to `rescope` before entering **Build**.
  - When `rescope.enabled: true` and `rescope.run_inline: true`, `node_rescope` immediately invokes the configured Rescoper provider (default `agy` / `gemini-4-neon`), creates atomic DAG-chained child stories, rewires any downstream `depends_on` references, and closes the parent.
- **Progress-Driven Internal Rework & Stagnation Detection:**
  - Internal rejections (Build local verification, Test, Review, Accept) route through `rework_router`, which computes diff and failure fingerprints.
  - As long as the pipeline makes forward progress (advancing to a further stage or producing a new diff with a new failure) within token, USD cost, and wall-clock budgets, rework continues (`guardrails.max_rework_cycles: 0` = unbounded by default).
  - Repeating stagnant cycles (`guardrails.max_stagnant_cycles`, default `3`) or exceeding `max_rework_cycles` triggers escalation.
- **Optional Fallback Unblock (`fallback:`):**
  - Before escalating to `status:needs-human`, if `fallback.enabled: true` and `fallback_attempts < fallback.max_attempts_per_issue` (default `1`), `rework_router` routes to `fallback_unblock` whenever local Build hits `fallback.trigger_after_build_retries` (default `3`) or stagnates (never on budget or missing-toolchain errors).
  - `node_fallback_unblock` runs the configured frontier CLI (`antigravity`, `claude`, `codex`, `command`, or `mock`) directly inside the live worktree with all existing WIP, then runs deterministic `.vibefab.yml` checks (`_run_deterministic_checks`).
  - If deterministic checks pass, the pipeline resets stagnation/retry counters and resumes seamlessly at **Test → Review → Accept → Publish → Merge**. If checks still fail (or the provider errors), the run escalates to `status:needs-human` with WIP checkpointed (`wip: checkpoint before escalation`) and protected from orphan worktree GC.
- **Out-of-Band Feedback (`status:changes-requested`):** Syncs `origin/main` (capturing any conflicts for autonomous resolution) and re-enters at **Plan** on the existing PR branch before **Build → Test → Review → Accept → Publish → Merge**.

---

## 6. Context Hygiene & Local AI Server Optimization

To maximize speed, quality, and reliability against a local AI server:

- **No LLM Reviews on Failing Builds:** The deterministic pre-review **Test** gate rejects broken builds/lint/tests before calling specialist reviewers.
- **Conditional Specialists:** Only run Security and UX/UI reviewers when the diff or Plan risk flags warrant them—keeping single-node local inference fast.
- **Stable System Prefixes & Rolling Tool-Output Compaction:** Role system prompts stay static for KV-cache prefix hits during normal turns. When prompt tokens cross `65%` of `num_ctx` (default `42k` for `64k` local models), `llm.py` compacts older bulky `tool` outputs down to 1-line stubs while keeping the latest 8 tool outputs intact so long Build loops never starve on context.
- **Empty / Truncated Thinking-Turn Recovery & Low-Effort JSON Repair:** If a thinking model exhausts `max_tokens` inside reasoning mid-loop (emitting no tool calls and empty text), `run_bounded_tool_loop` injects up to 3 in-context recovery nudges instead of breaking early; JSON-repair turns automatically drop `reasoning_effort` to `"low"`.
- **Small, Forgiving Tool Surface + Read-Only Dependency Cache Inspection:** `read_file` (line-ranged), `edit_file`, `write_file`, `search_code` (`rg`), `list_files`, `run_command`, `git_status`, `git_diff`, `git_log`. Read-only tools (`list_files`, `search_code`, `read_file`) may also inspect unpacked local dependency source caches (`$CARGO_HOME/registry/src`, `$CARGO_HOME/git/checkouts`, `$GOMODCACHE`)—with top-level package listing at cache roots—so local models can verify post-cutoff crate/library APIs while write tools remain strictly worktree-only.
- **Single-Model Residency by Default:** `vibefab.yml` defaults to a single resident model on the local AI server (`profile: local`) so all roles share loaded weights without thrashing VRAM/memory, while supporting per-role overrides (`profile: local-split`) and opt-in `retry_reasoning_effort` when desired.
- **Sequential Single-Worker Queue:** Matches single-node local AI server throughput naturally and eliminates cross-PR merge storms on evolving repos.

---

## 7. Target Repository Contract (`.vibefab.yml` & `AGENTS.md`)

Target repositories can include an optional `.vibefab.yml` (or supply an override in VibeFab's config directory) to specify deterministic verification commands and sensitive `protected_paths`:

```yaml
# .vibefab.yml (optional in target repo)
stack: python
commands:
  install: "pip install -e '.[dev]'"
  lint: "ruff check ."
  typecheck: "mypy src"
  test: "pytest -q"
  build: ""
protected_paths:
  - ".github/workflows/**"
  - "**/auth/**"
  - "**/migrations/**"
  - "**/billing/**"
timeouts:
  command_seconds: 120
```

- If `.vibefab.yml` is absent, VibeFab auto-detects common stacks (`pyproject.toml` / `pytest`, `package.json` / `npm test`, `Cargo.toml` / `cargo test`, `go.mod` / `go test ./...`) and applies sensible default `protected_paths` (CI workflows, auth, security, migrations, billing, deploy/Dockerfiles).
- If the target repo contains an **`AGENTS.md`** (or `CLAUDE.md` fallback), VibeFab automatically injects those repo-specific conventions into **Architect** and **Developer**.

### 7.1 Testing Sandbox & Headless UI Verification (`.vibefab.yml` & `vibefab.yml`)

VibeFab supports running target-repository builds, tests, and headless UI verification inside ephemeral **Docker** or **Podman** containers behind the `WorkspaceRunner` protocol (`DockerWorkspaceRunner`), while keeping `backend: "worktree"` as the zero-config default.

- **Host owns git & credentials:** `DockerWorkspaceRunner` composes `GitWorktreeRunner` for all git operations (`prepare_*`, `diff`, `commit_all`, `push_branch`). Only the issue's worktree directory is bind-mounted at `/workspace` (matching host UID/GID). Host SSH keys, git credentials, `GITHUB_TOKEN`, and LLM API keys are never mounted or forwarded into the container.
- **Container hardening & ceilings:** Containers start with `--init --cap-drop=ALL --security-opt=no-new-privileges`, CPU/memory/PID limits, and `softwarefactory.managed=true` labels for deterministic teardown and orphan GC. Server-level `FactoryConfig.sandbox` enforces `allowed_backends`, `allow_custom_dockerfile`, and max CPU/memory/PID caps.
- **Headless Web (Playwright) & Desktop (`Xvfb`) verification:** When `sandbox.ui_verification.enabled` is true (and UI/desktop files changed or `trigger: "always"`), the `Test` phase runs either a live Playwright probe across `routes × viewports` (checking HTTP status, `console.error`, `pageerror`, broken images, horizontal overflow, and full-page PNG screenshots) or a desktop `xvfb-run` verification command, persisting `ui_verification.json` and PNG screenshots into `AuditStore` for `UX_UI_REVIEW`, `Accept`, PR summaries, and the Web UI.
- **Operator CLI exercise tools:** Run `vibefab sandbox check` (verifies container daemon, policy ceilings, image build/pull, and `xvfb-run`) and `vibefab sandbox smoke` (creates a temporary worktree on the default branch, boots the sandbox container, runs all checks + UI verification, saves screenshots/report, and cleans up).

```yaml
# Example A: Headless Web App (Playwright in Docker)
sandbox:
  backend: "docker"
  image: "playwright" # preset -> mcr.microsoft.com/playwright:v1.49.0-noble
  network: "bridge"
  cpus: 2
  memory: "4g"
  pids_limit: 512
  mount_caches: ["npm"]
  ui_verification:
    enabled: true
    mode: "web"
    start_command: "npm run preview -- --host 127.0.0.1 --port 4173"
    url: "http://127.0.0.1:4173"
    ready_timeout_seconds: 45
    routes: ["/", "/dashboard"]
    viewports:
      - { name: "desktop", width: 1280, height: 800 }
      - { name: "mobile", width: 390, height: 844 }
    fail_on_console_error: true
    fail_on_page_error: true
    capture_screenshots: true
```

```yaml
# Example B: Rust + Desktop App on a Headless Server (Docker + Xvfb)
sandbox:
  backend: "docker"
  dockerfile: ".factory/Dockerfile.sandbox" # requires sandbox.allow_custom_dockerfile: true in vibefab.yml
  network: "bridge"
  xvfb: true
  cpus: 2
  memory: "4g"
  pids_limit: 512
  mount_caches: ["cargo"]
  ui_verification:
    enabled: true
    mode: "desktop"
    test_command: "bash scripts/verify-ui-sandbox.sh"
    capture_screenshots: true
```

### 7.2 Phase Skill Interface & Frontier Onboarding (`skills:`)

VibeFab defines a versioned **Phase Skill Interface (`contract_version: "1.0"`)** so participating repositories supply tailored checklists for every phase while VibeFab retains ownership of the immutable core protocol envelope (tool permissions, safety rails, KV-cache-friendly prompt framing, and strict JSON output schemas):

- **Core Phase Skills:** `spec`, `plan`, `build` (compact micro-skill for fixed inner-loop/pre-handoff mechanics only; open-ended reasoning stays driven by the model + Plan's compiled `build_brief`), `test`, `code_review`, and `accept`.
- **Smart Conditional Skills:** `security_review` (required when `protected_paths` are present), `ux_ui_review` (required only when web/desktop UI surfaces or `ui_verification` are detected), and `merge` (required when `merge.enabled` is true). Conditional phases may be explicitly opted out via `.vibefab.yml` `skills.phases.<phase>: disabled`.
- **Plan → Build `build_brief`:** `Plan` synthesizes a concise, issue-specific `build_brief` (exact helpers to reuse, fast targeted test command, subsystem-only pitfalls) injected into Build's user prompt, keeping Build's system prompt lean and static.
- **Interactive Grill Me + Frontier Onboarding (`vibefab skills onboard --interactive` & Web UI Wizard):** When a repo lacks required phase skills or `AGENTS.md` (including greenfield repos without a detected stack yet), VibeFab runs a one-branch-at-a-time Grill Me interview and invokes the configured Frontier CLI (`antigravity`, `claude`, `codex`, `command`, or `mock`) to author valid `.agents/skills/vibefab-<phase>/SKILL.md` files and `AGENTS.md` (locally or via a `vibefab/onboard-phase-skills` Pull Request).
- **Configurable Gate (`skills.gate_mode`):** `auto_onboard` (default in `vibefab.example.yml`: auto-onboards missing skills via Frontier in-memory and optionally opens an onboarding PR), `warn`, or `strict` (hard gate failing closed with `SkillGateError`).

---

## 8. Observability & Safety Guardrails

### 8.1 Clean GitHub Trail + Full Local Audit
- **On the GitHub Issue:** One live-updating status comment (edited in place as stages progress) showing current stage, rework cycle count, active PR link, and final status—preventing comment spam.
- **On the Pull Request:** Structured PR description containing:
  - `Closes #<issue>` link + prominent `⚠️ Protected Path Modified` warning banner whenever any `protected_paths` glob matched
  - Summary & Architect plan summary
  - Pre-review QA verification commands run + pass/fail evidence (and headless UI verification summary when executed)
  - Specialist review verdicts & findings (`code_reviewer`, plus `security_reviewer` / `ux_ui_reviewer` when triggered)
  - Internal UAT Acceptance Criteria checklist
- **Local Audit Store (SQLite + JSON artifacts):** Every run persists LangGraph checkpoints, full per-role transcripts, diffs, headless UI verification reports + PNG screenshots, tool invocations, token counts (prompt/cached/completion), and estimated USD cost per role and per issue.

### 8.2 Guardrails (Enabled by Default)
- **Per-Issue Uncached Token, Cost & Wall-Clock Caps:** Hard configurable ceilings (`max_tokens_per_issue`, `max_cost_usd_per_issue`, `max_wall_time_seconds`); breaches halt cleanly, checkpoint WIP (`wip: checkpoint before escalation` preserved across orphan cleanup), notify configured human-needed channels, and label `status:needs-human`.
- **Max Tool Steps per Role & Loop Detection:** Prevents infinite agent tool loops, with automatic duplicate-call detection and blocking.
- **Command Timeouts & POSIX Process-Group Cleanup (`killpg`):** Every `run_command` executes in its own POSIX session (`start_new_session=True`). On timeout or completion, the entire process group is terminated (`SIGTERM` → `SIGKILL`) so hanging test binaries never leak orphans or hold build locks (such as `target/.cargo-lock`).
- **Toolchain Preflight & Worktree-Scoped Shell Safety Checks:** Preflights required host compilers/linkers (or container daemon/image/`xvfb-run` when containerized) before burning LLM tokens, locks `cwd` and all file writes/shell mutations strictly inside the issue's git worktree, and blocks destructive escape patterns (`rm -rf /`, force-pushing `main`, credential exfiltration, host package/toolchain mutations).

---

## 9. Delivered Capabilities & Roadmap

### Shipped
1. **8-Phase LangGraph Pipeline & Hybrid Local + Frontier Architecture (`ARCHITECTURE.md`, `vibefab.example.yml`):**
   - `Spec → Plan → Build → Test → Review → Accept → Publish → Merge` with SQLite checkpoints, local audit logging, and private GitHub App authentication.
   - Four extensible frontier CLI touchpoints (`antigravity` / `agy`, `claude`, `codex`, custom `command`, `mock`): **Refinement Studio**, **Automated Rescoper** (Spec Scope Check + Plan `plan_max_files` tripwire), **Fallback Unblock** (`fallback:`), and **Automated Merge Gate** (`merge:`).
2. **Testing Sandbox (`DockerWorkspaceRunner`) & Headless UI Verification:**
   - Ephemeral hardened Docker/Podman containers behind `WorkspaceRunner` with host-owned git/credentials, server-level security ceilings, named build cache volumes, `Xvfb` desktop support, Playwright web probes, screenshot artifact persistence, and `vibefab sandbox check` / `smoke` CLI tools.
3. **Harness Resilience & Local-Model Ergonomics:**
   - Rolling tool-output compaction, empty/truncated thinking-turn recovery, low-effort JSON repair, read-only dependency cache inspection, POSIX `killpg` timeout cleanup, toolchain preflight, and WIP branch preservation on escalation.
4. **Web Dashboard (`vibefab ui`), Android App (`android/`) & Human-Needed Notifications:**
   - Live SSE Monitor, Kanban Board, Dependency DAG, Run History (including sandbox badges & UI verification screenshots), Refinement Studio UI, and mobile/desktop alerts (Web UI, Android, `ntfy`, Pushover, Slack/Discord webhooks).

### Future (v2+)
- Optional microVM isolation backends (QEMU/Firecracker) behind `WorkspaceRunner`.
- Optional parallel worktree workers for disjoint modules and multi-repo fleet scheduling.
