# SoftwareFactory — v1 Architecture & Specification

> **Status:** Agreed v1 Design Specification
> **Scope:** Standalone autonomous software factory driven by GitHub Issues and Pull Requests, powered by Python + LangGraph + LiteLLM against a local AI server (OpenAI-compatible endpoint).

---

## 1. Vision & Two-Tier Model Strategy

SoftwareFactory separates **high-level reasoning & acceptance** from **autonomous implementation & verification**:

1. **Upstream Planner & Out-of-Band Reviewer (Human / Frontier Cloud Model):**
   - Defines requirements, system architecture (`ARCHITECTURE.md` / ADRs), and structured GitHub Issues with explicit priorities, dependencies, and Acceptance Criteria.
   - Performs out-of-band UAT on Pull Requests opened by the factory—either merging the PR to promote the issue to **Done**, or posting actionable feedback and applying `status:changes-requested` to trigger autonomous rework.
2. **Execution Factory (Local AI Server):**
   - Connects to a **local AI server** exposing an OpenAI-compatible `/v1/chat/completions` endpoint (such as Ollama, vLLM, or `llama-server`) routed via LiteLLM.
   - Supports either a single resident model across all roles or per-role model overrides via `factory.yml` with zero pipeline code changes.

---

## 2. Core Stack & Runtime Topology

| Layer | v1 Choice | Rationale / Future Path |
|---|---|---|
| **Language** | Python 3.12+ | First-class LangGraph and LiteLLM ecosystem. |
| **Orchestrator** | **LangGraph** + SQLite checkpointer | Native stateful directed graphs with cycles, durable pause/resume, and deterministic control flow around LLM calls. |
| **Model Gateway** | **LiteLLM** (OpenAI-compatible) | Uniform per-role routing to a local AI server (and any other OpenAI-compatible provider via YAML config). |
| **Trigger Mode** | **Local CLI + GitHub Polling Daemon** | Supports single-issue CLI runs (`factory run --issue 42`) and continuous polling (`factory daemon`). No inbound webhooks or public tunnels needed. |
| **Repo Topology** | **Standalone Orchestrator** | `SoftwareFactory` lives in its own repository and targets **one configured external GitHub repository at a time** (single-worker sequential queue). |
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
| `status:blocked` | Out-of-order issue or missing prerequisite detected in Spec or Plan; factory skips it and moves to the next ready issue. | Factory |
| `status:needs-human` | Factory exhausted its stagnation/rework/cost budget or hit an unrecoverable error; requires human triage. | Factory |
| `status:done` | PR approved and merged via Merge gate (issue closed). | Merge Gate / Factory |

```mermaid
stateDiagram-v2
    [*] --> Ready: Issue created (status:ready)
    Ready --> InProgress: Scheduler picks issue
    InProgress --> Blocked: Spec/Plan detects missing prereq
    Blocked --> Ready: Blocker resolved & relabeled
    InProgress --> NeedsHuman: Stagnation, rework, or budget cap exceeded
    InProgress --> ReadyForMerge: Accept passes & Publish opens/updates PR
    ReadyForMerge --> Done: Merge gate or human approves & merges PR
    ReadyForMerge --> ChangesRequested: Merge gate or human comments + status:changes-requested
    ChangesRequested --> InProgress: Preempts queue, syncs main & re-enters Plan
    Done --> [*]
```

### 3.2 Merge Authority & Merge Gate Contract
- **Internal pipeline phases never merge to `main`.** They create or update `factory/issue-<number>-<slug>` and publish a Pull Request referencing `Closes #<number>`.
- Merging the PR (promoting the issue to **Done**) is controlled strictly by the **Merge** phase — either a human reviewer or an automated CLI agent (default: **Antigravity CLI `agy`** running **Gemini Neon** at **`high`** effort) executing the target repository's Merge skill (`.agents/skills/factory-merge/SKILL.md` or legacy `factory-uat`) under the v1.0 JSON verdict contract (`approve` → merge PR; `request_changes` → comment feedback + `status:changes-requested`).

