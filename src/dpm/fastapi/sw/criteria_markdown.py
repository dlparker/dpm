"""Render acceptance criteria as markdown for use in builder/reviewer LLM prompts.

Shared by the SW REST API and the SW UI so neither depends on the other being mounted.
"""
from typing import Optional

from dpm.markdown_text import shift_headings
from dpm.store.wrappers import ModelDB
from dpm.store.sw_models import CriterionStatus
from dpm.store.sw_wrappers import CriterionRecord
from dpm.store.work_package import STATUS_MARK


VERIFY_HELP = (
    "---\n"
    "Legend: [ ] pending, [x] pass, [!] fail, [~] waived.  \n"
    "Record a result with POST /api/{domain}/criteria/<id>/verify, body "
    '{{"status": "pass"|"fail"|"waived", "method": "test"|"manual"|"llm_review"|"inspection", '
    '"evidence": "...", "verified_by": "..."}}. Waived requires evidence.'
)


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


def task_criteria_markdown(db: ModelDB, domain: str, task_id: int) -> Optional[str]:
    """Markdown for a task: its criteria plus its story's criteria as context.
    Returns None if the task does not exist."""
    sw = db.sw_model_db
    task = db.get_task_by_id(task_id)
    if not task:
        return None
    swtask = sw.get_swtask_for_task(task_id)
    header = f"# Task T{task_id}: {task.name}\n\nStatus: {task.status}"
    if swtask:
        header += f"  \nGuardrail: {swtask.guardrail_type}"
    lines = [header, ""]
    if task.description:
        lines += [shift_headings(task.description, 3).strip(), ""]
    lines += ["## Acceptance criteria for this task", ""]
    lines += criteria_markdown_lines(sw.get_criteria_for_task(task_id))
    lines.append("")
    if task.phase_id:
        story = sw.get_story_for_phase(task.phase_id)
        if story:
            lines += [f"## Context: story S{story.phase_id}: {story.name}", ""]
            if story.description:
                lines += [shift_headings(story.description, 3).strip(), ""]
            lines += ["Story acceptance criteria (verified at story level):", ""]
            lines += criteria_markdown_lines(story.criteria)
            lines.append("")
    lines += [VERIFY_HELP.format(domain=domain)]
    return "\n".join(lines)


def phase_criteria_markdown(db: ModelDB, domain: str, phase_id: int) -> Optional[str]:
    """Markdown for a story (phase): its criteria and its task list.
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
    lines += [f"- T{t.task_id} ({t.status}): {t.name}" for t in tasks] or ["(none)"]
    lines += ["", VERIFY_HELP.format(domain=domain)]
    return "\n".join(lines)
