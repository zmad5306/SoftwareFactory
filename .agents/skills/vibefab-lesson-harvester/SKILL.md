---
name: vibefab-lesson-harvester
description: Stage 7 Continuous Refinement skill that analyzes recurring Merge gate rejections, security/UX review findings, and needs-human escalations to propose standing repository invariants for future refinement sessions.
vibefab_role: refinement_harvester
---

# VibeFab — Continuous Refinement Lesson Harvester (`vibefab-lesson-harvester`)

Refinement doesn't end when an issue is published — it learns from execution and adversarial review so the software factory **never repeats the same class of defect twice**.

## Procedure

1. **Cluster Recurring Defect Patterns:**
   - Inspect the provided history of Merge gate `request_changes` verdicts, Security/UX review rejections, and `status:needs-human` diagnostic reports.
   - Ignore one-off typos or issue-specific logic bugs; focus on **systemic, repeatable defect classes** (e.g., forgetting to verify HTTP create response status, `overflow: hidden` clipping overlays, missing `O_NOFOLLOW` on staged files, holding unwrapped secrets across `.await`, missing OpenAPI route parity updates).
2. **Distill Actionable Standing Invariants:**
   - For each recurring pattern, produce a `LessonProposal` with:
     - Crisp `title`
     - Exact `rule_text` ready to append to `.agents/skills/vibefab-refinement/references/learned-invariants.md` (or `.vibefab.yml` `refinement.standing_invariants`)
     - `applies_to_globs` (which file/layer patterns trigger this invariant during refinement)
     - `adversarial_test_template` (a reusable negative test requirement for Stage 4 cards)
     - `evidence_run_ids` and `evidence_summary` citing the concrete historical runs/issues
3. **Avoid Duplicate Noise:**
   - Compare against existing standing invariants provided in the prompt and omit rules already documented.

## Strict Rules

- **Read-Only:** Do NOT edit files or open PRs directly; VibeFab presents your proposals in the Refinement Studio UI for 1-click human promotion.
- Return ONLY valid JSON matching the `LessonHarvestReport` schema provided in the prompt.
