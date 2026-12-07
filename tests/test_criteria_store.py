#!/usr/bin/env python
import json
import pytest

from dpm.store.domains import DomainCatalog
from dpm.store.wrappers import ModelDB
from dpm.store.sw_models import GuardrailType, CriterionStatus, VerifyMethod
from dpm.store.sw_wrappers import CriteriaUnmet, CriterionRecord


@pytest.fixture
def sw_db(tmp_path):
    ModelDB(tmp_path, name_override="test_criteria.sqlite", autocreate=True)
    config = {
        "databases": {
            "TestDomain": {
                "path": str(tmp_path / "test_criteria.sqlite"),
                "description": "Test domain",
                "domain_mode": "software"
            }
        }
    }
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config))
    catalog = DomainCatalog.from_json_config(config_path)
    domain = catalog.pmdb_domains['TestDomain']
    return domain.db, domain


def make_story_and_task(db, domain, guardrail=GuardrailType.PRODUCTION):
    sw = db.sw_model_db
    epic = sw.add_epic(domain, "epic1", guardrail_type=guardrail)
    story = sw.add_story(domain, "story1", epic=epic)
    task = sw.add_task(domain, "task1", story=story)
    return epic, story, task


def mark_done(db, task_id):
    rec = db.get_task_by_id(task_id)
    rec.status = 'Done'
    rec.save()
    return rec


def test_add_and_list_criteria(sw_db):
    db, domain = sw_db
    _, story, task = make_story_and_task(db, domain)

    c1 = task.add_criterion("negative balance rejects txn")
    c2 = task.add_criterion("user sees insufficient funds alert")
    assert isinstance(c1, CriterionRecord)
    assert c1.status == CriterionStatus.PENDING
    assert c1.task_id == task.task_id and c1.phase_id is None and c1.project_id is None
    assert c2.position > c1.position
    assert [c.criterion_id for c in task.criteria] == [c1.criterion_id, c2.criterion_id]
    assert "PENDING".lower() in repr(c1).lower()

    sc = story.add_criterion("end to end withdrawal flow works")
    assert sc.phase_id == story.phase_id
    assert story.criteria == [sc]
    assert task.criteria[0] == c1

    # explicit position orders first
    c0 = task.add_criterion("first", position=0.5)
    assert task.criteria[0] == c0

    assert db.sw_model_db.get_criterion_by_id(c1.criterion_id) == c1
    assert db.sw_model_db.get_criterion_by_id(99999) is None


def test_add_criterion_validation(sw_db):
    db, domain = sw_db
    sw = db.sw_model_db
    epic, story, task = make_story_and_task(db, domain)
    with pytest.raises(Exception, match="exactly one"):
        sw.add_criterion("x")
    with pytest.raises(Exception, match="exactly one"):
        sw.add_criterion("x", task_id=task.task_id, phase_id=story.phase_id)
    with pytest.raises(Exception, match="empty"):
        sw.add_criterion("  ", task_id=task.task_id)
    with pytest.raises(Exception, match="Invalid task id"):
        sw.add_criterion("x", task_id=99999)
    with pytest.raises(Exception, match="Invalid phase id"):
        sw.add_criterion("x", phase_id=99999)
    pc = sw.add_criterion("epic exit criterion", project_id=epic.project_id)
    assert sw.get_criteria_for_project(epic.project_id) == [pc]


def test_verify_and_reset(sw_db):
    db, domain = sw_db
    _, _, task = make_story_and_task(db, domain)
    c = task.add_criterion("negative balance rejects txn")

    c.verify(CriterionStatus.PASS, method=VerifyMethod.TEST,
             evidence="tests/test_bank.py::test_negative", verified_by="llm:qwen")
    fetched = db.sw_model_db.get_criterion_by_id(c.criterion_id)
    assert fetched.status == CriterionStatus.PASS
    assert fetched.method == VerifyMethod.TEST
    assert fetched.evidence == "tests/test_bank.py::test_negative"
    assert fetched.verified_by == "llm:qwen"
    assert fetched.verified_time is not None
    assert fetched.is_satisfied

    fetched.reset()
    fetched = db.sw_model_db.get_criterion_by_id(c.criterion_id)
    assert fetched.status == CriterionStatus.PENDING
    assert fetched.method is None and fetched.evidence is None
    assert fetched.verified_by is None and fetched.verified_time is None

    with pytest.raises(Exception, match="reset"):
        c.verify(CriterionStatus.PENDING)


