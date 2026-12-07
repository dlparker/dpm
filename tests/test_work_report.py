#!/usr/bin/env python
import io
import json
from datetime import datetime

import pytest
from fastapi.testclient import TestClient

from dpm.cli import run
from dpm.fastapi.server import DPMServer
from dpm.store.sw_models import CriterionStatus, GuardrailType, VerifyMethod
from dpm.store.work_package import WorkPackageSpec, export_work_package, get_package_log
from dpm.store.work_report import (Decision, ReportApplyError, apply_decisions,
                                   last_model_name, parse_report, recent_report_logs,
                                   review_report)
from dpm.store.wrappers import ModelDB

NOW = datetime(2026, 12, 7, 14, 10, 0)


@pytest.fixture
def env(tmp_path):
    ModelDB(tmp_path, name_override="r.db", autocreate=True)
    config = {"databases": {"bank": {"path": str(tmp_path / "r.db"),
                                     "description": "", "domain_mode": "software"}}}
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(config))
    server = DPMServer(config_path)
    domain = server.dpm_manager.domain_catalog.pmdb_domains["bank"]
    db = domain.db
    sw = db.sw_model_db
    epic = sw.add_epic(domain, "Accounts", guardrail_type=GuardrailType.MVP)
    story = sw.add_story(domain, "Overdraft", epic=epic)
    s1 = story.add_criterion("end to end never negative")
    task = sw.add_task(domain, "Reject negative txn", story=story)
    c1 = task.add_criterion("reject when balance would go negative")
    c2 = task.add_criterion("alert names the shortfall")
    c3 = task.add_criterion("rejection is logged")
    package = export_work_package(db, "bank", WorkPackageSpec(task_ids=[task.task_id]), now=NOW)
    return dict(client=TestClient(server.app), config=config_path, db=db, sw=sw,
                story=story, task=task, c1=c1, c2=c2, c3=c3, s1=s1, package=package,
                tmp=tmp_path)


def report_for(env, body: str, header=True) -> str:
    head = f"# Report {env['package'].package_id}\n" if header else ""
    return head + body


# --- export logging ---

def test_export_logs_package_with_unique_ids(env):
    db, pkg = env["db"], env["package"]
    log = get_package_log(db, pkg.package_id)
    assert log is not None and log.markdown == pkg.markdown
    assert json.loads(log.work_task_ids) == [env["task"].task_id]
    assert json.loads(log.criteria_snapshot)[str(env["c1"].criterion_id)] == env["c1"].text
    again = export_work_package(db, "bank", WorkPackageSpec(task_ids=[env["task"].task_id]), now=NOW)
    assert again.package_id == "WP-bank-20261207-141001"


# --- parsing ---

def test_parse_tolerates_model_formatting():
    text = """Here is my report:

```
# Report WP-bank-20261207-141000
## C12
status: Pass
method: LLM review
evidence: test_reject passes
  and test_edge passes

### **C13**: alert text
- **Status:** failed
- **Method:** test
- **Evidence:** test_alert asserts wrong amount

## C14
status: maybe

## Questions
- Should alerts be localized?
- none
```
"""
    r = parse_report(text)
    assert r.package_id == "WP-bank-20261207-141000"
    assert [e.criterion_id for e in r.entries] == [12, 13, 14]
    e12, e13, e14 = r.entries
    assert e12.status == CriterionStatus.PASS and e12.method == VerifyMethod.LLM_REVIEW
    assert e12.evidence == "test_reject passes\nand test_edge passes"
    assert e13.status == CriterionStatus.FAIL and e13.method == VerifyMethod.TEST
    assert e13.evidence == "test_alert asserts wrong amount"
    assert e14.status is None
    assert r.questions == ["Should alerts be localized?"]
    assert r.problems == ["C14: unrecognized status 'maybe'"]


def test_parse_garbage():
    r = parse_report("I could not finish the task.")
    assert r.entries == [] and r.package_id is None
    assert len(r.problems) == 2


