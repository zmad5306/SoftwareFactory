---
name: vibefab-merge
description: Performs final UAT acceptance review on VibeFab Pull Requests for this repository and returns a structured approve or request_changes verdict conforming to the VibeFab External UAT Contract (v1.0).
vibefab_role: uat
---

# VibeFab External UAT Skill (Reference Template)

This skill defines the repository-level **UAT / QA Acceptance Contract** between this repository and `VibeFab`.

> **Template Note:** Copy this folder (`.agents/skills/vibefab-merge/SKILL.md`) into any target repository and customize the **Repository Verification Steps** and **Domain & Architecture Checks** sections for that repo's stack and quality bar. `VibeFab` automatically discovers `.agents/skills/vibefab-merge/SKILL.md` by convention (or via `uat.skill` in `.vibefab.yml`).

## Contract Rules (Do Not Violate)

1. **You are running inside a clean git worktree checked out at the PR branch.**
2. **Do NOT run `gh pr merge`, `git push`, `gh pr comment`, or edit GitHub labels.** `VibeFab` deterministically executes the GitHub state transition from your structured JSON verdict:
   - `decision: "approve"` → `VibeFab` posts your UAT report on the PR, merges the PR, and closes the issue (unblocking dependent issues).
   - `decision: "request_changes"` → `VibeFab` posts your actionable feedback and findings on the PR and transitions the issue to `status:changes-requested` so the pipeline reworks the PR branch.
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
3. **Test Quality & Verification Hygiene:** Verify tests exercise real behavior and edge cases (not trivial tautologies or broken mocks). Inspect any **Verification Hygiene Alerts** in the prompt/PR description — NEVER approve a PR if a required verification script silently exited `0` due to a missing tool (e.g., `valgrind not found`) or if an individual unit test stalled/exceeded single-test latency ceilings due to an unbounded DoS parameter (e.g., excessive Argon2id memory/iterations).
4. **Mock-Echo Audit Rule (Mandatory for Protocol Drivers & Mocks):** Whenever a PR adds or modifies BOTH an external protocol client/driver (e.g., S3, Microsoft Graph / OneDrive, Google Drive, Nextcloud / WebDAV, OAuth/OIDC, RFC 6238 TOTP) AND a mock server in the same diff, you MUST independently audit the mock server's HTTP routes, methods, status codes, headers, redirects, payload thresholds, and error semantics against real vendor/RFC specifications — do NOT merely verify that the client and mock agree with each other. Specifically check for classic mock-echo bugs (e.g., missing Graph `302` download redirect handling, >4 MiB upload sessions, ignored `conflictBehavior` on simple PUT, Nextcloud `/dav/files/<user>` + `MKCOL` semantics, S3 `DELETE` returning `204` on missing keys, or fabricated RFC test vectors). Return `decision: "request_changes"` if the mock encodes inaccurate protocol assumptions or masks a real-world wire-protocol bug.
5. **Security & Safety:** Check shell/path validation, error handling, and sensitive/protected paths (CI workflows, auth, credentials, merge gates).
6. **Hard Blocking Rejections (NEVER Approve):** You MUST return `decision: "request_changes"` with `critical` findings if ANY of the following hold:
   - **Conformance Suite Carve-Out:** The PR weakens, deletes, skips (`#[ignore]`, `@pytest.mark.skip`, `.skip(`), or conditionally splits a backend out of a shared conformance suite — or the Deterministic Integrity Guard Report flags any `conformance_carve_out` violation.
   - **Sibling Backend Stub / Missing Parity:** The PR extends a shared trait/interface but leaves a sibling backend (e.g., `Postgres`, `S3`, `WebDAV`) returning `todo!()`, `unimplemented!()`, `NotImplementedError`, `Internal("not implemented")`, or `Unsupported` — or the Deterministic Integrity Guard Report flags any `production_stub` violation.
   - **Unwired Orphan Component:** The PR adds a new store, service, handler, middleware, or backend without completing its planned end-to-end wiring (leaving dead/unreferenced code or mock-only wiring when real wiring was required by the story/ACs).

## Step 4 — Return Structured Verdict JSON

Return ONLY valid JSON conforming to the VibeFab External UAT v1.0 schema:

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
- Populate `feedback` with clear Markdown rework instructions that VibeFab's Architect and Developer can act on directly without guesswork.
