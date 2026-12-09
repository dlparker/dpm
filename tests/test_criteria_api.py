#!/usr/bin/env python
import json
import pytest
from fastapi.testclient import TestClient

from dpm.fastapi.server import DPMServer
from dpm.store.wrappers import ModelDB
from dpm.store.sw_models import GuardrailType


@pytest.fixture
def app_setup(tmp_path):
    domain_name = "swdom"
    db_name = f"{domain_name}.db"
    ModelDB(tmp_path, name_override=db_name, autocreate=True)
    config = {
        "databases": {
            domain_name: {
                "path": str(tmp_path / db_name),
                "description": "SW test domain",
                "domain_mode": "software",
            }
        }
    }
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config))
    server = DPMServer(config_path)
    domain = server.dpm_manager.domain_catalog.pmdb_domains[domain_name]
    sw = domain.db.sw_model_db
    epic = sw.add_epic(domain, "epic1")
    story = sw.add_story(domain, "story1", epic=epic, description="withdrawals")
    task = sw.add_task(domain, "task1", story=story, description="reject overdrafts")
    return dict(client=TestClient(server.app), domain=domain_name, db=domain.db,
                dom=domain, epic=epic, story=story, task=task)


def url(s, path):
    return f"/api/{s['domain']}{path}"


def test_criterion_crud(app_setup):
    s = app_setup
    c = s['client']
    tid = s['task'].task_id

    res = c.post(url(s, f"/tasks/{tid}/criteria"), json={"text": "negative balance rejects txn"})
    assert res.status_code == 201
    crit = res.json()
    cid = crit['criterion_id']
    assert crit['status'] == 'pending' and crit['task_id'] == tid

    c.post(url(s, f"/tasks/{tid}/criteria"), json={"text": "first", "position": 0.5})
    listing = c.get(url(s, f"/tasks/{tid}/criteria")).json()
    assert [x['text'] for x in listing] == ["first", "negative balance rejects txn"]

    assert c.get(url(s, f"/criteria/{cid}")).json()['text'] == "negative balance rejects txn"

    res = c.put(url(s, f"/criteria/{cid}"), json={"text": "zero or negative balance rejects txn",
                                                  "position": 9})
    assert res.status_code == 200
    assert res.json()['text'].startswith("zero") and res.json()['position'] == 9

    assert c.delete(url(s, f"/criteria/{cid}")).status_code == 204
    assert c.get(url(s, f"/criteria/{cid}")).status_code == 404


def test_criterion_owner_endpoints_and_errors(app_setup):
    s = app_setup
    c = s['client']
    pid = s['story'].phase_id
    prj = s['epic'].project_id

    assert c.post(url(s, f"/phases/{pid}/criteria"), json={"text": "s"}).status_code == 201
    assert len(c.get(url(s, f"/phases/{pid}/criteria")).json()) == 1
    assert c.post(url(s, f"/projects/{prj}/criteria"), json={"text": "p"}).status_code == 201
    assert len(c.get(url(s, f"/projects/{prj}/criteria")).json()) == 1

    assert c.get(url(s, "/tasks/9999/criteria")).status_code == 404
    assert c.get(url(s, "/phases/9999/criteria")).status_code == 404
    assert c.get(url(s, "/projects/9999/criteria")).status_code == 404
    assert c.post(url(s, "/tasks/9999/criteria"), json={"text": "x"}).status_code == 400
    assert c.post(url(s, f"/phases/{pid}/criteria"), json={"text": " "}).status_code == 400
    for method in ("get", "put", "delete"):
        kwargs = {"json": {}} if method == "put" else {}
        assert getattr(c, method)(url(s, "/criteria/9999"), **kwargs).status_code == 404
    assert c.post(url(s, "/criteria/9999/verify"), json={"status": "pass"}).status_code == 404

    cid = c.get(url(s, f"/phases/{pid}/criteria")).json()[0]['criterion_id']
    assert c.put(url(s, f"/criteria/{cid}"), json={"text": ""}).status_code == 400


def test_verify(app_setup):
    s = app_setup
    c = s['client']
    tid = s['task'].task_id
    cid = c.post(url(s, f"/tasks/{tid}/criteria"), json={"text": "a"}).json()['criterion_id']

    res = c.post(url(s, f"/criteria/{cid}/verify"),
                 json={"status": "pass", "method": "test", "evidence": "tests/x.py::t",
                       "verified_by": "llm:qwen"})
    assert res.status_code == 200
    body = res.json()
    assert body['status'] == 'pass' and body['method'] == 'test'
    assert body['verified_time'] is not None

    assert c.post(url(s, f"/criteria/{cid}/verify"), json={"status": "waived"}).status_code == 400
    assert c.post(url(s, f"/criteria/{cid}/verify"), json={"status": "bogus"}).status_code == 422
    res = c.post(url(s, f"/criteria/{cid}/verify"), json={"status": "waived", "evidence": "dup"})
    assert res.json()['status'] == 'waived'

    res = c.post(url(s, f"/criteria/{cid}/verify"), json={"status": "pending"})
    assert res.json()['status'] == 'pending' and res.json()['verified_by'] is None


