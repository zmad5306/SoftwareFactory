---
name: vibefab-refine
description: Lightweight Backlog Intake workflow that turns raw ideas, bug reports, or audit findings into concise, human-recognizable GitHub Stories ready for VibeFab's Frontier Plan + Multi-Step Local Build pipeline.
vibefab_role: refinement_orchestrator
---

# VibeFab — Backlog Intake Orchestrator (`vibefab-refine`)

Use this skill whenever turning raw feature ideas, bug reports, security advisories, or Holistic Audit findings into clean, human-recognizable GitHub Stories for `VibeFab`.

## Core Philosophy

Separate **Human Backlog Granularity** from **Local Execution Granularity**:
- **GitHub Issue = 1 coherent, human-recognizable Story → 1 complete PR** that leaves `main` fully wired and green.
- **Internal `Build` Steps:** VibeFab's `Plan` + Multi-Step Fresh-Context `Build` decomposes larger stories into sequential ~150–400 LOC steps on a single branch automatically — do **not** shatter a single human feature into synthetic micro-tickets (`"Part 1"`, `"Part 2"`, `"JSON Serializer Only"`).
- **Concise Contracts, Not Pseudocode:** Target ~25–50 lines per Story covering Goal, Behavioral/Wire Contract, Key Invariants/Edge Cases, Acceptance Criteria, and Verification Command.

## Two Crisp Intake Paths

1. **Quick Draft (1-Shot, Default)** — For bugs, audit findings, refactors, and clear features:
   - Run **deterministic repository grounding** (`0` Frontier tokens, <2s) to inspect `origin/<default_branch>`, `AGENTS.md`, `.vibefab.yml`, sequence counters, and open PRs.
   - Run **1 concise Frontier drafting pass** (`vibefab-story-slicer`) to produce 1 or more human-sized Stories with clean `depends_on` edges.
   - Validate with **deterministic structural checks** (non-empty titles/ACs, acyclic DAG, valid dependencies, frozen boundaries) — no cold-context Frontier 10-point DoR audit required.
   - Publish straight to GitHub (`status:ready` or `status:backlog`) via VibeFab's Control Plane.
2. **Guided Spec / Grill Me (Optional)** — For ambiguous new features or brand-new specs:
   - Run deterministic grounding (`0` Frontier tokens).
   - Run a short **Grill Me** interview (`vibefab-grill-me`) — 3–5 sharp product/architecture decisions (exploring the codebase instead of asking what code can answer), plus an optional 1-page Spec/ADR when scope crosses trust boundaries or schemas.
   - Draft concise human-sized Stories (`vibefab-story-slicer`), validate deterministically, and publish to GitHub.

## Target-Repo Delegation & Guardrails

- Respect target repository instructions (`AGENTS.md` / `GEMINI.md` / `CLAUDE.md`), `.vibefab.yml` (`protected_paths`, `commands`, `refinement:`), and any repo overlay (`.agents/skills/vibefab-refinement/SKILL.md`).
- **Control Plane Publishing:** Never run `gh issue create` directly inside headless Intake turns; return structured JSON so VibeFab publishes issues in topological order with resolved `depends_on: [#N]` links.
- Legacy cold-context DoR audit (`vibefab-dor-auditor`) and Lesson Harvesting (`vibefab-lesson-harvester`) remain available when explicitly enabled or invoked, but are not required in the default Backlog Intake flow.
