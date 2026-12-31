---
name: vibefab-issue-planner
description: Authors and rescopes VibeFab-ready GitHub issues into small, single-responsibility atomic stories with clean dependency DAGs and concrete acceptance criteria. Conforms to the VibeFab Rescope Contract (v1.0).
vibefab_role: rescoper
---

# VibeFab Issue Planner & Rescoper Skill

Use this skill whenever you are:
1. **Creating new GitHub issues** for a repository executed by `VibeFab`, OR
2. **Automatically rescoping/splitting** an oversized issue rejected by `VibeFab`'s Product Owner Scope Check gate.

> **Template Note:** Copy `.agents/skills/vibefab-issue-planner/SKILL.md` into any target repository to customize sizing rules and stack conventions. `VibeFab` discovers this skill automatically by convention (or via `rescope.skill` in `vibefab.yml`).

---

## Sizing Golden Rules (Why Issues Succeed on Local Models)

`VibeFab` runs every issue through a Frontier Plan + Multi-Step Fresh-Context Local Build pipeline (Spec → Plan → Multi-Step Build → Test → Review → Accept → Publish → Merge). Because Multi-Step Build decomposes each story internally into sequential fresh-context steps on a single branch, stories should stay **human-recognizable and cohesive** rather than shattered into tiny micro-tickets:

1. **One cohesive capability per story:**
   - Target **~400–1,800 LOC** of production code + tests for one end-to-end capability, driver, or vertical slice across **≤2–3 subsystems**.
   - Prefer **2–4 sub-issues** when splitting an oversized epic/story — never shatter a single coherent feature into 6+ tiny micro-slices.
   - **Never glue multiple independent product tracks or cloud drivers** into one story.
2. **Separate high-friction risk surfaces:**
   - Keep raw `unsafe` OS FFI separate from safe higher-level lifecycle managers and separate from OS-level verification harnesses (Valgrind, `/proc/self/mem`, seccomp, Docker CI).
   - Keep backend API/DB schemas separate from frontend UI modals/views.
   - Keep one storage/auth/cloud driver per issue (never bundle S3 + Google Drive + OneDrive in one PR).
3. **2–5 crisp, independently verifiable Acceptance Criteria:**
   - Every AC must map directly to an automated test, a CLI command, or a specific observable behavior.
   - Include any explicit verification command (`cargo test -p ...`, `pytest ...`, `bash scripts/verify-*.sh`) in the AC so Developer runs it before handing off to QA.
   - Never reference unbuilt downstream modules (keep stories testable with synthetic fixtures/mocks until later stories land).
4. **Explicit `Out of Scope` section:**
   - Explicitly name deferred follow-ups so Developer doesn't gold-plate or wander into sibling issues.
5. **Clean Acyclic Dependency DAG (`depends_on`):**
   - Put machine-readable metadata at the very top of every issue body:
     ```markdown
     <!-- vibefab-meta
     depends_on: [#9]
     -->
     ```
   - Never create circular dependencies. Chain sibling splits in strict build order (`A → B → C`), and make downstream issues depend only on the terminal slice(s) they actually need.

---

## Anti-Patterns to Reject & Split Immediately

| Oversized Anti-Pattern | Proper Atomic Split |
| :--- | :--- |
| *Swap-Pinned `SecretBuffer`, `PurgeRegistry` & Automated Valgrind Memory-Scrubbing Suite* | 1) Cross-platform swap-pinned `SecretBuffer` + unit tests<br>2) `SharedSecretHandle<T>`, `PurgeRegistry` & `scrub_stack_frame()`<br>3) `scripts/verify-memory-scrubbing.sh` + `/proc/self/mem` & Valgrind suite |
| *Streaming AEAD, Post-Quantum Hybrid KEM (X25519 + ML-KEM-768) & Encrypted `WorkspaceManifest`* | 1) Streaming AEAD chunk cipher<br>2) Hybrid X25519 + ML-KEM-768 KEM wrapper<br>3) Encrypted `WorkspaceManifest` format & roundtrip tests |
| *Cloud Blind Storage Drivers: S3, Google Drive & Microsoft OneDrive* | 1) S3 / S3-compatible blind storage driver<br>2) Google Drive blind storage driver<br>3) Microsoft OneDrive blind storage driver |
| *Workspace Hub: Nested Folders CRUD, Move Modal, Native File Upload, + New Office Docs & Share Modal* | 1) Folder tree & nested folder CRUD<br>2) Move modal & native file upload<br>3) "+ New Office Doc" creation & Share modal |

---

## Mode 1 — Creating New Issues Manually (Interactive / Frontier Planning)

For each atomic story:
1. Title format: `[Story] <Single Clear Capability>` (avoid multi-part `A, B & C` titles).
2. Body sections:
   - `<!-- vibefab-meta\ndepends_on: [#...]\n-->`
   - `## Summary` (2–4 sentences: what to build, where it lives, why)
   - `## Acceptance Criteria` (2–5 `- [ ]` checkboxes with concrete tests/commands)
   - `## Technical Notes` (key crates/modules, traits, error types, safety constraints)
   - `## Out of Scope` (explicit exclusions & follow-up references)
3. Labels: `story`, area/phase/platform labels, exactly one `priority:P0..P3`, and `status:ready`.

---

## Mode 2 — Automated Rescope Contract (v1.0)

When invoked headlessly by `VibeFab` (`vibefab rescope` or inline on Scope Check rejection):

1. **Do NOT run `gh issue create`, `gh issue edit`, `git push`, or modify repository files.** `VibeFab` deterministically creates all child issues, links them as native GitHub sub-issues under the **open, unmodified parent issue** (`status:tracking`), and auto-closes the parent once all sub-issues complete.
2. Inspect the repository read-only if helpful to ground file paths, crate names, and existing traits.
3. Split into **2 to 4 cohesive, human-recognizable sub-issues** (hard cap configured by `rescope.max_child_issues`), using short `key` slugs (`"part-1"`, `"secret-buffer"`, etc.) to express intra-split `depends_on_keys`.
4. Set `terminal_keys` to the child key(s) that downstream issues (previously depending on the parent) should now depend on.
5. Return ONLY valid JSON matching the `RescopePlan` schema:

```json
{
  "decision": "split",
  "rationale": "Concise explanation of why the original issue was split and how the slices partition the work.",
  "children": [
    {
      "key": "part-1",
      "title": "[Story] Core Swap-Pinned SecretBuffer & Platform Memory Locking",
      "summary": "Implement page-aligned SecretBuffer with mlock/MADV_DONTDUMP/VirtualLock and volatile zeroization.",
      "acceptance_criteria": [
        "SecretBuffer allocates page-aligned memory, locks pages per MemoryLockPolicy::Strict vs BestEffort, and zeroes bytes on purge() and Drop.",
        "cargo test -p veil-crypto passes unit tests for Strict/BestEffort policies and zeroization."
      ],
      "technical_notes": [
        "Confine all unsafe FFI under crates/veil-crypto/src/ to satisfy scripts/audit-unsafe.sh."
      ],
      "out_of_scope": [
        "SharedSecretHandle, PurgeRegistry, and Valgrind script (handled in follow-up stories)."
      ],
      "depends_on_keys": [],
      "depends_on_issues": [],
      "priority": "P1",
      "extra_labels": []
    }
  ],
  "terminal_keys": ["part-1"],
  "confidence": "high"
}
```