### 3.3 Hybrid Issue Contract
Upstream issues combine standard GitHub labels with lightweight, human-readable body metadata:

- **Priority Labels:** `priority:P0` (highest), `priority:P1`, `priority:P2`, `priority:P3` (default if omitted: `P2`).
- **Optional Merge Gate Labels:** `merge-provider:<name>`, `merge-model:<model>`, `merge-effort:<effort>`, `merge-skill:<skill>` (legacy `uat-*` labels also supported).
- **Issue Body Metadata:** Lightweight dependency declaration, optional per-issue Merge gate settings, and explicit Acceptance Criteria:

```markdown
<!-- factory-meta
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

1. **Preemption Order:**
   - **Bucket 1 (Highest):** Open issues labeled `status:changes-requested` (sorted by `priority:P0` → `P3`, then lowest issue number). Finishing open PRs always takes precedence over starting new work.
   - **Bucket 2:** Open issues labeled `status:ready` whose `depends_on` issues are **all closed/merged** (sorted by `priority:P0` → `P3`, then lowest issue number).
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
    SPEC -->|"Structured AC"| PLAN

    PLAN -->|"Out-of-order / missing code prereq"| BLK
    PLAN -->|"Implementation & Test Plan\n(+ risk_surfaces & conflict plan)"| BUILD["3. Build"]

    BUILD -->|"Branch diff"| TEST["4. Test\n(deterministic checks -> Test verification)"]
    TEST -->|"Checks/tests failed\n(skip LLM reviewers)"| BUDGET{"Within stagnation &\nbudget limits?"}
    TEST -->|"All checks passed + evidence"| REV["5. Review\n(Code + conditional Security & UX/UI)"]

    REV -->|"Any reviewer rejects"| BUDGET
    REV -->|"All approve"| ACC["6. Accept"]

    ACC -->|"AC gap found"| BUDGET
    ACC -->|"All AC verified"| PUB["7. Publish\nOpen/Update PR (+ protected-path banner)\nLabel status:ready-for-merge"]

    PUB -->|"Merge gate enabled"| MERGE["8. Merge\n(CLI agent or human verdict)"]

    BUDGET -->|"Yes: route structured feedback"| BUILD
    BUDGET -->|"No"| HUM["Label status:needs-human\nwith diagnostic report"]
```

### 5.1 Phase Responsibilities & Specialist Review Routing

All models are configurable per phase in YAML (`factory.yml`), targeting a single resident local AI server model by default (with optional per-phase overrides via `profile: local-split`):

