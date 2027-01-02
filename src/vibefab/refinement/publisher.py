"""Atomic topological GitHub publisher for Refinement Studio Epics, Stories, Sub-issues, and ADRs."""

from __future__ import annotations

import re
from typing import Any

from vibefab.issue_parser import parse_issue_metadata
from vibefab.refinement.deterministic import toposort_draft_stories
from vibefab.refinement.models import (
    CreatedIssueRef,
    PublishMutationItem,
    PublishResult,
    RefinementSession,
    render_epic_markdown,
    render_story_markdown,
)
from vibefab.rescope.executor import rewrite_issue_depends_on

_TAXONOMY_LABEL_COLORS: dict[str, tuple[str, str]] = {
    "epic": ("1d4ed8", "Parent tracking epic"),
    "story": ("0e6f84", "Atomic execution-ready story"),
    "status:backlog": ("6e7781", "Refined draft parked in backlog"),
}


def _slugify(text: str, max_len: int = 36) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (slug[:max_len].rstrip("-")) or "adr"


def _collect_required_label_specs(
    session: RefinementSession,
    queue_label: str,
) -> dict[str, tuple[str, str]]:
    specs: dict[str, tuple[str, str]] = dict(_TAXONOMY_LABEL_COLORS)
    draft = session.draft
    if draft is None:
        return specs
    all_labels: list[str] = list(draft.epic.labels) + [queue_label]
    for st in draft.stories:
        all_labels.extend(st.labels)
        all_labels.append(f"priority:{st.priority}")
    for lbl in all_labels:
        clean = lbl.strip()
        if not clean:
            continue
        if clean not in specs:
            color = "0c6b49" if clean.startswith("area:") else "535966"
            specs[clean] = (color, f"VibeFab refinement label ({clean})")
    return specs


def build_publish_plan(
    session: RefinementSession,
    *,
    queue_label: str = "status:ready",
    adr_mode: str | None = None,
    link_sub_issues: bool = True,
) -> PublishResult:
    """Build a deterministic dry-run mutation plan previewing exact GitHub operations."""
    if session.draft is None or not session.draft.stories:
        raise ValueError("Cannot build publish plan before stories are drafted.")

    ordered, err = toposort_draft_stories(session.draft.stories)
    if err:
        raise ValueError(f"Draft DAG is invalid: {err}")

    eff_adr_mode = adr_mode or session.adr_mode_selected
    has_adr = bool(
        session.refinement
        and session.refinement.adr_proposal.required
        and session.refinement.adr_proposal.markdown.strip()
    )

    mutations: list[PublishMutationItem] = []
    order = 1

    label_specs = _collect_required_label_specs(session, queue_label)
    mutations.append(
        PublishMutationItem(
            order=order,
            kind="ensure_labels",
            label=f"Ensure {len(label_specs)} labels exist",
            detail=", ".join(sorted(label_specs.keys())[:8]),
        )
    )
    order += 1

    if session.draft.epic.milestone.strip():
        mutations.append(
            PublishMutationItem(
                order=order,
                kind="ensure_milestone",
                label=f'Ensure Milestone "{session.draft.epic.milestone.strip()}"',
                detail="Creates milestone if missing",
            )
        )
        order += 1

    if has_adr and eff_adr_mode == "adr_pr_first" and session.refinement is not None:
        adr = session.refinement.adr_proposal
        mutations.append(
            PublishMutationItem(
                order=order,
                kind="create_adr_pr",
                label=f"Open Design-Only ADR PR -> {adr.path}",
                detail=adr.title,
            )
        )
        order += 1

    if session.draft.epic.create_epic:
        mutations.append(
            PublishMutationItem(
                order=order,
                kind="create_epic",
                label=f"Create Epic: {session.draft.epic.title}",
                detail=f"Labels: {', '.join(session.draft.epic.labels)}",
            )
        )
        order += 1

    source_num = (
        session.source_issue_number
        if session.mode == "existing_issue" and session.source_issue_number is not None
        else None
    )
    in_place_refinement = (
        source_num is not None and len(ordered) == 1 and not session.draft.epic.create_epic
    )

    for st in ordered:
        dep_issues = [n for n in st.depends_on_issues if n != source_num]
        deps = [*st.depends_on_keys, *(f"#{n}" for n in dep_issues)]
        if in_place_refinement and source_num is not None:
            mutations.append(
                PublishMutationItem(
                    order=order,
                    kind="update_story",
                    label=f"Update #{source_num} in place: [{st.key}] {st.title}",
                    detail=(
                        f"Priority {st.priority} · {queue_label} · replaces prior status label · "
                        f"depends_on: [{', '.join(deps)}]"
                    ),
                    story_key=st.key,
                )
            )
        else:
            mutations.append(
                PublishMutationItem(
                    order=order,
                    kind="create_story",
                    label=f"Create [{st.key}] {st.title}",
                    detail=f"Priority {st.priority} · {queue_label} · depends_on: [{', '.join(deps)}]",
                    story_key=st.key,
                )
            )
        order += 1
        if session.draft.epic.create_epic and link_sub_issues:
            mutations.append(
                PublishMutationItem(
                    order=order,
                    kind="link_sub_issue",
                    label=f"Link [{st.key}] as native GitHub Sub-issue of Epic",
                    story_key=st.key,
                )
            )
            order += 1

    if session.draft.epic.create_epic:
        mutations.append(
            PublishMutationItem(
                order=order,
                kind="update_epic_checklist",
                label="Update Epic body with live #N task checklist",
                detail=f"{len(ordered)} stories wired bi-directionally",
            )
        )
        order += 1

    if source_num is not None and not in_place_refinement:
        mutations.append(
            PublishMutationItem(
                order=order,
                kind="supersede_source_issue",
                label=f"Close & supersede original #{source_num}",
                detail="Links replacement stories, removes active status labels, and closes original issue",
            )
        )
        order += 1

    if session.source_audit_id:
        fids_label = ", ".join(session.source_audit_finding_ids)
        mutations.append(
            PublishMutationItem(
                order=order,
                kind="link_audit_findings",
                label=f"Link issues to audit {session.source_audit_id} (status -> pending_fix)",
                detail=(
                    f"Findings: {fids_label}"
                    if fids_label
                    else "Links published issues and marks matching findings pending_fix"
                ),
            )
        )

    return PublishResult(
        dry_run=True,
        queue_label=queue_label,
        adr_mode=eff_adr_mode,
        mutations=mutations,
        linked_audit_id=session.source_audit_id,
        linked_audit_finding_ids=list(session.source_audit_finding_ids),
    )


