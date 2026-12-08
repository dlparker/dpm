#!/usr/bin/env python
"""Files attached to notes: storage, limits, serving and the notes modal."""
import json

import pytest
from fastapi.testclient import TestClient

from dpm.fastapi.server import DPMServer
from dpm.store.wrappers import MAX_NOTE_FILE_BYTES, ModelDB, NoteFileRejected, sniff_image_type

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


@pytest.fixture
def app(tmp_path):
    ModelDB(tmp_path, name_override="d.db", autocreate=True)
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"databases": {"d": {"path": str(tmp_path / "d.db"),
                                                   "description": ""}}}))
    server = DPMServer(cfg)
    db = server.dpm_manager.domain_catalog.pmdb_domains["d"].db
    project = db.add_project("Game")
    phase = db.add_phase("Phase 1", project_id=project.project_id)
    task = db.add_task("Turrets", project_id=project.project_id, phase_id=phase.phase_id)
    return dict(client=TestClient(server.app), db=db, project=project, phase=phase, task=task)


# --- store ---

def test_sniff_image_type():
    assert sniff_image_type(PNG) == "image/png"
    assert sniff_image_type(b"\xff\xd8\xff\xe0rest") == "image/jpeg"
    assert sniff_image_type(b"GIF89a...") == "image/gif"
    assert sniff_image_type(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
    assert sniff_image_type(SVG) is None and sniff_image_type(b"") is None


def test_note_with_file(app):
    db, task = app["db"], app["task"]
    note = db.add_note("", title="Gun range idea", task_id=task.task_id,
                       file_name="C:\\Users\\me\\sketch.png", file_data=PNG)
    f = note.file
    assert f is not None and f.filename == "sketch.png"     # path stripped
    assert f.content_type == "image/png" and f.is_image and f.size == len(PNG)
    info, data = db.get_note_file_data(f.file_id)
    assert data == PNG and info == f

    # a name claiming to be an image doesn't make it one
    fake = db.add_note("x", task_id=task.task_id, file_name="evil.png", file_data=SVG)
    assert not fake.file.is_image and fake.file.content_type == "application/octet-stream"
    svg = db.add_note("x", task_id=task.task_id, file_name="d.svg", file_data=SVG)
    assert svg.file.content_type == "image/svg+xml" and not svg.file.is_image
    assert db.add_note("plain", task_id=task.task_id).file is None


def test_file_limits(app):
    db, tid = app["db"], app["task"].task_id
    with pytest.raises(NoteFileRejected, match="empty"):
        db.add_note("", task_id=tid, file_name="a.png", file_data=b"")
    with pytest.raises(NoteFileRejected, match="limit"):
        db.add_note("", task_id=tid, file_name="big.bin", file_data=b"0" * (MAX_NOTE_FILE_BYTES + 1))
    with pytest.raises(NoteFileRejected, match="no name"):
        db.add_note("", task_id=tid, file_name=" ", file_data=PNG)
    assert db.get_notes_for_task(app["task"]) == []    # nothing half-created


def test_deletes_cascade_to_files(app):
    db, task = app["db"], app["task"]
    n1 = db.add_note("", task_id=task.task_id, file_name="a.png", file_data=PNG)
    fid = n1.file.file_id
    n1.delete_from_db()
    assert db.get_note_file_data(fid) is None
    n2 = db.add_note("", task_id=task.task_id, file_name="b.png", file_data=PNG)
    fid = n2.file.file_id
    db.get_task_by_id(task.task_id).delete_from_db()
    assert db.get_note_file_data(fid) is None


# --- UI ---

def notes_url(app, kind="task", entity_id=None):
    return f"/d/notes/{kind}/{entity_id or app['task'].task_id}"


def test_upload_image_and_serve_it(app):
    client = app["client"]
    res = client.post(notes_url(app), data={"title": "Range sketch", "body": "see the curve"},
                      files={"file": ("sketch.png", PNG, "image/png")})
    assert res.status_code == 200
    note = app["db"].get_notes_for_task(app["task"])[0]
    url = f"/d/note-file/{note.file.file_id}"
    assert f'<img src="http://testserver{url}"' in res.text or f'<img src="{url}"' in res.text
    assert "sketch.png" in res.text and "see the curve" in res.text

    got = client.get(url)
    assert got.status_code == 200 and got.content == PNG
    assert got.headers["content-type"] == "image/png"
    assert got.headers["content-disposition"].startswith("inline")
    assert got.headers["x-content-type-options"] == "nosniff"

    modal = client.get(f"/d/notes-modal/task/{app['task'].task_id}").text
    assert 'type="file"' in modal and 'hx-encoding="multipart/form-data"' in modal


def test_non_image_is_download_only(app):
    client = app["client"]
    client.post(notes_url(app, "phase", app["phase"].phase_id), data={"body": ""},
                files={"file": ("diagram.svg", SVG, "image/svg+xml")})
    note = app["db"].get_notes_for_phase(app["phase"])[0]
    got = client.get(f"/d/note-file/{note.file.file_id}")
    assert got.headers["content-type"] == "application/octet-stream"
    assert got.headers["content-disposition"].startswith("attachment")
    assert "diagram.svg" in got.headers["content-disposition"]
    listing = client.get(f"/d/notes-modal/phase/{app['phase'].phase_id}").text
    assert "<img" not in listing and "download" in listing


def test_upload_errors_and_optional_body(app):
    client = app["client"]
    res = client.post(notes_url(app), data={"body": "  "})
    assert "needs some text or an attached file" in res.text
    res = client.post(notes_url(app), data={"body": ""}, files={"file": ("e.png", b"", "image/png")})
    assert "File not attached" in res.text and "is empty" in res.text
    assert app["db"].get_notes_for_task(app["task"]) == []

    # text notes still work, without a file
    client.post(notes_url(app, "project", app["project"].project_id), data={"body": "text only"})
    assert app["db"].get_notes_for_project(app["project"])[0].body == "text only"
    assert client.get("/d/note-file/999").status_code == 404


def test_edit_file_note_caption(app):
    client, db, task = app["client"], app["db"], app["task"]
    note = db.add_note("old caption", task_id=task.task_id, file_name="a.png", file_data=PNG)
    form = {"body": "", "title": "t", "note_type": "task", "entity_id": task.task_id}
    res = client.post(f"/d/note/{note.note_id}", data=form)
    assert res.status_code == 200
    saved = db.get_note_by_id(note.note_id)
    assert saved.body == "" and saved.file is not None     # caption cleared, file kept
