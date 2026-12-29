---
name: factory-groom
description: End-to-end SoftwareFactory Grooming Studio procedure that transforms raw requirements, bug reports, security findings, or architectural ideas into Definition-of-Ready (DoR) verified GitHub Epics & Stories ready for autonomous coding agents.
factory_role: grooming_orchestrator
---

# SoftwareFactory — Upstream Issue Grooming & Definition-of-Ready (DoR) Orchestrator

Use this skill whenever grooming raw requirements, bug reports, security findings, or architectural ideas into execution-ready GitHub Epics and Stories for `SoftwareFactory`.

## Core Philosophy

Most autonomous agent failures happen **before a single line of code is written** — caused by underspecified interfaces, hidden conflicts with in-flight PRs, missing negative/edge-case requirements, or unbounded scope.

Good grooming front-loads architectural decisions, explicit boundaries, and adversarial failure modes into the issue card so the autonomous implementing agent spends its tokens engineering and verifying, not guessing.

## Modular Stage Procedure

Execute grooming across six disciplined stages (each backed by a focused SoftwareFactory sub-skill):

1. **Ground in Live Repository Reality (`factory-repo-scout`)** — Inspect `origin/<default_branch>`, read `AGENTS.md` / `GEMINI.md` / `CLAUDE.md`, `.factory.yml`, and any target-repo grooming overlay (`.agents/skills/factory-grooming/SKILL.md`), audit open PRs for collision hot spots, probe sequence counters (DB migrations, route counts), and catalog frozen boundaries.
2. **Resolve Architectural Ambiguities & ADR Gate (`factory-arch-refiner`)** — Surface every design fork where two reasonable engineers would diverge as crisp interactive Decision Cards; trigger a Design-Only ADR first when scope crosses multiple subsystems, trust boundaries, schemas, or wire formats.
3. **Slice Epics into Right-Sized, Independently Shippable Stories (`factory-story-slicer`)** — Enforce 1 Story = 1 green mergeable PR, bottom-up layer dependency ordering, strict scope ceilings (~150–400 LOC, 2–5 files, ≤1 DB migration), explicit acyclic `depends_on`, parallel lane flags, upfront sequence reservations, and canonical card structure including **Non-Goals & Frozen Boundaries** and **3–6 Adversarial Edge Cases**.
4. **Verify 10-Point Definition-of-Ready Gate (`factory-dor-auditor`)** — Run in a **fresh cold context** alongside deterministic checks to validate all 10 DoR gates and clean-room sanitization before anything moves to `status:ready`.
5. **Atomic GitHub Publishing (Control Plane)** — Never run `gh issue create` directly inside headless Grooming Studio turns; let SoftwareFactory deterministically create the Epic, create Stories in topological order with resolved `depends_on: [#N]`, wire native GitHub Sub-issues, apply labels & milestones, and optionally open the Design ADR PR first.
6. **Continuous Grooming Loop (`factory-lesson-harvester`)** — Harvest recurring findings from Merge gate rejections and `status:needs-human` runs and promote them into standing repository invariants (`references/learned-invariants.md` or `.factory.yml`).

## Target-Repo Delegation & Agent Files

Always respect the target repository's 3-layer precedence:
- **Layer 1:** SoftwareFactory core grooming skills & JSON contracts.
- **Layer 2:** Target repo `AGENTS.md` / `GEMINI.md` / `CLAUDE.md`, `.agents/rules/*.md`, and `.factory.yml` (`protected_paths`, `commands`, `grooming:`).
- **Layer 3:** Target repo overlay skill (`.agents/skills/factory-grooming/SKILL.md` or frontmatter `factory_role: grooming`) plus `references/learned-invariants.md`.