def test_waive_requires_evidence(sw_db):
    db, domain = sw_db
    _, _, task = make_story_and_task(db, domain)
    c = task.add_criterion("perf under 100ms")
    with pytest.raises(Exception, match="evidence"):
        c.verify(CriterionStatus.WAIVED)
    c.verify(CriterionStatus.WAIVED, evidence="deferred to perf story")
    assert c.is_satisfied


def test_text_edit_resets_verification(sw_db):
    db, domain = sw_db
    _, _, task = make_story_and_task(db, domain)
    c = task.add_criterion("negative balance rejects txn")
    c.verify(CriterionStatus.PASS, method=VerifyMethod.MANUAL, verified_by="human")

    # position change alone keeps verification
    c.position = 5.0
    c.save()
    assert c.status == CriterionStatus.PASS

    c.text = "zero or negative balance rejects txn"
    c.save()
    fetched = db.sw_model_db.get_criterion_by_id(c.criterion_id)
    assert fetched.text == "zero or negative balance rejects txn"
    assert fetched.status == CriterionStatus.PENDING
    assert fetched.verified_by is None

    fetched.text = ""
    with pytest.raises(Exception, match="empty"):
        fetched.save()


def test_delete_criterion(sw_db):
    db, domain = sw_db
    _, _, task = make_story_and_task(db, domain)
    c = task.add_criterion("x")
    cid = c.criterion_id
    c.delete_from_db()
    assert c.criterion_id is None
    assert db.sw_model_db.get_criterion_by_id(cid) is None
    assert task.criteria == []


def test_gate_blocks_unmet_criteria(sw_db):
    db, domain = sw_db
    _, _, task = make_story_and_task(db, domain)
    c1 = task.add_criterion("a")
    c2 = task.add_criterion("b")
    c1.verify(CriterionStatus.PASS)
    c2.verify(CriterionStatus.FAIL)

    with pytest.raises(CriteriaUnmet) as exc:
        mark_done(db, task.task_id)
    assert exc.value.open_criteria == [c2]
    assert "1 of 2" in str(exc.value)
    assert db.get_task_by_id(task.task_id).status != 'Done'

    c2.verify(CriterionStatus.WAIVED, evidence="out of scope")
    assert mark_done(db, task.task_id).status == 'Done'

    # saving an already-Done task does not re-run the gate
    rec = db.get_task_by_id(task.task_id)
    rec.description = "edited"
    rec.save()
    assert db.get_task_by_id(task.task_id).status == 'Done'


@pytest.mark.parametrize("guardrail,blocked", [
    (GuardrailType.PRODUCTION, True),
    (GuardrailType.MVP, True),
    (GuardrailType.PROTOTYPE, False),
    (GuardrailType.POC, False),
    (GuardrailType.STUDY, False),
    (GuardrailType.RESEARCH, False),
])
def test_gate_guardrail_requires_criteria(sw_db, guardrail, blocked):
    db, domain = sw_db
    _, _, task = make_story_and_task(db, domain, guardrail=guardrail)
    assert task.guardrail_type == guardrail
    if blocked:
        with pytest.raises(CriteriaUnmet, match="at least one"):
            mark_done(db, task.task_id)
    else:
        assert mark_done(db, task.task_id).status == 'Done'


def test_gate_ignores_plain_tasks(sw_db):
    """Tasks without the SW overlay and without criteria are not gated."""
    db, domain = sw_db
    project = db.add_project("plain")
    task = db.add_task("plain task", project_id=project.project_id)
    assert mark_done(db, task.task_id).status == 'Done'


def test_story_completion(sw_db):
    db, domain = sw_db
    sw = db.sw_model_db
    epic, story, task = make_story_and_task(db, domain)
    tc = task.add_criterion("task criterion")

    assert not story.can_complete
    assert "tasks not done" in story.completion_block_reason

    tc.verify(CriterionStatus.PASS)
    mark_done(db, task.task_id)
    # PRODUCTION story with no criteria of its own cannot complete
    assert "at least one" in story.completion_block_reason

    sc = story.add_criterion("integration works")
    assert "not passed" in story.completion_block_reason
    sc.verify(CriterionStatus.PASS)
    assert story.can_complete

    # POC story with done tasks and no criteria can complete
    poc_story = sw.add_story(domain, "poc story", epic=epic, guardrail_type=GuardrailType.POC)
    assert poc_story.can_complete


