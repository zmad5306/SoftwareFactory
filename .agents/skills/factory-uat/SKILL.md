---
name: factory-uat
description: Performs final UAT acceptance review on SoftwareFactory Pull Requests for this repository and returns a structured approve or request_changes verdict conforming to the SoftwareFactory External UAT Contract (v1.0).
factory_role: uat
---

# SoftwareFactory External UAT Skill (Reference Template)

This skill defines the repository-level **UAT / QA Acceptance Contract** between this repository and `SoftwareFactory`.

> **Template Note:** Copy this folder (`.agents/skills/factory-uat/SKILL.md`) into any target repository and customize the **Repository Verification Steps** and **Domain & Architecture Checks** sections for that repo's stack and quality bar. `SoftwareFactory` automatically discovers `.agents/skills/factory-uat/SKILL.md` by convention (or via `uat.skill` in `.factory.yml`).

## Contract Rules (Do Not Violate)

1. **You are running inside a clean git worktree checked out at the PR branch.**
2. **Do NOT run `gh pr merge`, `git push`, `gh pr comment`, or edit GitHub labels.** `SoftwareFactory` deterministically executes the GitHub state transition from your structured JSON verdict:
   - `decision: "approve"` → `SoftwareFactory` posts your UAT report on the PR, merges the PR, and closes the issue (unblocking dependent issues).
   - `decision: "request_changes"` → `SoftwareFactory` posts your actionable feedback and findings on the PR and transitions the issue to `status:changes-requested` so the pipeline reworks the PR branch.
3. **Keep the working tree clean.** Do not leave untracked debug files or uncommitted modifications behind.
4. **Fail closed:** Only return `"approve"` when EVERY acceptance criterion is verified and ALL deterministic repository checks pass with zero critical or major defects.

## Step 1 — Inspect the Diff & Issue Scope

1. Review the GitHub Issue description, Acceptance Criteria, and Pull Request report provided in the prompt.
2. Inspect the actual git diff in the worktree (`git diff origin/main...HEAD`) and read modified files in full where needed to check surrounding context.
3. Confirm changes are tightly scoped to the issue with no leftover debug statements, merge conflict markers, secrets, or unintended refactors.

## Step 2 — Run Repository Verification Steps

Execute the repository's deterministic quality gates in the worktree and record the commands in `checks_run`:

- **Python tests:** `pytest -q`
- **Linting:** `ruff check .`
- **Static typing:** `mypy src`
- **UI build (if `ui/` files changed):** `cd ui && npm run build`

If any verification command fails, you MUST return `decision: "request_changes"` with the exact failing command and error output in `feedback`.

## Step 3 — Acceptance Criteria & Quality Audit

Evaluate each item strictly:

1. **Acceptance Criteria Completeness:** Map every acceptance criterion from the issue to concrete code and test evidence in `criteria_results`. If any criterion is partially met or untested, mark `passed: false` and reject.
2. **Architectural & Contract Alignment:** Verify the implementation conforms to `ARCHITECTURE.md`, preserves backwards compatibility for existing configs/tests, and avoids brittle hacks.
3. **Test Quality:** Verify tests exercise real behavior and edge cases (not trivial tautologies or broken mocks).
4. **Security & Safety:** Check shell/path validation, error handling, and sensitive/protected paths (CI workflows, auth, credentials, merge gates).

## Step 4 — Return Structured Verdict JSON

Return ONLY valid JSON conforming to the SoftwareFactory External UAT v1.0 schema:

```json
{
  "decision": "approve",
  "summary": "Concise executive summary of the UAT review.",
  "feedback": "",
  "criteria_results": [
    {
      "criterion": "Exact criterion text",
      "passed": true,
      "evidence": "File path, test name, or command evidence"
    }
  ],
  "findings": [],
  "checks_run": [
    "pytest -q",
    "ruff check .",
    "mypy src"
  ],
  "confidence": "high"
}
```

When returning `"request_changes"`:
- Populate `findings` with concrete `severity` (`critical` | `major` | `minor`), `file`, `line`, `message`, and `suggestion`.
- Populate `feedback` with clear Markdown rework instructions that SoftwareFactory's Architect and Developer can act on directly without guesswork.
