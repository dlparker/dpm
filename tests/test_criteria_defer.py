#!/usr/bin/env python
"""Deferring acceptance criteria: up to the parent, or sideways to another story."""
import pytest

from dpm.store.sw_models import CriterionStatus, GuardrailType, VerifyMethod
from dpm.store.sw_wrappers import CriteriaUnmet, DeferralRefused

from test_criteria_store import sw_db, mark_done  # noqa: F401  (fixture)


@pytest.fixture
def tree(sw_db):  # noqa: F811
    db, domain = sw_db
    sw = db.sw_model_db
    vision = sw.add_vision(domain, "Game")
    epic = sw.add_epic(domain, "POC", vision=vision, guardrail_type=GuardrailType.POC)
    story = sw.add_story(domain, "Move and shoot", epic=epic)
    later = sw.add_story(domain, "More ship types", epic=epic)
    task = sw.add_task(domain, "Turrets", story=story)
    loose = sw.add_task(domain, "Loose task", epic=epic)
    return dict(db=db, sw=sw, vision=vision, epic=epic, story=story, later=later,
                task=task, loose=loose)


def test_defer_climbs_the_tree_and_records_history(tree):
    sw, task, story, epic, vision = tree["sw"], tree["task"], tree["story"], tree["epic"], tree["vision"]
    keep = task.add_criterion("range formula uses caliber")
    c = task.add_criterion("range proportional to caliber")
    assert not c.is_deferred

    c.defer("needs a second caliber", deferred_by="human:ui")
    assert (c.task_id, c.phase_id) == (None, story.phase_id)
    assert c.status == CriterionStatus.PENDING and c.is_deferred
    assert [x.criterion_id for x in task.criteria] == [keep.criterion_id]
    assert c in story.criteria

    c.defer("still one ship type")
    assert c.project_id == epic.project_id
    c.defer("parked at vision")
    assert c.project_id == vision.project_id
    with pytest.raises(DeferralRefused, match="top-level"):
        c.defer("nowhere left")

    hops = c.deferrals
    assert [(h.from_kind, h.to_kind) for h in hops] == [
        ("task", "phase"), ("phase", "project"), ("project", "project")]
    assert hops[0].from_name == f"T{task.task_id} Turrets"
    assert hops[0].to_name == f"S{story.phase_id} Move and shoot"
    assert hops[1].to_name == f"E{epic.project_id} POC"
    assert hops[2].to_name == f"P{vision.project_id} Game"
    assert hops[0].reason == "needs a second caliber" and hops[0].deferred_by == "human:ui"

    # resolving it where it landed: no longer "deferred", history kept
    c.verify(CriterionStatus.PASS, method=VerifyMethod.TEST, evidence="t1")
    assert not c.is_deferred and len(c.deferrals) == 3


def test_task_without_story_defers_to_its_project(tree):
    c = tree["loose"].add_criterion("x")
    c.defer("later")
    assert c.project_id == tree["epic"].project_id


def test_only_open_criteria_with_a_reason_defer(tree):
    task = tree["task"]
    c = task.add_criterion("x")
    with pytest.raises(DeferralRefused, match="reason"):
        c.defer("  ")
    c.verify(CriterionStatus.FAIL, evidence="nope")
    c.defer("can't test yet")           # failed criteria may move, keeping the result
    assert c.status == CriterionStatus.FAIL and c.evidence == "nope"
    c.verify(CriterionStatus.PASS)
    with pytest.raises(DeferralRefused, match="pass"):
        c.defer("why")
    w = task.add_criterion("y")
    w.verify(CriterionStatus.WAIVED, evidence="not needed")
    with pytest.raises(DeferralRefused, match="waived"):
        w.defer("why")


def test_deferral_unblocks_task_and_blocks_story(tree):
    db, task, story = tree["db"], tree["task"], tree["story"]
    ok = task.add_criterion("ok")
    later = task.add_criterion("later")
    ok.verify(CriterionStatus.PASS)
    with pytest.raises(CriteriaUnmet):
        mark_done(db, task.task_id)
    later.defer("needs more ships")
    mark_done(db, task.task_id)                   # task can close now
    s = tree["sw"].get_story_for_phase(story.phase_id)
    assert "criteria" in (s.completion_block_reason or "")   # story holds the deferred one


def test_moving_into_done_story_reopens_it(tree):
    db, sw, story, task = tree["db"], tree["sw"], tree["story"], tree["task"]
    a = task.add_criterion("a")
    a.verify(CriterionStatus.PASS)
    mark_done(db, task.task_id)
    s = sw.get_story_for_phase(story.phase_id)
    s.status = "Done"
    s.save()
    assert sw.get_story_for_phase(story.phase_id).status == "Done"
    other = tree["later"].add_criterion("multi-caliber check")
    other.move_to_story(story.phase_id, "belongs with move and shoot")
    assert sw.get_story_for_phase(story.phase_id).status == "Doing"


def test_move_story_criterion_sideways(tree):
    sw, story, later, task = tree["sw"], tree["story"], tree["later"], tree["task"]
    c = story.add_criterion("proportional range")
    c.move_to_story(later.phase_id, "needs multiple ship types", deferred_by="human:ui")
    assert c.phase_id == later.phase_id and c.is_deferred
    h = c.deferrals[-1]
    assert (h.from_kind, h.from_id, h.to_kind, h.to_id) == ("phase", story.phase_id, "phase", later.phase_id)

    with pytest.raises(DeferralRefused, match="already on that story"):
        c.move_to_story(later.phase_id, "again")
    t = task.add_criterion("task level")
    with pytest.raises(DeferralRefused, match="not on a story"):
        t.move_to_story(later.phase_id, "x")
    plain = sw.model_db.add_phase("plain phase", project_id=tree["vision"].project_id)
    with pytest.raises(DeferralRefused, match="not a story"):
        c.move_to_story(plain.phase_id, "x")


