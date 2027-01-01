# Agent Guidelines for VibeFab

## Core Architecture Principle (State Machine > Model Memory)

- **VibeFab is a deterministic state machine; local models are stateless, narrow transition workers.** Local models cannot reliably store massive state, track multi-step progress, or stay focused across long loops.
- **Three non-negotiable state invariants:**
  1. **Never lose state:** Persist plans, checkpoints, and progress durably on disk/git and push checkpoints to the remote feature branch (`origin/vibefab/issue-N-...`).
  2. **States are tracked as commits:** Record known-good code states as real git commits (`wip(step-...)`, `wip(retry): ...`, `wip: checkpoint ...`) and squash cleanly via `--force-with-lease` on `Publish`.
  3. **Roll back to a known-good state when off the rails:** Verify transitions deterministically and enforce monotonic progress — commit/advance on forward progress, `git reset --hard <last-good-commit>` on regressions (preserving build caches), and enforce hard anti-drift/focus guards.
- **Design litmus test:** Whenever implementing a feature or fixing a factory failure, move state *out* of the LLM's context window and *into* VibeFab's deterministic state machine; keep local worker prompts narrow and focused on the active transition (e.g., one `BuildStep` or a compact **Targeted Verification Repair** prompt without greenfield boilerplate or stale resolved errors).
- See [`ARCHITECTURE.md` §1.2](./ARCHITECTURE.md#12-core-design-paradigm-deterministic-state-machine--stateless-local-workers) for the full design paradigm.

## Pull Request Workflow (Required)

- **Always open a Pull Request for code changes.** Whenever you implement a feature, fix a bug, or modify repository files, do not leave changes uncommitted or local-only:
  1. Create a descriptive branch off `main` (e.g. `fix/<short-slug>` or `feat/<short-slug>`). Never push directly to `main` unless the user explicitly asks.
  2. Stage and commit your verified changes with a clear commit message.
  3. Push the branch to `origin` (`git push -u origin <branch>`).
  4. Open a Pull Request against `main` via `gh pr create` (falling back to `gh api -X POST repos/{owner}/{repo}/pulls` if GraphQL writes are restricted) and share the PR URL with the user.
  5. **Verify the PR is mergeable before hand-off.** Always run `gh pr view <number> --json mergeable,mergeStateStatus` (waiting briefly if `UNKNOWN`) and confirm `mergeable` is `MERGEABLE` with zero conflicts against `main`. If `origin/main` moved ahead and introduced conflicts (including bundled assets under `src/vibefab/ui/static/`), fetch and merge/rebase `origin/main`, resolve conflicts, re-run the build/tests, push, and re-verify `MERGEABLE` before handing off.
- Only skip pushing / opening a PR if the user explicitly asks to keep changes local or refrain from creating a PR.

## Build & Verification Checklist

- **Web UI changes (`ui/`):** Always run `npm run lint && npm run build` inside `ui/` and include the updated bundled assets under `src/vibefab/ui/static/` in the commit so `vibefab ui` serves the latest SPA.
- **Python changes (`src/`, `tests/`):** Run the relevant `pytest` suite along with `ruff check` and `mypy` on modified modules before opening the PR.
