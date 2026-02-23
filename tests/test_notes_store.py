#!/usr/bin/env python
from pathlib import Path
import pytest

from dpm.store.models import Note
from dpm.store.wrappers import ModelDB, NoteRecord


@pytest.fixture
def create_db():
    db_dir = Path("/tmp")
    target_db_name = "discard_test_notes_store.sqlite"
    target_db_path = db_dir / target_db_name
    if target_db_path.exists():
        target_db_path.unlink()
    model_db = ModelDB(db_dir, name_override=target_db_name, autocreate=True)
    return model_db


def test_note_create_and_get(create_db):
    db = create_db
    project = db.add_project("proj1", "Test project")

    note = db.add_note(body="Hello world", project_id=project.project_id)
    assert note.note_id is not None
    assert note.body == "Hello world"
    assert note.title is None
    assert note.project_id == project.project_id
    assert note.phase_id is None
    assert note.task_id is None
    assert note.created_time is not None
    assert note.updated_time is not None
    assert "note" in repr(note)

    fetched = db.get_note_by_id(note.note_id)
    assert fetched is not None
    assert fetched == note
    assert fetched.body == "Hello world"


def test_note_with_title(create_db):
    db = create_db
    project = db.add_project("proj2", "Another project")
    note = db.add_note(body="Body text", title="My title", project_id=project.project_id)
    assert note.title == "My title"
    fetched = db.get_note_by_id(note.note_id)
    assert fetched.title == "My title"
    assert "My title" in repr(note)


def test_note_get_nonexistent(create_db):
    db = create_db
    result = db.get_note_by_id(99999)
    assert result is None


def test_note_update_via_save(create_db):
    db = create_db
    project = db.add_project("proj3", "proj")
    note = db.add_note(body="original body", project_id=project.project_id)
    orig_created = note.created_time

    note.body = "updated body"
    note.title = "new title"
    note.save()

    fetched = db.get_note_by_id(note.note_id)
    assert fetched.body == "updated body"
    assert fetched.title == "new title"
    assert fetched.created_time == orig_created
    assert fetched.updated_time >= orig_created


def test_note_delete(create_db):
    db = create_db
    project = db.add_project("proj4", "proj")
    note = db.add_note(body="to be deleted", project_id=project.project_id)
    note_id = note.note_id

    note.delete_from_db()
    assert note.note_id is None

    # Idempotent: deleting again should not raise
    note.delete_from_db()

    assert db.get_note_by_id(note_id) is None


def test_notes_for_project(create_db):
    db = create_db
    project = db.add_project("proj5", "proj")
    other_project = db.add_project("proj6", "other")

    n1 = db.add_note(body="note 1", project_id=project.project_id)
    n2 = db.add_note(body="note 2", project_id=project.project_id)
    db.add_note(body="other note", project_id=other_project.project_id)

    notes = db.get_notes_for_project(project)
    assert len(notes) == 2
    ids = {n.note_id for n in notes}
    assert n1.note_id in ids
    assert n2.note_id in ids


def test_notes_for_phase(create_db):
    db = create_db
    project = db.add_project("proj7", "proj")
    phase = db.add_phase("phase1", project=project)

    n1 = db.add_note(body="phase note 1", phase_id=phase.phase_id)
    n2 = db.add_note(body="phase note 2", phase_id=phase.phase_id)

    notes = db.get_notes_for_phase(phase)
    assert len(notes) == 2
    ids = {n.note_id for n in notes}
    assert n1.note_id in ids
    assert n2.note_id in ids


def test_notes_for_task(create_db):
    db = create_db
    project = db.add_project("proj8", "proj")
    task = db.add_task("task1", project_id=project.project_id)

    n1 = db.add_note(body="task note 1", task_id=task.task_id)
    n2 = db.add_note(body="task note 2", task_id=task.task_id)

    notes = db.get_notes_for_task(task)
    assert len(notes) == 2
    ids = {n.note_id for n in notes}
    assert n1.note_id in ids
    assert n2.note_id in ids


def test_note_invalid_fk(create_db):
    db = create_db
    with pytest.raises(Exception):
        db.add_note(body="bad", project_id=99999)

    with pytest.raises(Exception):
        db.add_note(body="bad", phase_id=99999)

    with pytest.raises(Exception):
        db.add_note(body="bad", task_id=99999)


def test_note_eq(create_db):
    db = create_db
    project = db.add_project("proj9", "proj")
    n1 = db.add_note(body="n1", project_id=project.project_id)
    n2 = db.add_note(body="n2", project_id=project.project_id)
    n1_copy = db.get_note_by_id(n1.note_id)
    assert n1 == n1_copy
    assert n1 != n2


def test_cascade_delete_task_deletes_notes(create_db):
    db = create_db
    project = db.add_project("proj10", "proj")
    task = db.add_task("task_cascade", project_id=project.project_id)
    note = db.add_note(body="will be deleted", task_id=task.task_id)
    note_id = note.note_id

    task.delete_from_db()
    assert db.get_note_by_id(note_id) is None


def test_cascade_delete_phase_deletes_notes(create_db):
    db = create_db
    project = db.add_project("proj11", "proj")
    phase = db.add_phase("phase_cascade", project=project)
    note = db.add_note(body="phase note cascade", phase_id=phase.phase_id)
    note_id = note.note_id

    phase.delete_from_db()
    assert db.get_note_by_id(note_id) is None


def test_cascade_delete_project_deletes_notes(create_db):
    db = create_db
    project = db.add_project("proj12", "proj")
    note = db.add_note(body="project note cascade", project_id=project.project_id)
    note_id = note.note_id

    # Need a phases list to be empty for simple delete
    project.delete_from_db()
    assert db.get_note_by_id(note_id) is None