| Phase | Key | Focus | Tool Access | Inputs | Outputs / Gate |
|---|---|---|---|---|---|
| 1 | **`spec`** | Requirements & scope | Read-only (issue + repo docs) | GitHub Issue, comments, repo `ARCHITECTURE.md` | Normalized Acceptance Criteria, scope boundaries, or `BLOCKED` if requirements/feature prereqs are missing. |
| 2 | **`plan`** | Design, risk tagging & out-of-order check | Read-only (`list_files`, `search_code`, `read_file`, `git_log`) | Issue + Spec + `AGENTS.md` + current repo state (+ review feedback & conflict state on rework) | Concrete file-level implementation & test plan, `risk_surfaces` (`security`, `ui`), or `BLOCKED` if required codebase prerequisites do not exist yet. |
| 3 | **`build`** | Code, tests & conflict resolution | Read/Write/Exec in worktree (`read_file`, `edit_file`, `write_file`, `search_code`, `list_files`, `run_command`, `git_status/diff`) | Plan + `AGENTS.md` + any prior Test/Review/Accept feedback or merge conflicts | Code changes, unit/integration tests, resolved conflicts, passing local build/test run. |
| 4 | **`test`** | Deterministic build, lint & test verification | Read/Write tests + Exec (`run_command`, `read_file`, `edit_file`) | Issue + Acceptance Criteria + `.factory.yml` commands | Runs deterministic checks first and **short-circuits directly to rework on failure** (0 LLM tokens wasted); once green, verifies test coverage and emits `PASS`/`FAIL` + command logs. |
| 5a | **`code_review`** _(always)_ | Cold-context engineering quality review | Read-only (`git_diff`, `read_file`, `search_code`) | Issue + Spec + Plan + `git diff` (cold context) | `APPROVE` or `REJECT` with file/line-referenced findings. |
| 5b | **`security_review`** _(conditional)_ | Vulnerabilities, auth, secrets & protected paths | Read-only (`git_diff`, `read_file`, `search_code`) | Triggered when diff touches `protected_paths`, auth/security/migration/billing paths, or Plan flags `"security"` | `APPROVE` or `REJECT` with security findings & mitigations. |
| 5c | **`ux_ui_review`** _(conditional)_ | User flow, accessibility, states & visual consistency | Read-only (`git_diff`, `read_file`, `search_code`) | Triggered when diff touches UI/frontend paths (`*.tsx`, `*.vue`, `*.css`, `components/`, etc.) or Plan flags `"ui"` | `APPROVE` or `REJECT` with UX/UI findings. |
| 6 | **`accept`** | Pre-PR acceptance criteria gate | Read-only (`git_diff`, `read_file`) | Original Issue + Acceptance Criteria + `git diff` + Review & Test evidence | Criterion-by-criterion checklist verdict (`ACCEPT` → Publish PR & `status:ready-for-merge`, or `REJECT` → back to Build). |
| 7 | **`publish`** | Push branch & open/update Pull Request | Git + GitHub API | Verified worktree branch + phase handoff reports | Pushes branch, opens/updates PR with Test/Review/Accept summary, and sets `status:ready-for-merge`. |
| 8 | **`merge`** | Final external acceptance gate & merge | Isolated worktree + CLI agent / human | Published PR, diff, repo `.agents/skills/factory-merge/SKILL.md` | `approve` → merges PR & sets `status:done`; `request_changes` → comments feedback & sets `status:changes-requested`. |

### 5.2 Rework & Re-entry Rules
- **Internal Rejections (QA Gate, Specialist Reviewers, Internal UAT):** Route back to **Developer** with structured critique under a **shared cap of 3 rework cycles per run**. Exceeding 3 cycles (or the per-issue cost/token budget) labels the issue `status:needs-human` with a concise diagnostic report.
- **Out-of-Band Feedback (`status:changes-requested`):** Syncs `origin/main` (capturing any conflicts for autonomous resolution) and re-enters at **Architect** on the existing PR branch so design/plan updates are considered before **Developer → Pre-Review QA Gate → Specialist Reviewers → Internal UAT → PR update → `status:ready-for-uat`**.

---

## 6. Context Hygiene & Local AI Server Optimization

To maximize speed, quality, and reliability against a local AI server:

- **No LLM Reviews on Failing Builds:** The deterministic pre-review gate rejects broken builds/lint/tests before calling specialist reviewers.
- **Conditional Specialists:** Only run Security and UX/UI reviewers when the diff or Architect risk flags warrant them—keeping single-node local inference fast.
- **Stable System Prefixes:** Role system prompts sit statically at the top of each prompt so KV prefix caches hit across multi-turn tool loops.
- **Small, Forgiving Tool Surface (6–9 tools):** `read_file` (line-ranged), `edit_file`, `write_file`, `search_code` (`rg`), `list_files`, `run_command`, `git_status`, `git_diff`, `git_log`. Clear structured error messages let models self-correct malformed tool arguments.
- **Single-Model Residency by Default:** `factory.yml` defaults to a single resident model on the local AI server (`profile: local`) so all roles share loaded weights without thrashing VRAM/memory, while supporting per-role model overrides (`profile: local-split`) when desired.
- **Sequential Single-Worker Queue:** Matches single-node local AI server throughput naturally and eliminates cross-PR merge storms on evolving repos.

---

## 7. Target Repository Contract (`.factory.yml` & `AGENTS.md`)

