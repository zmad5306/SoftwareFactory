# SoftwareFactory External UAT Skill Contract (v1.0)

SoftwareFactory supports automated final UAT / code-review acceptance by handing off a Pull Request worktree to an external CLI agent (starting with **Antigravity CLI (`agy`)**, extensible to any CLI provider).

## 1. Skill Discovery (Convention or Configuration)

Each target repository can define a standard Agent Skill (`SKILL.md` with YAML frontmatter) describing how to verify and accept PRs for that project.

### Precedence Order (Highest Wins)
1. **CLI flag:** `factory uat --skill <name-or-path>` or `factory run --uat-skill <name-or-path>`
2. **GitHub Issue override:** `uat_skill` / `uat.skill` in `<!-- factory-meta ... -->`, `UAT Skill:` line, or `uat-skill:<name>` label
3. **Target repo `.factory.yml`:**
   ```yaml
   uat:
     enabled: true
     skill: "factory-uat"   # skill name or relative path to SKILL.md
     provider: "antigravity"
     model: "gemini-4-neon"
     effort: "high"
   ```
4. **Factory `factory.yml`:** `external_uat.skill`
5. **Repository Convention (zero config):** SoftwareFactory automatically checks:
   - `.agents/skills/factory-uat/SKILL.md` *(recommended)*
   - `.agents/skills/uat-review/SKILL.md`
   - `.agents/skills/uat/SKILL.md`
   - `.factory/skills/uat/SKILL.md`
   - Any `.agents/skills/*/SKILL.md` whose YAML frontmatter sets `factory_role: uat`

## 2. Per-Issue Model & Effort Overrides

Issues can specify which external UAT provider, model, effort level, or skill to use. When omitted, SoftwareFactory applies its smart default: **Antigravity (`agy`) + Gemini Neon (`gemini-4-neon`) + `high` effort**.

### Option A — Inside `<!-- factory-meta ... -->` (or YAML frontmatter)
```markdown
<!-- factory-meta
depends_on: [#12]
uat:
  provider: antigravity
  model: neon          # neon | helium | carbon | hydrogen | argon | orchestrator | exact CLI slug
  effort: xhigh        # low | medium | high | xhigh | max
  skill: factory-uat
-->
```

Flat keys are also supported (`uat_provider`, `uat_model`, `uat_effort`, `uat_skill`).

### Option B — GitHub Labels (Overrides Issue Body)
- `uat-provider:antigravity`
- `uat-model:gemini-4-carbon`
- `uat-effort:xhigh`
- `uat-skill:factory-uat`

### Option C — Plain Markdown Lines
```markdown
UAT Model: neon
UAT Effort: high
```

## 3. Verdict Contract (Strict JSON)

The external UAT CLI runs inside the checked-out PR worktree and returns a single JSON object matching the v1.0 contract schema (enforced via `--json-schema` on Antigravity CLI):

```json
{
  "decision": "approve | request_changes",
  "summary": "Concise executive summary of the UAT review.",
  "feedback": "Actionable Markdown rework instructions when decision is request_changes (empty string when approve).",
  "criteria_results": [
    {
      "criterion": "Acceptance criterion text",
      "passed": true,
      "evidence": "Concrete file/test/command evidence"
    }
  ],
  "findings": [
    {
      "severity": "critical | major | minor",
      "file": "path/to/file",
      "line": 42,
      "message": "What is wrong",
      "suggestion": "How to fix it"
    }
  ],
  "checks_run": ["pytest -q"],
  "confidence": "high | medium | low"
}
```

### Deterministic Enforcement by SoftwareFactory
- **`decision == "approve"`**:
  - SoftwareFactory posts the structured UAT acceptance report as a PR comment.
  - When `auto_merge: true` (default), SoftwareFactory merges the PR (`squash` by default), deletes the `factory/*` branch, and transitions the issue to `status:done` (GitHub closes the issue via `Closes #<N>`, unblocking downstream `depends_on` issues).
- **`decision == "request_changes"`**:
  - SoftwareFactory posts the structured findings and `feedback` as a PR comment.
  - SoftwareFactory transitions the issue to `status:changes-requested` so the scheduler preempts new work and re-enters **Architect -> Developer -> QA -> Specialists -> Internal UAT** on the existing PR branch.
  - Guardrail: if automated UAT rejections exceed `external_uat.max_uat_rounds` (default `3`), SoftwareFactory escalates to `status:needs-human` instead of looping indefinitely.

## 4. Extensibility (Adding New CLI Providers)

1. **Zero-code via YAML (`provider: "command"`):** Configure any installed CLI tool in `factory.yml`:
   ```yaml
   external_uat:
     enabled: true
     provider: "command"
     providers:
       command:
         command:
           - "my-review-cli"
           - "--prompt-file"
           - "{prompt_file}"
           - "--schema-file"
           - "{schema_file}"
           - "--model"
           - "{model}"
           - "--effort"
           - "{effort}"
   ```
2. **Python Plugin (`ExternalUATProvider`):** Subclass `software_factory.uat.ExternalUATProvider` and register it with `software_factory.uat.default_uat_registry.register("my_tool", MyToolProvider)`.