def test_delete_removes_history(tree):
    sw, task, story = tree["sw"], tree["task"], tree["story"]
    c = task.add_criterion("x")
    c.defer("later")
    c.delete_from_db()
    assert sw.get_deferrals(c.criterion_id) == []
    d = task.add_criterion("y")
    d.defer("later")
    # deleting the story that now owns it cascades through the history too
    sw.delete_sw_overlay_for_phase(story.phase_id)
    assert sw.get_criteria_for_phase(story.phase_id) == []


# --- exports and report review ---

def test_exports_and_review_mark_deferred(tree):
    from dpm.fastapi.sw.criteria_markdown import phase_criteria_markdown
    from dpm.store.work_package import WorkPackageSpec, export_work_package
    from dpm.store.work_report import parse_report, review_report

    db, task, story = tree["db"], tree["task"], tree["story"]
    task.add_criterion("formula uses caliber")
    c = task.add_criterion("range proportional to caliber")
    c.defer("needs a second caliber")

    md = phase_criteria_markdown(db, "TestDomain", story.phase_id)
    assert md and "deferred, not testable yet (needs a second caliber)" in md

    wp = export_work_package(db, "TestDomain", WorkPackageSpec(task_ids=[task.task_id]))
    assert f"**C{c.criterion_id}**: range proportional" in wp.markdown
    assert "do not attempt or report it" in wp.markdown
    assert "Criteria marked _deferred_" in wp.markdown

    report = parse_report(f"# Report {wp.package_id}\n## C{c.criterion_id}\nstatus: pass\n"
                          "method: inspection\nevidence: looked at it\n")
    item = review_report(db, report).items[0]
    assert any("deferred (needs a second caliber)" in w for w in item.warnings)
    assert not item.default_accept
    assert item.owner_label == f"S{story.phase_id} Move and shoot"


# --- UI ---

@pytest.fixture
def ui(tmp_path):
    import json
    from fastapi.testclient import TestClient
    from dpm.fastapi.server import DPMServer
    from dpm.store.wrappers import ModelDB
    ModelDB(tmp_path, name_override="d.db", autocreate=True)
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"databases": {"d": {"path": str(tmp_path / "d.db"),
                                                   "description": "", "domain_mode": "software"}}}))
    server = DPMServer(cfg)
    domain = server.dpm_manager.domain_catalog.pmdb_domains["d"]
    sw = domain.db.sw_model_db
    epic = sw.add_epic(domain, "POC")
    story = sw.add_story(domain, "Move and shoot", epic=epic)
    later = sw.add_story(domain, "More ship types", epic=epic)
    task = sw.add_task(domain, "Turrets", story=story)
    return dict(client=TestClient(server.app), sw=sw, epic=epic, story=story, later=later, task=task)


def test_ui_defer_from_task_panel(ui):
    client, task, story = ui["client"], ui["task"], ui["story"]
    c = task.add_criterion("range proportional to caliber")
    panel = client.get(f"/sw/d/criteria/task/{task.task_id}/panel").text
    assert f"Defer to S{story.phase_id} Move and shoot" in panel
    assert "Move to story" not in panel           # only story criteria move sideways

    res = client.post(f"/sw/d/criterion/{c.criterion_id}/defer", data={"reason": " "})
    assert "requires a reason" in res.text
    res = client.post(f"/sw/d/criterion/{c.criterion_id}/defer",
                      data={"reason": "needs a second caliber"})
    assert res.status_code == 200 and f"C{c.criterion_id}" not in res.text
    assert res.headers.get("HX-Trigger") == "refresh-board"
    moved = ui["sw"].get_criterion_by_id(c.criterion_id)
    assert moved.phase_id == story.phase_id and moved.deferrals[0].deferred_by == "human:ui"

    story_panel = client.get(f"/sw/d/criteria/story/{story.phase_id}/panel").text
    assert f"Deferred from T{task.task_id} Turrets: needs a second caliber" in story_panel
    assert f"Defer to E{ui['epic'].project_id} POC" in story_panel
    assert f"S{ui['later'].phase_id} More ship types (POC)" in story_panel


def test_ui_move_to_story_and_epic_list(ui):
    client, story, later, epic = ui["client"], ui["story"], ui["later"], ui["epic"]
    c = story.add_criterion("proportional range")
    res = client.post(f"/sw/d/criterion/{c.criterion_id}/move",
                      data={"phase_id": later.phase_id, "reason": "needs multiple ship types"})
    assert res.status_code == 200
    later_panel = client.get(f"/sw/d/criteria/story/{later.phase_id}/panel").text
    assert f"Moved from S{story.phase_id} Move and shoot: needs multiple ship types" in later_panel

    d = story.add_criterion("park it")
    client.post(f"/sw/d/criterion/{d.criterion_id}/defer", data={"reason": "epic-wide"})
    listing = client.get(f"/sw/d/criteria/project/{epic.project_id}/list").text
    assert "1 open / 1" in listing and "park it" in listing
    assert f"Deferred from S{story.phase_id} Move and shoot: epic-wide" in listing
    page = client.get(f"/sw/d/epic/{epic.epic_id}").text
    assert f"/sw/d/criteria/project/{epic.project_id}/list" in page


def test_ui_refuses_satisfied(ui):
    client, task = ui["client"], ui["task"]
    c = task.add_criterion("done already")
    c.verify(CriterionStatus.PASS)
    assert "Defer…" not in client.get(f"/sw/d/criteria/task/{task.task_id}/panel").text
    res = client.post(f"/sw/d/criterion/{c.criterion_id}/defer", data={"reason": "x"})
    assert "only pending or failed" in res.text
