# SoftwareFactory

An autonomous, GitHub-driven **6-role software factory** built with **Python**, **LangGraph**, and **LiteLLM**.

Hand it structured GitHub Issues (planned by a frontier model such as Neon), and SoftwareFactory schedules work by priority and dependency order, implements and tests changes in isolated git worktrees, runs fresh-context internal reviews and UAT, and opens Pull Requests ready for out-of-band acceptance—automatically reworking feedback and resolving merge conflicts without human intervention.

## Key Highlights

- **Two-Tier Model Architecture:** Designed for frontier planning & out-of-band review paired with **DeepSeek API** execution on Day 1 (`deepseek-reasoner` + `deepseek-chat`) and a zero-code-change config migration path to a **local Mac Mini** (Ollama / MLX / `llama-server`).
- **6-Role LangGraph Pipeline:** `Product Owner` → `Architect` → `Developer` → `Code Reviewer` → `QA Tester` → `Internal UAT Simulator`, each running in a fresh context window with structured handoffs and SQLite checkpoints.
- **GitHub Control Plane:** Deterministic DAG & priority scheduler using GitHub Labels (`status:ready`, `status:changes-requested`, `status:blocked`, `status:ready-for-uat`, `status:needs-human`) and PRs—never auto-merging to `main`.
- **Autonomous Rework & Conflict Resolution:** Out-of-band feedback (`status:changes-requested`) preempts new work, merges `origin/main`, resolves merge conflicts autonomously via the agents, and re-verifies before returning to UAT.

## Quickstart

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

cp factory.example.yml factory.yml
# Edit factory.yml with your target_repo ("owner/repo")

export DEEPSEEK_API_KEY="sk-..."
export GITHUB_TOKEN="ghp_..."   # or authenticate via `gh auth login`

# Initialize required status:* and priority:P0..P3 labels on the target repo
factory init-labels --config factory.yml

# Inspect the scheduled queue
factory status --config factory.yml

# Run the next highest-priority eligible issue (or a specific --issue N)
factory run --config factory.yml

# Or run continuously as a polling daemon
factory daemon --config factory.yml

# Inspect local SQLite audit trail & token/USD cost breakdown
factory audit --config factory.yml
```

## Sandbox End-to-End Verification (No API Key Required)

Run the disposable local git repository harness to watch the full 6-role LangGraph loop—including priority scheduling, dependency blocking, out-of-order detection, self-review rework, and autonomous merge conflict resolution—execute locally:

```bash
python scripts/run_sandbox_e2e.py
```

## Documentation & Prompts

- Full v1 engineering specification: [`ARCHITECTURE.md`](./ARCHITECTURE.md)
- Upstream Neon Prompt Kit (issue planner & out-of-band UAT reviewer): [`prompts/neon/README.md`](./prompts/neon/README.md)
