"""'Blocked by' choices shared by the generic and SW task create/edit forms
(rendered by the `_blocker_checklist.html` partial)."""
from __future__ import annotations

from typing import Optional

from dpm.store.wrappers import ModelDB, TaskRecord


def blocker_options(db: ModelDB, exclude_task_id: Optional[int] = None) -> list[dict]:
    """Every task in the domain except the one being edited, with its phase
    (story) name for context."""
    phase_names: dict[int, str] = {}
    for project in db.get_projects():
        for phase in project.get_phases():
            assert phase.phase_id is not None
            phase_names[phase.phase_id] = phase.name
    options = []
    for t in db.get_tasks():
        if t.task_id == exclude_task_id:
            continue
        options.append({"task_id": t.task_id, "name": t.name, "status": t.status,
                        "where": phase_names.get(t.phase_id, "") if t.phase_id else ""})
    return options


def current_blocker_ids(task: TaskRecord) -> list[int]:
    return [b.task_id for b in task.get_blockers(only_not_done=False)]


def parse_blocker_ids(form) -> list[int]:
    return [int(b) for b in form.getlist("blocker_ids") if isinstance(b, str) and b]


def blocker_loop_message(db: ModelDB, task: TaskRecord, blocker_ids: list[int]) -> Optional[str]:
    """A user-facing message if any chosen blocker already waits on `task`,
    directly or through other tasks; None if the choice is fine."""
    loops = []
    for bid in blocker_ids:
        other = db.get_task_by_id(bid)
        if other is None:
            continue
        upstream = {b.task_id for b in other.get_blockers(descend=True, only_not_done=False)}
        if task.task_id in upstream:
            loops.append(other.name)
    if not loops:
        return None
    return ("That would make a loop: " + ", ".join(f"'{n}'" for n in loops)
            + " already waits on this task. Nothing was saved.")


def set_blockers(db: ModelDB, task: TaskRecord, blocker_ids: list[int]):
    """Make the task's blockers exactly `blocker_ids`. Check loops first."""
    current = {b.task_id: b for b in task.get_blockers(only_not_done=False)}
    for bid, blocker in current.items():
        if bid not in blocker_ids:
            task.delete_blocker(blocker)
    for bid in blocker_ids:
        if bid not in current:
            blocker = db.get_task_by_id(bid)
            if blocker is not None:
                task.add_blocker(blocker)
