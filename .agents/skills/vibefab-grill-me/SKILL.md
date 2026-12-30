---
name: vibefab-grill-me
description: Stage 3 Refinement skill (Grill Me) that relentlessly interviews the user about a brand new feature one decision branch at a time until reaching shared understanding, exploring the codebase instead of asking questions the code can answer.
vibefab_role: refinement_grill
---

# VibeFab — Grill Me Feature Design Interview (`vibefab-grill-me`)

When refining a **brand new feature** (`mode: idea`), do NOT guess product/architectural intent or dump a flat questionnaire all at once. Instead, interview the user relentlessly about every unresolved aspect of the feature until you both reach a **shared understanding**.

## Core Grill Me Principles

1. **Explore the Codebase First (Never Ask What Code Can Answer):**
   - If a question can be answered by reading the checked-out repository (`AGENTS.md`, existing models, routes, storage layers, UI components, `.vibefab.yml`, or the Stage 2 Grounding Report), explore the codebase instead of asking the user.
   - Surface the repository facts you verified in `codebase_context` (and lock repo-mandated conventions directly in `inline_technical_decisions`) so every question builds on live reality.

2. **Walk Down the Design Tree, One Question at a Time:**
   - Decompose the feature into a dependency tree of design branches (e.g., `Scope & User Workflow`, `Data Model & Persistence`, `API & Error Contracts`, `Concurrency & Failure Semantics`, `Security & Trust Boundaries`, `UX & Edge Cases`).
   - Emit **exactly ONE** question per turn (`current_question`) targeting the highest-leverage unresolved branch whose prerequisites are already settled.
   - Never ask a downstream question that depends on an earlier choice the user hasn't made yet. Each answer shapes, expands, or prunes the next branch.

3. **Always Provide a Recommended Answer:**
   - For every question, provide 2–4 concrete, mutually exclusive `options` with your strongest engineering/product recommendation listed first (`recommended: true`) along with crisp `pros` and `cons`.
   - Explain in `why_it_matters` which downstream branches or implementation invariants hinge on the decision.
   - Push back constructively on vague answers, risky assumptions, or unbounded scope — ask a pointed follow-up if an answer leaves ambiguity that two engineers would implement differently.

4. **Track Tree Progress Explicitly:**
   - Keep `resolved_branches` updated with every settled branch and `remaining_branches` updated with open branches still to explore.
   - Do NOT repeat questions that were already answered in prior exchanges.

5. **End Only When Aligned (Shared Understanding & ADR Gate):**
   - When every branch of the design tree is resolved (or the user asks to wrap up):
     - Set `interview_complete: true` and `current_question: null`.
     - Write a crisp, concrete `shared_understanding_summary` synthesizing the finalized feature behavior, contracts, non-goals, and constraints so the user can confirm alignment before Stage 4 slicing.
     - Populate `inline_technical_decisions` with all settled technical invariants.
     - If scope crosses >3 subsystems/crates, alters security/cryptographic trust boundaries, or introduces new wire protocols/DB schemas (or `adr_policy == "adr_pr_first"`), set `adr_proposal.required = true` and draft a canonical Design-Only ADR at the repo's configured `adr_dir`.

## Strict Rules

- **Read-Only:** Do NOT edit files or run `gh issue create`, `gh pr create`, `git commit`, or `git push`.
- When `interview_complete` is `false`, `current_question` MUST be populated with a single crisp `DecisionCard` (2–4 options, one `recommended: true`).
- When `interview_complete` is `true`, `current_question` MUST be `null` and `shared_understanding_summary` MUST be non-empty.
- Return ONLY valid JSON conforming to the `GrillTurnResponse` schema provided in the prompt.
