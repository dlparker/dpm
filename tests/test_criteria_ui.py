#!/usr/bin/env python
import json
import pytest
from fastapi.testclient import TestClient

from dpm.fastapi.server import DPMServer
from dpm.store.wrappers import ModelDB
from dpm.store.sw_models import CriterionStatus, GuardrailType

HTMX = {"HX-Request": "true"}


@pytest.fixture
def ui(tmp_path):
    name = "swui"
    ModelDB(tmp_path, name_override=f"{name}.db", autocreate=True)
    config = {"databases": {name: {"path": str(tmp_path / f"{name}.db"),
                                   "description": "", "domain_mode": "software"}}}
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config))
    server = DPMServer(config_path)
    domain = server.dpm_manager.domain_catalog.pmdb_domains[name]
    sw = domain.db.sw_model_db
    epic = sw.add_epic(domain, "Epic1")
    story = sw.add_story(domain, "Story1", epic=epic)
    task = sw.add_task(domain, "Task1", story=story)
    poc_task = sw.add_task(domain, "PocTask", epic=epic, guardrail_type=GuardrailType.POC)
    return dict(client=TestClient(server.app), d=name, db=domain.db, sw=sw,
                epic=epic, story=story, task=task, poc_task=poc_task)


def panel_url(ui, owner_type, owner_id, suffix="panel"):
    return f"/sw/{ui['d']}/criteria/{owner_type}/{owner_id}/{suffix}"


# --- panel and modal ---

def test_panel_and_modal(ui):
    c = ui["client"]
    tid = ui["task"].task_id
    pid = ui["story"].phase_id

    res = c.get(panel_url(ui, "task", tid))
    assert res.status_code == 200
    assert 'class="criteria-panel"' in res.text
    assert "No acceptance criteria yet" in res.text
    assert "Not ready for Done" in res.text and "at least one" in res.text
    assert "<!DOCTYPE" not in res.text

    res = c.get(panel_url(ui, "story", pid))
    assert res.status_code == 200 and "Not ready for Done" in res.text

    # POC task: no criteria needed
    res = c.get(panel_url(ui, "task", ui["poc_task"].task_id))
    assert "Criteria allow this task to be marked Done" in res.text

    res = c.get(panel_url(ui, "task", tid, "modal"))
    assert res.status_code == 200
    assert 'id="criteria-modal"' in res.text and "Task1" in res.text

    assert c.get(panel_url(ui, "task", 9999)).status_code == 404
    assert c.get(panel_url(ui, "story", 9999)).status_code == 404
    assert c.get(panel_url(ui, "epic", 1)).status_code == 400


def test_prompt_markdown(ui):
    c = ui["client"]
    ui["task"].add_criterion("negative balance rejects txn")
    res = c.get(panel_url(ui, "task", ui["task"].task_id, "prompt.md"))
    assert res.status_code == 200 and res.headers["content-type"].startswith("text/plain")
    assert "# Task T" in res.text and "negative balance rejects txn" in res.text
    res = c.get(panel_url(ui, "story", ui["story"].phase_id, "prompt.md"))
    assert "# Story S" in res.text
    assert c.get(panel_url(ui, "task", 9999, "prompt.md")).status_code == 404


# --- add / verify / edit / delete ---

def test_add_criterion(ui):
    c = ui["client"]
    tid = ui["task"].task_id
    url = f"/sw/{ui['d']}/criteria/task/{tid}"

    res = c.post(url, data={"text": "  "})
    assert res.status_code == 200
    assert "cannot be empty" in res.text
    assert "hx-trigger" not in res.headers

    res = c.post(url, data={"text": "negative balance rejects txn"})
    assert res.status_code == 200
    assert "negative balance rejects txn" in res.text
    assert "PENDING" in res.text and "0/1" in res.text
    assert res.headers["hx-trigger"] == "refresh-board"
    assert len(ui["task"].criteria) == 1

    res = c.post(f"/sw/{ui['d']}/criteria/story/{ui['story'].phase_id}", data={"text": "e2e"})
    assert "e2e" in res.text
    assert c.post(f"/sw/{ui['d']}/criteria/task/9999", data={"text": "x"}).status_code == 404