# --- review ---

def test_review_flags(env):
    db, sw = env["db"], env["sw"]
    c1, c2, c3, s1 = env["c1"], env["c2"], env["c3"], env["s1"]
    # after export: c2 reworded, s1 verified by a human
    c2.text = "alert names the shortfall amount"
    c2.save()
    s1.verify(CriterionStatus.PASS, VerifyMethod.MANUAL, "clicked through", "human:ui")
    text = report_for(env, f"""
## C{c1.criterion_id}
status: pass
method: test
evidence: test_reject
## C{c2.criterion_id}
status: pass
evidence: test_alert
## C{s1.criterion_id}
status: fail
evidence: saw negative
## C9999
status: pass
evidence: made up
## C{c3.criterion_id}
status: waived
""")
    review = review_report(db, parse_report(text))
    assert review.package_found
    items = {i.criterion_id: i for i in review.items}
    assert items[c1.criterion_id].default_accept
    assert items[c1.criterion_id].owner_label == f"T{env['task'].task_id} Reject negative txn"
    assert any("reworded" in w for w in items[c2.criterion_id].warnings)
    s1_warn = items[s1.criterion_id].warnings
    assert "not part of this package" not in s1_warn  # story criteria are in the package
    assert any("recorded by human:ui" in w for w in s1_warn)
    assert items[9999].errors and not items[9999].default_accept
    assert items[c3.criterion_id].errors == ["waived without a reason"]
    assert review.not_reported == []


def test_review_unknown_package_and_missing_criteria(env):
    c1 = env["c1"]
    text = f"# Report WP-bank-20200101-000000\n## C{c1.criterion_id}\nstatus: pass\nevidence: x\n"
    review = review_report(env["db"], parse_report(text))
    assert not review.package_found
    assert any("not exported from this domain" in p for p in review.report.problems)
    assert review.items[0].default_accept  # nothing to compare against, so no flag

    text = report_for(env, f"## C{c1.criterion_id}\nstatus: pass\nevidence: x\n")
    review = review_report(env["db"], parse_report(text))
    assert {c.criterion_id for c in review.not_reported} == {env["c2"].criterion_id,
                                                             env["c3"].criterion_id}


# --- apply ---

def test_apply_records_and_logs(env):
    db, c1, c2 = env["db"], env["c1"], env["c2"]
    report = parse_report(report_for(env, "## C1\nstatus: pass\n"))
    applied = apply_decisions(db, [
        Decision(c1.criterion_id, CriterionStatus.PASS, VerifyMethod.TEST, "test_reject"),
        Decision(c2.criterion_id, CriterionStatus.FAIL, None, "wrong amount"),
    ], "qwen4_35B", "human:cli", report)
    assert len(applied) == 2
    got = db.sw_model_db.get_criterion_by_id(c1.criterion_id)
    assert got.status == CriterionStatus.PASS and got.evidence == "test_reject"
    assert got.verified_by == "llm:qwen4_35B (accepted by human:cli)"
    assert db.sw_model_db.get_criterion_by_id(c2.criterion_id).status == CriterionStatus.FAIL
    logs = recent_report_logs(db)
    assert logs[0].package_id == env["package"].package_id
    assert json.loads(logs[0].applied_criteria) == [c1.criterion_id, c2.criterion_id]
    assert last_model_name(db) == "qwen4_35B"


def test_apply_is_all_or_nothing(env):
    db, c1 = env["db"], env["c1"]
    with pytest.raises(ReportApplyError) as e:
        apply_decisions(db, [
            Decision(c1.criterion_id, CriterionStatus.PASS, None, "ok"),
            Decision(env["c2"].criterion_id, CriterionStatus.WAIVED, None, "  "),
            Decision(9999, CriterionStatus.PASS, None, "x"),
        ], "m", "human:cli")
    assert len(e.value.problems) == 2
    assert db.sw_model_db.get_criterion_by_id(c1.criterion_id).status == CriterionStatus.PENDING
    assert recent_report_logs(db) == []


