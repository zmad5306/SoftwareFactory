# Agent Guidelines for SoftwareFactory

## Pull Request Workflow (Required)

- **Always open a Pull Request for code changes.** Whenever you implement a feature, fix a bug, or modify repository files, do not leave changes uncommitted or local-only:
  1. Create a descriptive branch off `main` (e.g. `fix/<short-slug>` or `feat/<short-slug>`). Never push directly to `main` unless the user explicitly asks.
  2. Stage and commit your verified changes with a clear commit message.
  3. Push the branch to `origin` (`git push -u origin <branch>`).
  4. Open a Pull Request against `main` via `gh pr create` (falling back to `gh api -X POST repos/{owner}/{repo}/pulls` if GraphQL writes are restricted) and share the PR URL with the user.
- Only skip pushing / opening a PR if the user explicitly asks to keep changes local or refrain from creating a PR.

## Build & Verification Checklist

- **Web UI changes (`ui/`):** Always run `npm run lint && npm run build` inside `ui/` and include the updated bundled assets under `src/software_factory/ui/static/` in the commit so `factory ui` serves the latest SPA.
- **Python changes (`src/`, `tests/`):** Run the relevant `pytest` suite along with `ruff check` and `mypy` on modified modules before opening the PR.