def test_delete_cascades(sw_db):
    db, domain = sw_db
    sw = db.sw_model_db
    epic, story, task = make_story_and_task(db, domain)
    tc = task.add_criterion("t")
    sc = story.add_criterion("s")
    pc = sw.add_criterion("p", project_id=epic.project_id)

    db.get_task_by_id(task.task_id).delete_from_db()
    assert sw.get_criterion_by_id(tc.criterion_id) is None
    assert sw.get_criterion_by_id(sc.criterion_id) is not None

    db.get_phase_by_id(story.phase_id).delete_from_db()
    assert sw.get_criterion_by_id(sc.criterion_id) is None

    db.get_project_by_id(epic.project_id).delete_from_db()
    assert sw.get_criterion_by_id(pc.criterion_id) is None


# --- reopen on criterion change ---

def done_task_with_passed_criterion(db, domain):
    epic, story, task = make_story_and_task(db, domain)
    c = task.add_criterion("a")
    c.verify(CriterionStatus.PASS)
    mark_done(db, task.task_id)
    return epic, story, task, c


def done_story(db, story):
    sc = story.add_criterion("integration works")
    sc.verify(CriterionStatus.PASS)
    story.status = 'Done'
    story.save()
    return sc


@pytest.mark.parametrize("change", ["reset", "fail", "reword", "add", "delete_last"])
def test_criterion_change_reopens_done_task(sw_db, change):
    db, domain = sw_db
    _, _, task, c = done_task_with_passed_criterion(db, domain)
    if change == "reset":
        c.reset()
    elif change == "fail":
        c.verify(CriterionStatus.FAIL, method=VerifyMethod.LLM_REVIEW)
    elif change == "reword":
        c.text = "a, but stricter"
        c.save()
    elif change == "add":
        task.add_criterion("new requirement")
    elif change == "delete_last":
        c.delete_from_db()   # PRODUCTION task now has no criteria
    assert db.get_task_by_id(task.task_id).status == 'Doing'


def test_criterion_change_that_keeps_task_done(sw_db):
    db, domain = sw_db
    _, _, task, c = done_task_with_passed_criterion(db, domain)
    c.position = 3.0
    c.save()
    c.verify(CriterionStatus.WAIVED, evidence="superseded")
    assert db.get_task_by_id(task.task_id).status == 'Done'
    # deleting a satisfied criterion while another remains keeps it done
    c2 = task.add_criterion("b")   # reopens
    c2.verify(CriterionStatus.PASS)
    mark_done(db, task.task_id)
    c.delete_from_db()
    assert db.get_task_by_id(task.task_id).status == 'Done'


def test_reopened_task_reopens_story(sw_db):
    db, domain = sw_db
    sw = db.sw_model_db
    _, story, task, c = done_task_with_passed_criterion(db, domain)
    done_story(db, story)
    assert sw.get_story_for_phase(story.phase_id).status == 'Done'
    c.reset()
    assert db.get_task_by_id(task.task_id).status == 'Doing'
    assert sw.get_story_for_phase(story.phase_id).status == 'Doing'


def test_manual_task_reopen_reopens_story(sw_db):
    db, domain = sw_db
    sw = db.sw_model_db
    _, story, task, _ = done_task_with_passed_criterion(db, domain)
    done_story(db, story)
    rec = db.get_task_by_id(task.task_id)
    rec.status = 'ToDo'
    rec.save()
    assert sw.get_story_for_phase(story.phase_id).status == 'Doing'


def test_story_criterion_change_reopens_story(sw_db):
    db, domain = sw_db
    sw = db.sw_model_db
    _, story, task, _ = done_task_with_passed_criterion(db, domain)
    sc = done_story(db, story)
    sc.verify(CriterionStatus.FAIL)
    assert sw.get_story_for_phase(story.phase_id).status == 'Doing'
    # task is unaffected by story criteria
    assert db.get_task_by_id(task.task_id).status == 'Done'


# --- story status ---

