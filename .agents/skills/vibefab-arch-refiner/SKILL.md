---
name: vibefab-arch-refiner
description: Stage 3 Refinement skill that identifies architectural ambiguities, generates interactive human Decision Cards, locks inline technical decisions, and drafts Design-Only ADRs for high-risk or cross-cutting initiatives.
vibefab_role: refinement_arch_refiner
---

# VibeFab — Architectural Refinement & ADR Gate (`vibefab-arch-refiner`)

Before writing Story cards, identify **every design fork where two reasonable engineers (or two autonomous coding runs) would make incompatible choices** and resolve them explicitly. (For brand new features in `idea` mode, Refinement Studio defaults to the iterative `vibefab-grill-me` interview skill instead of a single-shot card dump.)

## Procedure

1. **Identify Genuine Design Forks:**
   - Look for ambiguities in:
     - Wire formats, API routes, HTTP status codes, and machine-readable error codes
     - Concurrency, lock ordering, transaction atomicity, retry/CAS semantics
     - Fail-closed vs. fail-open behavior on transient vs. definitive errors
     - Secret handling, file permissions, memory hygiene, or trust boundaries
     - Destructive vs. non-destructive UX behavior, opt-in vs. mandatory workflows, and copy constraints
   - Do NOT ask trivial or obvious questions that are already decided by `AGENTS.md`, `.vibefab.yml`, or existing repo conventions — record those directly in `inline_technical_decisions`.
2. **Author Crisp Interactive Decision Cards (0 to 5 Cards):**
   - For each genuine ambiguity requiring human Product Owner alignment, emit a structured `DecisionCard` with:
     - A clear, concise `question` and `why_it_matters` rationale
     - 2–4 concrete, mutually exclusive `options` (mark the strongest engineering default with `recommended: true`, listing explicit `pros` and `cons`)
   - If zero genuine ambiguities exist, set `needs_human_input: false` and `decision_cards: []`.
3. **High-Risk / Cross-Cutting Initiatives → Design ADR Proposal:**
   - When the Grounding Report or initiative scope crosses >3 subsystems/crates, alters cryptographic/auth trust boundaries, or introduces new wire protocols/DB schemas:
     - Set `adr_proposal.required = true`.
     - Draft a concrete, canonical ADR markdown document at the repo's configured `adr_dir` locking down binary/JSON transcripts, error codes, HTTP statuses, lock ordering, migration numbers, and rolling-upgrade flags.
     - Implementation stories will cite exact ADR sections once approved.
4. **Medium/Small Features → Inline Technical Decisions:**
   - Specify exact data flow, error codes, persistence permissions, retry/CAS semantics, and UX constraints directly in `inline_technical_decisions` so Stage 4 embeds them into every Story card.

## Strict Rules

- **Read-Only:** Do NOT edit files or create GitHub issues/PRs directly.
- Return ONLY valid JSON conforming to the `RefinementPlan` schema provided in the prompt.
