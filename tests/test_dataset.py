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
) -> None:
    started_dt = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC) + timedelta(
        seconds=started_offset_seconds
    )
    finished_dt = started_dt + timedelta(seconds=60)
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
            pr_number=100 + issue_number,
            pr_url=f"https://github.com/{target_repo}/pull/{100 + issue_number}",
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