def resolve_story_audit_finding_ids(
    story: Any,
    session_finding_ids: list[str],
) -> list[str]:
    """Return the audit finding IDs relevant to a drafted story.

    When a session covers multiple findings and a story explicitly mentions a subset of those
    finding IDs in its title/goal/contract/ACs, return only the specifically matched IDs;
    otherwise return all session finding IDs.
    """
    cleaned = list(dict.fromkeys(fid.strip() for fid in session_finding_ids if fid and fid.strip()))
    if len(cleaned) <= 1:
        return cleaned
    haystack = "\n".join(
        [
            str(getattr(story, "title", "") or ""),
            str(getattr(story, "problem_goal", "") or ""),
            str(getattr(story, "contract_spec", "") or ""),
            " ".join(str(ac) for ac in (getattr(story, "acceptance_criteria", None) or [])),
        ]
    )
    matched = [
        fid
        for fid in cleaned
        if re.search(rf"(?<![A-Za-z0-9_]){re.escape(fid)}(?![A-Za-z0-9_])", haystack, re.IGNORECASE)
    ]
    return matched if matched else cleaned


def build_finding_issue_map(
    stories: list[Any],
    created_stories: list[CreatedIssueRef],
    session_finding_ids: list[str],
) -> dict[str, list[int]]:
    """Map each audit finding ID to the specific created story issue number(s) that address it."""
    cleaned = list(dict.fromkeys(fid.strip() for fid in session_finding_ids if fid and fid.strip()))
    all_nums = [ref.number for ref in created_stories if ref.number > 0]
    if not cleaned or not all_nums:
        return {}
    if len(cleaned) == 1 or len(all_nums) == 1:
        return {fid: list(all_nums) for fid in cleaned}

    num_by_key = {ref.key: ref.number for ref in created_stories if ref.number > 0}
    specific: dict[str, list[int]] = {fid: [] for fid in cleaned}
    for st in stories:
        issue_num = num_by_key.get(getattr(st, "key", ""))
        if not issue_num:
            continue
        story_fids = resolve_story_audit_finding_ids(st, cleaned)
        if len(story_fids) < len(cleaned):
            for fid in story_fids:
                if issue_num not in specific[fid]:
                    specific[fid].append(issue_num)

    result: dict[str, list[int]] = {}
    for fid in cleaned:
        result[fid] = specific[fid] if specific[fid] else list(all_nums)
    return result


