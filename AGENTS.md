# Agent Guidelines for VibeFab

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
