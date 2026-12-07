#!/usr/bin/env python
import io
import json
from datetime import datetime

import pytest

from dpm.cli import run
from dpm.store.domains import DomainCatalog
from dpm.store.sw_models import CriterionStatus, GuardrailType, VerifyMethod
from dpm.store.work_package import (PackageEmpty, PackageNotReady, WorkPackageSpec,
                                    build_work_package)
from dpm.store.wrappers import ModelDB

NOW = datetime(2026, 12, 7, 14, 10, 0)


@pytest.fixture
def config_path(tmp_path):
    ModelDB(tmp_path, name_override="wp.sqlite", autocreate=True)
    config = {"databases": {"bank": {"path": str(tmp_path / "wp.sqlite"),
                                     "description": "bank", "domain_mode": "software"}}}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    return path


@pytest.fixture
def bank(config_path):
    """Epic > story with three tasks: one blocker (Done), one to do, one sibling."""
    domain = DomainCatalog.from_json_config(config_path).pmdb_domains["bank"]
    db = domain.db
    sw = db.sw_model_db
    epic = sw.add_epic(domain, "Accounts", description="Retail accounts",
                       guardrail_type=GuardrailType.MVP)
    story = sw.add_story(domain, "Overdraft protection",
                         description="Customers never go negative", epic=epic)
    story.add_criterion("WHEN any withdrawal flow runs, THE SYSTEM SHALL never persist a negative balance")
    ledger = sw.add_task(domain, "Balance ledger", description="Ledger model", story=story)
    ledger.add_criterion("ledger sums match").verify(
        CriterionStatus.PASS, VerifyMethod.TEST, "test_ledger_sums")
    ledger.status = "Done"
    ledger.save()
    reject = sw.add_task(domain, "Reject negative txn",
                         description="Check before commit", story=story)
    c = reject.add_criterion("WHEN a transaction would make the balance negative, "
                             "THE SYSTEM SHALL reject it and alert the user")
    c2 = reject.add_criterion("alert names the shortfall")
    c2.verify(CriterionStatus.FAIL, VerifyMethod.TEST, "test_alert fails")
    reject.add_blocker(db.get_task_by_id(ledger.task_id))
    fees = sw.add_task(domain, "Overdraft fees", description="SECRET IDEA: charge fees", story=story)
    db.add_note("maybe use a queue?", title="half-baked", task_id=reject.task_id)
    return dict(domain=domain, db=db, epic=epic, story=story, ledger=ledger,
                reject=reject, fees=fees, c=c, c2=c2)


def build(bank, **kw):
    return build_work_package(bank["db"], "bank", WorkPackageSpec(**kw), now=NOW)


def section(md, title):
    start = md.index(f"## {title}")
    nxt = md.find("\n## ", start + 1)
    return md[start: nxt if nxt != -1 else None]


def test_task_package_layout(bank):
    r = bank["reject"]
    wp = build(bank, task_ids=[r.task_id], goal="Stop overdrafts",
               out_of_scope=["fee calculation"])
    md = wp.markdown
    assert wp.package_id == "WP-bank-20261207-141000"
    assert wp.work_task_ids == [r.task_id]
    assert md.startswith("---\npackage_id: WP-bank-20261207-141000\n")

    work = section(md, "Work (implement this)")
    assert f"### Task T{r.task_id}: Reject negative txn" in work
    assert f"**C{bank['c'].criterion_id}**" in work
    assert "[!]" in work and "test_alert fails" in work
    assert f"Depends on: T{bank['ledger'].task_id} 'Balance ledger' (Done)" in work
    assert "Overdraft fees" not in work

    ctx = section(md, "Context (read only, do not implement)")
    assert "Epic E" in ctx and "Retail accounts" in ctx
    assert "Customers never go negative" in ctx
    assert "never persist a negative balance" in ctx
    # sibling shows by title only; its description stays out
    assert f"- T{bank['fees'].task_id} (ToDo): Overdraft fees" in ctx
    assert "SECRET IDEA" not in md
    # blocker included as context with its criteria
    assert "### Task T%d: Balance ledger (Done)" % bank["ledger"].task_id in ctx
    assert "ledger sums match" in ctx

    assert "- fee calculation" in section(md, "Out of scope")
    assert f"# Report {wp.package_id}" in md
    assert section(md, "Goal").strip().endswith("Stop overdrafts")


