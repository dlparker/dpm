#!/usr/bin/env python
"""Markdown descriptions: rendering, heading shifts, org import, CLI and pages."""
import io
import json
import shutil

import pytest
from fastapi.testclient import TestClient

from dpm.cli import run
from dpm.fastapi.server import DPMServer
from dpm.markdown_text import (drop_title, markdown_summary, org_to_markdown,
                               render_markdown, shift_headings)
from dpm.store.sw_models import GuardrailType
from dpm.store.work_package import WorkPackageSpec, build_work_package
from dpm.store.wrappers import ModelDB

needs_pandoc = pytest.mark.skipif(shutil.which("pandoc") is None, reason="pandoc not installed")

ORG = """* POC Phase 1

A basic version of the game.

1. World models
   1. map
      1. center based coord
   2. ships
2. View models
"""


# --- rendering ---

def test_render_shifts_headings_to_top_level():
    html = render_markdown("# Top\n\ntext\n\n## Sub\n", top_level=3)
    assert "<h3>Top</h3>" in html and "<h4>Sub</h4>" in html
    # already deep enough headings are moved up to the requested level too
    assert "<h3>Deep</h3>" in render_markdown("#### Deep\n", top_level=3)
    assert "<h6>" in render_markdown("# a\n\n###### f\n", top_level=3)  # capped at h6


def test_render_is_safe_and_keeps_line_breaks():
    html = render_markdown("<script>alert(1)</script>\n[x](javascript:alert(1)) **b**")
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert 'href="javascript' not in html
    assert "<br />" in html and "<strong>b</strong>" in html
    assert render_markdown(None) == "" and render_markdown("  ") == ""


def test_nested_lists_render():
    html = render_markdown("1.  one\n    1.  inner\n2.  two\n")
    assert html.count("<ol>") == 2 and "<li>inner</li>" in html


def test_shift_headings_text():
    md = "Title\n=====\n\nbody\r\n\r\n## Sub\n\n```\n# not a heading\n```\n"
    out = shift_headings(md, 4)
    assert out.startswith("#### Title\n")
    assert "##### Sub" in out and "# not a heading" in out
    assert "\r" not in out
    assert shift_headings("no headings\n", 4) == "no headings\n"


def test_summary_and_drop_title():
    md = "# Title\n\nA basic\nversion.\n\n- item one\n- item **two**\n"
    assert markdown_summary(md) == "Title · A basic version. · item one · item two"
    assert markdown_summary("x " * 200, length=20).endswith("…")
    assert drop_title(md).startswith("A basic")
    assert drop_title("text first\n\n# Later\n") == "text first\n\n# Later\n"


@needs_pandoc
def test_org_to_markdown():
    md = org_to_markdown(ORG)
    assert md.startswith("# POC Phase 1")
    assert "1.  World models" in md and "        1.  center based coord" in md
    assert "<a id" not in md


# --- CLI ---

@pytest.fixture
def game(tmp_path):
    ModelDB(tmp_path, name_override="g.db", autocreate=True)
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"databases": {"game": {
        "path": "./g.db", "description": "", "domain_mode": "software"}}}))
    server = DPMServer(cfg)
    domain = server.dpm_manager.domain_catalog.pmdb_domains["game"]
    sw = domain.db.sw_model_db
    epic = sw.add_epic(domain, "POC Phase 1", guardrail_type=GuardrailType.POC)
    story = sw.add_story(domain, "World models", epic=epic)
    task = sw.add_task(domain, "Map model", story=story)
    return dict(cfg=cfg, client=TestClient(server.app), db=domain.db, sw=sw, domain=domain,
                epic=epic, story=story, task=task, tmp=tmp_path)


def cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    return run(list(argv), out=out, err=err), out.getvalue(), err.getvalue()