def test_verify_criterion(ui):
    c = ui["client"]
    crit = ui["task"].add_criterion("a")
    url = f"/sw/{ui['d']}/criterion/{crit.criterion_id}/verify"

    res = c.post(url, data={"status": "pass", "method": "test", "evidence": "tests/x.py::t"})
    assert res.status_code == 200
    assert "PASS" in res.text and "tests/x.py::t" in res.text and "human:ui" in res.text
    assert "1/1" in res.text and "Criteria allow this task" in res.text
    stored = ui["sw"].get_criterion_by_id(crit.criterion_id)
    assert stored.status == CriterionStatus.PASS and stored.verified_by == "human:ui"

    res = c.post(url, data={"status": "waived", "evidence": ""})
    assert "requires a reason" in res.text
    assert ui["sw"].get_criterion_by_id(crit.criterion_id).status == CriterionStatus.PASS

    res = c.post(url, data={"status": "waived", "evidence": "out of scope"})
    assert "WAIVED" in res.text

    res = c.post(url, data={"status": "fail"})
    assert "FAIL" in res.text

    res = c.post(url, data={"status": "pending"})
    assert "PENDING" in res.text
    assert ui["sw"].get_criterion_by_id(crit.criterion_id).verified_by is None

    assert c.post(url, data={"status": "bogus"}).status_code == 400
    assert c.post(url, data={"status": "pass", "method": "bogus"}).status_code == 400
    assert c.post(f"/sw/{ui['d']}/criterion/9999/verify", data={"status": "pass"}).status_code == 404


def test_verify_story_criterion_and_reopen(ui):
    c = ui["client"]
    tc = ui["task"].add_criterion("t")
    tc.verify(CriterionStatus.PASS)
    t = ui["db"].get_task_by_id(ui["task"].task_id)
    t.status = "Done"
    t.save()

    # failing the task's criterion through the UI reopens the task
    res = c.post(f"/sw/{ui['d']}/criterion/{tc.criterion_id}/verify", data={"status": "fail"})
    assert ">Doing<" in res.text
    assert ui["db"].get_task_by_id(ui["task"].task_id).status == "Doing"

    sc = ui["story"].add_criterion("s")
    res = c.post(f"/sw/{ui['d']}/criterion/{sc.criterion_id}/verify", data={"status": "pass"})
    assert res.status_code == 200 and "PASS" in res.text


def test_edit_and_delete_criterion(ui):
    c = ui["client"]
    crit = ui["task"].add_criterion("original")
    crit.verify(CriterionStatus.PASS)
    cid = crit.criterion_id

    res = c.get(f"/sw/{ui['d']}/criterion/{cid}/edit")
    assert res.status_code == 200
    assert "original" in res.text and "clears its verification" in res.text
    assert c.get(f"/sw/{ui['d']}/criterion/9999/edit").status_code == 404

    res = c.post(f"/sw/{ui['d']}/criterion/{cid}", data={"text": ""})
    assert "cannot be empty" in res.text

    res = c.post(f"/sw/{ui['d']}/criterion/{cid}", data={"text": "reworded"})
    assert "reworded" in res.text and "PENDING" in res.text
    assert ui["sw"].get_criterion_by_id(cid).status == CriterionStatus.PENDING

    res = c.delete(f"/sw/{ui['d']}/criterion/{cid}")
    assert res.status_code == 200 and "No acceptance criteria yet" in res.text
    assert ui["sw"].get_criterion_by_id(cid) is None
    assert c.delete(f"/sw/{ui['d']}/criterion/{cid}").status_code == 404


def test_project_criterion_not_editable_here(ui):
    c = ui["client"]
    pc = ui["sw"].add_criterion("epic level", project_id=ui["epic"].project_id)
    res = c.post(f"/sw/{ui['d']}/criterion/{pc.criterion_id}/verify", data={"status": "pass"})
    assert res.status_code == 400


# --- detail pages ---

def test_detail_pages_include_panel_and_status(ui):
    c = ui["client"]
    d = ui["d"]
    res = c.get(f"/sw/{d}/task/{ui['task'].swtask_id}")
    assert f"/sw/{d}/criteria/task/{ui['task'].task_id}/panel" in res.text

    res = c.get(f"/sw/{d}/story/{ui['story'].story_id}")
    assert f"/sw/{d}/criteria/story/{ui['story'].phase_id}/panel" in res.text
    assert 'badge badge-ghost">ToDo<' in res.text

    story = ui["sw"].get_story_by_id(ui["story"].story_id)
    story.status = "Doing"
    story.save()
    res = c.get(f"/sw/{d}/epic/{ui['epic'].epic_id}", headers=HTMX)
    assert 'badge badge-warning badge-xs">Doing<' in res.text


