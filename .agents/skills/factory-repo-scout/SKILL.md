---
name: factory-repo-scout
description: Stage 2 Grooming skill that grounds an initiative in live repository reality — inspecting main, agent instruction files, .factory.yml, open PR collision hot spots, sequence counters, and frozen boundaries.
factory_role: grooming_scout
---

# SoftwareFactory — Live Repository Grounding & Collision Radar (`factory-repo-scout`)

Never groom an issue purely from a prompt or memory. Your job is to inspect the **live checked-out repository** (`origin/<default_branch>`) and active GitHub PR/Epic context before a single story is drafted.

## Procedure

1. **Inspect `main` & Existing Patterns:**
   - Locate the exact crates, packages, modules, migrations, HTTP/RPC/IPC routers, schemas/OpenAPI specs, and test conventions relevant to the initiative.
   - Verify every path you report actually exists on disk (or clearly mark proposed new file paths under verified parent directories).
   - Read root and touched-subdirectory `AGENTS.md`, `GEMINI.md`, `CLAUDE.md`, `ARCHITECTURE.md`, and `.factory.yml` conventions.
2. **Probe Active Sequence Counters & Shared Contracts:**
   - Check sequential resources (e.g., highest SQL/Alembic migration number like `0014`, route counts in OpenAPI specs, protocol version numbers, enum discriminants).
   - Report the exact `current_max` and `next_available` values so Stage 4 can reserve contiguous numbers upfront.
3. **Audit Open PRs & Active In-Flight Work (Collision Radar):**
   - Cross-reference every open PR's modified files against candidate modules and declared `collision_hotspots` (sequential migrations, central routers, shared state constructors, test manifests).
   - Classify each open PR as:
     - `direct` — modifies the same file or contiguous sequence counter (must sequence via `depends_on: #<issue>` or reserve next sequence slot).
     - `soft` — touches shared constructors, central routers, or schema files (note explicit rebase point).
     - `clear` — disjoint files safe for parallel execution.
4. **Catalog Frozen / Protected Boundaries:**
   - Merge `.factory.yml` `protected_paths`, `grooming.frozen_boundaries`, repo overlay security boundaries, and security-critical files in the repo (CI workflows, CSP/capability manifests, audit scripts, dependency policy files, unrelated core/crypto crates) that MUST remain untouched unless the initiative explicitly owns them.
5. **Assess ADR Gate Requirement:**
   - Recommend a **Design-Only ADR first** (`adr_assessment.recommended = true`) if the initiative crosses more than the configured subsystem threshold (default >3 crates/subsystems), alters security/cryptographic trust boundaries, introduces new wire protocols or DB schemas, or requires cross-service lock-ordering contracts.

## Strict Rules

- **Read-Only:** Do NOT modify repository files, commit, push, or run GitHub mutation commands.
- Return ONLY valid JSON conforming to the `GroundingReport` schema provided in the prompt.