def test_task_done_gate_409(app_setup):
    s = app_setup
    c = s['client']
    tid = s['task'].task_id

    # PRODUCTION task with no criteria
    res = c.put(url(s, f"/tasks/{tid}"), json={"status": "Done"})
    assert res.status_code == 409
    assert "at least one" in res.json()['detail']['message']
    assert res.json()['detail']['open_criteria'] == []

    cid = c.post(url(s, f"/tasks/{tid}/criteria"), json={"text": "a"}).json()['criterion_id']
    res = c.put(url(s, f"/tasks/{tid}"), json={"status": "Done"})
    assert res.status_code == 409
    assert [x['criterion_id'] for x in res.json()['detail']['open_criteria']] == [cid]

    c.post(url(s, f"/criteria/{cid}/verify"), json={"status": "pass"})
    assert c.put(url(s, f"/tasks/{tid}"), json={"status": "Done"}).json()['status'] == 'Done'

    # failing the criterion reopens the task
    c.post(url(s, f"/criteria/{cid}/verify"), json={"status": "fail"})
    assert c.get(url(s, f"/tasks/{tid}")).json()['status'] == 'Doing'

    # other update errors are still 400
    s['db'].add_task("other")
    assert c.put(url(s, f"/tasks/{tid}"), json={"name": "other"}).status_code == 400


def test_story_status(app_setup):
    s = app_setup
    c = s['client']
    pid = s['story'].phase_id
    tid = s['task'].task_id

    res = c.get(url(s, f"/phases/{pid}/story"))
    assert res.status_code == 200
    body = res.json()
    assert body['status'] == 'ToDo' and body['guardrail_type'] == GuardrailType.PRODUCTION
    assert body['can_complete'] is False and "tasks not done" in body['completion_block_reason']

    assert c.put(url(s, f"/phases/{pid}/story/status"), json={"status": "Nope"}).status_code == 400
    assert c.put(url(s, f"/phases/{pid}/story/status"), json={"status": "Doing"}).json()['status'] == 'Doing'
    res = c.put(url(s, f"/phases/{pid}/story/status"), json={"status": "Done"})
    assert res.status_code == 409

    tc = c.post(url(s, f"/tasks/{tid}/criteria"), json={"text": "t"}).json()['criterion_id']
    c.post(url(s, f"/criteria/{tc}/verify"), json={"status": "pass"})
    c.put(url(s, f"/tasks/{tid}"), json={"status": "Done"})
    sc = c.post(url(s, f"/phases/{pid}/criteria"), json={"text": "s"}).json()['criterion_id']
    res = c.put(url(s, f"/phases/{pid}/story/status"), json={"status": "Done"})
    assert res.status_code == 409
    assert res.json()['detail']['open_criteria'][0]['criterion_id'] == sc

    c.post(url(s, f"/criteria/{sc}/verify"), json={"status": "pass"})
    res = c.put(url(s, f"/phases/{pid}/story/status"), json={"status": "Done"})
    assert res.status_code == 200 and res.json()['can_complete'] is True

    # plain phase has no story
    phase = s['db'].add_phase("plain phase", project_id=s['epic'].project_id)
    assert c.get(url(s, f"/phases/{phase.phase_id}/story")).status_code == 404
    assert c.put(url(s, f"/phases/{phase.phase_id}/story/status"),
                 json={"status": "Done"}).status_code == 404


def test_markdown_export(app_setup):
    s = app_setup
    c = s['client']
    tid = s['task'].task_id
    pid = s['story'].phase_id
    c1 = c.post(url(s, f"/tasks/{tid}/criteria"), json={"text": "negative balance rejects txn"}).json()
    c2 = c.post(url(s, f"/tasks/{tid}/criteria"), json={"text": "alert shown"}).json()
    c.post(url(s, f"/criteria/{c2['criterion_id']}/verify"),
           json={"status": "pass", "method": "manual", "verified_by": "human"})
    c.post(url(s, f"/phases/{pid}/criteria"), json={"text": "end to end works"})

    res = c.get(url(s, f"/tasks/{tid}/criteria.md"))
    assert res.status_code == 200
    assert res.headers['content-type'].startswith("text/plain")
    md = res.text
    assert f"# Task T{tid}: task1" in md
    assert "Guardrail: production" in md
    assert "reject overdrafts" in md
    assert f"- [ ] C{c1['criterion_id']} (pending): negative balance rejects txn" in md
    assert f"- [x] C{c2['criterion_id']} (pass): alert shown" in md
    assert "_manual / human_" in md
    assert "story S" in md and "end to end works" in md
    assert "/api/" not in md and "POST" not in md
    assert "Legend:" in md

    md = c.get(url(s, f"/phases/{pid}/criteria.md")).text
    assert f"# Story S{pid}: story1" in md
    assert "end to end works" in md
    # each task is included in full so the story export can be the prompt
    assert f"### T{tid}: task1" in md
    assert "reject overdrafts" in md
    assert "#### Acceptance criteria for this task" in md
    assert "negative balance rejects txn" in md and "alert shown" in md
    assert "/api/" not in md and "POST" not in md

    # task with no criteria and no story
    plain = s['db'].add_task("plain", project_id=s['epic'].project_id)
    md = c.get(url(s, f"/tasks/{plain.task_id}/criteria.md")).text
    assert "(none defined)" in md and "Guardrail" not in md

    assert c.get(url(s, "/tasks/9999/criteria.md")).status_code == 404
    assert c.get(url(s, "/phases/9999/criteria.md")).status_code == 404
