#!/usr/bin/env python
from pathlib import Path
import json
import pytest
from fastapi.testclient import TestClient

from dpm.fastapi.server import DPMServer
from dpm.fastapi.dpm.api_router import NoteCreate, NoteUpdate
from dpm.store.wrappers import ModelDB


@pytest.fixture
def full_app_create(tmp_path):
    domain_name = "domain1"
    domain_db_name = f"{domain_name}.db"
    db_path = Path(tmp_path) / domain_db_name
    db1 = ModelDB(tmp_path, name_override=domain_db_name, autocreate=True)
    config = {
        "databases": {
            domain_name: {
                "path": str(db_path),
                "description": "Test domain 1"
            }
        }
    }
    config_path = tmp_path / "config.json"
    with open(config_path, "w") as f:
        json.dump(config, f)

    server = DPMServer(config_path)
    dpm_manager = server.dpm_manager
    domain = dpm_manager.domain_catalog.pmdb_domains[domain_name]

    return dict(app=server.app,
                domain_name=domain_name,
                db=domain.db,
                db_dir=domain.db_path.parent,
                target_db_name=domain.db_path.name)


def test_note_crud(full_app_create):
    setup = full_app_create
    db: ModelDB = setup['db']
    domain = setup['domain_name']
    client = TestClient(setup['app'])

    # Create a project to attach notes to
    project = db.add_project("test_project", "A test project")
    pid = project.project_id

    # POST /api/{domain}/notes — create note
    create_url = f"/api/{domain}/notes"
    payload = NoteCreate(body="First note", title="Title A", project_id=pid)
    res = client.post(create_url, json=payload.model_dump())
    assert res.status_code == 201
    data = res.json()
    note_id = data['note_id']
    assert data['body'] == "First note"
    assert data['title'] == "Title A"
    assert data['project_id'] == pid

    # GET /api/{domain}/notes/{note_id}
    get_url = f"/api/{domain}/notes/{note_id}"
    res = client.get(get_url)
    assert res.status_code == 200
    data = res.json()
    assert data['note_id'] == note_id
    assert data['body'] == "First note"

    # PUT /api/{domain}/notes/{note_id}
    update_url = f"/api/{domain}/notes/{note_id}"
    update = NoteUpdate(body="Updated body", title="Updated title")
    res = client.put(update_url, json=update.model_dump())
    assert res.status_code == 200
    data = res.json()
    assert data['body'] == "Updated body"
    assert data['title'] == "Updated title"

    # GET after update confirms changes
    res = client.get(get_url)
    assert res.status_code == 200
    assert res.json()['body'] == "Updated body"

    # DELETE /api/{domain}/notes/{note_id}
    res = client.delete(delete_url := f"/api/{domain}/notes/{note_id}")
    assert res.status_code == 204

    # GET after delete returns 404
    res = client.get(get_url)
    assert res.status_code == 404


def test_note_list_for_entities(full_app_create):
    setup = full_app_create
    db: ModelDB = setup['db']
    domain = setup['domain_name']
    client = TestClient(setup['app'])

    project = db.add_project("list_proj", "proj")
    phase = db.add_phase("list_phase", project=project)
    task = db.add_task("list_task", project_id=project.project_id, phase_id=phase.phase_id)

    pid = project.project_id
    phid = phase.phase_id
    tid = task.task_id

    # Create notes for each entity type
    client.post(f"/api/{domain}/notes", json={"body": "pnote", "project_id": pid})
    client.post(f"/api/{domain}/notes", json={"body": "phnote", "phase_id": phid})
    client.post(f"/api/{domain}/notes", json={"body": "tnote", "task_id": tid})

    # GET project notes
    res = client.get(f"/api/{domain}/projects/{pid}/notes")
    assert res.status_code == 200
    notes = res.json()
    assert len(notes) == 1
    assert notes[0]['body'] == "pnote"

    # GET phase notes
    res = client.get(f"/api/{domain}/phases/{phid}/notes")
    assert res.status_code == 200
    notes = res.json()
    assert len(notes) == 1
    assert notes[0]['body'] == "phnote"

    # GET task notes
    res = client.get(f"/api/{domain}/tasks/{tid}/notes")
    assert res.status_code == 200
    notes = res.json()
    assert len(notes) == 1
    assert notes[0]['body'] == "tnote"


def test_note_404_on_nonexistent(full_app_create):
    setup = full_app_create
    domain = setup['domain_name']
    client = TestClient(setup['app'])

    res = client.get(f"/api/{domain}/notes/99999")
    assert res.status_code == 404

    res = client.put(f"/api/{domain}/notes/99999", json={"body": "x"})
    assert res.status_code == 404

    res = client.delete(f"/api/{domain}/notes/99999")
    assert res.status_code == 404


def test_note_400_on_invalid_fk(full_app_create):
    setup = full_app_create
    domain = setup['domain_name']
    client = TestClient(setup['app'])

    res = client.post(f"/api/{domain}/notes",
                      json={"body": "bad", "project_id": 99999})
    assert res.status_code == 400


def test_note_404_for_entity_notes_list(full_app_create):
    setup = full_app_create
    domain = setup['domain_name']
    client = TestClient(setup['app'])

    res = client.get(f"/api/{domain}/projects/99999/notes")
    assert res.status_code == 404

    res = client.get(f"/api/{domain}/phases/99999/notes")
    assert res.status_code == 404

    res = client.get(f"/api/{domain}/tasks/99999/notes")
    assert res.status_code == 404