def test_story_status_and_gate(sw_db):
    db, domain = sw_db
    sw = db.sw_model_db
    _, story, task = make_story_and_task(db, domain)
    assert story.status == 'ToDo'
    with pytest.raises(Exception, match="Status not valid"):
        story.status = 'Finished'

    story.status = 'Doing'
    story.save()
    assert sw.get_story_for_phase(story.phase_id).status == 'Doing'

    story.status = 'Done'
    with pytest.raises(CriteriaUnmet, match="tasks not done"):
        story.save()
    assert sw.get_story_for_phase(story.phase_id).status == 'Doing'

    tc = task.add_criterion("t")
    tc.verify(CriterionStatus.PASS)
    mark_done(db, task.task_id)
    sc = story.add_criterion("s")
    with pytest.raises(CriteriaUnmet) as exc:
        story.save()
    assert exc.value.open_criteria == [sc]

    sc.verify(CriterionStatus.PASS)
    story.save()
    assert sw.get_story_for_phase(story.phase_id).status == 'Done'

    # re-saving a Done story (e.g. rename) does not re-run the gate
    story.description = "renamed"
    story.save()


def test_story_status_migration(tmp_path):
    """An existing database whose story table predates the status column gets it added."""
    import sqlite3
    db = ModelDB(tmp_path, name_override="old.sqlite", autocreate=True)
    db.close()
    conn = sqlite3.connect(tmp_path / "old.sqlite")
    conn.execute("ALTER TABLE story DROP COLUMN status")
    conn.execute("INSERT INTO project (name, name_lower) VALUES ('p', 'p')")
    conn.execute("INSERT INTO phase (name, name_lower, project_id, position) VALUES ('s', 's', 1, 1.0)")
    conn.execute("INSERT INTO story (phase_id, guardrail_type) VALUES (1, 'PRODUCTION')")
    conn.commit()
    cols = [r[1] for r in conn.execute("PRAGMA table_info(story)")]
    assert "status" not in cols
    conn.close()

    db = ModelDB(tmp_path, name_override="old.sqlite")
    story = db.sw_model_db.get_story_for_phase(1)
    assert story.status == 'ToDo'


@pytest.mark.parametrize("legacy,canonical",
                         [("Todo", "ToDo"), ("InProgress", "Doing"), ("Blocked", "ToDo")])
def test_legacy_task_status_migrated(sw_db, tmp_path, legacy, canonical):
    """Legacy status values written by older code are rewritten on open."""
    import sqlite3
    db, domain = sw_db
    _, _, task = make_story_and_task(db, domain)
    assert task.status == 'ToDo'
    db.close()
    conn = sqlite3.connect(tmp_path / "test_criteria.sqlite")
    conn.execute("UPDATE task SET status = ? WHERE id = ?", (legacy, task.task_id))
    conn.commit()
    conn.close()

    db = ModelDB(tmp_path, name_override="test_criteria.sqlite")
    assert db.get_task_by_id(task.task_id).status == canonical


@pytest.mark.parametrize("bad", ["InProgress", "Blocked", "Todo", ""])
def test_save_rejects_invalid_status(sw_db, bad):
    db, domain = sw_db
    _, _, task = make_story_and_task(db, domain)
    rec = db.get_task_by_id(task.task_id)
    rec.status = bad
    with pytest.raises(Exception, match="Status not valid"):
        rec.save()
    assert db.get_task_by_id(task.task_id).status == 'ToDo'


@pytest.mark.parametrize("how", ["sw_add", "generic_add", "move_in"])
def test_new_task_reopens_done_story(sw_db, how):
    db, domain = sw_db
    sw = db.sw_model_db
    epic, story, task, _ = done_task_with_passed_criterion(db, domain)
    done_story(db, story)
    if how == "sw_add":
        sw.add_task(domain, "late task", story=story)
    elif how == "generic_add":
        db.add_task("late task", phase_id=story.phase_id)
    elif how == "move_in":
        loose = sw.add_task(domain, "loose task", epic=epic)
        rec = db.get_task_by_id(loose.task_id)
        rec.phase_id = story.phase_id
        rec.save()
    assert sw.get_story_for_phase(story.phase_id).status == 'Doing'


def test_done_task_added_to_done_story_keeps_it_done(sw_db):
    db, domain = sw_db
    sw = db.sw_model_db
    _, story, _, _ = done_task_with_passed_criterion(db, domain)
    done_story(db, story)
    db.add_task("already finished", phase_id=story.phase_id, status='Done')
    assert sw.get_story_for_phase(story.phase_id).status == 'Done'
