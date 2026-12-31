---
name: vibefab-story-slicer
description: Stage 4 Refinement skill that slices grounded, decision-locked initiatives into atomic, independently shippable Epics & Stories with acyclic dependency DAGs, frozen boundaries, adversarial edge cases, and canonical cards.
vibefab_role: refinement_slicer
---

# VibeFab — Atomic Story Slicer & Canonical Card Author (`vibefab-story-slicer`)

Decompose the grounded, decision-locked specification into a clean **Epic → Stories** hierarchy (or a single standalone Story for small self-contained fixes) optimized for autonomous coding agents to implement cleanly in **1–2 turns**.

## Seven Strict Slicing Rules

1. **One Story = One Green, Mergeable PR:**
   - Every Story MUST leave `main` compiling, formatted, lint-clean, and passing 100% of CI tests. Never split a Story so PR #1 breaks the build until PR #2 lands.
2. **Bottom-Up Dependency Ordering:**
   - Follow the target repository's `refinement.layer_order` when defined; otherwise sequence foundational contracts before consumers:
     1. Core types / crypto / wire formats
     2. Storage / DB migrations / server API / OpenAPI
     3. Shared client / CLI engine & integration tests
     4. Frontend / desktop IPC & UI + E2E tests
     5. Platform-specific OS hardening / CI gates
   - *Vertical-Slice Exception:* Self-contained UX fixes or tiny full-stack features (1 small endpoint + 1 modal) may be refined as a single atomic vertical-slice Story.
3. **Strict Scope Ceiling & Prior-Failure Decomposition Rule:**
   - Target **~150–400 LOC** across **2–5 focused files**.
   - Split any Story that introduces **more than 1 database migration**, modifies **more than 2–3 major subsystems**, or mixes unrelated concerns (e.g., refactoring + new feature, custom zero-dependency parser + HTTP/API client + full mock server + 20-test matrix, or multiple independent cloud/storage drivers).
   - **Small file count does NOT mean small scope:** 2–3 files totaling 1,500–2,000+ LOC (e.g. a zero-dep parser + full driver + stateful mock HTTP server + conformance suite) will exhaust local coding agents' turn and token budgets even if large legacy peer PRs exist on `main`.
   - **Mandatory Split on Prior Failure:** Whenever `Prior Autonomous Execution Failure History` shows that an existing issue ALREADY failed autonomous execution (token cap exceeded, repeated `Test` rejections for missing deliverables/tests, or rework exhaustion), you **MUST** split it into **2 to 4 independently green, mergeable stories (~250–500 LOC each)** chained via `depends_on_keys` (e.g. S1: config/types/parser + unit tests -> S2: core driver/service -> S3: mock server & full conformance/integration test suite). Do NOT keep it as 1 monolith story.
4. **Explicit Acyclic Dependency Graph & Parallel Lanes:**
   - Assign every story a short stable `key` (`S1`, `S2`, ...) and express intra-epic dependencies via `depends_on_keys` plus external open issue/PR dependencies via `depends_on_issues`.
   - Flag disjoint stories that share no files or sequence counters with the same `wave` and distinct `parallel_lane` labels so factory workers can run safely without merge conflicts.
5. **Reserve Shared Sequence Numbers Upfront:**
   - When multiple Stories need sequential DB migrations or version slots, assign each Story its exact reserved sequence tag (e.g., `mig 0015` on `S2`, `mig 0016` on `S3`) and strictly chain their `depends_on_keys`.
6. **No Parity-Breaking Stories (Shared Conformance Invariant):**
   - If the repository maintains dual or multiple backend implementations (e.g., `InMemory` + `Postgres`, or multiple storage/driver backends) covered by a shared conformance suite, any Story that adds or extends a method on the shared trait/interface **MUST** update ALL active backend implementations and any required schema migrations together in the same Story.
   - **NEVER** slice a trait change so that one backend ships with `todo!()`, `unimplemented!()`, `NotImplementedError`, or `Internal("not implemented")` / `Unsupported` stubs, and **NEVER** instruct or allow carving out, skipping (`#[ignore]`, `@pytest.mark.skip`, `.skip(`), or conditionally splitting tests in the shared conformance suite.
