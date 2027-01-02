"""Tests for conflict-aware parallel issue scheduling and parent/child mutual exclusion."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any
from unittest.mock import Mock

import pytest

from vibefab.config import FactoryConfig, ParallelConfig, ParallelExecutionConfig
from vibefab.coordination import (
    ActiveRunScope,
    RepoCoordinator,
    build_issue_scope,
    coerce_active_run_scope,
)
from vibefab.github_client import InMemoryGitHubControlPlane
from vibefab.hw_scheduler import HardwareAdmissionController
from vibefab.issue_parser import parse_issue_metadata
from vibefab.models import (
    GitHubIssue,
    IssueComment,
    RunSummary,
    ScheduledWorkItem,
    StatusLabel,
)
from vibefab.orchestrator import FactoryOrchestrator, select_non_conflicting_candidates
from vibefab.scheduler import ScheduledCandidate


def _make_issue(
    number: int,
    title: str = "",
    body: str = "",
    *,
    labels: list[str] | None = None,
    comments: list[IssueComment] | None = None,
) -> GitHubIssue:
    return GitHubIssue(
        number=number,
        title=title or f"Issue #{number}",
        body=body,
        labels=labels if labels is not None else [StatusLabel.READY.value, "priority:P1"],
        comments=comments or [],
    )


def _make_candidate(
    issue: GitHubIssue,
    *,
    kind: str = "ready",
    parent_story: int | None = None,
    parent_epic: int | None = None,
    requires_local_llm: bool = True,
) -> ScheduledCandidate:
    meta = parse_issue_metadata(issue)
    work_item = (
        ScheduledWorkItem(issue=issue, metadata=meta, is_rework=(kind == "rework"))
        if kind in {"ready", "rework"}
        else None
    )
    return ScheduledCandidate(
        kind=kind,  # type: ignore[arg-type]
        issue_number=issue.number,
        work_item=work_item,
        parent_story=parent_story,
        parent_epic=parent_epic,
        requires_local_llm=requires_local_llm,
    )


def test_parallel_config_conflict_aware_defaults_and_alias() -> None:
    assert ParallelConfig is ParallelExecutionConfig
    cfg = ParallelConfig()
    assert cfg.avoid_file_overlap is True
    assert cfg.enforce_parent_child_exclusion is True
    assert cfg.overlap_strict_mode is False

    factory_cfg = FactoryConfig(target_repo="acme/demo")
    assert factory_cfg.parallel.avoid_file_overlap is True
    assert factory_cfg.parallel.enforce_parent_child_exclusion is True
    assert factory_cfg.parallel.overlap_strict_mode is False


def test_hard_parent_active_defers_child_even_in_soft_mode(
    caplog: pytest.LogCaptureFixture,
) -> None:
    parent = _make_issue(68, "Parent story", "Implement HTTP router")
    child = _make_issue(
        92,
        "Child sub-issue",
        "<!-- vibefab-meta\nsplit_from: 68\n-->\nSub-task for #68",
    )
    unrelated = _make_issue(120, "Unrelated CLI tweak", "Touch crates/veil-cli/src/main.rs")
    all_issues = [parent, child, unrelated]

    active_scopes = [build_issue_scope(parent, all_issues=all_issues)]
    candidates = [_make_candidate(child, parent_story=68), _make_candidate(unrelated)]

    with caplog.at_level(logging.INFO, logger="vibefab.orchestrator"):
        selected = select_non_conflicting_candidates(
            candidates,
            active_scopes,
            max_slots=2,
            enforce_parent_child_exclusion=True,
            avoid_file_overlap=True,
            overlap_strict_mode=False,
            all_issues=all_issues,
        )

    assert [c.issue_number for c in selected] == [120]
    assert any("Deferring #92: overlaps active parent #68" in rec.message for rec in caplog.records)


def test_hard_child_active_defers_parent_even_in_soft_mode(
    caplog: pytest.LogCaptureFixture,
) -> None:
    parent = _make_issue(68, "Parent story", "Implement HTTP router")
    child = _make_issue(
        92,
        "Child sub-issue",
        "<!-- vibefab-meta\nsplit_from: 68\n-->\nSub-task for #68",
    )
    unrelated = _make_issue(120, "Unrelated CLI tweak", "Touch crates/veil-cli/src/main.rs")
    all_issues = [parent, child, unrelated]

    active_scopes = [build_issue_scope(child, all_issues=all_issues)]
    candidates = [_make_candidate(parent), _make_candidate(unrelated)]

    with caplog.at_level(logging.INFO, logger="vibefab.orchestrator"):
        selected = select_non_conflicting_candidates(
            candidates,
            active_scopes,
            max_slots=2,
            enforce_parent_child_exclusion=True,
            avoid_file_overlap=True,
            overlap_strict_mode=False,
            all_issues=all_issues,
        )

    assert [c.issue_number for c in selected] == [120]
    assert any("Deferring #68: overlaps active child #92" in rec.message for rec in caplog.records)


def test_hard_parent_and_child_in_same_poll_batch_dispatches_only_one(
    caplog: pytest.LogCaptureFixture,
) -> None:
    parent = _make_issue(68, "Parent story", "Parent implementation")
    child = _make_issue(
        92,
        "Child sub-issue",
        "> Split from #68\nChild slice",
    )
    unrelated = _make_issue(120, "Unrelated story", "Touch crates/veil-cli/src/main.rs")
    all_issues = [parent, child, unrelated]

    candidates = [
        _make_candidate(parent),
        _make_candidate(child, parent_story=68),
        _make_candidate(unrelated),
    ]

    with caplog.at_level(logging.INFO, logger="vibefab.orchestrator"):
        selected = select_non_conflicting_candidates(
            candidates,
            [],
            max_slots=2,
            enforce_parent_child_exclusion=True,
            avoid_file_overlap=True,
            overlap_strict_mode=False,
            all_issues=all_issues,
        )

    assert [c.issue_number for c in selected] == [68, 120]
    assert any("Deferring #92: overlaps selected parent #68" in rec.message for rec in caplog.records)

    # Reverse order (child first in queue): child is selected and parent is deferred.
    selected_rev = select_non_conflicting_candidates(
        [_make_candidate(child, parent_story=68), _make_candidate(parent)],
        [],
        max_slots=2,
        enforce_parent_child_exclusion=True,
        avoid_file_overlap=True,
        overlap_strict_mode=False,
        all_issues=all_issues,
    )
    assert [c.issue_number for c in selected_rev] == [92]


def test_transitive_grandparent_grandchild_exclusion_and_sibling_concurrency() -> None:
    grandparent = _make_issue(
        10,
        "Epic story",
        "Top-level story",
        comments=[IssueComment(id=1, body="<!-- vibefab-sub-issues: [68] -->")],
    )
    parent = _make_issue(
        68,
        "Middle story",
        "<!-- vibefab-meta\nsplit_from: 10\n-->",
        comments=[IssueComment(id=2, body="<!-- vibefab-sub-issues: [92, 93] -->")],
    )
    child_a = _make_issue(
        92,
        "Leaf A",
        "<!-- vibefab-meta\nsplit_from: 68\n-->\nTouch crates/veil-a/src/lib.rs",
    )
    child_b = _make_issue(
        93,
        "Leaf B",
        "<!-- vibefab-meta\nsplit_from: 68\n-->\nTouch crates/veil-b/src/lib.rs",
    )
    all_issues = [grandparent, parent, child_a, child_b]

    # Active grandparent #10 excludes grandchild #92 transitively.
    selected_under_gp = select_non_conflicting_candidates(
        [_make_candidate(child_a, parent_story=68)],
        [build_issue_scope(grandparent, all_issues=all_issues)],
        max_slots=2,
        enforce_parent_child_exclusion=True,
        avoid_file_overlap=True,
        overlap_strict_mode=False,
        all_issues=all_issues,
    )
    assert selected_under_gp == []

    # Siblings #92 and #93 (same parent #68, not active) CAN run concurrently.
    selected_siblings = select_non_conflicting_candidates(
        [_make_candidate(child_a, parent_story=68), _make_candidate(child_b, parent_story=68)],
        [],
        max_slots=2,
        enforce_parent_child_exclusion=True,
        avoid_file_overlap=True,
        overlap_strict_mode=False,
        all_issues=all_issues,
    )
    assert [c.issue_number for c in selected_siblings] == [92, 93]


def test_parent_child_exclusion_can_be_disabled() -> None:
    parent = _make_issue(68, "Parent story", "Parent body")
    child = _make_issue(92, "Child story", "<!-- vibefab-meta\nsplit_from: 68\n-->")
    all_issues = [parent, child]

    selected = select_non_conflicting_candidates(
        [_make_candidate(parent), _make_candidate(child, parent_story=68)],
        [],
        max_slots=2,
        enforce_parent_child_exclusion=False,
        avoid_file_overlap=True,
        overlap_strict_mode=False,
        all_issues=all_issues,
    )
    assert [c.issue_number for c in selected] == [68, 92]


def test_soft_file_overlap_prefers_non_overlapping_then_fills_idle_slots(
    caplog: pytest.LogCaptureFixture,
) -> None:
    active_issue = _make_issue(
        100,
        "Active HTTP handler refactor",
        "Update crates/veil-server/src/http.rs",
    )
    overlapping_a = _make_issue(
        125,
        "Add header validation",
        "Modify crates/veil-server/src/http.rs",
        labels=[StatusLabel.READY.value, "priority:P0"],
    )
    non_overlapping_b = _make_issue(
        120,
        "Add CLI flag",
        "Modify crates/veil-cli/src/main.rs",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )
    all_issues = [active_issue, overlapping_a, non_overlapping_b]
    active_scopes = [build_issue_scope(active_issue, all_issues=all_issues)]
    candidates = [_make_candidate(overlapping_a), _make_candidate(non_overlapping_b)]

    # With 1 free slot: prefers non-overlapping #120 over higher-priority overlapping #125.
    with caplog.at_level(logging.INFO, logger="vibefab.orchestrator"):
        selected_one = select_non_conflicting_candidates(
            candidates,
            active_scopes,
            max_slots=1,
            enforce_parent_child_exclusion=True,
            avoid_file_overlap=True,
            overlap_strict_mode=False,
            all_issues=all_issues,
        )
    assert [c.issue_number for c in selected_one] == [120]
    assert any(
        "Preferring #120 over #125 to avoid file overlap on crates/veil-server/src/http.rs"
        in rec.message
        for rec in caplog.records
    )

    # With 2 free slots in soft mode: picks #120 first, then fills the remaining idle slot with #125.
    selected_two = select_non_conflicting_candidates(
        candidates,
        active_scopes,
        max_slots=2,
        enforce_parent_child_exclusion=True,
        avoid_file_overlap=True,
        overlap_strict_mode=False,
        all_issues=all_issues,
    )
    assert [c.issue_number for c in selected_two] == [120, 125]


def test_overlap_penalty_ranks_exact_file_above_subsystem_above_zero() -> None:
    active_scope = coerce_active_run_scope(
        {
            "issue_number": 100,
            "parent_number": None,
            "child_numbers": [],
            "path_hints": ["crates/veil-server/src/http.rs"],
            "subsystems": ["crates/veil-server"],
        }
    )
    exact_file_cand = _make_issue(
        101, "Exact file collision", "Edit crates/veil-server/src/http.rs"
    )
    same_subsys_cand = _make_issue(
        102, "Same crate different file", "Edit crates/veil-server/src/routes.rs"
    )
    zero_overlap_cand = _make_issue(
        103, "Different crate", "Edit crates/veil-cli/src/main.rs"
    )
    candidates = [
        _make_candidate(exact_file_cand),
        _make_candidate(same_subsys_cand),
        _make_candidate(zero_overlap_cand),
    ]

    # 2 slots in soft mode -> zero overlap (#103) first, then subsystem-only (#102) over exact file (#101).
    selected = select_non_conflicting_candidates(
        candidates,
        [active_scope],
        max_slots=2,
        enforce_parent_child_exclusion=True,
        avoid_file_overlap=True,
        overlap_strict_mode=False,
    )
    assert [c.issue_number for c in selected] == [103, 102]


def test_strict_mode_keeps_slot_idle_instead_of_colliding(
    caplog: pytest.LogCaptureFixture,
) -> None:
    active_scope = ActiveRunScope(
        issue_number=100,
        path_hints=frozenset({"crates/veil-server/src/http.rs"}),
        subsystems=frozenset({"crates/veil-server"}),
    )
    overlapping_file = _make_issue(125, "Hot file edit", "Edit crates/veil-server/src/http.rs")
    overlapping_subsys = _make_issue(126, "Same crate edit", "Edit crates/veil-server/src/routes.rs")

    with caplog.at_level(logging.INFO, logger="vibefab.orchestrator"):
        selected = select_non_conflicting_candidates(
            [_make_candidate(overlapping_file), _make_candidate(overlapping_subsys)],
            [active_scope],
            max_slots=2,
            enforce_parent_child_exclusion=True,
            avoid_file_overlap=True,
            overlap_strict_mode=True,
        )

    assert selected == []
    assert any(
        "Deferring #125" in rec.message and "overlap_strict_mode=True" in rec.message
        for rec in caplog.records
    )

    # Same-batch strict mode: two candidates editing the same file -> only the first runs.
    same_batch = select_non_conflicting_candidates(
        [
            _make_candidate(_make_issue(201, "First", "Edit crates/veil-server/src/http.rs")),
            _make_candidate(_make_issue(202, "Second", "Edit crates/veil-server/src/http.rs")),
        ],
        [],
        max_slots=2,
        enforce_parent_child_exclusion=True,
        avoid_file_overlap=True,
        overlap_strict_mode=True,
    )
    assert [c.issue_number for c in same_batch] == [201]


def test_queue_priority_preserved_when_no_overlaps_exist() -> None:
    c1 = _make_candidate(_make_issue(301, "P0 task", "Edit crates/alpha/src/a.rs"))
    c2 = _make_candidate(_make_issue(302, "P1 task", "Edit crates/beta/src/b.rs"))
    c3 = _make_candidate(_make_issue(303, "P2 task", "No file hints in body"))
    c4 = _make_candidate(_make_issue(304, "P3 task", "Edit crates/gamma/src/g.rs"))

    selected = select_non_conflicting_candidates(
        [c1, c2, c3, c4],
        [],
        max_slots=3,
        enforce_parent_child_exclusion=True,
        avoid_file_overlap=True,
        overlap_strict_mode=True,
    )
    assert [c.issue_number for c in selected] == [301, 302, 303]


def test_max_local_llm_slots_respected_while_admitting_non_gpu_work() -> None:
    active_scope = ActiveRunScope(
        issue_number=10,
        path_hints=frozenset({"crates/veil-server/src/http.rs"}),
        subsystems=frozenset({"crates/veil-server"}),
    )
    local_overlap = _make_candidate(
        _make_issue(11, "Local overlapping", "Edit crates/veil-server/src/http.rs"),
        kind="ready",
        requires_local_llm=True,
    )
    local_clean_1 = _make_candidate(
        _make_issue(12, "Local clean 1", "Edit crates/veil-cli/src/a.rs"),
        kind="ready",
        requires_local_llm=True,
    )
    local_clean_2 = _make_candidate(
        _make_issue(13, "Local clean 2", "Edit crates/veil-docs/src/b.rs"),
        kind="ready",
        requires_local_llm=True,
    )
    merge_clean = _make_candidate(
        _make_issue(14, "Merge PR", "Edit crates/veil-core/src/c.rs"),
        kind="merge",
        requires_local_llm=False,
    )

    selected = select_non_conflicting_candidates(
        [local_overlap, local_clean_1, local_clean_2, merge_clean],
        [active_scope],
        max_slots=2,
        enforce_parent_child_exclusion=True,
        avoid_file_overlap=True,
        overlap_strict_mode=False,
        max_local_llm_slots=1,
    )
    # 1 local slot goes to non-overlapping #12 (skipping #11); 2nd slot takes non-GPU #14.
    assert [c.issue_number for c in selected] == [12, 14]


def test_active_worker_tracks_scope_and_updates_on_plan_files_to_modify() -> None:
    orch = object.__new__(FactoryOrchestrator)
    orch._pool_lock = threading.RLock()
    orch._active_workers = {}
    orch._cancel_events = {}
    orch.on_event = None
    orch._external_in_flight_provider = None
    orch.pause_controller = None  # type: ignore[assignment]

    parent = _make_issue(68, "Parent", "Parent work")
    child = _make_issue(
        92,
        "Child with prose only",
        "<!-- vibefab-meta\nsplit_from: 68\n-->\nNo concrete paths yet",
    )
    all_issues = [parent, child]

    orch._register_active_worker(
        run_id="run-92",
        issue_number=92,
        current_stage="spec",
        issue=child,
        all_issues=all_issues,
    )
    slot = orch._active_workers["run-92"]
    assert slot["issue_number"] == 92
    assert slot["parent_number"] == 68
    assert slot["child_numbers"] == []
    assert slot["path_hints"] == []
    assert slot["subsystems"] == []

    # Plan completes and emits concrete files_to_modify via worker callback.
    cb = orch._make_worker_event_callback("run-92")
    cb(
        {
            "type": "stage_completed",
            "run_id": "run-92",
            "issue_number": 92,
            "role": "plan",
            "stage": "plan",
            "files_to_modify": ["./crates/veil-server/src/http.rs"],
        }
    )

    updated = orch._active_workers["run-92"]
    assert updated["path_hints"] == ["crates/veil-server/src/http.rs"]
    assert updated["subsystems"] == ["crates/veil-server"]

    # Subsequent candidate selection now sees the concrete planned file on run-92.
    cand_overlap = _make_candidate(
        _make_issue(125, "Hot file", "Update crates/veil-server/src/http.rs")
    )
    cand_clean = _make_candidate(_make_issue(120, "CLI tweak", "Update crates/veil-cli/src/main.rs"))
    scopes = orch.get_active_run_scopes(all_issues=all_issues)
    selected = select_non_conflicting_candidates(
        [cand_overlap, cand_clean],
        scopes,
        max_slots=1,
        enforce_parent_child_exclusion=True,
        avoid_file_overlap=True,
        overlap_strict_mode=False,
        all_issues=all_issues,
    )
    assert [c.issue_number for c in selected] == [120]


def test_orchestrator_daemon_enforces_parent_child_exclusion_and_avoids_file_overlap() -> None:
    github = InMemoryGitHubControlPlane(repo="acme/demo")
    # #68 (parent, P0) and #92 (child of #68, P0) MUST NOT run concurrently.
    # #125 (P1) overlaps #68's hot file `crates/veil-server/src/http.rs`, while #120 (P2) is clean.
    github.create_issue(
        number=68,
        title="Parent HTTP server overhaul",
        body="Modify crates/veil-server/src/http.rs",
        labels=[StatusLabel.READY.value, "priority:P0"],
    )
    github.create_issue(
        number=92,
        title="Child sub-issue of #68",
        body="<!-- vibefab-meta\nsplit_from: 68\n-->\nModify crates/veil-server/src/http.rs",
        labels=[StatusLabel.READY.value, "priority:P0"],
    )
    github.create_issue(
        number=125,
        title="Overlapping HTTP tweak",
        body="Modify crates/veil-server/src/http.rs",
        labels=[StatusLabel.READY.value, "priority:P1"],
    )
    github.create_issue(
        number=120,
        title="Independent CLI feature",
        body="Modify crates/veil-cli/src/main.rs",
        labels=[StatusLabel.READY.value, "priority:P2"],
    )

    cfg = FactoryConfig(
        target_repo="acme/demo",
        parallel=ParallelExecutionConfig(
            enabled=True,
            max_parallel_issues=2,
            max_local_llm_workers=2,
            spawn_cooldown_seconds=0.0,
            avoid_file_overlap=True,
            enforce_parent_child_exclusion=True,
            overlap_strict_mode=False,
        ),
    )

    orch = object.__new__(FactoryOrchestrator)
    orch.config = cfg
    orch.github = github
    orch.keep_worktree = True
    orch.on_event = None
    orch.coordinator = RepoCoordinator()
    orch.hw_controller = HardwareAdmissionController(cfg.parallel)
    orch.hw_controller.record_sample(gpu_util_pct=15.0, gpu_vram_pct=20.0, cpu_pct=15.0, ram_pct=20.0)
    orch._pool_lock = threading.RLock()
    orch._active_workers = {}
    orch._cancel_events = {}
    orch._external_in_flight_provider = None
    orch.maybe_auto_trigger_system_audit = Mock()  # type: ignore[method-assign]

    first_batch_barrier = threading.Barrier(2)
    first_batch_seen: list[int] = []
    currently_running: set[int] = set()
    concurrent_pairs: list[tuple[int, int]] = []
    state_lock = threading.Lock()
    stop_event = threading.Event()

    def _fake_execute(item: ScheduledWorkItem, **kwargs: Any) -> RunSummary:
        num = item.issue.number
        with state_lock:
            for other in currently_running:
                concurrent_pairs.append((min(num, other), max(num, other)))
            currently_running.add(num)
            is_first_wave = len(first_batch_seen) < 2
            if is_first_wave:
                first_batch_seen.append(num)
        if is_first_wave:
            first_batch_barrier.wait(timeout=3.0)
        time.sleep(0.02)
        github.set_status_label(num, StatusLabel.DONE)
        github.close_issue(num)
        with state_lock:
            currently_running.discard(num)
            done_count = sum(1 for i in github.list_issues(state="all") if i.state == "closed")
            if done_count >= 4:
                stop_event.set()
        return RunSummary(
            run_id=kwargs.get("run_id") or f"run-{num}",
            target_repo="acme/demo",
            issue_number=num,
            issue_title=item.issue.title,
            is_rework=False,
            final_status=StatusLabel.DONE,
            branch_name=f"vibefab/issue-{num}",
        )

    orch._execute_work_item = _fake_execute  # type: ignore[method-assign,assignment]

    summaries = orch.run_daemon(
        max_polls=20,
        stop_event=stop_event,
        sleep_fn=lambda _: time.sleep(0.01),
    )

    # First concurrent wave must pair #68 (P0) with non-overlapping #120 (skipping child #92 and
    # file-overlapping #125).
    assert sorted(first_batch_seen) == [68, 120]
    # Parent #68 and child #92 must NEVER run concurrently.
    assert (68, 92) not in concurrent_pairs
    # All 4 stories eventually complete once conflicting runs finish.
    assert sorted(s.issue_number for s in summaries) == [68, 92, 120, 125]