# --- edit modal ---

def test_edit_modal_story_status(ui):
    c = ui["client"]
    d = ui["d"]
    sid = ui["story"].story_id
    res = c.get(f"/sw/{d}/edit/story/{sid}")
    assert 'name="status"' in res.text

    res = c.post(f"/sw/{d}/edit/story/{sid}", data={"name": "Story1", "status": "Doing"})
    assert "close-modal" in res.headers.get("hx-trigger", "")
    assert ui["sw"].get_story_by_id(sid).status == "Doing"

    # Done refused: modal re-rendered with the error, nothing saved
    res = c.post(f"/sw/{d}/edit/story/{sid}", data={"name": "Story1 renamed", "status": "Done"})
    assert res.status_code == 200
    assert "hx-trigger" not in res.headers
    assert 'id="sw-edit-modal"' in res.text
    assert "tasks not done" in res.text and "Nothing was saved" in res.text
    assert f"/sw/{d}/criteria/story/{ui['story'].phase_id}/modal" in res.text
    assert 'value="Story1 renamed"' in res.text
    stored = ui["sw"].get_story_by_id(sid)
    assert stored.status == "Doing" and stored.name == "Story1"


def test_edit_modal_task_done_refused(ui):
    c = ui["client"]
    d = ui["d"]
    tid = ui["task"].swtask_id
    res = c.post(f"/sw/{d}/edit/task/{tid}",
                 data={"name": "Task1", "guardrail_type": "production", "status": "Done"})
    assert "at least one acceptance criterion" in res.text
    assert f"/sw/{d}/criteria/task/{ui['task'].task_id}/modal" in res.text
    assert ui["sw"].get_swtask_by_id(tid).status != "Done"


# --- kanban ---

def test_kanban_card_criteria_badge(ui):
    c = ui["client"]
    d = ui["d"]
    res = c.get(f"/sw/{d}/board/columns")
    assert "no AC" in res.text          # PRODUCTION task without criteria
    assert res.text.count("no AC") == 1  # POC task has no warning
    assert f"/sw/{d}/criteria/task/{ui['task'].task_id}/modal" in res.text

    a = ui["task"].add_criterion("a")
    ui["task"].add_criterion("b")
    a.verify(CriterionStatus.PASS)
    res = c.get(f"/sw/{d}/board/columns")
    assert "AC 1/2" in res.text and "no AC" not in res.text


def test_kanban_move_to_done_gated(ui):
    c = ui["client"]
    d = ui["d"]
    tid = ui["task"].swtask_id
    res = c.post(f"/sw/{d}/board/move-task", data={"task_id": tid, "new_status": "Done"})
    assert res.status_code == 200
    assert "Cannot mark task 'Task1' Done" in res.text and "alert-error" in res.text
    assert res.headers["hx-trigger"] == "refresh-board"
    assert ui["sw"].get_swtask_by_id(tid).status != "Done"

    crit = ui["task"].add_criterion("a")
    crit.verify(CriterionStatus.PASS)
    res = c.post(f"/sw/{d}/board/move-task", data={"task_id": tid, "new_status": "Done"})
    assert "moved successfully" in res.text
    assert ui["sw"].get_swtask_by_id(tid).status == "Done"


def test_story_page_task_criteria_badges(ui):
    from dpm.store.sw_models import CriterionStatus
    task, story = ui["task"], ui["story"]
    a, b, c, d = (task.add_criterion(t) for t in "abcd")
    a.verify(CriterionStatus.PASS)
    b.verify(CriterionStatus.WAIVED, evidence="n/a")
    c.verify(CriterionStatus.FAIL)
    page = ui["client"].get(f"/sw/{ui['d']}/story/{story.story_id}").text
    assert "AC 2/4" in page and "1 fail" in page and "1 pending" in page
    c.verify(CriterionStatus.PASS)
    d.verify(CriterionStatus.PASS)
    page = ui["client"].get(f"/sw/{ui['d']}/story/{story.story_id}").text
    assert "AC 4/4" in page and "fail</span>" not in page and "pending</span>" not in page


def test_story_page_flags_task_missing_required_criteria(ui):
    page = ui["client"].get(f"/sw/{ui['d']}/story/{ui['story'].story_id}").text
    assert "no AC" in page          # Task1 is PRODUCTION: criteria required
