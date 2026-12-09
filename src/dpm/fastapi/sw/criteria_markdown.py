"""Render acceptance criteria as markdown for use in builder/reviewer LLM prompts.

Shared by the SW REST API and the SW UI so neither depends on the other being mounted.
"""
from typing import Optional

from dpm.markdown_text import shift_headings
from dpm.store.wrappers import ModelDB, TaskRecord
from dpm.store.sw_models import CriterionStatus
from dpm.store.sw_wrappers import CriterionRecord
from dpm.store.work_package import STATUS_MARK


LEGEND = "---\nLegend: [ ] pending, [x] pass, [!] fail, [~] waived."


def criteria_markdown_lines(criteria: list[CriterionRecord]) -> list[str]:
    if not criteria:
        return ["(none defined)"]
    lines = []
    for c in criteria:
        line = f"- {STATUS_MARK[c.status]} C{c.criterion_id} ({c.status}): {c.text}"
        if c.status != CriterionStatus.PENDING:
            details = [d for d in (c.method, c.evidence, c.verified_by) if d]
            if details:
                line += f"  \n  _{' / '.join(str(d) for d in details)}_"
        if c.is_deferred:
            line += f"  \n  _deferred, not testable yet ({c.deferrals[-1].reason}); do not attempt it_"
        lines.append(line)
    return lines


def _task_body_lines(db: ModelDB, task: TaskRecord, criteria_level: int,
                     description_level: int) -> list[str]:
    """Status, guardrail, full description and criteria of one task. The criteria
    heading is at criteria_level; the description's headings start at description_level."""
    sw = db.sw_model_db
    assert task.task_id is not None
    swtask = sw.get_swtask_for_task(task.task_id)
    status = f"Status: {task.status}"
    if swtask:
        status += f"  \nGuardrail: {swtask.guardrail_type}"
    lines = [status, ""]
    if task.description:
        lines += [shift_headings(task.description, description_level).strip(), ""]
    lines += ["#" * criteria_level + " Acceptance criteria for this task", ""]
    lines += criteria_markdown_lines(sw.get_criteria_for_task(task.task_id))
    lines.append("")
    return lines


def task_criteria_markdown(db: ModelDB, task_id: int) -> Optional[str]:
    """Markdown for a task: its description and criteria, plus its story's as context.
    Returns None if the task does not exist."""
    sw = db.sw_model_db
    task = db.get_task_by_id(task_id)
    if not task:
        return None
    lines = [f"# Task T{task_id}: {task.name}", ""]
    lines += _task_body_lines(db, task, 2, 3)
    if task.phase_id:
        story = sw.get_story_for_phase(task.phase_id)
        if story:
            lines += [f"## Context: story S{story.phase_id}: {story.name}", ""]
            if story.description:
                lines += [shift_headings(story.description, 3).strip(), ""]
            lines += ["Story acceptance criteria (verified at story level):", ""]
            lines += criteria_markdown_lines(story.criteria)
            lines.append("")
    lines.append(LEGEND)
    return "\n".join(lines)


def phase_criteria_markdown(db: ModelDB, phase_id: int) -> Optional[str]:
    """Markdown for a story (phase): its description and criteria, then each task
    in full (description and criteria), so it can serve as a prompt for the story.
    Returns None if the phase does not exist."""
    sw = db.sw_model_db
    phase = db.get_phase_by_id(phase_id)
    if not phase:
        return None
    story = sw.get_story_for_phase(phase_id)
    header = f"# Story S{phase_id}: {phase.name}"
    if story:
        header += f"\n\nStatus: {story.status}  \nGuardrail: {story.guardrail_type}"
    lines = [header, ""]
    if phase.description:
        lines += [shift_headings(phase.description, 3).strip(), ""]
    lines += ["## Acceptance criteria for this story", ""]
    lines += criteria_markdown_lines(sw.get_criteria_for_phase(phase_id))
    lines += ["", "## Tasks", ""]
    tasks = db.get_tasks_by_phase_id(phase_id)
    if not tasks:
        lines += ["(none)", ""]
    for t in tasks:
        lines += [f"### T{t.task_id}: {t.name}", ""]
        lines += _task_body_lines(db, t, 4, 4)
    lines.append(LEGEND)
    return "\n".join(lines)