def test_apply_fail_reopens_done_task(env):
    db, task = env["db"], env["task"]
    for c in (env["c1"], env["c2"], env["c3"]):
        c.verify(CriterionStatus.PASS, VerifyMethod.TEST, "ok")
    rec = db.get_task_by_id(task.task_id)
    rec.status = "Done"
    rec.save()
    apply_decisions(db, [Decision(env["c2"].criterion_id, CriterionStatus.FAIL, None, "broken")],
                    "m", "human:cli")
    assert db.get_task_by_id(task.task_id).status == "Doing"


# --- CLI ---

def cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    code = run(list(argv), out=out, err=err)
    return code, out.getvalue(), err.getvalue()


def test_cli_review_and_apply(env):
    c1, c2 = env["c1"], env["c2"]
    path = env["tmp"] / "report.md"
    path.write_text(report_for(env, f"""
## C{c1.criterion_id}
status: pass
method: test
evidence: test_reject
## C{c2.criterion_id}
status: fail
## Questions
- Is the alert a toast or a modal?
"""))
    cfg = str(env["config"])
    code, out, err = cli("-c", cfg, "review", str(path))
    assert code == 0
    assert f"[accept] C{c1.criterion_id}" in out
    assert f"[skip  ] C{c2.criterion_id}" in out and "! no evidence given" in out
    assert f"[ n/a  ] C{env['c3'].criterion_id}: not reported" in out
    assert "Is the alert a toast or a modal?" in out
    assert "1 result(s) would be applied" in err
    assert env["db"].sw_model_db.get_criterion_by_id(c1.criterion_id).status == CriterionStatus.PENDING

    code, _, err = cli("-c", cfg, "review", str(path), "--apply")
    assert code == 2 and "--model" in err

    code, _, err = cli("-c", cfg, "review", str(path), "--apply", "-m", "qwen4_35B",
                       "--accept", f"C{c2.criterion_id}")
    assert code == 0 and "applied 2 result(s) as llm:qwen4_35B" in err
    sw = env["db"].sw_model_db
    assert sw.get_criterion_by_id(c2.criterion_id).status == CriterionStatus.FAIL

    assert cli("-c", cfg, "review", str(path), "--accept", "C9999")[0] == 2
    assert cli("-c", cfg, "review", str(env["tmp"] / "nope.md"))[0] == 2


# --- UI ---

def test_ui_page_lists_packages(env):
    res = env["client"].get("/sw/bank/reports")
    assert res.status_code == 200
    assert env["package"].package_id in res.text
    res = env["client"].get(f"/sw/bank/packages/{env['package'].package_id}.md")
    assert res.status_code == 200 and res.text == env["package"].markdown
    assert env["client"].get("/sw/bank/packages/WP-x.md").status_code == 404
    assert "/sw/bank/reports" in env["client"].get("/sw/bank").text


