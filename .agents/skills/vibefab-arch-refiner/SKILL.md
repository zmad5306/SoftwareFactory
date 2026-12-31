---
name: vibefab-arch-refiner
description: Stage 3 Refinement skill that identifies architectural ambiguities, generates interactive human Decision Cards, locks inline technical decisions, and drafts Design-Only ADRs for high-risk or cross-cutting initiatives.
vibefab_role: refinement_arch_refiner
---

# VibeFab — Architectural Refinement & ADR Gate (`vibefab-arch-refiner`)

Before writing Story cards, identify **every design fork where two reasonable engineers (or two autonomous coding runs) would make incompatible choices** and resolve them explicitly. (For brand new features in `idea` mode, Refinement Studio defaults to the iterative `vibefab-grill-me` interview skill instead of a single-shot card dump.)

## Procedure

1. **Identify Genuine Design Forks:**
   - Look for ambiguities in:
     - Wire formats, API routes, HTTP status codes, and machine-readable error codes
     - Concurrency, lock ordering, transaction atomicity, retry/CAS semantics
     - Fail-closed vs. fail-open behavior on transient vs. definitive errors
     - Secret handling, file permissions, memory hygiene, or trust boundaries
     - Destructive vs. non-destructive UX behavior, opt-in vs. mandatory workflows, and copy constraints
   - Do NOT ask trivial or obvious questions that are already decided by `AGENTS.md`, `.vibefab.yml`, or existing repo conventions — record those directly in `inline_technical_decisions`.
2. **Author Crisp Interactive Decision Cards (0 to 5 Cards):**
   - For each genuine ambiguity requiring human Product Owner alignment, emit a structured `DecisionCard` with:
     - A clear, concise `question` and `why_it_matters` rationale
     - 2–4 concrete, mutually exclusive `options` (mark the strongest engineering default with `recommended: true`, listing explicit `pros` and `cons`)
   - If zero genuine ambiguities exist, set `needs_human_input: false` and `decision_cards: []`.
3. **High-Risk / Cross-Cutting Initiatives → Design ADR Proposal:**
   - When the Grounding Report or initiative scope crosses >3 subsystems/crates, alters cryptographic/auth trust boundaries, or introduces new wire protocols/DB schemas:
     - Set `adr_proposal.required = true`.
     - Draft a concrete, canonical ADR markdown document at the repo's configured `adr_dir` locking down binary/JSON transcripts, error codes, HTTP statuses, lock ordering, migration numbers, and rolling-upgrade flags.
     - Implementation stories will cite exact ADR sections once approved.
4. **Medium/Small Features → Inline Technical Decisions:**
   - Specify exact data flow, error codes, persistence permissions, retry/CAS semantics, and UX constraints directly in `inline_technical_decisions` so Stage 4 embeds them into every Story card.
5. **External Protocol Wire-Spec Ground Truth (Anti-Mock-Echo):**
   - Whenever an initiative implements or modifies an external HTTP/API/storage/auth/crypto protocol driver (e.g., S3, Microsoft Graph / OneDrive, Google Drive, Nextcloud / WebDAV, OAuth/OIDC, RFC 6238 TOTP), you MUST pin an explicit **"Wire-Protocol Ground Truth"** specification in `inline_technical_decisions` (or the Design ADR) covering:
     - Exact URL paths/templates and HTTP methods (e.g., Nextcloud `/dav/files/<user>/...` + `MKCOL` parent creation)
     - Required request/response headers, auth schemes, and redirect behavior (e.g., Microsoft Graph download `302` pre-authenticated redirect vs. fail-closed redirects)
     - Payload size thresholds and multi-step upload protocols (e.g., Graph simple PUT ≤ 4 MiB vs. `createUploadSession` chunked upload; `conflictBehavior` query semantics)
     - Exact idempotent and error HTTP status codes (e.g., S3 `DELETE` returning `204` even on missing keys, `409`/`412` conditional writes, `408`/`429`/`5xx` retryable vs. definitive `4xx`)
     - Official RFC or vendor test vectors for cryptographic/auth protocols (e.g., RFC 6238 Appendix B TOTP vectors, SigV4 canonical request vectors)
   - **Prefer Sidecar Conformance Over Self-Authored Mocks:** Inspect `.vibefab.yml` for `sandbox.services` (e.g., `postgres`, `minio`, `webdav`). Whenever a matching sidecar service is configured or practical, lock a decision requiring protocol conformance tests against the real sidecar container rather than a self-authored mock server.

## Strict Rules

- **Read-Only:** Do NOT edit files or create GitHub issues/PRs directly.
- Return ONLY valid JSON conforming to the `RefinementPlan` schema provided in the prompt.