@needs_pandoc
def test_cli_describe_org_round_trip(game):
    org = game["tmp"] / "epic.org"
    org.write_text(ORG)
    cfg, eid = str(game["cfg"]), game["epic"].project_id
    code, _, err = cli("-c", cfg, "describe", f"E{eid}", str(org), "--drop-title")
    assert code == 0 and "description set" in err
    stored = game["db"].get_project_by_id(eid).description
    assert stored.startswith("A basic version of the game.") and "POC Phase 1" not in stored
    assert cli("-c", cfg, "describe", f"E{eid}")[1] == stored
    code, out, _ = cli("-c", cfg, "describe", f"E{eid}", "--to", "org")
    assert "1. World models" in out


def test_cli_describe_markdown_and_errors(game, monkeypatch):
    cfg, tid = str(game["cfg"]), game["task"].task_id
    md = game["tmp"] / "t.md"
    md.write_text("Draw the **map**.\n")
    assert cli("-c", cfg, "describe", f"T{tid}", str(md))[0] == 0
    assert game["db"].get_task_by_id(tid).description == "Draw the **map**.\n"

    monkeypatch.setattr("sys.stdin", io.StringIO("# Story\n\nfrom stdin\n"))
    sid = game["story"].phase_id
    assert cli("-c", cfg, "describe", f"S{sid}", "-", "--drop-title")[0] == 0
    assert game["db"].get_phase_by_id(sid).description == "from stdin\n"

    empty = game["tmp"] / "empty.md"
    empty.write_text("  \n")
    code, _, err = cli("-c", cfg, "describe", f"T{tid}", str(empty))
    assert code == 0 and "cleared" in err

    assert cli("-c", cfg, "describe", "X1", str(md))[0] == 2
    assert cli("-c", cfg, "describe", "T999")[0] == 2
    assert cli("-c", cfg, "describe", f"T{tid}", str(game["tmp"] / "nope.md"))[0] == 2
    assert cli("-c", cfg, "describe", f"T{tid}", str(md), "--to", "org")[0] == 2


# --- pages and exports ---

DESC = "# Overview\n\nA basic version.\n\n1.  World models\n    1.  map\n2.  View models\n"


def test_epic_page_renders_markdown(game):
    epic = game["epic"]
    project = game["db"].get_project_by_id(epic.project_id)
    project.description = DESC
    project.save()
    res = game["client"].get(f"/sw/game/epic/{epic.epic_id}")
    assert res.status_code == 200
    assert '<div class="md-content' in res.text
    assert "<h3>Overview</h3>" in res.text and "<li>map</li>" in res.text
    assert ".md-content ol { list-style: decimal" in res.text  # styles in page head


def test_list_views_show_one_line_summary(game):
    game["sw"].add_vision(game["domain"], "Great Game", description=DESC)
    res = game["client"].get("/sw/game")
    assert res.status_code == 200
    assert "- Overview · A basic version. · World models · map · View models</span>" in res.text
    assert "<h3>Overview</h3>" not in res.text


def test_work_package_demotes_description_headings(game):
    rec = game["db"].get_task_by_id(game["task"].task_id)
    rec.description = DESC
    rec.save()
    wp = build_work_package(game["db"], "game",
                            WorkPackageSpec(task_ids=[game["task"].task_id]))
    assert "\n#### Overview\n" in wp.markdown
    assert "\n# Overview" not in wp.markdown


def test_filters_available_to_embedding_hosts():
    """A host that builds its own template environment gets the filters from the routers."""
    from jinja2 import DictLoader, Environment
    from jinja2_fragments.fastapi import Jinja2Blocks
    from dpm.fastapi.dpm.ui_router import PMDBUIRouter

    class Host:
        templates = Jinja2Blocks(env=Environment(loader=DictLoader({})))
        dpm_manager = None

    PMDBUIRouter(Host(), None)  # type: ignore[arg-type]
    tmpl = Host.templates.env.from_string("{{ d|markdown }}|{{ d|md_summary }}")
    assert tmpl.render(d="# Hi\n\n*x*") == "<h3>Hi</h3>\n<p><em>x</em></p>\n|Hi · x"
