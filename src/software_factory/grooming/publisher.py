"""Atomic topological GitHub publisher for Grooming Studio Epics, Stories, Sub-issues, and ADRs."""

from __future__ import annotations

import re
from typing import Any

from software_factory.grooming.deterministic import toposort_draft_stories
from software_factory.grooming.models import (
    CreatedIssueRef,
    GroomingSession,
    PublishMutationItem,
    PublishResult,
    render_epic_markdown,
    render_story_markdown,
)

_TAXONOMY_LABEL_COLORS: dict[str, tuple[str, str]] = {
    "epic": ("1d4ed8", "Parent tracking epic"),
    "story": ("0e6f84", "Atomic execution-ready story"),
    "status:backlog": ("6e7781", "Groomed draft parked in backlog"),
}


def _slugify(text: str, max_len: int = 36) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return (slug[:max_len].rstrip("-")) or "adr"


def _collect_required_label_specs(
    session: GroomingSession,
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
            specs[clean] = (color, f"SoftwareFactory grooming label ({clean})")
    return specs


def build_publish_plan(
    session: GroomingSession,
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

    for st in ordered:
        deps = [*st.depends_on_keys, *(f"#{n}" for n in st.depends_on_issues)]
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

    return PublishResult(
        dry_run=True,
        queue_label=queue_label,
        adr_mode=eff_adr_mode,
        mutations=mutations,
    )


def publish_grooming_session(
    session: GroomingSession,
    github: Any,
    *,
    queue_label: str = "status:ready",
    adr_mode: str | None = None,
    link_sub_issues: bool = True,
    dry_run: bool = False,
) -> PublishResult:
    """Atomically publish a DoR-verified GroomingSession to GitHub in topological order."""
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
                f"Design-Only Architecture Decision Record generated by SoftwareFactory Grooming Studio.\n\n"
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

    # 5. Create Child Stories in topological order, wiring real #N dependencies + Sub-issues
    key_to_number: dict[str, int] = {}
    created_stories: list[CreatedIssueRef] = []
    sub_issues_linked = 0

    for st in ordered:
        resolved_deps: list[int] = []
        for dk in st.depends_on_keys:
            if dk in key_to_number:
                resolved_deps.append(key_to_number[dk])
        resolved_deps.extend(st.depends_on_issues)

        story_title = st.title.strip()
        if not story_title.startswith("[Story]"):
            story_title = f"[Story] {story_title}"

        body = render_story_markdown(
            st,
            epic_number=epic_ref.number if epic_ref else None,
            epic_title=session.draft.epic.title,
            resolved_deps=resolved_deps,
            adr_reference=adr_pr_url or session.draft.epic.adr_reference,
        )

        # Effective queue label: when ADR PR first is chosen and ADR PR opened, hold stories
        # in backlog only if caller requested status:backlog; otherwise honor caller's queue_label.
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
        )
        github.update_issue(epic_ref.number, body=final_epic_body)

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
    )
