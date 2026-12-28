# Upstream Prompt Kit

Reusable prompts for any **upstream frontier model** in SoftwareFactory's two-tier workflow:

1. **[`issue_planner.md`](./issue_planner.md)** — Turn a product idea or feature specification into an `ARCHITECTURE.md` plus a dependency-ordered set of factory-ready GitHub Issues (`status:ready`, `priority:P0..P3`, `depends_on`, optional `uat` model/effort overrides, and testable Acceptance Criteria).
2. **[`uat_reviewer.md`](./uat_reviewer.md)** — Manual out-of-band UAT prompt template for reviewing a Pull Request labeled `status:ready-for-uat`.
3. **[`uat_skill_contract.md`](./uat_skill_contract.md)** — Automated External UAT Skill Contract (v1.0) for wiring target repositories (`.agents/skills/factory-uat/SKILL.md` or `.factory.yml`) to Antigravity CLI (`agy`) or any extensible CLI provider.