def test_manifest_lists_every_criterion(bank):
    wp = build(bank, task_ids=[bank["reject"].task_id])
    front = wp.markdown.split("---")[1]
    for cid in wp.criterion_ids:
        assert f"\n  {cid}: 20" in front
    # task criteria (2), story criterion (1), blocker criterion (1)
    assert len(wp.criterion_ids) == 4


def test_notes_excluded_unless_asked(bank):
    tid = bank["reject"].task_id
    assert "maybe use a queue" not in build(bank, task_ids=[tid]).markdown
    md = build(bank, task_ids=[tid], include_notes=True).markdown
    assert "**half-baked**: maybe use a queue?" in section(md, "Work (implement this)")


def test_story_selection_takes_unfinished_tasks(bank):
    bank["fees"].add_criterion("fee shown before commit")
    wp = build(bank, story_ids=[bank["story"].phase_id])
    assert wp.work_task_ids == [bank["reject"].task_id, bank["fees"].task_id]
    assert "SECRET IDEA" in section(wp.markdown, "Work (implement this)")


def test_required_criteria_gate(bank):
    # fees is MVP (inherited) with no criteria
    with pytest.raises(PackageNotReady) as e:
        build(bank, story_ids=[bank["story"].phase_id])
    assert "Overdraft fees" in str(e.value) and "mvp" in str(e.value).lower()
    wp = build(bank, story_ids=[bank["story"].phase_id], force=True)
    assert any("Overdraft fees" in w for w in wp.warnings)


def test_unrequired_guardrail_only_warns(bank):
    sw = bank["db"].sw_model_db
    t = sw.add_task(bank["domain"], "Spike", story=bank["story"],
                    guardrail_type=GuardrailType.POC)
    wp = build(bank, task_ids=[t.task_id])
    assert wp.warnings == [f"task T{t.task_id} 'Spike' has no acceptance criteria"]


def test_empty_and_missing(bank):
    with pytest.raises(PackageEmpty):
        build(bank, task_ids=[9999])
    ledger = bank["ledger"]
    wp = build(bank, task_ids=[ledger.task_id])  # Done task: allowed, but warned
    assert any("already Done" in w for w in wp.warnings)


def test_explicit_context_task(bank):
    wp = build(bank, task_ids=[bank["reject"].task_id], context_task_ids=[bank["fees"].task_id])
    ctx = section(wp.markdown, "Context (read only, do not implement)")
    assert "SECRET IDEA" in ctx
    assert "SECRET IDEA" not in section(wp.markdown, "Work (implement this)")


# --- CLI ---

def cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    code = run(list(argv), out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_cli_tree(bank, config_path):
    code, out, _ = cli("-c", str(config_path), "tree")
    assert code == 0
    assert "Overdraft protection (ToDo) AC 0/1" in out
    assert "Reject negative txn (ToDo) AC 0/2" in out
    assert "Overdraft fees (ToDo) no AC" in out
    assert "Balance ledger" not in out
    _, out, _ = cli("-c", str(config_path), "tree", "--all")
    assert "Balance ledger (Done) AC 1/1" in out


def test_cli_export_to_file(bank, config_path, tmp_path):
    dest = tmp_path / "wp.md"
    code, out, err = cli("-c", str(config_path), "export",
                         "-t", f"T{bank['reject'].task_id}", "-o", str(dest))
    assert code == 0 and out == ""
    assert dest.read_text().startswith("---\npackage_id: WP-bank-")
    assert "1 task(s), 4 criteria, ~" in err


def test_cli_env_config_and_errors(bank, config_path, monkeypatch):
    monkeypatch.setenv("DPM_CONFIG", str(config_path))
    code, out, _ = cli("export", "-s", str(bank["story"].phase_id))
    assert code == 3
    code, out, err = cli("export", "-s", str(bank["story"].phase_id), "--force")
    assert code == 0 and "## Work (implement this)" in out
    assert "warning:" in err
    assert cli("export")[0] == 2
    assert cli("-d", "nope", "tree")[0] == 2
    assert cli("export", "-t", "abc")[0] == 2
    monkeypatch.delenv("DPM_CONFIG")
    code, _, err = cli("tree")
    assert code == 2 and "DPM_CONFIG" in err
