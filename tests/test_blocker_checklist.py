#!/usr/bin/env python
"""The shared 'Blocked by' checklist on the generic task create/edit forms."""
import re

from fastapi.testclient import TestClient

from test_kboard import full_app_create  # noqa: F401  (fixture)


def setup(full_app_create):  # noqa: F811
    db, d = full_app_create["db"], full_app_create["domain_name"]
    project = db.add_project("Game")
    phase = db.add_phase("Move and shoot", project_id=project.project_id)
    a = db.add_task("Map", project_id=project.project_id, phase_id=phase.phase_id)
    b = db.add_task("Ships", project_id=project.project_id, phase_id=phase.phase_id)
    done = db.add_task("Old work", project_id=project.project_id)
    rec = db.get_task_by_id(done.task_id)
    rec.status = "Done"
    rec.save()
    return TestClient(full_app_create["app"]), db, d, project, phase, a, b, done


def row_classes(html, task_id):
    m = re.search(r'<label class="([^"]*)">\s*<input type="checkbox" name="blocker_ids" value="%d"'
                  % task_id, html)
    assert m, task_id
    return m.group(1)


def blockers(db, task_id):
    return sorted(x.task_id for x in db.get_task_by_id(task_id).get_blockers(only_not_done=False))


def test_create_page_uses_shared_checklist(full_app_create):  # noqa: F811
    client, db, d, project, phase, a, b, done = setup(full_app_create)
    page = client.get(f"/{d}/phase/{phase.phase_id}/task/new").text
    assert f"T{a.task_id}" in page and "· Move and shoot" in page      # ids and phase names
    assert "hidden" in row_classes(page, done.task_id)               # done tasks hidden...
    assert "show 1 done task" in page                                # ...behind the toggle
    assert "hidden" not in row_classes(page, a.task_id)

    client.post(f"/{d}/phase/{phase.phase_id}/task/new",
                data={"name": "Gunnery", "status": "ToDo", "blocker_ids": [str(a.task_id), str(b.task_id)]})
    new = db.get_task_by_name("Gunnery")
    assert blockers(db, new.task_id) == sorted([a.task_id, b.task_id])
    client.post(f"/{d}/project/{project.project_id}/task/new",
                data={"name": "Scoring", "status": "ToDo", "blocker_ids": [str(new.task_id)]})
    assert blockers(db, db.get_task_by_name("Scoring").task_id) == [new.task_id]


def test_edit_page_and_modal_keep_done_blocker_and_refuse_loops(full_app_create):  # noqa: F811
    client, db, d, project, phase, a, b, done = setup(full_app_create)
    db.get_task_by_id(a.task_id).add_blocker(db.get_task_by_id(done.task_id))
    db.get_task_by_id(b.task_id).add_blocker(db.get_task_by_id(a.task_id))      # b waits on a

    for url in (f"/{d}/task/{a.task_id}/edit", f"/{d}/task/{a.task_id}/edit-modal"):
        page = client.get(url).text
        assert "hidden" not in row_classes(page, done.task_id)       # chosen done blocker shown
        assert f'name="blocker_ids" value="{a.task_id}"' not in page  # not itself

    form = {"name": "Map", "status": "ToDo", "project_id": str(project.project_id),
            "phase_id": str(phase.phase_id)}
    # a can't wait on b: b already waits on a
    res = client.post(f"/{d}/task/{a.task_id}/edit", data={**form, "name": "Map v2",
                                                         "blocker_ids": [str(b.task_id)]})
    assert "would make a loop" in res.text
    res = client.post(f"/{d}/task/{a.task_id}/edit-modal", data={**form, "name": "Map v2",
                                                               "blocker_ids": [str(b.task_id)]})
    assert "would make a loop" in res.text and "close-modal" not in res.headers.get("hx-trigger", "")
    assert db.get_task_by_id(a.task_id).name == "Map"                # nothing saved
    assert blockers(db, a.task_id) == [done.task_id]

    # keeping the done blocker and clearing it both work
    client.post(f"/{d}/task/{a.task_id}/edit-modal", data={**form, "blocker_ids": [str(done.task_id)]})
    assert blockers(db, a.task_id) == [done.task_id]
    client.post(f"/{d}/task/{a.task_id}/edit", data=form)
    assert blockers(db, a.task_id) == []


def test_edit_modal_stays_open_with_edits_on_error(full_app_create):  # noqa: F811
    client, db, d, project, phase, a, b, done = setup(full_app_create)
    db.get_task_by_id(b.task_id).add_blocker(db.get_task_by_id(a.task_id))      # b waits on a
    url = f"/{d}/task/{a.task_id}/edit-modal"
    form = {"name": "Map v2", "status": "Doing", "description": "edited text",
            "project_id": str(project.project_id), "phase_id": str(phase.phase_id)}

    res = client.post(url, data={**form, "blocker_ids": [str(b.task_id)]})
    assert "close-modal" not in res.headers.get("hx-trigger", "")
    assert 'id="modal-phase_id"' in res.text or "Edit Task" in res.text        # the form again
    assert "would make a loop" in res.text
    assert 'value="Map v2"' in res.text and "edited text" in res.text          # user's edits kept
    assert re.search(r'<option value="Doing"\s+selected', res.text)
    assert re.search(r'name="blocker_ids" value="%d"\s+class="checkbox checkbox-sm"\s+checked'
                     % b.task_id, res.text)                                    # choice kept

    # a save the store refuses (bad status) also re-renders the form with the reason
    res = client.post(url, data={**form, "status": "Blocked"})
    assert "Edit Task" in res.text and "Nothing was saved" in res.text
    assert db.get_task_by_id(a.task_id).name == "Map"


def test_edit_page_error_wording_matches_modal(full_app_create):  # noqa: F811
    client, db, d, project, phase, a, b, done = setup(full_app_create)
    form = {"name": "Ships", "status": "ToDo", "project_id": str(project.project_id),
            "phase_id": str(phase.phase_id)}
    page = client.post(f"/{d}/task/{a.task_id}/edit", data=form).text
    modal = client.post(f"/{d}/task/{a.task_id}/edit-modal", data=form).text
    msg = "Already have a task named Ships. Nothing was saved."
    assert msg in page and msg in modal
    assert db.get_task_by_id(a.task_id).name == "Map"