def publish_refinement_session(
    session: RefinementSession,
    github: Any,
    *,
    queue_label: str = "status:ready",
    adr_mode: str | None = None,
    link_sub_issues: bool = True,
    dry_run: bool = False,
) -> PublishResult:
    """Atomically publish a DoR-verified RefinementSession to GitHub in topological order."""
    plan = build_publish_plan(
        session,
        queue_label=queue_label,
        adr_mode=adr_mode,
        link_sub_issues=link_sub_issues,
    )
    if dry_run:
        return plan

    assert session.draft is not None
    ordered, err = toposort_draft_stories(session.draft.stories)
    if err:
        raise ValueError(f"Draft DAG is invalid: {err}")

    eff_adr_mode = adr_mode or session.adr_mode_selected

    # 1. Ensure factory & taxonomy labels
    github.ensure_factory_labels()
    labels_created: list[str] = []
    if hasattr(github, "ensure_labels"):
        labels_created = github.ensure_labels(_collect_required_label_specs(session, queue_label))

    # 2. Ensure milestone if configured
    milestone_num: int | None = None
    if session.draft.epic.milestone.strip() and hasattr(github, "ensure_milestone"):
        milestone_num = github.ensure_milestone(session.draft.epic.milestone.strip())

    # 3. Optional Design-Only ADR PR first
    adr_pr_number: int | None = None
    adr_pr_url = ""
    if (
        eff_adr_mode == "adr_pr_first"
        and session.refinement is not None
        and session.refinement.adr_proposal.required
        and session.refinement.adr_proposal.markdown.strip()
        and hasattr(github, "create_file_pr")
    ):
        adr = session.refinement.adr_proposal
        branch_slug = _slugify(adr.title or session.title)
        adr_pr = github.create_file_pr(
            branch_name=f"docs/adr-{branch_slug}",
            base_branch=session.base_branch,
            file_path=adr.path or f"docs/adr/{branch_slug}.md",
            content=adr.markdown,
            commit_message=f"docs(adr): {adr.title or session.title}",
            pr_title=f"[ADR] {adr.title or session.title}",
            pr_body=(
                f"Design-Only Architecture Decision Record generated by VibeFab Refinement Studio.\n\n"
                f"File: `{adr.path}`"
            ),
        )
        adr_pr_number = adr_pr.number
        adr_pr_url = adr_pr.html_url

    # 4. Create Parent Epic issue
    epic_ref: CreatedIssueRef | None = None
    if session.draft.epic.create_epic:
        epic_title = session.draft.epic.title.strip() or f"[Epic] {session.title}"
        if not epic_title.startswith("[Epic]"):
            epic_title = f"[Epic] {epic_title}"
        epic_labels = list(dict.fromkeys([*session.draft.epic.labels, "epic"]))
        initial_body = render_epic_markdown(
            session.draft.epic,
            stories=ordered,
            adr_pr_url=adr_pr_url,
            source_audit_id=session.source_audit_id,
            source_audit_finding_ids=session.source_audit_finding_ids,
        )
        epic_issue = github.create_issue(
            title=epic_title,
            body=initial_body,
            labels=epic_labels,
            milestone=milestone_num,
        )
        epic_ref = CreatedIssueRef(
            key="EPIC",
            number=epic_issue.number,
            title=epic_issue.title,
            html_url=epic_issue.html_url,
            is_epic=True,
        )

    # 5. Create or update Stories in topological order, wiring real #N dependencies + Sub-issues
    source_num = (
        session.source_issue_number
        if session.mode == "existing_issue" and session.source_issue_number is not None
        else None
    )
    in_place_refinement = (
        source_num is not None and len(ordered) == 1 and not session.draft.epic.create_epic
    )

    key_to_number: dict[str, int] = {}
    created_stories: list[CreatedIssueRef] = []
    sub_issues_linked = 0
    updated_source_issue: int | None = None
    superseded_source_issue: int | None = None

    for st in ordered:
        resolved_deps: list[int] = []
        for dk in st.depends_on_keys:
            if dk in key_to_number:
                resolved_deps.append(key_to_number[dk])
        resolved_deps.extend(n for n in st.depends_on_issues if n != source_num)

        story_title = st.title.strip()
        if not story_title.startswith("[Story]"):
            story_title = f"[Story] {story_title}"

        story_audit_fids = (
            resolve_story_audit_finding_ids(st, session.source_audit_finding_ids)
            if session.source_audit_id or session.source_audit_finding_ids
            else []
        )

        body = render_story_markdown(
            st,
            epic_number=epic_ref.number if epic_ref else None,
            epic_title=session.draft.epic.title if (dry_run and session.draft.epic.create_epic) else "",
            resolved_deps=resolved_deps,
            adr_reference=adr_pr_url or session.draft.epic.adr_reference,
            source_audit_id=session.source_audit_id,
            source_audit_finding_ids=story_audit_fids,
        )

        # Effective queue label: strip any old status:* labels (e.g. status:needs-human,
        # status:blocked) and apply the caller's target queue_label.
        story_labels = list(
            dict.fromkeys(
                [
                    *[lbl for lbl in st.labels if not lbl.lower().startswith("status:")],
                    "story",
                    f"priority:{st.priority}",
                    queue_label,
                ]
            )
        )

        if in_place_refinement and source_num is not None:
            updated = github.update_issue(
                source_num,
                title=story_title,
                body=body,
                state="open",
                labels=story_labels,
            )
            if hasattr(github, "add_issue_comment"):
                github.add_issue_comment(
                    source_num,
                    f"VibeFab Refinement Studio refined this issue in place (session `{session.id}`) "
                    f"and moved it to `{queue_label}`.",
                )
            key_to_number[st.key] = updated.number
            updated_source_issue = updated.number
            created_stories.append(
                CreatedIssueRef(
                    key=st.key,
                    number=updated.number,
                    title=updated.title,
                    html_url=updated.html_url,
                    is_epic=False,
                )
            )
            continue

        created = github.create_issue(
            title=story_title,
            body=body,
            labels=story_labels,
            milestone=milestone_num,
        )
        key_to_number[st.key] = created.number
        created_stories.append(
            CreatedIssueRef(
                key=st.key,
                number=created.number,
                title=created.title,
                html_url=created.html_url,
                is_epic=False,
            )
        )

        if (
            epic_ref is not None
            and link_sub_issues
            and created.database_id is not None
            and hasattr(github, "link_sub_issue")
        ) and github.link_sub_issue(epic_ref.number, created.database_id):
            sub_issues_linked += 1

    # 6. Update Parent Epic body with live `#N` checklist links
    if epic_ref is not None:
        final_epic_body = render_epic_markdown(
            session.draft.epic,
            story_refs=created_stories,
            adr_pr_url=adr_pr_url,
            source_audit_id=session.source_audit_id,
            source_audit_finding_ids=session.source_audit_finding_ids,
        )
        github.update_issue(epic_ref.number, body=final_epic_body)

    # 7. When splitting an existing issue into multiple stories/epic, rewire downstream
    # open dependents onto the terminal child story(ies) and close & supersede the original.
    rewired_dependents: list[int] = []
    if source_num is not None and not in_place_refinement:
        depended_on_keys: set[str] = set()
        for st in ordered:
            depended_on_keys.update(st.depends_on_keys)
        terminal_numbers = [
            key_to_number[st.key]
            for st in ordered
            if st.key not in depended_on_keys and st.key in key_to_number
        ]
        if not terminal_numbers and created_stories:
            terminal_numbers = [created_stories[-1].number]

        created_num_set = {ref.number for ref in created_stories}
        if epic_ref is not None:
            created_num_set.add(epic_ref.number)
        if terminal_numbers and hasattr(github, "list_issues"):
            try:
                for other in github.list_issues(state="open"):
                    if other.number == source_num or other.number in created_num_set:
                        continue
                    other_meta = parse_issue_metadata(other)
                    if source_num not in other_meta.depends_on:
                        continue
                    new_body = rewrite_issue_depends_on(other.body, source_num, terminal_numbers)
                    if new_body != other.body:
                        github.update_issue(other.number, body=new_body)
                        rewired_dependents.append(other.number)
            except Exception:  # noqa: BLE001
                pass

        cleaned_labels: list[str] | None = None
        if hasattr(github, "get_issue"):
            try:
                existing = github.get_issue(source_num)
                cleaned_labels = [
                    lbl for lbl in existing.labels if not lbl.lower().startswith("status:")
                ]
            except Exception:  # noqa: BLE001
                cleaned_labels = None
        if hasattr(github, "add_issue_comment"):
            lines = [
                f"Superseded by VibeFab Refinement Studio (session `{session.id}`).",
                "",
            ]
            if epic_ref is not None:
                lines.append(f"- **Tracking Epic:** #{epic_ref.number} — {epic_ref.title}")
            lines.append("### Replacement Stories")
            for ref in created_stories:
                lines.append(f"- #{ref.number} — {ref.title}")
            if rewired_dependents:
                rewired_str = ", ".join(f"#{n}" for n in sorted(rewired_dependents))
                term_str = ", ".join(f"#{n}" for n in terminal_numbers)
                lines.append("")
                lines.append(
                    f"- **Rewired Downstream Dependents:** {rewired_str} (now depend on {term_str})"
                )
            github.add_issue_comment(source_num, "\n".join(lines))
        github.update_issue(source_num, state="closed", labels=cleaned_labels)
        superseded_source_issue = source_num

    return PublishResult(
        dry_run=False,
        queue_label=queue_label,
        adr_mode=eff_adr_mode,
        mutations=plan.mutations,
        epic_issue=epic_ref,
        story_issues=created_stories,
        adr_pr_number=adr_pr_number,
        adr_pr_url=adr_pr_url,
        sub_issues_linked=sub_issues_linked,
        milestone_number=milestone_num,
        labels_created=labels_created,
        updated_source_issue=updated_source_issue,
        superseded_source_issue=superseded_source_issue,
        rewired_dependents=rewired_dependents,
        linked_audit_id=session.source_audit_id,
        linked_audit_finding_ids=list(session.source_audit_finding_ids),
    )