def test_ui_review_and_apply(env):
    client, c1, c2, c3 = env["client"], env["c1"], env["c2"], env["c3"]
    text = report_for(env, f"""
## C{c1.criterion_id}
status: pass
method: test
evidence: test_reject
## C{c2.criterion_id}
status: fail
## C{c3.criterion_id}
status: waived
## Questions
- Toast or modal?
""")
    res = client.post("/sw/bank/reports/review", data={"report": "", "model": ""})
    assert "Paste a report or choose a file" in res.text

    res = client.post("/sw/bank/reports/review",
                      files={"report_file": ("r.md", text.encode(), "text/markdown")},
                      data={"report": "", "model": "qwen4_35B"})
    assert res.status_code == 200
    html = res.text
    assert "package found" in html and "Toast or modal?" in html
    assert f'name="accept" value="{c1.criterion_id}" class="checkbox checkbox-sm mt-1"\n                   checked' in html
    assert "✗ waived without a reason" in html
    assert "! no evidence given" in html

    form = {"report": text, "model": "qwen4_35B",
            "cid": [str(c1.criterion_id), str(c2.criterion_id), str(c3.criterion_id)],
            "accept": [str(c1.criterion_id), str(c2.criterion_id)],
            f"status_{c1.criterion_id}": "pass", f"method_{c1.criterion_id}": "test",
            f"evidence_{c1.criterion_id}": "test_reject",
            f"status_{c2.criterion_id}": "fail", f"method_{c2.criterion_id}": "",
            f"evidence_{c2.criterion_id}": "reviewer: amount wrong",
            f"status_{c3.criterion_id}": "waived", f"method_{c3.criterion_id}": "",
            f"evidence_{c3.criterion_id}": ""}
    res = client.post("/sw/bank/reports/apply", data=form)
    assert res.status_code == 200
    assert "Recorded 2 result(s) from qwen4_35B" in res.text
    assert 'id="report-history"' in res.text and 'hx-swap-oob="true"' in res.text
    sw = env["sw"]
    got2 = sw.get_criterion_by_id(c2.criterion_id)
    assert got2.status == CriterionStatus.FAIL and got2.evidence == "reviewer: amount wrong"
    assert got2.verified_by == "llm:qwen4_35B (accepted by human:ui)"
    assert sw.get_criterion_by_id(c3.criterion_id).status == CriterionStatus.PENDING


def test_ui_apply_errors_keep_edits(env):
    client, c1 = env["client"], env["c1"]
    text = report_for(env, f"## C{c1.criterion_id}\nstatus: pass\nevidence: e\n")
    base = {"report": text, "cid": [str(c1.criterion_id)],
            f"status_{c1.criterion_id}": "waived", f"method_{c1.criterion_id}": "",
            f"evidence_{c1.criterion_id}": ""}
    res = client.post("/sw/bank/reports/apply", data={**base, "model": "m"})
    assert "Nothing selected to apply" in res.text
    res = client.post("/sw/bank/reports/apply",
                      data={**base, "model": "", "accept": [str(c1.criterion_id)]})
    assert "Enter the model" in res.text
    res = client.post("/sw/bank/reports/apply",
                      data={**base, "model": "m", "accept": [str(c1.criterion_id)]})
    assert "waiving requires a reason" in res.text
    # the reviewer's edited status survives the round trip
    assert '<option value="waived" selected>' in res.text
    res = client.post("/sw/bank/reports/apply",
                      data={**base, "model": "m", "accept": [str(c1.criterion_id)],
                            f"status_{c1.criterion_id}": ""})
    assert f"C{c1.criterion_id}: choose pass, fail or waived" in res.text
    assert env["sw"].get_criterion_by_id(c1.criterion_id).status == CriterionStatus.PENDING


def test_ui_flagged_row_can_be_fixed_and_accepted(env):
    client, c3 = env["client"], env["c3"]
    text = report_for(env, f"## C{c3.criterion_id}\nstatus: waived\n")
    res = client.post("/sw/bank/reports/review", data={"report": text, "model": "m"})
    row = res.text[res.text.index(f'id="review-C{c3.criterion_id}"'):]
    row = row[:row.index("</li>")]
    assert "checked" not in row and "disabled" not in row  # flagged, but fixable
    res = client.post("/sw/bank/reports/apply", data={
        "report": text, "model": "m", "cid": [str(c3.criterion_id)],
        "accept": [str(c3.criterion_id)], f"status_{c3.criterion_id}": "waived",
        f"method_{c3.criterion_id}": "", f"evidence_{c3.criterion_id}": "logging is a later story"})
    assert "Recorded 1 result(s)" in res.text
    got = env["sw"].get_criterion_by_id(c3.criterion_id)
    assert got.status == CriterionStatus.WAIVED and got.evidence == "logging is a later story"
