"""Import and review reports returned by LLM workers for exported work packages.

The model never writes to DPM: its report is parsed and shown for review, and
only the results a human accepts here are recorded.
"""
from __future__ import annotations

import json
import logging
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response
from starlette.datastructures import UploadFile

from dpm.fastapi.filters import install_filters
from dpm.fastapi.ops import ServerOps
from dpm.store.domains import DPMManager
from dpm.store.sw_models import CriterionStatus, VerifyMethod
from dpm.store.sw_wrappers import CriterionRecord, SWModelDB
from dpm.store.work_package import get_package_log, recent_package_logs
from dpm.store.work_report import (Decision, ReportApplyError, apply_decisions,
                                   last_model_name, parse_report, recent_report_logs,
                                   review_report)
from dpm.store.wrappers import ModelDB

logger = logging.getLogger("SWReportRouter")

UI_REVIEWER = "human:ui"
PROPOSABLE = [CriterionStatus.PASS, CriterionStatus.FAIL, CriterionStatus.WAIVED]


class SWReportRouter:

    def __init__(self, server: ServerOps, dpm_manager: DPMManager) -> None:
        self.server = server
        self.dpm_manager = dpm_manager
        self.templates = server.templates
        install_filters(self.templates)

    def _db(self, domain: str) -> ModelDB:
        return self.dpm_manager.get_db_for_domain(domain)

    def _render(self, request: Request, template: str, context: dict) -> Response:
        if request.headers.get("HX-Request") == "true":
            return self.templates.TemplateResponse(template, context, block_name="sb_main_content")
        return self.templates.TemplateResponse(template, context)

    @staticmethod
    def _owner_link(request: Request, sw: SWModelDB, domain: str,
                    c: Optional[CriterionRecord]) -> Optional[str]:
        if c is None:
            return None
        if c.task_id is not None:
            swtask = sw.get_swtask_for_task(c.task_id)
            if swtask:
                return str(request.url_for("sw:task", domain=domain, swtask_id=swtask.swtask_id))
        if c.phase_id is not None:
            story = sw.get_story_for_phase(c.phase_id)
            if story:
                return str(request.url_for("sw:story", domain=domain, story_id=story.story_id))
        return None

    def _page_context(self, request: Request, domain: str) -> dict:
        db = self._db(domain)
        reports = recent_report_logs(db)
        imports_by_pkg: dict[str, int] = {}
        for r in reports:
            if r.package_id:
                imports_by_pkg[r.package_id] = imports_by_pkg.get(r.package_id, 0) + 1
        packages = [{"log": p, "task_count": len(json.loads(p.work_task_ids)),
                     "criteria_count": len(json.loads(p.criteria_snapshot)),
                     "imports": imports_by_pkg.get(p.package_id, 0)}
                    for p in recent_package_logs(db)]
        return {"request": request, "domain": domain, "packages": packages,
                "reports": [{"log": r, "applied": len(json.loads(r.applied_criteria))}
                            for r in reports],
                "model": last_model_name(db)}

    def _review_context(self, request: Request, domain: str, report_text: str, model: str,
                        error: Optional[str] = None, overrides: Optional[dict] = None) -> dict:
        db = self._db(domain)
        review = review_report(db, parse_report(report_text))
        rows = []
        for item in review.items:
            e = item.entry
            o = (overrides or {}).get(item.criterion_id, {})
            rows.append({
                "item": item,
                "link": self._owner_link(request, db.sw_model_db, domain, item.criterion),
                "accept": o.get("accept", item.default_accept),
                "status": o.get("status", e.status.value if e.status else ""),
                "method": o.get("method", e.method.value if e.method else ""),
                "evidence": o.get("evidence", e.evidence),
            })
        return {"request": request, "domain": domain, "review": review, "rows": rows,
                "report_text": report_text, "model": model, "error": error,
                "statuses": PROPOSABLE, "methods": list(VerifyMethod)}

    def become_router(self) -> APIRouter:
        router = APIRouter(prefix="/sw")

        @router.get("/{domain}/reports", response_class=HTMLResponse, name="sw:reports")
        async def reports_page(request: Request, domain: str) -> Response:
            return self._render(request, "sw_reports.html", self._page_context(request, domain))

        @router.get("/{domain}/packages/{package_id}.md", response_class=PlainTextResponse,
                    name="sw:package-markdown")
        async def package_markdown(domain: str, package_id: str) -> Response:
            log = get_package_log(self._db(domain), package_id)
            if not log:
                raise HTTPException(status_code=404, detail="Package not found")
            return PlainTextResponse(log.markdown)

        @router.post("/{domain}/reports/review", response_class=HTMLResponse,
                     name="sw:report-review")
        async def report_review(request: Request, domain: str) -> Response:
            form = await request.form()
            text = str(form.get("report") or "")
            upload = form.get("report_file")
            if isinstance(upload, UploadFile) and upload.filename:
                text = (await upload.read()).decode("utf-8", errors="replace")
            model = str(form.get("model") or "").strip()
            if not text.strip():
                context = self._page_context(request, domain)
                context["error"] = "Paste a report or choose a file"
                return self.templates.TemplateResponse("sw_report_import.html", context)
            context = self._review_context(request, domain, text, model)
            return self.templates.TemplateResponse("sw_report_review.html", context)

        @router.post("/{domain}/reports/apply", response_class=HTMLResponse,
                     name="sw:report-apply")
        async def report_apply(request: Request, domain: str) -> Response:
            form = await request.form()
            text = str(form.get("report") or "")
            model = str(form.get("model") or "").strip()
            accepted = {int(str(v)) for v in form.getlist("accept")}
            overrides: dict[int, dict] = {}
            decisions = []
            problems = []
            for cid_str in form.getlist("cid"):
                cid = int(str(cid_str))
                status = str(form.get(f"status_{cid}") or "")
                method = str(form.get(f"method_{cid}") or "")
                evidence = str(form.get(f"evidence_{cid}") or "")
                overrides[cid] = {"accept": cid in accepted, "status": status,
                                  "method": method, "evidence": evidence}
                if cid in accepted:
                    if status not in [s.value for s in PROPOSABLE]:
                        problems.append(f"C{cid}: choose pass, fail or waived")
                        continue
                    if method and method not in [m.value for m in VerifyMethod]:
                        problems.append(f"C{cid}: unknown method '{method}'")
                        continue
                    vm = VerifyMethod(method) if method else None
                    decisions.append(Decision(cid, CriterionStatus(status), vm, evidence))

            def again(error: str) -> Response:
                context = self._review_context(request, domain, text, model,
                                               error=error, overrides=overrides)
                return self.templates.TemplateResponse("sw_report_review.html", context)

            if problems:
                return again("; ".join(problems))
            if not decisions:
                return again("Nothing selected to apply")
            if not model:
                return again("Enter the model that produced this report")
            db = self._db(domain)
            try:
                applied = apply_decisions(db, decisions, model, UI_REVIEWER, parse_report(text))
            except ReportApplyError as e:
                return again(str(e))
            sw = db.sw_model_db
            results = [{"c": c, "link": self._owner_link(request, sw, domain, c),
                        "owner": c.task_id and f"T{c.task_id}" or f"S{c.phase_id}"}
                       for c in applied]
            context = self._page_context(request, domain)
            context.update({"results": results, "applied_model": model})
            return self.templates.TemplateResponse("sw_report_result.html", context)

        return router