7. **Mandatory Epic Integration & Wiring Capstone Story:**
   - Whenever an Epic slices a subsystem or feature into **2 or more Stories**, you **MUST** include a final **Integration & Wiring Capstone Story** whose `depends_on_keys` includes all sibling implementation stories in that Epic.
   - The Capstone Story's Acceptance Criteria MUST explicitly verify:
     - Zero unwired orphan traits, stores, handlers, or `InMemory`-only islands remain in production code.
     - End-to-end live wiring is exercised by real integration tests (e.g., HTTP/RPC routers calling real stores, `main`/server startup wiring non-mock production backends, and full shared conformance suites green across every active backend).

## Mandatory Canonical Card Elements (Every Story)

1. **`title`:** Prefixed with `[Story] ` (and Epic prefixed with `[Epic] `). Single clear capability — avoid bundled `A, B & C` titles.
2. **`problem_goal`:** 2–3 crisp sentences explaining why this change exists and its concrete outcome.
3. **`target_modules`:** Exact repository paths verified against `origin/<default_branch>`.
4. **`contract_spec`:** Exact endpoints, HTTP status codes, JSON/binary fields, migration filename/number, or error codes.
   - **Mandatory "Wire-Protocol Ground Truth" Table (External Protocols):** Whenever a Story implements an external HTTP/API/storage/auth/crypto protocol driver (e.g., S3, Microsoft Graph / OneDrive, Google Drive, Nextcloud / WebDAV, OAuth/OIDC, RFC 6238 TOTP), `contract_spec` MUST include an explicit **"Wire-Protocol Ground Truth"** table pinning:
     - Exact endpoints/paths and HTTP methods
     - Required headers, auth flows, and redirect handling (e.g., Graph `302` download redirect vs. fail-closed redirects)
     - Payload size thresholds & session protocols (e.g., >4 MiB upload sessions, `conflictBehavior` semantics, `MKCOL` collection creation)
     - Idempotent and error status codes (e.g., S3 `DELETE` → `204` on missing keys, `412`/`409` CAS collisions)
     - Official RFC / vendor test vectors (never invented ad-hoc fixtures)
   - **Prefer Sidecar Conformance Over Self-Authored Mocks:** When `sandbox.services` is configured in `.vibefab.yml` (e.g., `postgres`, `minio`, `webdav`), target the real sidecar container (using its `expose_env` variables) for protocol conformance tests instead of asking the coding agent to hand-roll a mock server that can echo its own wrong assumptions.
5. **`invariants`:** Concurrency/lock ordering, secret/memory hygiene, fail-closed error semantics, and UX/copy rules (incorporating all repo standing invariants).
6. **`non_goals` & `frozen_boundaries`:** Explicitly list what is out of scope and every untouchable security/config file or crate so autonomous agents never over-engineer or loosen security configs.
7. **`adversarial_edge_cases` (3–6 Concrete Failure Modes):** Every story MUST require negative tests for concrete failure, race, cancellation, tamper/abuse, and boundary inputs (with expected error codes/statuses).
8. **`acceptance_criteria` & `verification_commands`:** Objective, verifiable assertions (never vague words like "works well" or "clean UI") naming exact test files and full repo verification commands (`lint`, `typecheck`, `test`, `build`, security audits).
9. **Labels & Metadata:** Include `story`, appropriate area/phase/platform labels from the repo taxonomy, exact priority (`P0..P3`), and optional `merge` gate effort overrides (e.g., `xhigh`) for security-critical stories.

## Strict Rules

- **Read-Only:** Never run `gh issue create`, `gh issue edit`, or modify repository files.
- Return ONLY valid JSON matching the `RefinementDraft` (or single-story refinement) schema provided in the prompt.
