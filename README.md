# SoftwareFactory

An autonomous, GitHub-driven **6-role software factory** built with **Python**, **LangGraph**, and **LiteLLM**.

Hand it structured GitHub Issues (planned by a frontier model such as Neon), and SoftwareFactory schedules work by priority and dependency order, implements and tests changes in isolated git worktrees, runs fresh-context internal reviews and UAT, and opens Pull Requests ready for out-of-band acceptance—automatically reworking feedback and resolving merge conflicts without human intervention.

## Key Highlights

- **Two-Tier Model Architecture:** Designed for frontier planning & out-of-band review paired with **DeepSeek API** execution on Day 1 (`deepseek-reasoner` + `deepseek-chat`) and a zero-code-change config migration path to a **local Mac Mini** (Ollama / MLX / `llama-server`).
- **6-Role LangGraph Pipeline:** `Product Owner` → `Architect` → `Developer` → `Code Reviewer` → `QA Tester` → `Internal UAT Simulator`, each running in a fresh context window with structured handoffs.
- **GitHub Control Plane:** Deterministic DAG & priority scheduler using GitHub Labels (`status:ready`, `status:changes-requested`, `status:blocked`, `status:ready-for-uat`, `status:needs-human`) and PRs—never auto-merging to `main`.
- **Autonomous Rework & Conflict Resolution:** Out-of-band feedback (`status:changes-requested`) preempts new work, syncs `main`, resolves merge conflicts autonomously via the agents, and re-verifies before returning to UAT.

## Documentation

- Read the full v1 engineering specification in [`ARCHITECTURE.md`](./ARCHITECTURE.md).