Target repositories can include an optional `.factory.yml` (or supply an override in SoftwareFactory's config directory) to specify deterministic verification commands and sensitive `protected_paths`:

```yaml
# .factory.yml (optional in target repo)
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

- If `.factory.yml` is absent, SoftwareFactory auto-detects common stacks (`pyproject.toml` / `pytest`, `package.json` / `npm test`, `Cargo.toml` / `cargo test`, `go.mod` / `go test ./...`) and applies sensible default `protected_paths` (CI workflows, auth, security, migrations, billing, deploy/Dockerfiles).
- If the target repo contains an **`AGENTS.md`** (or `CLAUDE.md` fallback), SoftwareFactory automatically injects those repo-specific conventions into **Architect** and **Developer**.

---

## 8. Observability & Safety Guardrails

### 8.1 Clean GitHub Trail + Full Local Audit
- **On the GitHub Issue:** One live-updating status comment (edited in place as stages progress) showing current stage, rework cycle count, active PR link, and final status—preventing comment spam.
- **On the Pull Request:** Structured PR description containing:
  - `Closes #<issue>` link + prominent `⚠️ Protected Path Modified` warning banner whenever any `protected_paths` glob matched
  - Summary & Architect plan summary
  - Pre-review QA verification commands run + pass/fail evidence
  - Specialist review verdicts & findings (`code_reviewer`, plus `security_reviewer` / `ux_ui_reviewer` when triggered)
  - Internal UAT Acceptance Criteria checklist
- **Local Audit Store (SQLite + JSON artifacts):** Every run persists LangGraph checkpoints, full per-role transcripts, diffs, tool invocations, token counts (prompt/cached/completion), and estimated USD cost per role and per issue.

### 8.2 Guardrails (Enabled by Default in v1)
- **Per-Issue Cost & Token Cap:** Hard configurable ceiling (e.g., max tokens and max USD per issue run); breaches halt cleanly and label `status:needs-human`.
- **Max Tool Steps per Role:** Prevents infinite agent tool loops (e.g., max 25 tool calls for Developer, 15 for QA, 10 for read-only roles).
- **Command Timeouts:** Configurable per-command wall-clock timeout (default 120s) to kill hung tests or servers.
- **Worktree-Scoped Shell Safety Checks:** Every command runs with `cwd` locked to the issue's git worktree, rejecting obvious destructive escape patterns (e.g., writing/deleting paths outside the worktree, `rm -rf /`, force-pushing `main`, credential exfiltration). *(Full OS/network isolation upgrades to Docker in v2 via the `WorkspaceRunner` interface.)*

---

## 9. Milestone 1 Deliverables & Roadmap

### Milestone 1 (v1 MVP)
1. **Architecture & Configuration (`ARCHITECTURE.md`, `factory.example.yml`):** Complete spec and per-role local AI server YAML configuration via LiteLLM.
2. **Python Package & CLI/Daemon (`software_factory/`):**
   - GitHub client + hybrid issue metadata parser + deterministic priority/DAG scheduler.
   - `WorkspaceRunner` interface + `GitWorktreeRunner` implementation with autonomous `git merge origin/main` conflict capture.
   - 6-role LangGraph state machine with SQLite checkpointing, guardrails, and local audit logging.
   - CLI (`factory run`, `factory daemon`, `factory status`, `factory audit`, `factory init-labels`).
3. **Upstream Prompt Kit (`prompts/upstream/`):**
   - Reusable system/task prompt templates so any upstream frontier model outputs factory-ready GitHub Issues (`priority` labels, `depends_on`, verifiable Acceptance Criteria) and structured out-of-band UAT reviews (`changes-requested` feedback).
4. **Verification Suite:**
   - Automated unit & mocked-LLM LangGraph tests covering priority ordering, dependency blocking, PO/Architect out-of-order detection, internal self-review loops, retry-cap escalation, autonomous merge conflict resolution, and `status:changes-requested` rework.
   - Sandbox test-repo harness script to validate the full end-to-end loop against a disposable target repository.

### Future (v2+)
- `DockerWorkspaceRunner` (drop-in container isolation per target repo).
- Optional local-to-cloud escalation routing when a task exhausts local retries.
- Optional parallel worktree workers for disjoint modules and multi-repo fleet support.
