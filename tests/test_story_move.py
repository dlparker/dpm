#!/usr/bin/env python
"""Moving a story to another epic takes its tasks along."""
from dpm.store.sw_models import GuardrailType

from test_criteria_store import sw_db  # noqa: F401  (fixture)


def _tree(db, domain):
    sw = db.sw_model_db
    vision = sw.add_vision(domain, "Game")
    first = sw.add_epic(domain, "First", vision=vision, guardrail_type=GuardrailType.POC)
    second = sw.add_epic(domain, "Second", vision=vision, guardrail_type=GuardrailType.POC)
    story = sw.add_story(domain, "Steering", epic=first)
    task = sw.add_task(domain, "Helm display", story=story)
    return sw, second, story, task


def test_story_reparent_moves_tasks_and_they_stay_saveable(sw_db):  # noqa: F811
    db, domain = sw_db
    sw, second, story, task = _tree(db, domain)

    story.project_id = second.project_id
    story.save()

    moved = sw.get_swtask_by_id(task.swtask_id)
    assert moved.project_id == second.project_id
    moved.status = "Done"
    moved.save()  # used to raise "Task cannot be in phase but not in same project"
    assert sw.get_swtask_by_id(task.swtask_id).status == "Done"


def test_migrate_repairs_tasks_left_in_the_old_project(sw_db):  # noqa: F811
    db, domain = sw_db
    sw, second, story, task = _tree(db, domain)
    old_project = story.project_id
    # the state an older version left behind: story moved, task did not
    story.project_id = second.project_id
    story.save()
    with db.engine.connect() as conn:
        conn.exec_driver_sql("UPDATE task SET project_id = ? WHERE id = ?", (old_project, task.task_id))
        conn.commit()
    assert db.get_task_by_id(task.task_id).project_id == old_project

    sw.migrate()
    assert db.get_task_by_id(task.task_id).project_id == second.project_id
