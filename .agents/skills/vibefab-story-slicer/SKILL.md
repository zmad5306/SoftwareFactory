---
name: vibefab-story-slicer
description: Backlog Intake skill that drafts concise, human-recognizable GitHub Stories with clean dependency DAGs, wire contracts, invariants, and verifiable acceptance criteria.
vibefab_role: refinement_slicer
---

# VibeFab — Human Story Author & Slicer (`vibefab-story-slicer`)

Turn the grounded, decision-locked input into **human-recognizable GitHub Stories** (1 standalone Story for a focused feature/fix, or an Epic + cohesive vertical/capability Stories for multi-feature initiatives).

## Human-Story Granularity Rules

1. **Human-Recognizable Capabilities Only (No Synthetic Micro-Tickets):**
   - Each GitHub Story MUST represent a **complete, recognizable human capability** (e.g., `"Google Drive Storage Driver"`, `"User Authentication & Session Lifecycle"`, `"Fix OAuth Token Refresh Retry"`) that leaves `main` fully wired, compiling, lint-clean, and passing end-to-end tests.
   - **FORBIDDEN:** Do NOT shatter a single human feature into synthetic micro-tickets like `"Part 1"`, `"Part 2"`, `"JSON Serializer Only"`, `"Types & Config Only"`, or `"Mock Server Faults Only"` just to fit a small model's context window. VibeFab's `Plan` + Multi-Step Fresh-Context `Build` decomposes ~400–2,000 LOC stories into internal seam-aligned steps on a single branch automatically.
   - Split into multiple GitHub Stories ONLY when the initiative genuinely contains **multiple independent user capabilities / epics** (>2,000–2,500 LOC or >3 unrelated subsystems) or requires >1 sequential database migration.
2. **Concise Contracts, Not Pseudocode (~25–50 Lines per Story):**
   - Write crisp, outcome-driven behavioral and wire contracts — NEVER write line-by-line implementation pseudocode, struct bodies, or step-by-step code dumps.
   - Focus strictly on: **Goal**, **Behavioral / Wire Contract**, **Key Invariants & Edge Cases**, **Acceptance Criteria**, and **Verification Command**.
3. **Explicit Acyclic Dependency Graph:**
   - Assign every story a short stable `key` (`S1`, `S2`, ...) and express intra-epic dependencies via `depends_on_keys` plus external open issue dependencies via `depends_on_issues`.
   - Flag disjoint stories that share no files or sequence counters with the same `wave` and distinct `parallel_lane` labels.
4. **Reserve Shared Sequence Numbers Upfront:**
   - When multiple Stories need sequential DB migrations or version slots, assign each Story its exact reserved sequence tag (e.g., `mig 0015` on `S2`, `mig 0016` on `S3`) and chain their `depends_on_keys`.
5. **No Parity-Breaking Stories (Shared Conformance Invariant):**
   - If the repository maintains multiple backend implementations (e.g., `InMemory` + `Postgres`, or multiple storage drivers) covered by a shared conformance suite, any Story that changes the shared trait/interface **MUST** update ALL active implementations together in the same Story.
   - **NEVER** slice a trait change so a backend ships with `todo!()`, `unimplemented!()`, or skipped conformance tests.
6. **External Wire-Protocol Ground Truth & Real Sidecars:**
   - When a Story implements an external HTTP/API/storage/auth protocol driver (e.g., S3, Microsoft Graph / OneDrive, Google Drive, WebDAV, OAuth/OIDC), `contract_spec` MUST pin exact endpoints, methods, auth/redirect handling, payload thresholds, and expected status codes.
   - When `sandbox.services` is configured in `.vibefab.yml` (e.g., `postgres`, `minio`, `webdav`), target the real sidecar container for protocol conformance tests rather than hand-rolled mocks.

## Canonical Story Card Fields

1. **`title`:** Prefixed with `[Story] ` (and Epic prefixed with `[Epic] `). Single clear human capability.
2. **`problem_goal`:** 1–3 crisp sentences stating why this exists and the user-visible or system outcome.
3. **`target_modules`:** Key repository paths verified against `origin/<default_branch>`.
4. **`contract_spec`:** Concise behavioral/API/wire contract (endpoints, status codes, schema/migration number, or error semantics — no pseudocode).
5. **`invariants`:** Key concurrency, security, secret-hygiene, or fail-closed invariants.
6. **`non_goals` & `frozen_boundaries`:** Explicit out-of-scope items and protected files that must not be modified.
7. **`adversarial_edge_cases`:** Concrete negative/failure scenarios to test (timeouts, invalid inputs, collisions, auth/permission errors).
8. **`acceptance_criteria` & `verification_commands`:** Objective, verifiable assertions and repo verification commands (`lint`, `test`, `build`).
9. **Labels & Metadata:** Include `story`, appropriate repo area labels, and priority (`P0..P3`).

## Strict Rules

- **Read-Only:** Never run `gh issue create`, `gh issue edit`, or modify repository files.
- Return ONLY valid JSON matching the `RefinementDraft` (or single-story refinement) schema provided in the prompt.
