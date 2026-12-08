from __future__ import annotations

import logging
from fastapi import APIRouter, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, Response

from dpm.fastapi.filters import install_filters
from dpm.fastapi.ops import ServerOps
from dpm.fastapi.sw.criteria_markdown import task_criteria_markdown, phase_criteria_markdown
from dpm.store.domains import DPMManager
from dpm.store.sw_models import CriterionStatus, VerifyMethod
from dpm.store.sw_wrappers import CriterionRecord, DeferralRefused, DEFERRABLE_STATUSES, SWModelDB

logger = logging.getLogger("SWCriteriaRouter")

# Criteria owners supported in the UI: "task" keyed by Task.id, "story" keyed by Phase.id
OWNER_TYPES = ("task", "story")
UI_VERIFIER = "human:ui"


class SWCriteriaRouter:
    """Router for the acceptance criteria panel (inline on detail pages, or in a modal)."""

    def __init__(self, server: ServerOps, dpm_manager: DPMManager) -> None:
        self.server = server
        self.dpm_manager = dpm_manager
        self.templates = server.templates
        install_filters(self.templates)

    def _get_sw_db(self, domain: str) -> SWModelDB:
        return self.dpm_manager.get_db_for_domain(domain).sw_model_db

    def _get_owner(self, sw: SWModelDB, owner_type: str, owner_id: int):
        if owner_type == "task":
            owner = sw.get_swtask_for_task(owner_id)
        elif owner_type == "story":
            owner = sw.get_story_for_phase(owner_id)
        else:
            raise HTTPException(status_code=400, detail=f"Invalid owner type: {owner_type}")
        if not owner:
            raise HTTPException(status_code=404, detail=f"{owner_type} {owner_id} not found")
        return owner

    def _get_criterion(self, sw: SWModelDB, criterion_id: int) -> CriterionRecord:
        c = sw.get_criterion_by_id(criterion_id)
        if not c:
            raise HTTPException(status_code=404, detail="Criterion not found")
        return c

    @staticmethod
    def _owner_of(c: CriterionRecord) -> tuple[str, int]:
        if c.task_id is not None:
            return "task", c.task_id
        if c.phase_id is not None:
            return "story", c.phase_id
        raise HTTPException(status_code=400, detail="Project-level criteria are not editable in this view")

    def _panel_context(self, request: Request, domain: str, owner_type: str, owner_id: int,
                       error: str | None = None) -> dict:
        sw = self._get_sw_db(domain)
        owner = self._get_owner(sw, owner_type, owner_id)
        criteria = owner.criteria
        defer_targets = {}
        for c in criteria:
            target = sw.deferral_target(c) if c.status in DEFERRABLE_STATUSES else None
            defer_targets[c.criterion_id] = sw.owner_label(*target) if target else None
        other_stories = []
        if owner_type == "story":
            for story in sw.get_stories():
                if story.phase_id != owner_id:
                    epic = self.dpm_manager.get_db_for_domain(domain).get_project_by_id(story.project_id)
                    where = f" ({epic.name})" if epic else ""
                    other_stories.append((story.phase_id, f"S{story.phase_id} {story.name}{where}"))
        return {
            "request": request,
            "domain": domain,
            "owner_type": owner_type,
            "owner_id": owner_id,
            "owner": owner,
            "criteria": criteria,
            "satisfied_count": sum(1 for c in criteria if c.is_satisfied),
            "block_reason": owner.completion_block_reason,
            "methods": list(VerifyMethod),
            "defer_targets": defer_targets,
            "other_stories": other_stories,
            "error": error,
        }

    def _panel(self, request: Request, domain: str, owner_type: str, owner_id: int,
               error: str | None = None) -> Response:
        context = self._panel_context(request, domain, owner_type, owner_id, error)
        response = self.templates.TemplateResponse("sw_criteria_panel.html", context)
        if error is None:
            # status of the owner may have changed (reopen), so the board should redraw
            response.headers["HX-Trigger"] = "refresh-board"
        return response

    def become_router(self) -> APIRouter:
        router = APIRouter(prefix="/sw")

        @router.get("/{domain}/criteria/{owner_type}/{owner_id}/panel",
                    response_class=HTMLResponse, name="sw:criteria-panel")
        async def criteria_panel(request: Request, domain: str, owner_type: str, owner_id: int) -> Response:
            context = self._panel_context(request, domain, owner_type, owner_id)
            return self.templates.TemplateResponse("sw_criteria_panel.html", context)

        @router.get("/{domain}/criteria/{owner_type}/{owner_id}/modal",
                    response_class=HTMLResponse, name="sw:criteria-modal")
        async def criteria_modal(request: Request, domain: str, owner_type: str, owner_id: int) -> Response:
            context = self._panel_context(request, domain, owner_type, owner_id)
            return self.templates.TemplateResponse("sw_criteria_modal.html", context)

        @router.get("/{domain}/criteria/{owner_type}/{owner_id}/prompt.md",
                    response_class=PlainTextResponse, name="sw:criteria-prompt")
        async def criteria_prompt(request: Request, domain: str, owner_type: str, owner_id: int) -> Response:
            db = self.dpm_manager.get_db_for_domain(domain)
            self._get_owner(db.sw_model_db, owner_type, owner_id)
            if owner_type == "task":
                md = task_criteria_markdown(db, domain, owner_id)
            else:
                md = phase_criteria_markdown(db, domain, owner_id)
            return PlainTextResponse(md)

        @router.post("/{domain}/criteria/{owner_type}/{owner_id}",
                     response_class=HTMLResponse, name="sw:criterion-add")
        async def criterion_add(request: Request, domain: str, owner_type: str, owner_id: int,
                                text: str = Form("")) -> Response:
            sw = self._get_sw_db(domain)
            owner = self._get_owner(sw, owner_type, owner_id)
            if not text.strip():
                return self._panel(request, domain, owner_type, owner_id,
                                   error="Criterion text cannot be empty")
            owner.add_criterion(text.strip())
            return self._panel(request, domain, owner_type, owner_id)

        @router.post("/{domain}/criterion/{criterion_id}/verify",
                     response_class=HTMLResponse, name="sw:criterion-verify")
        async def criterion_verify(request: Request, domain: str, criterion_id: int,
                                   status: str = Form(...),
                                   method: str = Form(""),
                                   evidence: str = Form("")) -> Response:
            sw = self._get_sw_db(domain)
            c = self._get_criterion(sw, criterion_id)
            owner_type, owner_id = self._owner_of(c)
            try:
                new_status = CriterionStatus(status)
                verify_method = VerifyMethod(method) if method else None
            except ValueError:
                raise HTTPException(status_code=400, detail="Invalid status or method")
            evidence_text = evidence.strip() or None
            if new_status == CriterionStatus.PENDING:
                c.reset()
            elif new_status == CriterionStatus.WAIVED and not evidence_text:
                return self._panel(request, domain, owner_type, owner_id,
                                   error="Waiving a criterion requires a reason in the evidence field")
            else:
                c.verify(new_status, method=verify_method, evidence=evidence_text,
                         verified_by=UI_VERIFIER)
            return self._panel(request, domain, owner_type, owner_id)

        @router.post("/{domain}/criterion/{criterion_id}/defer",
                     response_class=HTMLResponse, name="sw:criterion-defer")
        async def criterion_defer(request: Request, domain: str, criterion_id: int,
                                  reason: str = Form("")) -> Response:
            sw = self._get_sw_db(domain)
            c = self._get_criterion(sw, criterion_id)
            owner_type, owner_id = self._owner_of(c)
            try:
                c.defer(reason, deferred_by=UI_VERIFIER)
            except DeferralRefused as e:
                return self._panel(request, domain, owner_type, owner_id, error=str(e))
            return self._panel(request, domain, owner_type, owner_id)

        @router.post("/{domain}/criterion/{criterion_id}/move",
                     response_class=HTMLResponse, name="sw:criterion-move")
        async def criterion_move(request: Request, domain: str, criterion_id: int,
                                 phase_id: int = Form(...),
                                 reason: str = Form("")) -> Response:
            sw = self._get_sw_db(domain)
            c = self._get_criterion(sw, criterion_id)
            owner_type, owner_id = self._owner_of(c)
            try:
                c.move_to_story(phase_id, reason, deferred_by=UI_VERIFIER)
            except DeferralRefused as e:
                return self._panel(request, domain, owner_type, owner_id, error=str(e))
            return self._panel(request, domain, owner_type, owner_id)

        @router.get("/{domain}/criteria/project/{project_id}/list",
                    response_class=HTMLResponse, name="sw:project-criteria")
        async def project_criteria(request: Request, domain: str, project_id: int) -> Response:
            """Read-only list of criteria held by an epic or higher-level project,
            typically ones deferred up from its stories."""
            sw = self._get_sw_db(domain)
            criteria = sw.get_criteria_for_project(project_id)
            criteria.sort(key=lambda c: c.is_satisfied)
            context = {"request": request, "domain": domain, "criteria": criteria,
                       "open_count": sum(1 for c in criteria if not c.is_satisfied)}
            return self.templates.TemplateResponse("sw_project_criteria.html", context)

        @router.get("/{domain}/criterion/{criterion_id}/edit",
                    response_class=HTMLResponse, name="sw:criterion-edit")
        async def criterion_edit(request: Request, domain: str, criterion_id: int) -> Response:
            sw = self._get_sw_db(domain)
            c = self._get_criterion(sw, criterion_id)
            context = {"request": request, "domain": domain, "c": c}
            return self.templates.TemplateResponse("sw_criteria_edit_row.html", context)

        @router.post("/{domain}/criterion/{criterion_id}",
                     response_class=HTMLResponse, name="sw:criterion-update")
        async def criterion_update(request: Request, domain: str, criterion_id: int,
                                   text: str = Form("")) -> Response:
            sw = self._get_sw_db(domain)
            c = self._get_criterion(sw, criterion_id)
            owner_type, owner_id = self._owner_of(c)
            if not text.strip():
                return self._panel(request, domain, owner_type, owner_id,
                                   error="Criterion text cannot be empty")
            c.text = text.strip()
            c.save()
            return self._panel(request, domain, owner_type, owner_id)

        @router.delete("/{domain}/criterion/{criterion_id}",
                       response_class=HTMLResponse, name="sw:criterion-delete")
        async def criterion_delete(request: Request, domain: str, criterion_id: int) -> Response:
            sw = self._get_sw_db(domain)
            c = self._get_criterion(sw, criterion_id)
            owner_type, owner_id = self._owner_of(c)
            c.delete_from_db()
            return self._panel(request, domain, owner_type, owner_id)

        return router
