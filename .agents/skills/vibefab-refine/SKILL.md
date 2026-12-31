---
name: vibefab-refine
description: End-to-end VibeFab Refinement Studio procedure that transforms raw requirements, bug reports, security findings, or architectural ideas into Definition-of-Ready (DoR) verified GitHub Epics & Stories ready for autonomous coding agents.
vibefab_role: refinement_orchestrator
---

# VibeFab — Upstream Issue Refinement & Definition-of-Ready (DoR) Orchestrator

Use this skill whenever refining raw requirements, bug reports, security findings, or architectural ideas into execution-ready GitHub Epics and Stories for `VibeFab`.

## Core Philosophy

Most autonomous agent failures happen **before a single line of code is written** — caused by underspecified interfaces, hidden conflicts with in-flight PRs, missing negative/edge-case requirements, or unbounded scope.

Good refinement front-loads architectural decisions, explicit boundaries, and adversarial failure modes into the issue card so the autonomous implementing agent spends its tokens engineering and verifying, not guessing.

## Modular Stage Procedure

Execute refinement across six disciplined stages (each backed by a focused VibeFab sub-skill):

1. **Ground in Live Repository Reality (`vibefab-repo-scout`)** — Inspect `origin/<default_branch>`, read `AGENTS.md` / `GEMINI.md` / `CLAUDE.md`, `.vibefab.yml`, and any target-repo refinement overlay (`.agents/skills/vibefab-refinement/SKILL.md`), audit open PRs for collision hot spots, probe sequence counters (DB migrations, route counts), and catalog frozen boundaries.
2. **Clarify Design & ADR Gate (`vibefab-grill-me` / `vibefab-arch-refiner`)** — For brand new features (`mode: idea`), leverage the **Grill Me** skill (`vibefab-grill-me`) to walk down the feature's decision tree one question at a time (exploring the codebase instead of asking what code can answer, recommending an answer for each decision) until shared understanding is reached. For bugs, security findings, refactors, and existing-issue rescopes, use `vibefab-arch-refiner` to emit crisp Decision Cards; trigger a Design-Only ADR first when scope crosses multiple subsystems, trust boundaries, schemas, or wire formats.
3. **Slice Epics into Human-Recognizable, End-to-End Stories (`vibefab-story-slicer`)** — Enforce 1 Story = 1 complete capability = 1 green mergeable PR (~300–1,500 LOC, up to ~2,000 LOC when cohesive, ≤2–3 subsystems, ≤1 DB migration; VibeFab's multi-step `Build` decomposes seams internally on one branch), bottom-up layer dependency ordering, explicit acyclic `depends_on`, parallel lane flags, upfront sequence reservations, and canonical card structure including **Non-Goals & Frozen Boundaries** and **3–6 Adversarial Edge Cases**.
4. **Verify 10-Point Definition-of-Ready Gate (`vibefab-dor-auditor`)** — Run in a **fresh cold context** alongside deterministic checks to validate all 10 DoR gates and clean-room sanitization before anything moves to `status:ready`.
5. **Atomic GitHub Publishing (Control Plane)** — Never run `gh issue create` directly inside headless Refinement Studio turns; let VibeFab deterministically create the Epic, create Stories in topological order with resolved `depends_on: [#N]`, wire native GitHub Sub-issues, apply labels & milestones, and optionally open the Design ADR PR first.
6. **Continuous Refinement Loop (`vibefab-lesson-harvester`)** — Harvest recurring findings from Merge gate rejections and `status:needs-human` runs and promote them into standing repository invariants (`references/learned-invariants.md` or `.vibefab.yml`).

## Target-Repo Delegation & Agent Files

Always respect the target repository's 3-layer precedence:
- **Layer 1:** VibeFab core refinement skills & JSON contracts.
- **Layer 2:** Target repo `AGENTS.md` / `GEMINI.md` / `CLAUDE.md`, `.agents/rules/*.md`, and `.vibefab.yml` (`protected_paths`, `commands`, `refinement:`).
- **Layer 3:** Target repo overlay skill (`.agents/skills/vibefab-refinement/SKILL.md` or frontmatter `vibefab_role: refinement`) plus `references/learned-invariants.md`.
