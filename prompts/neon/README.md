# Neon Prompt Kit

Reusable prompts for the **upstream frontier model (e.g., Neon)** in SoftwareFactory's two-tier workflow:

1. **[`issue_planner.md`](./issue_planner.md)** — Turn a product idea or feature specification into an `ARCHITECTURE.md` plus a dependency-ordered set of factory-ready GitHub Issues (`status:ready`, `priority:P0..P3`, `depends_on`, and testable Acceptance Criteria).
2. **[`uat_reviewer.md`](./uat_reviewer.md)** — Perform structured out-of-band UAT review on a Pull Request labeled `status:ready-for-uat`, deciding whether to merge/close as **Done** or post targeted rework feedback and apply `status:changes-requested`.
