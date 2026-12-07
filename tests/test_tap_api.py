#!/usr/bin/env python
"""TAP (Talk And Point) focus endpoints on the standalone server."""
import json

from fastapi.testclient import TestClient

from dpm.fastapi.server import DPMServer
from dpm.store.wrappers import ModelDB


def make_client(tmp_path):
    ModelDB(tmp_path, name_override="tap.db", autocreate=True)
    config = {"databases": {"tapdom": {"path": str(tmp_path / "tap.db"), "description": ""}}}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    server = DPMServer(path)
    return server, TestClient(server.app)


def test_focus_created_on_first_get(tmp_path):
    server, client = make_client(tmp_path)
    assert server.tap_focus is None
    res = client.get("/tap/api/tap_focus")
    assert res.status_code == 200
    body = res.json()
    assert body["task_id"] == 1 and body["uuid"]
    assert server.tap_focus.state["domain"] == "tapdom"
    # same focus on later calls
    assert client.get("/tap/api/tap_focus").json()["uuid"] == body["uuid"]


def test_set_task_before_and_after_focus_exists(tmp_path):
    server, client = make_client(tmp_path)
    # no focus yet: this used to fail with an undefined 'domain'
    res = client.get("/tap/api/tap_focus/set_task", params={"task_id": 7})
    assert res.status_code == 200 and res.json()["task_id"] == 7
    first = res.json()["uuid"]
    res = client.get("/tap/api/tap_focus/set_task", params={"task_id": 9})
    assert res.json() == {"task_id": 9, "uuid": first}
    assert client.get("/tap/api/tap_focus").json()["task_id"] == 9
