"""Unit and CLI tests for `vibefab dataset` (SFT/DPO extraction, redaction, and splitting)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from typer.testing import CliRunner

from vibefab.audit import AuditStore
from vibefab.cli import app
from vibefab.dataset import (
    DATASET_SCHEMA_VERSION,
    REDACTED_SECRET,
    DatasetExportOptions,
    _compact_messages_for_training,
    compute_dataset_stats,
    export_dataset,
    redact_secrets_in_text,
    redact_secrets_recursive,
)
from vibefab.models import RoleName, RunSummary, StatusLabel, TokenUsage


def _make_audit(tmp_path: Path) -> AuditStore:
    state_dir = tmp_path / ".vibefab-state"
    return AuditStore(
        db_path=state_dir / "audit.sqlite",
        artifacts_dir=state_dir / "runs",
    )


def _record_run(
    audit: AuditStore,
    *,
    run_id: str,
    issue_number: int,
    final_status: StatusLabel,
    target_repo: str = "owner/veil",
    issue_title: str = "Implement storage feature",
    is_rework: bool = False,
    started_offset_seconds: int = 0,
    pr_number: int | None = None,
) -> None:
    started_dt = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC) + timedelta(
        seconds=started_offset_seconds
    )
    finished_dt = started_dt + timedelta(seconds=60)
    resolved_pr = (100 + issue_number) if pr_number is None else pr_number
    audit.start_run(
        run_id=run_id,
        issue_number=issue_number,
        issue_title=issue_title,
        is_rework=is_rework,
        branch_name=f"vibefab/issue-{issue_number}",
        target_repo=target_repo,
    )
    audit.finish_run(
        RunSummary(
            run_id=run_id,
            target_repo=target_repo,
            issue_number=issue_number,
            issue_title=issue_title,
            is_rework=is_rework,
            final_status=final_status,
            branch_name=f"vibefab/issue-{issue_number}",
            pr_number=resolved_pr,
            pr_url=f"https://github.com/{target_repo}/pull/{resolved_pr}",
            rework_cycles=1 if is_rework else 0,
            usage=TokenUsage(prompt_tokens=1500, cached_tokens=500, completion_tokens=400),
            started_at=started_dt.isoformat(),
            finished_at=finished_dt.isoformat(),
        )
    )


def _sample_tool_transcript(
    *,
    user_prompt: str = "Implement helper normalize_key in src/keys.py",
    file_content: str = "def normalize_key(k: str) -> str:\n    return k.strip()\n",
    final_summary: str = "Implemented normalize_key and tests.",
    tool_output: str = "OK: Wrote 54 bytes to src/keys.py.",
) -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": "You are VibeFab Build phase."},
        {"role": "user", "content": user_prompt},
        {
            "role": "assistant",
            "content": "Writing src/keys.py now.",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "write_file",
                        "arguments": json.dumps(
                            {"path": "src/keys.py", "content": file_content}
                        ),
                    },
                }
            ],
        },
        {
            "role": "tool",
            "tool_call_id": "call_1",
            "name": "write_file",
            "content": tool_output,
        },
        {
            "role": "assistant",
            "content": json.dumps(
                {
                    "summary": final_summary,
                    "files_changed": ["src/keys.py"],
                    "local_checks_passed": True,
                }
            ),
        },
    ]


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return []
    return [json.loads(line) for line in text.splitlines() if line.strip()]


# ---------------------------------------------------------------------------
# 1. SFT Trajectory Extraction & Quality Filtering
# ---------------------------------------------------------------------------


def test_sft_extraction_filters_status_max_chars_errors_and_preserves_tool_calls(
    tmp_path: Path,
) -> None:
    audit = _make_audit(tmp_path)

    # Merged run (status:done) with Plan, winning Build (with tool_calls), deterministic Publish,
    # an errored event, and an oversized event exceeding max_chars.
    _record_run(
        audit,
        run_id="run-merged-1",
        issue_number=1,
        final_status=StatusLabel.DONE,
    )
    audit.record_role_event(
        run_id="run-merged-1",
        role=RoleName.PLAN,
        model="antigravity/gemini-helium",
        iteration=1,
        decision="proceed",
        usage=TokenUsage(prompt_tokens=800, cached_tokens=200, completion_tokens=250),
        transcript=[
            {"role": "system", "content": "You are VibeFab Plan."},
            {"role": "user", "content": "Plan issue #1"},
            {"role": "assistant", "content": '{"decision": "proceed", "files_to_modify": ["src/keys.py"]}'},
        ],
        structured_output={"decision": "proceed", "files_to_modify": ["src/keys.py"]},
    )
    audit.record_role_event(
        run_id="run-merged-1",
        role=RoleName.BUILD,
        model="openai/qwen4",
        iteration=2,
        decision="completed",
        usage=TokenUsage(prompt_tokens=1200, cached_tokens=300, completion_tokens=350),
        transcript=_sample_tool_transcript(),
        structured_output={"summary": "Implemented normalize_key.", "local_checks_passed": True},
    )
    # Deterministic local auto-merge event -> excluded from SFT
    audit.record_role_event(
        run_id="run-merged-1",
        role=RoleName.MERGE,
        model="deterministic-local-auto-merge",
        iteration=3,
        decision="approve",
        usage=TokenUsage(),
        transcript=[{"role": "system", "content": "Merged PR #101 locally"}],
        structured_output={"local_auto_merge": True, "merged": True},
    )
    # Error decision -> excluded from SFT
    audit.record_role_event(
        run_id="run-merged-1",
        role=RoleName.CODE_REVIEW,
        model="openai/qwen4",
        iteration=4,
        decision="error",
        usage=TokenUsage(prompt_tokens=400, completion_tokens=50),
        transcript=[
            {"role": "user", "content": "Review PR"},
            {"role": "assistant", "content": "Error parsing"},
        ],
        structured_output={"error": "parse error"},
    )
    # Oversized trajectory (> max_chars=2000) -> excluded from SFT
    audit.record_role_event(
        run_id="run-merged-1",
        role=RoleName.ACCEPT,
        model="openai/qwen4",
        iteration=5,
        decision="accept",
        usage=TokenUsage(prompt_tokens=3000, completion_tokens=200),
        transcript=[
            {"role": "system", "content": "You are Accept."},
            {"role": "user", "content": "X" * 2500},
            {"role": "assistant", "content": '{"decision": "accept"}'},
        ],
        structured_output={"decision": "accept"},
    )

    # Escalated run (status:needs-human) -> excluded when only_merged=True, included when False
    _record_run(
        audit,
        run_id="run-human-2",
        issue_number=2,
        final_status=StatusLabel.NEEDS_HUMAN,
        started_offset_seconds=120,
    )
    audit.record_role_event(
        run_id="run-human-2",
        role=RoleName.PLAN,
        model="openai/qwen4",
        iteration=1,
        decision="proceed",
        usage=TokenUsage(prompt_tokens=500, completion_tokens=150),
        transcript=[
            {"role": "system", "content": "You are Plan."},
            {"role": "user", "content": "Plan issue #2"},
            {"role": "assistant", "content": '{"decision": "proceed"}'},
        ],
        structured_output={"decision": "proceed"},
    )

    out_dir = tmp_path / "export-merged"
    result = export_dataset(
        audit,
        out_dir,
        DatasetExportOptions(
            target_repo="owner/veil",
            format="sft",
            only_merged=True,
            eval_split=0.0,
            max_chars_per_example=2000,
        ),
    )

    assert result.stats.sft_total == 2
    assert result.stats.sft_by_role == {"build": 1, "plan": 1}
    assert result.stats.sft_by_tier == {"frontier": 1, "local": 1}
    assert result.stats.skipped_reasons["run_not_merged"] == 1
    assert result.stats.skipped_reasons["deterministic_event"] == 1
    assert result.stats.skipped_reasons["non_winning_decision"] == 1
    assert result.stats.skipped_reasons["exceeds_max_chars"] == 1

    rows = _read_jsonl(out_dir / "sft_train.jsonl")
    assert len(rows) == 2
    build_row = next(r for r in rows if r["metadata"]["role"] == "build")
    msgs = build_row["messages"]
    assert [m["role"] for m in msgs] == ["system", "user", "assistant", "tool", "assistant"]
    assert msgs[2]["tool_calls"][0]["type"] == "function"
    assert msgs[2]["tool_calls"][0]["function"]["name"] == "write_file"
    assert msgs[3]["tool_call_id"] == "call_1"

    # With only_merged=False, issue #2's winning Plan event is included too.
    stats_all = compute_dataset_stats(
        audit,
        DatasetExportOptions(
            target_repo="owner/veil",
            format="sft",
            only_merged=False,
            max_chars_per_example=2000,
        ),
    )
    assert stats_all.sft_total == 3
    assert stats_all.sft_by_role == {"build": 1, "plan": 2}


# ---------------------------------------------------------------------------
# 2. DPO Preference Pairs (build_rework, merge_rework, review_calibration)
# ---------------------------------------------------------------------------


def test_dpo_extraction_all_three_pair_kinds(tmp_path: Path) -> None:
    audit = _make_audit(tmp_path)

    # --- Pair Kind 1: build_rework (within a single merged run) ---
    _record_run(
        audit,
        run_id="run-rework-10",
        issue_number=10,
        final_status=StatusLabel.DONE,
    )
    audit.record_role_event(
        run_id="run-rework-10",
        role=RoleName.BUILD,
        model="openai/qwen4",
        iteration=1,
        decision="completed",
        usage=TokenUsage(prompt_tokens=900, completion_tokens=200),
        transcript=_sample_tool_transcript(
            user_prompt="Implement safe_div(a, b) in math_ops.py",
            file_content="def safe_div(a, b):\n    return a / b\n",
            final_summary="Initial implementation missing zero check.",
        ),
        structured_output={"summary": "Initial build", "local_checks_passed": True},
    )
    audit.record_role_event(
        run_id="run-rework-10",
        role=RoleName.TEST,
        model="openai/qwen4",
        iteration=2,
        decision="fail",
        usage=TokenUsage(prompt_tokens=400, completion_tokens=100),
        transcript=[
            {"role": "user", "content": "Run tests"},
            {"role": "assistant", "content": '{"decision": "fail", "summary": "ZeroDivisionError"}'},
        ],
        structured_output={"decision": "fail", "summary": "ZeroDivisionError on b=0"},
    )
    audit.record_role_event(
        run_id="run-rework-10",
        role=RoleName.BUILD,
        model="openai/qwen4",
        iteration=3,
        decision="completed",
        usage=TokenUsage(prompt_tokens=950, completion_tokens=240),
        transcript=_sample_tool_transcript(
            user_prompt="Implement safe_div(a, b) in math_ops.py\nRework feedback: ZeroDivisionError",
            file_content="def safe_div(a, b):\n    if b == 0:\n        raise ValueError('zero')\n    return a / b\n",
            final_summary="Added explicit zero check and test.",
        ),
        structured_output={"summary": "Fixed build", "local_checks_passed": True},
    )

    # --- Pair Kind 2 & 3: merge_rework + review_calibration (issue #20 across 2 runs) ---
    _record_run(
        audit,
        run_id="run-20-attempt1",
        issue_number=20,
        final_status=StatusLabel.CHANGES_REQUESTED,
        started_offset_seconds=200,
    )
    audit.record_role_event(
        run_id="run-20-attempt1",
        role=RoleName.BUILD,
        model="openai/qwen4",
        iteration=1,
        decision="completed",
        usage=TokenUsage(prompt_tokens=1000, completion_tokens=250),
        transcript=_sample_tool_transcript(
            user_prompt="Verify Ed25519 signature in auth.rs",
            file_content="pub fn check(sig: &[u8]) -> bool { key.verify(msg, sig).is_ok() }",
            final_summary="Used key.verify() for signature check.",
        ),
        structured_output={"summary": "Used key.verify()", "local_checks_passed": True},
    )
    # Local security_review erroneously approves!
    audit.record_role_event(
        run_id="run-20-attempt1",
        role=RoleName.SECURITY_REVIEW,
        model="openai/qwen4",
        iteration=2,
        decision="approve",
        usage=TokenUsage(prompt_tokens=700, completion_tokens=120),
        transcript=[
            {"role": "system", "content": "You are VibeFab Security Review."},
            {"role": "user", "content": "Audit auth.rs diff for cryptographic flaws."},
            {
                "role": "assistant",
                "content": json.dumps(
                    {"decision": "approve", "summary": "Looks fine.", "findings": []}
                ),
            },
        ],
        structured_output={"decision": "approve", "summary": "Looks fine.", "findings": []},
    )
    # Frontier Merge catches the malleable Ed25519 signature bug!
    frontier_findings = [
        {
            "severity": "critical",
            "file": "auth.rs",
            "message": "Must use verify_strict() instead of verify() to reject malleable signatures.",
        }
    ]
    audit.record_role_event(
        run_id="run-20-attempt1",
        role=RoleName.MERGE,
        model="antigravity/gemini-4-neon",
        iteration=3,
        decision="request_changes",
        usage=TokenUsage(prompt_tokens=1200, completion_tokens=300),
        transcript=[
            {"role": "user", "content": "Review PR #120"},
            {"role": "assistant", "content": '{"decision": "request_changes"}'},
        ],
        structured_output={
            "verdict": {
                "decision": "request_changes",
                "summary": "Critical Ed25519 malleability vulnerability in auth.rs.",
                "findings": frontier_findings,
            }
        },
    )

    # Subsequent merged rework run for issue #20
    _record_run(
        audit,
        run_id="run-20-attempt2",
        issue_number=20,
        final_status=StatusLabel.DONE,
        is_rework=True,
        started_offset_seconds=500,
    )
    audit.record_role_event(
        run_id="run-20-attempt2",
        role=RoleName.BUILD,
        model="openai/qwen4",
        iteration=1,
        decision="completed",
        usage=TokenUsage(prompt_tokens=1100, completion_tokens=280),
        transcript=_sample_tool_transcript(
            user_prompt="Rework auth.rs to use verify_strict()",
            file_content="pub fn check(sig: &[u8]) -> bool { key.verify_strict(msg, sig).is_ok() }",
            final_summary="Switched to verify_strict() with malleability test.",
        ),
        structured_output={"summary": "Switched to verify_strict()", "local_checks_passed": True},
    )

    out_dir = tmp_path / "dpo-out"
    result = export_dataset(
        audit,
        out_dir,
        DatasetExportOptions(
            target_repo="owner/veil",
            format="both",
            only_merged=True,
            eval_split=0.0,
        ),
    )

    assert result.stats.dpo_total == 3
    assert result.stats.dpo_by_pair_kind == {
        "build_rework": 1,
        "merge_rework": 1,
        "review_calibration": 1,
    }

    dpo_rows = _read_jsonl(out_dir / "dpo_train.jsonl")
    by_kind = {r["metadata"]["pair_kind"]: r for r in dpo_rows}

    # Verify build_rework pair
    br = by_kind["build_rework"]
    assert br["metadata"]["rejecting_gate"] == "test"
    assert br["prompt"][-1]["content"] == "Implement safe_div(a, b) in math_ops.py"
    assert "ZeroDivisionError" not in br["prompt"][-1]["content"]
    assert "ValueError('zero')" in json.dumps(br["chosen"])
    assert "ValueError('zero')" not in json.dumps(br["rejected"])

    # Verify merge_rework pair
    mr = by_kind["merge_rework"]
    assert mr["metadata"]["rejected_run_id"] == "run-20-attempt1"
    assert mr["metadata"]["chosen_run_id"] == "run-20-attempt2"
    assert len(mr["metadata"]["merge_findings"]) == 1
    assert "verify_strict()" in mr["metadata"]["merge_findings"][0]["message"]
    assert "verify_strict" in json.dumps(mr["chosen"])
    assert "verify_strict" not in json.dumps(mr["rejected"])

    # Verify review_calibration pair
    rc = by_kind["review_calibration"]
    assert rc["metadata"]["role"] == "security_review"
    assert rc["metadata"]["frontier_role"] == "merge"
    assert rc["metadata"]["findings_count"] == 1
    chosen_json = json.loads(rc["chosen"][0]["content"])
    assert chosen_json["decision"] == "reject"
    assert chosen_json["findings"][0]["severity"] == "critical"
    rejected_json = json.loads(rc["rejected"][0]["content"])
    assert rejected_json["decision"] == "approve"

    # Also verify SFT excluded the superseded earlier build attempt in run-rework-10!
    sft_rows = _read_jsonl(out_dir / "sft_train.jsonl")
    issue10_builds = [
        r for r in sft_rows if r["metadata"]["issue_number"] == 10 and r["metadata"]["role"] == "build"
    ]
    assert len(issue10_builds) == 1
    assert "ValueError('zero')" in json.dumps(issue10_builds[0]["messages"])


# ---------------------------------------------------------------------------
# 3. Leak-Free Issue-Grouped Train/Eval Split
# ---------------------------------------------------------------------------


def test_leak_free_issue_grouped_train_eval_split(tmp_path: Path) -> None:
    audit = _make_audit(tmp_path)

    # Create 10 distinct issues, each with multiple SFT roles + a build_rework DPO pair.
    for num in range(1, 11):
        rid = f"run-split-{num}"
        _record_run(
            audit,
            run_id=rid,
            issue_number=num,
            final_status=StatusLabel.DONE,
            started_offset_seconds=num * 100,
        )
        audit.record_role_event(
            run_id=rid,
            role=RoleName.PLAN,
            model="openai/qwen4",
            iteration=1,
            decision="proceed",
            usage=TokenUsage(prompt_tokens=300, completion_tokens=100),
            transcript=[
                {"role": "user", "content": f"Plan issue #{num}"},
                {"role": "assistant", "content": f'{{"decision": "proceed", "plan_summary": "Issue {num}"}}'},
            ],
            structured_output={"decision": "proceed"},
        )
        audit.record_role_event(
            run_id=rid,
            role=RoleName.BUILD,
            model="openai/qwen4",
            iteration=2,
            decision="fail",
            usage=TokenUsage(prompt_tokens=400, completion_tokens=120),
            transcript=_sample_tool_transcript(
                user_prompt=f"Build issue #{num}",
                file_content=f"VAL = {num} # broken\n",
                final_summary="Broken draft",
            ),
            structured_output={"local_checks_passed": False},
        )
        audit.record_role_event(
            run_id=rid,
            role=RoleName.BUILD,
            model="openai/qwen4",
            iteration=3,
            decision="completed",
            usage=TokenUsage(prompt_tokens=450, completion_tokens=150),
            transcript=_sample_tool_transcript(
                user_prompt=f"Build issue #{num}",
                file_content=f"VAL = {num}\n",
                final_summary=f"Completed issue #{num}",
            ),
            structured_output={"local_checks_passed": True},
        )

    out_a = tmp_path / "split-a"
    out_b = tmp_path / "split-b"
    opts = DatasetExportOptions(
        target_repo="owner/veil",
        format="both",
        eval_split=0.2,
        seed=42,
    )
    res_a = export_dataset(audit, out_a, opts)
    res_b = export_dataset(audit, out_b, opts)

    assert res_a.manifest["splits"]["total_issues"] == 10
    assert res_a.manifest["splits"]["eval_issues"] == 2
    assert res_a.manifest["splits"]["train_issues"] == 8

    sft_train_issues = {r["metadata"]["issue_number"] for r in _read_jsonl(out_a / "sft_train.jsonl")}
    sft_eval_issues = {r["metadata"]["issue_number"] for r in _read_jsonl(out_a / "sft_eval.jsonl")}
    dpo_train_issues = {r["metadata"]["issue_number"] for r in _read_jsonl(out_a / "dpo_train.jsonl")}
    dpo_eval_issues = {r["metadata"]["issue_number"] for r in _read_jsonl(out_a / "dpo_eval.jsonl")}

    # Zero overlap within SFT, within DPO, AND across SFT vs DPO!
    assert sft_train_issues.isdisjoint(sft_eval_issues)
    assert dpo_train_issues.isdisjoint(dpo_eval_issues)
    assert sft_train_issues == dpo_train_issues
    assert sft_eval_issues == dpo_eval_issues
    assert len(sft_eval_issues) == 2
    assert len(sft_train_issues) == 8

    # Deterministic repeatability with same seed
    assert res_b.manifest["splits"] == res_a.manifest["splits"]
    sft_eval_b = {r["metadata"]["issue_number"] for r in _read_jsonl(out_b / "sft_eval.jsonl")}
    assert sft_eval_b == sft_eval_issues


# ---------------------------------------------------------------------------
# 4. Deterministic Secret Redaction
# ---------------------------------------------------------------------------


def test_secret_redaction_scrubs_all_sensitive_patterns_in_export(tmp_path: Path) -> None:
    pem_key = (
        "-----BEGIN PRIVATE KEY-----\n"
        "MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKgwggSkAgEAAoIBAQC1234567890\n"
        "-----END PRIVATE KEY-----"
    )
    gh_pat = "ghp_1234567890abcdefABCDEF1234567890abcd"
    bearer_tok = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.superSecretPayload"
    discord_url = "https://discord.com/api/webhooks/123456789012345678/AbCdEfGhIjKlMnOpQrStUvWxYz0123456789"
    pg_dsn = "postgres://admin:UltraSecretPass99@db.internal:5432/prod"

    sample_text = (
        f"key:\n{pem_key}\n"
        f"token={gh_pat}\n"
        f"Authorization: Bearer {bearer_tok}\n"
        f"webhook={discord_url}\n"
        f"DATABASE_URL={pg_dsn}\n"
    )
    scrubbed, count = redact_secrets_in_text(sample_text)
    assert count >= 5
    assert "MIIEvgIBADAN" not in scrubbed
    assert gh_pat not in scrubbed
    assert bearer_tok not in scrubbed
    assert "AbCdEfGhIjKlMnOpQrStUvWxYz" not in scrubbed
    assert "UltraSecretPass99" not in scrubbed
    assert f"postgres://admin:{REDACTED_SECRET}@db.internal:5432/prod" in scrubbed
    assert f"Authorization: Bearer {REDACTED_SECRET}" in scrubbed
    assert scrubbed.count(REDACTED_SECRET) >= 5

    # Recursive scrub across nested tool args + metadata during full export
    audit = _make_audit(tmp_path)
    _record_run(
        audit,
        run_id="run-secret-1",
        issue_number=99,
        final_status=StatusLabel.DONE,
        issue_title=f"Fix webhook {discord_url}",
    )
    audit.record_role_event(
        run_id="run-secret-1",
        role=RoleName.BUILD,
        model="openai/qwen4",
        iteration=1,
        decision="completed",
        usage=TokenUsage(prompt_tokens=600, completion_tokens=150),
        transcript=_sample_tool_transcript(
            user_prompt=f"Connect with {pg_dsn} and Bearer {bearer_tok}",
            file_content=f"PEM = '''{pem_key}'''\nTOKEN = '{gh_pat}'\n",
            tool_output=f"OK webhook={discord_url}",
        ),
        structured_output={"summary": "Done"},
    )

    out_dir = tmp_path / "redacted-out"
    res = export_dataset(
        audit,
        out_dir,
        DatasetExportOptions(
            target_repo="owner/veil",
            format="sft",
            eval_split=0.0,
            redact_secrets=True,
        ),
    )
    assert res.redactions_applied >= 6
    assert res.manifest["redactions_applied"] == res.redactions_applied
    raw_jsonl = (out_dir / "sft_train.jsonl").read_text(encoding="utf-8")
    for leak in ("MIIEvgIBADAN", gh_pat, bearer_tok, "AbCdEfGhIjKlMnOpQrStUvWxYz", "UltraSecretPass99"):
        assert leak not in raw_jsonl
    assert REDACTED_SECRET in raw_jsonl

    # Verify redact_secrets_recursive handles tuples/lists/dicts cleanly
    nested_out, nested_cnt = redact_secrets_recursive({"a": [gh_pat], "b": (pg_dsn,)})
    assert nested_cnt == 2
    assert nested_out["a"][0] == REDACTED_SECRET
    assert nested_out["b"] == (f"postgres://admin:{REDACTED_SECRET}@db.internal:5432/prod",)


# ---------------------------------------------------------------------------
# 5. CLI Commands: `vibefab dataset stats` and `vibefab dataset export`
# ---------------------------------------------------------------------------


def test_cli_dataset_stats_and_export_end_to_end(tmp_path: Path) -> None:
    state_dir = tmp_path / ".vibefab-state"
    cfg_path = tmp_path / "vibefab.yml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "target_repo": "owner/veil",
                "state_dir": str(state_dir),
            }
        ),
        encoding="utf-8",
    )

    audit = AuditStore(db_path=state_dir / "audit.sqlite", artifacts_dir=state_dir / "runs")
    # Populate two repos so --repo vs --all-repos filtering is tested end-to-end.
    _record_run(
        audit,
        run_id="run-cli-1",
        issue_number=1,
        final_status=StatusLabel.DONE,
        target_repo="owner/veil",
    )
    audit.record_role_event(
        run_id="run-cli-1",
        role=RoleName.BUILD,
        model="openai/qwen4",
        iteration=1,
        decision="completed",
        usage=TokenUsage(prompt_tokens=1000, cached_tokens=200, completion_tokens=300),
        transcript=_sample_tool_transcript(
            user_prompt="Use token ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234567890",
        ),
        structured_output={"local_checks_passed": True},
    )
    _record_run(
        audit,
        run_id="run-cli-other",
        issue_number=2,
        final_status=StatusLabel.DONE,
        target_repo="owner/other",
    )
    audit.record_role_event(
        run_id="run-cli-other",
        role=RoleName.PLAN,
        model="openai/qwen4",
        iteration=1,
        decision="proceed",
        usage=TokenUsage(prompt_tokens=400, completion_tokens=100),
        transcript=[
            {"role": "user", "content": "Plan other repo"},
            {"role": "assistant", "content": '{"decision": "proceed"}'},
        ],
        structured_output={"decision": "proceed"},
    )

    runner = CliRunner()

    # 1. `vibefab dataset stats` (Rich table output)
    res_table = runner.invoke(app, ["dataset", "stats", "--config", str(cfg_path)])
    assert res_table.exit_code == 0, res_table.output
    assert "VibeFab Dataset Stats" in res_table.output
    assert "SFT Trajectories" in res_table.output
    assert "build_rework" in res_table.output

    # 2. `vibefab dataset stats --json` (repo-scoped vs --all-repos)
    res_json = runner.invoke(app, ["dataset", "stats", "--config", str(cfg_path), "--json"])
    assert res_json.exit_code == 0, res_json.output
    parsed_stats = json.loads(res_json.output)
    assert parsed_stats["target_repo"] == "owner/veil"
    assert parsed_stats["sft_total"] == 1
    assert parsed_stats["readiness_status"] == "collecting"

    res_json_all = runner.invoke(
        app, ["dataset", "stats", "--config", str(cfg_path), "--all-repos", "--json"]
    )
    assert res_json_all.exit_code == 0, res_json_all.output
    parsed_all = json.loads(res_json_all.output)
    assert parsed_all["all_repos"] is True
    assert parsed_all["sft_total"] == 2

    # 3. `vibefab dataset export`
    out_dir = tmp_path / "exported-ds"
    res_exp = runner.invoke(
        app,
        [
            "dataset",
            "export",
            "--config",
            str(cfg_path),
            "--out",
            str(out_dir),
            "--all-repos",
            "--format",
            "both",
            "--eval-split",
            "0.5",
            "--seed",
            "7",
        ],
    )
    assert res_exp.exit_code == 0, res_exp.output
    assert "VibeFab Dataset Export Summary" in res_exp.output
    assert (out_dir / "sft_train.jsonl").is_file()
    assert (out_dir / "sft_eval.jsonl").is_file()
    assert (out_dir / "dpo_train.jsonl").is_file()
    assert (out_dir / "dpo_eval.jsonl").is_file()
    manifest_file = out_dir / "manifest.json"
    assert manifest_file.is_file()

    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    assert manifest["schema_version"] == DATASET_SCHEMA_VERSION
    assert manifest["redactions_applied"] == 1
    assert manifest["splits"]["total_issues"] == 2
    assert manifest["splits"]["train_issues"] == 1
    assert manifest["splits"]["eval_issues"] == 1

    # Invalid --format returns exit code 2
    res_bad = runner.invoke(
        app,
        ["dataset", "export", "--config", str(cfg_path), "--out", str(out_dir), "--format", "csv"],
    )
    assert res_bad.exit_code == 2


# ---------------------------------------------------------------------------
# 6. Deterministic Tool-Output Compaction & Strict-Drop Opt-Out
# ---------------------------------------------------------------------------


def _large_multiturn_transcript(
    *,
    system_text: str = "You are VibeFab Build phase.",
    user_text: str = "Implement storage indexing and verify all tests pass.",
    tool_turns: int = 6,
    tool_blob_chars: int = 25_000,
    final_assistant_json: str | None = None,
    code_snippet: str = "pub fn index_entry(k: &str) -> usize { k.len() }",
) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_text},
        {"role": "user", "content": user_text},
    ]
    for i in range(1, tool_turns + 1):
        call_id = f"call_{i}"
        messages.append(
            {
                "role": "assistant",
                "content": f"Step {i}: inspecting file and running verification ({code_snippet}).",
                "tool_calls": [
                    {
                        "id": call_id,
                        "type": "function",
                        "function": {
                            "name": "read_file" if i < tool_turns else "run_command",
                            "arguments": json.dumps(
                                {
                                    "path": f"src/mod_{i}.rs",
                                    "snippet": code_snippet,
                                }
                            ),
                        },
                    }
                ],
            }
        )
        head_tag = f"HEAD_MARKER_{i}::"
        tail_tag = f"::TAIL_MARKER_{i}"
        pad_len = max(0, tool_blob_chars - len(head_tag) - len(tail_tag))
        messages.append(
            {
                "role": "tool",
                "tool_call_id": call_id,
                "name": "read_file" if i < tool_turns else "run_command",
                "content": f"{head_tag}{'L' * pad_len}{tail_tag}",
            }
        )
    messages.append(
        {
            "role": "assistant",
            "content": final_assistant_json
            or json.dumps(
                {
                    "summary": f"Completed work: {code_snippet}",
                    "files_changed": ["src/mod_1.rs"],
                    "local_checks_passed": True,
                }
            ),
        }
    )
    return messages


def test_tool_output_compaction_preserves_supervision_and_rescues_large_trajectories(
    tmp_path: Path,
) -> None:
    # 1. Direct unit test of `_compact_messages_for_training` Pass 1 + Pass 2
    raw_msgs = _large_multiturn_transcript(tool_turns=6, tool_blob_chars=25_000)
    orig_snapshot = json.loads(json.dumps(raw_msgs))

    # Pass 1 shrinks each 25 KB tool turn to <= 3000 chars while leaving total well under 128 KB.
    compacted_p1, was_compacted_p1 = _compact_messages_for_training(
        raw_msgs,
        max_chars=128_000,
        max_tool_result_chars=3_000,
    )
    assert was_compacted_p1 is True
    # Input list/dicts must never be mutated in place.
    assert raw_msgs == orig_snapshot
    # Every system, user, and assistant message (including tool_calls) must remain 100% identical.
    for orig, comp in zip(raw_msgs, compacted_p1, strict=True):
        if orig["role"] != "tool":
            assert comp == orig
        else:
            assert len(comp["content"]) <= 3_000
            assert "HEAD_MARKER_" in comp["content"]
            assert "TAIL_MARKER_" in comp["content"]
            assert "chars for training] ..." in comp["content"]

    # Pass 2: tight max_chars forces older tool messages (indices 0..2) down to <= 500 chars
    # while keeping the last 3 tool messages at full max_tool_result_chars (3000).
    compacted_p2, was_compacted_p2 = _compact_messages_for_training(
        raw_msgs,
        max_chars=12_000,
        max_tool_result_chars=3_000,
    )
    assert was_compacted_p2 is True
    tool_msgs_p2 = [m for m in compacted_p2 if m["role"] == "tool"]
    assert len(tool_msgs_p2) == 6
    for older in tool_msgs_p2[:-3]:
        assert len(older["content"]) <= 500
        assert "HEAD_MARKER_" in older["content"]
        assert "TAIL_MARKER_" in older["content"]
    for recent in tool_msgs_p2[-3:]:
        assert 500 < len(recent["content"]) <= 3_000

    # 2. End-to-end SFT export rescues 150 KB build + 145 KB code_review + 160 KB security_review
    audit = _make_audit(tmp_path)
    _record_run(audit, run_id="run-big-1", issue_number=31, final_status=StatusLabel.DONE)

    build_transcript = _large_multiturn_transcript(
        system_text="You are VibeFab Build.",
        user_text="Build feature #31.",
        tool_turns=6,
        tool_blob_chars=25_000,  # ~150 KB raw
    )
    code_review_transcript = _large_multiturn_transcript(
        system_text="You are VibeFab Code Review.",
        user_text="Review diff for #31.",
        tool_turns=5,
        tool_blob_chars=29_000,  # ~145 KB raw
        final_assistant_json=json.dumps({"decision": "approve", "summary": "Clean.", "findings": []}),
    )
    sec_review_transcript = _large_multiturn_transcript(
        system_text="You are VibeFab Security Review.",
        user_text="Audit crypto diff for #31.",
        tool_turns=6,
        tool_blob_chars=27_000,  # ~162 KB raw
        final_assistant_json=json.dumps({"decision": "approve", "summary": "Safe.", "findings": []}),
    )
    audit.record_role_event(
        run_id="run-big-1",
        role=RoleName.BUILD,
        model="openai/qwen4",
        iteration=1,
        decision="completed",
        usage=TokenUsage(prompt_tokens=20_000, completion_tokens=1_200),
        transcript=build_transcript,
        structured_output={"local_checks_passed": True},
    )
    audit.record_role_event(
        run_id="run-big-1",
        role=RoleName.CODE_REVIEW,
        model="openai/qwen4",
        iteration=2,
        decision="approve",
        usage=TokenUsage(prompt_tokens=18_000, completion_tokens=800),
        transcript=code_review_transcript,
        structured_output={"decision": "approve", "findings": []},
    )
    audit.record_role_event(
        run_id="run-big-1",
        role=RoleName.SECURITY_REVIEW,
        model="openai/qwen4",
        iteration=3,
        decision="approve",
        usage=TokenUsage(prompt_tokens=22_000, completion_tokens=900),
        transcript=sec_review_transcript,
        structured_output={"decision": "approve", "findings": []},
    )

    out_dir = tmp_path / "big-sft-out"
    res = export_dataset(
        audit,
        out_dir,
        DatasetExportOptions(target_repo="owner/veil", format="sft", eval_split=0.0),
    )
    assert res.stats.sft_total == 3
    assert res.stats.compacted_sft_examples == 3
    assert res.stats.skipped_reasons.get("exceeds_max_chars", 0) == 0
    assert res.manifest["sft"]["compacted"] == 3

    rows = _read_jsonl(out_dir / "sft_train.jsonl")
    assert len(rows) == 3
    assert all(r["metadata"]["compacted"] is True for r in rows)
    build_row = next(r for r in rows if r["metadata"]["role"] == "build")
    assert build_row["messages"][0]["content"] == "You are VibeFab Build."
    assert build_row["messages"][1]["content"] == "Build feature #31."
    assert build_row["messages"][-1]["content"] == build_transcript[-1]["content"]
    assert build_row["messages"][2]["tool_calls"] == build_transcript[2]["tool_calls"]


def test_no_compact_tool_outputs_preserves_strict_drop_behavior_and_cli_flags(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / ".vibefab-state"
    cfg_path = tmp_path / "vibefab.yml"
    cfg_path.write_text(
        yaml.safe_dump({"target_repo": "owner/veil", "state_dir": str(state_dir)}),
        encoding="utf-8",
    )
    audit = AuditStore(db_path=state_dir / "audit.sqlite", artifacts_dir=state_dir / "runs")
    _record_run(audit, run_id="run-strict-1", issue_number=32, final_status=StatusLabel.DONE)
    audit.record_role_event(
        run_id="run-strict-1",
        role=RoleName.BUILD,
        model="openai/qwen4",
        iteration=1,
        decision="completed",
        usage=TokenUsage(prompt_tokens=20_000, completion_tokens=1_000),
        transcript=_large_multiturn_transcript(tool_turns=6, tool_blob_chars=25_000),  # ~150 KB
        structured_output={"local_checks_passed": True},
    )

    # Strict opt-out via Python API drops the 150 KB trajectory as exceeds_max_chars
    strict_stats = compute_dataset_stats(
        audit,
        DatasetExportOptions(
            target_repo="owner/veil",
            format="sft",
            compact_tool_outputs=False,
            max_chars_per_example=128_000,
        ),
    )
    assert strict_stats.sft_total == 0
    assert strict_stats.compacted_sft_examples == 0
    assert strict_stats.skipped_reasons["exceeds_max_chars"] == 1

    # CLI with default compaction rescues it and shows compacted counts in Rich table & JSON
    runner = CliRunner()
    res_table = runner.invoke(app, ["dataset", "stats", "--config", str(cfg_path)])
    assert res_table.exit_code == 0, res_table.output
    assert "Compacted Examples" in res_table.output
    assert "SFT=1, DPO=0" in res_table.output

    res_json_no_compact = runner.invoke(
        app,
        [
            "dataset",
            "stats",
            "--config",
            str(cfg_path),
            "--no-compact-tool-outputs",
            "--max-chars",
            "128000",
            "--max-dpo-chars",
            "200000",
            "--max-tool-result-chars",
            "3000",
            "--json",
        ],
    )
    assert res_json_no_compact.exit_code == 0, res_json_no_compact.output
    parsed = json.loads(res_json_no_compact.output)
    assert parsed["sft_total"] == 0
    assert parsed["compacted_sft_examples"] == 0
    assert parsed["skipped_reasons"]["exceeds_max_chars"] == 1

    # CLI export with new flags writes manifest with updated option values
    out_dir = tmp_path / "cli-compact-export"
    res_exp = runner.invoke(
        app,
        [
            "dataset",
            "export",
            "--config",
            str(cfg_path),
            "--out",
            str(out_dir),
            "--max-chars",
            "128000",
            "--max-dpo-chars",
            "200000",
            "--max-tool-result-chars",
            "2000",
            "--compact-tool-outputs",
            "--eval-split",
            "0.0",
        ],
    )
    assert res_exp.exit_code == 0, res_exp.output
    manifest = json.loads((out_dir / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["options"]["max_chars_per_example"] == 128_000
    assert manifest["options"]["max_chars_per_dpo_example"] == 200_000
    assert manifest["options"]["max_tool_result_chars"] == 2_000
    assert manifest["options"]["compact_tool_outputs"] is True
    assert manifest["sft"]["compacted"] == 1


# ---------------------------------------------------------------------------
# 7. DPO Fixes: Budget, Fallback Unblock, Standalone UAT Merge & Calibration
# ---------------------------------------------------------------------------


def test_dpo_build_rework_large_multiturn_and_fallback_unblock(tmp_path: Path) -> None:
    audit = _make_audit(tmp_path)

    # Run 1: >64 KB multi-turn failing build -> >64 KB passing build
    _record_run(audit, run_id="run-br-big", issue_number=41, final_status=StatusLabel.DONE)
    audit.record_role_event(
        run_id="run-br-big",
        role=RoleName.BUILD,
        model="openai/qwen4",
        iteration=1,
        decision="fail",
        usage=TokenUsage(prompt_tokens=15_000, completion_tokens=1_200),
        transcript=_large_multiturn_transcript(
            user_text="Implement parser for issue #41",
            tool_turns=5,
            tool_blob_chars=18_000,  # ~90 KB raw
            code_snippet="fn parse() -> Option<u32> { None }",
        ),
        structured_output={"build_step_id": "step-1", "local_checks_passed": False},
    )
    audit.record_role_event(
        run_id="run-br-big",
        role=RoleName.BUILD,
        model="openai/qwen4",
        iteration=2,
        decision="completed",
        usage=TokenUsage(prompt_tokens=16_000, completion_tokens=1_300),
        transcript=_large_multiturn_transcript(
            user_text="Implement parser for issue #41 (retry)",
            tool_turns=5,
            tool_blob_chars=18_000,  # ~90 KB raw
            code_snippet="fn parse() -> Option<u32> { Some(42) }",
        ),
        structured_output={"build_step_id": "step-1", "local_checks_passed": True},
    )

    # Run 2: failing local build rescued by Frontier `fallback_unblock` with valid transcript
    _record_run(
        audit,
        run_id="run-br-fb",
        issue_number=42,
        final_status=StatusLabel.DONE,
        started_offset_seconds=200,
    )
    audit.record_role_event(
        run_id="run-br-fb",
        role=RoleName.BUILD,
        model="openai/qwen4",
        iteration=1,
        decision="fail",
        usage=TokenUsage(prompt_tokens=2_000, completion_tokens=500),
        transcript=_sample_tool_transcript(
            user_prompt="Fix deadlock in scheduler.rs",
            file_content="lock.lock().unwrap(); // deadlocks",
            final_summary="Failed cargo test due to deadlock.",
        ),
        structured_output={"local_checks_passed": False},
    )
    audit.record_role_event(
        run_id="run-br-fb",
        role=RoleName.FALLBACK_UNBLOCK,
        model="antigravity/gemini-4-neon",
        iteration=2,
        decision="completed",
        usage=TokenUsage(prompt_tokens=4_000, completion_tokens=900),
        transcript=_sample_tool_transcript(
            user_prompt="Unblock deadlock in scheduler.rs",
            file_content="drop(guard); // deadlock fixed",
            final_summary="Resolved lock ordering deadlock.",
        ),
        structured_output={"local_checks_passed": True},
    )

    out_dir = tmp_path / "dpo-br-out"
    res = export_dataset(
        audit,
        out_dir,
        DatasetExportOptions(target_repo="owner/veil", format="dpo", eval_split=0.0),
    )
    assert res.stats.dpo_total == 2
    assert res.stats.dpo_by_pair_kind == {"build_rework": 2}
    assert res.stats.compacted_dpo_examples == 1
    assert res.manifest["dpo"]["compacted"] == 1

    rows = _read_jsonl(out_dir / "dpo_train.jsonl")
    by_issue = {r["metadata"]["issue_number"]: r for r in rows}

    big_pair = by_issue[41]
    assert big_pair["metadata"]["compacted"] is True
    assert big_pair["metadata"]["chosen_tier"] == "local"
    assert big_pair["metadata"]["chosen_role"] == "build"
    assert "Some(42)" in json.dumps(big_pair["chosen"])
    assert "None" in json.dumps(big_pair["rejected"])

    fb_pair = by_issue[42]
    assert fb_pair["metadata"]["chosen_tier"] == "frontier"
    assert fb_pair["metadata"]["chosen_role"] == "fallback_unblock"
    assert "drop(guard)" in json.dumps(fb_pair["chosen"])
    assert "deadlocks" in json.dumps(fb_pair["rejected"])


def test_dpo_merge_rework_standalone_uat_and_fallback_unblock_winner(tmp_path: Path) -> None:
    audit = _make_audit(tmp_path)

    # Issue #51: build run -> standalone uat-* rejection (no build inside!) -> rework run rescued by
    # fallback_unblock -> standalone uat-* DONE approval (no build inside!).
    _record_run(
        audit,
        run_id="run-51-build1",
        issue_number=51,
        pr_number=510,
        final_status=StatusLabel.READY_FOR_MERGE,
        started_offset_seconds=10,
    )
    audit.record_role_event(
        run_id="run-51-build1",
        role=RoleName.BUILD,
        model="openai/qwen4",
        iteration=1,
        decision="completed",
        usage=TokenUsage(prompt_tokens=10_000, completion_tokens=800),
        transcript=_large_multiturn_transcript(
            user_text="Implement issue #51 endpoint",
            tool_turns=4,
            tool_blob_chars=20_000,
            code_snippet="return status_200_without_auth()",
        ),
        structured_output={"local_checks_passed": True},
    )

    # Standalone uat-* rejection run: contains ONLY merge(request_changes)
    _record_run(
        audit,
        run_id="uat-51-20261201T120500Z-abc123",
        issue_number=51,
        pr_number=510,
        final_status=StatusLabel.CHANGES_REQUESTED,
        started_offset_seconds=100,
    )
    audit.record_role_event(
        run_id="uat-51-20261201T120500Z-abc123",
        role=RoleName.MERGE,
        model="antigravity/gemini-4-neon",
        iteration=1,
        decision="request_changes",
        usage=TokenUsage(prompt_tokens=2_000, completion_tokens=400),
        transcript=[
            {"role": "user", "content": "Review PR #510"},
            {"role": "assistant", "content": '{"decision": "request_changes"}'},
        ],
        structured_output={
            "verdict": {
                "decision": "request_changes",
                "summary": "Missing auth middleware on endpoint.",
                "findings": [
                    {
                        "severity": "critical",
                        "file": "src/api.rs",
                        "message": "Endpoint lacks authentication check.",
                    }
                ],
            }
        },
    )

    # Rework build run: local build fails, Frontier fallback_unblock fixes it!
    _record_run(
        audit,
        run_id="run-51-rework2",
        issue_number=51,
        pr_number=510,
        final_status=StatusLabel.READY_FOR_MERGE,
        is_rework=True,
        started_offset_seconds=200,
    )
    audit.record_role_event(
        run_id="run-51-rework2",
        role=RoleName.BUILD,
        model="openai/qwen4",
        iteration=1,
        decision="fail",
        usage=TokenUsage(prompt_tokens=3_000, completion_tokens=400),
        transcript=_sample_tool_transcript(
            user_prompt="Add auth middleware to endpoint",
            file_content="broken_auth_attempt()",
            final_summary="Compile error in auth guard.",
        ),
        structured_output={"local_checks_passed": False},
    )
    audit.record_role_event(
        run_id="run-51-rework2",
        role=RoleName.FALLBACK_UNBLOCK,
        model="antigravity/gemini-4-neon",
        iteration=2,
        decision="completed",
        usage=TokenUsage(prompt_tokens=5_000, completion_tokens=900),
        transcript=_sample_tool_transcript(
            user_prompt="Unblock auth middleware on PR #510",
            file_content="require_bearer_auth()?; return status_200()",
            final_summary="Added require_bearer_auth() middleware and tests.",
        ),
        structured_output={"local_checks_passed": True},
    )

    # Standalone uat-* approval run (`status:done`, no build inside itself)
    _record_run(
        audit,
        run_id="uat-51-20261201T121000Z-def456",
        issue_number=51,
        pr_number=510,
        final_status=StatusLabel.DONE,
        started_offset_seconds=300,
    )
    audit.record_role_event(
        run_id="uat-51-20261201T121000Z-def456",
        role=RoleName.MERGE,
        model="antigravity/gemini-4-neon",
        iteration=1,
        decision="approve",
        usage=TokenUsage(prompt_tokens=1_500, completion_tokens=200),
        transcript=[
            {"role": "user", "content": "Re-review PR #510"},
            {"role": "assistant", "content": '{"decision": "approve"}'},
        ],
        structured_output={"verdict": {"decision": "approve", "summary": "LGTM", "findings": []}},
    )

    out_dir = tmp_path / "dpo-mr-out"
    res = export_dataset(
        audit,
        out_dir,
        DatasetExportOptions(
            target_repo="owner/veil",
            format="dpo",
            only_merged=True,
            eval_split=0.0,
        ),
    )
    assert res.stats.dpo_by_pair_kind.get("merge_rework") == 1
    assert res.stats.skipped_reasons.get("dpo_missing_build_events", 0) == 0

    rows = _read_jsonl(out_dir / "dpo_train.jsonl")
    mr = next(r for r in rows if r["metadata"]["pair_kind"] == "merge_rework")
    assert mr["metadata"]["rejected_run_id"] == "uat-51-20261201T120500Z-abc123"
    assert mr["metadata"]["rejected_build_run_id"] == "run-51-build1"
    assert mr["metadata"]["chosen_run_id"] == "uat-51-20261201T121000Z-def456"
    assert mr["metadata"]["chosen_build_run_id"] == "run-51-rework2"
    assert mr["metadata"]["chosen_tier"] == "frontier"
    assert mr["metadata"]["chosen_role"] == "fallback_unblock"
    assert mr["metadata"]["compacted"] is True
    assert "require_bearer_auth" in json.dumps(mr["chosen"])
    assert "status_200_without_auth" in json.dumps(mr["rejected"])
    assert "Missing auth middleware" in mr["metadata"]["merge_rejection_summary"]


def test_dpo_review_calibration_standalone_uat_compaction_and_round_isolation(
    tmp_path: Path,
) -> None:
    audit = _make_audit(tmp_path)

    # Round 1 build run with oversized (~140 KB) falsely-approving local code_review & security_review
    _record_run(
        audit,
        run_id="run-61-build1",
        issue_number=61,
        pr_number=610,
        final_status=StatusLabel.READY_FOR_MERGE,
        started_offset_seconds=10,
    )
    audit.record_role_event(
        run_id="run-61-build1",
        role=RoleName.BUILD,
        model="openai/qwen4",
        iteration=1,
        decision="completed",
        usage=TokenUsage(prompt_tokens=1_000, completion_tokens=300),
        transcript=_sample_tool_transcript(user_prompt="Build #61 round 1"),
        structured_output={"local_checks_passed": True},
    )
    audit.record_role_event(
        run_id="run-61-build1",
        role=RoleName.CODE_REVIEW,
        model="openai/qwen4",
        iteration=2,
        decision="approve",
        usage=TokenUsage(prompt_tokens=18_000, completion_tokens=600),
        transcript=_large_multiturn_transcript(
            system_text="You are VibeFab Code Review.",
            user_text="Review PR #610 round 1.",
            tool_turns=5,
            tool_blob_chars=28_000,  # ~140 KB raw
            final_assistant_json=json.dumps(
                {"decision": "approve", "summary": "Round 1 code looks good.", "findings": []}
            ),
        ),
        structured_output={"decision": "approve", "findings": []},
    )
    audit.record_role_event(
        run_id="run-61-build1",
        role=RoleName.SECURITY_REVIEW,
        model="openai/qwen4",
        iteration=3,
        decision="approve",
        usage=TokenUsage(prompt_tokens=20_000, completion_tokens=600),
        transcript=_large_multiturn_transcript(
            system_text="You are VibeFab Security Review.",
            user_text="Security audit PR #610 round 1.",
            tool_turns=5,
            tool_blob_chars=29_000,  # ~145 KB raw
            final_assistant_json=json.dumps(
                {"decision": "approve", "summary": "Round 1 security looks good.", "findings": []}
            ),
        ),
        structured_output={"decision": "approve", "findings": []},
    )

    # Round 1 standalone uat-* rejection with high-severity finding -> should link to BOTH reviews
    _record_run(
        audit,
        run_id="uat-61-round1",
        issue_number=61,
        pr_number=610,
        final_status=StatusLabel.CHANGES_REQUESTED,
        started_offset_seconds=100,
    )
    audit.record_role_event(
        run_id="uat-61-round1",
        role=RoleName.MERGE,
        model="antigravity/gemini-4-neon",
        iteration=1,
        decision="request_changes",
        usage=TokenUsage(prompt_tokens=3_000, completion_tokens=400),
        transcript=[
            {"role": "user", "content": "Merge Gate review PR #610 round 1"},
            {"role": "assistant", "content": '{"decision": "request_changes"}'},
        ],
        structured_output={
            "verdict": {
                "decision": "request_changes",
                "summary": "Round 1 SQL injection bug missed by local reviewers.",
                "findings": [
                    {
                        "severity": "high",
                        "file": "src/db.py",
                        "message": "Unsanitized SQL interpolation in query.",
                    }
                ],
            }
        },
    )

    # Round 2 build run: ONLY code_review approves (no security_review ran in round 2!)
    _record_run(
        audit,
        run_id="run-61-build2",
        issue_number=61,
        pr_number=610,
        final_status=StatusLabel.READY_FOR_MERGE,
        is_rework=True,
        started_offset_seconds=200,
    )
    audit.record_role_event(
        run_id="run-61-build2",
        role=RoleName.BUILD,
        model="openai/qwen4",
        iteration=1,
        decision="completed",
        usage=TokenUsage(prompt_tokens=1_000, completion_tokens=300),
        transcript=_sample_tool_transcript(user_prompt="Build #61 round 2"),
        structured_output={"local_checks_passed": True},
    )
    audit.record_role_event(
        run_id="run-61-build2",
        role=RoleName.CODE_REVIEW,
        model="openai/qwen4",
        iteration=2,
        decision="approve",
        usage=TokenUsage(prompt_tokens=1_000, completion_tokens=200),
        transcript=[
            {"role": "system", "content": "You are VibeFab Code Review."},
            {"role": "user", "content": "Review PR #610 round 2."},
            {
                "role": "assistant",
                "content": json.dumps(
                    {"decision": "approve", "summary": "Round 2 looks fine.", "findings": []}
                ),
            },
        ],
        structured_output={"decision": "approve", "findings": []},
    )

    # Round 2 standalone uat-* rejection -> must pair ONLY with round 2's code_review,
    # NEVER leaking round 1's stale security_review across the uat-61-round1 Merge Gate boundary!
    _record_run(
        audit,
        run_id="uat-61-round2",
        issue_number=61,
        pr_number=610,
        final_status=StatusLabel.CHANGES_REQUESTED,
        started_offset_seconds=300,
    )
    audit.record_role_event(
        run_id="uat-61-round2",
        role=RoleName.MERGE,
        model="antigravity/gemini-4-neon",
        iteration=1,
        decision="request_changes",
        usage=TokenUsage(prompt_tokens=3_000, completion_tokens=400),
        transcript=[
            {"role": "user", "content": "Merge Gate review PR #610 round 2"},
            {"role": "assistant", "content": '{"decision": "request_changes"}'},
        ],
        structured_output={
            "verdict": {
                "decision": "request_changes",
                "summary": "Round 2 pagination off-by-one bug.",
                "findings": [
                    {
                        "severity": "major",
                        "file": "src/api.py",
                        "message": "Off-by-one limit calculation drops last page.",
                    }
                ],
            }
        },
    )

    # Round 3 standalone uat-* rejection with NO intervening build run -> must stop at uat-61-round2
    # and NOT emit any stale calibration pairs from round 2!
    _record_run(
        audit,
        run_id="uat-61-round3-stale",
        issue_number=61,
        pr_number=610,
        final_status=StatusLabel.CHANGES_REQUESTED,
        started_offset_seconds=400,
    )
    audit.record_role_event(
        run_id="uat-61-round3-stale",
        role=RoleName.MERGE,
        model="antigravity/gemini-4-neon",
        iteration=1,
        decision="request_changes",
        usage=TokenUsage(prompt_tokens=1_000, completion_tokens=200),
        transcript=[
            {"role": "user", "content": "Re-check PR #610"},
            {"role": "assistant", "content": '{"decision": "request_changes"}'},
        ],
        structured_output={
            "verdict": {
                "decision": "request_changes",
                "summary": "Still failing.",
                "findings": [{"severity": "critical", "file": "src/api.py", "message": "Still broken."}],
            }
        },
    )

    out_dir = tmp_path / "dpo-cal-out"
    res = export_dataset(
        audit,
        out_dir,
        DatasetExportOptions(target_repo="owner/veil", format="dpo", eval_split=0.0),
    )
    assert res.stats.dpo_by_pair_kind.get("review_calibration") == 3
    assert res.stats.compacted_dpo_examples == 2
    cal_rows = [
        r for r in _read_jsonl(out_dir / "dpo_train.jsonl") if r["metadata"]["pair_kind"] == "review_calibration"
    ]
    # Expect exactly 3 pairs:
    # - uat-61-round1 <-> run-61-build1 (code_review, compacted)
    # - uat-61-round1 <-> run-61-build1 (security_review, compacted)
    # - uat-61-round2 <-> run-61-build2 (code_review, uncompacted)
    # Zero pairs for uat-61-round2 <-> run-61-build1 security_review, and zero for uat-61-round3-stale!
    assert len(cal_rows) == 3
    signatures = {
        (r["metadata"]["frontier_run_id"], r["metadata"]["local_run_id"], r["metadata"]["role"])
        for r in cal_rows
    }
    assert signatures == {
        ("uat-61-round1", "run-61-build1", "code_review"),
        ("uat-61-round1", "run-61-build1", "security_review"),
        ("uat-61-round2", "run-61-build2", "code_review"),
    }
    round1_rows = [r for r in cal_rows if r["metadata"]["frontier_run_id"] == "uat-61-round1"]
    assert all(r["metadata"]["compacted"] is True for r in round1_rows)
    for r in round1_rows:
        assert r["prompt"][0]["role"] == "system"
        assert "HEAD_MARKER_" in json.dumps(r["rejected"])
        assert "TAIL_MARKER_" in json.dumps(r["rejected"])
        chosen_payload = json.loads(r["chosen"][0]["content"])
        assert chosen_payload["decision"] == "reject"
        assert chosen_payload["findings"][0]["severity"] == "high"


def test_secret_redaction_runs_on_compacted_outputs(tmp_path: Path) -> None:
    audit = _make_audit(tmp_path)
    _record_run(audit, run_id="run-sec-compact", issue_number=71, final_status=StatusLabel.DONE)

    gh_pat = "ghp_999988887777666655554444333322221111abcd"
    bearer_tok = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.CompactedSecretTailToken"
    oversized_tool_with_secrets = (
        f"START_LOG token={gh_pat}\n"
        + ("Z" * 30_000)
        + f"\nEND_LOG Authorization: Bearer {bearer_tok}"
    )

    audit.record_role_event(
        run_id="run-sec-compact",
        role=RoleName.BUILD,
        model="openai/qwen4",
        iteration=1,
        decision="completed",
        usage=TokenUsage(prompt_tokens=10_000, completion_tokens=500),
        transcript=_sample_tool_transcript(
            user_prompt="Verify logs for issue #71",
            tool_output=oversized_tool_with_secrets,
        ),
        structured_output={"local_checks_passed": True},
    )

    out_dir = tmp_path / "sec-compact-out"
    res = export_dataset(
        audit,
        out_dir,
        DatasetExportOptions(
            target_repo="owner/veil",
            format="sft",
            eval_split=0.0,
            compact_tool_outputs=True,
            max_tool_result_chars=3_000,
            redact_secrets=True,
        ),
    )
    assert res.stats.sft_total == 1
    assert res.stats.compacted_sft_examples == 1
    assert res.redactions_applied >= 2
    raw_jsonl = (out_dir / "sft_train.jsonl").read_text(encoding="utf-8")
    assert gh_pat not in raw_jsonl
    assert bearer_tok not in raw_jsonl
    assert REDACTED_SECRET in raw_jsonl
    assert "chars for training] ..." in raw_jsonl

