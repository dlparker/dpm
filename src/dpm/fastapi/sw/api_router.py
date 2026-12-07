"""REST API for software-taxonomy features: acceptance criteria and story status."""
from typing import Optional
from datetime import datetime

from fastapi import APIRouter, HTTPException
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel

from dpm.store.wrappers import ModelDB
from dpm.store.sw_models import CriterionStatus, VerifyMethod, GuardrailType
from dpm.store.sw_wrappers import CriteriaUnmet, CriterionRecord, StoryRecord
from dpm.fastapi.sw.criteria_markdown import task_criteria_markdown, phase_criteria_markdown


class CriterionCreate(BaseModel):
    text: str
    position: Optional[float] = None


class CriterionUpdate(BaseModel):
    text: Optional[str] = None
    position: Optional[float] = None


class CriterionVerify(BaseModel):
    status: CriterionStatus      # PENDING resets the criterion
    method: Optional[VerifyMethod] = None
    evidence: Optional[str] = None
    verified_by: Optional[str] = None


class CriterionResponse(BaseModel):
    criterion_id: int
    text: str
    position: float
    status: CriterionStatus
    method: Optional[VerifyMethod]
    evidence: Optional[str]
    verified_by: Optional[str]
    verified_time: Optional[datetime]
    task_id: Optional[int]
    phase_id: Optional[int]
    project_id: Optional[int]
    created_time: Optional[datetime]
    updated_time: Optional[datetime]


class StoryStatusUpdate(BaseModel):
    status: str


class StoryResponse(BaseModel):
    story_id: int
    phase_id: int
    name: str
    status: str
    guardrail_type: GuardrailType
    can_complete: bool
    completion_block_reason: Optional[str]


def criterion_to_response(c: CriterionRecord) -> CriterionResponse:
    return CriterionResponse(
        criterion_id=c.criterion_id, # type: ignore
        text=c.text,
        position=c.position,
        status=c.status,
        method=c.method,
        evidence=c.evidence,
        verified_by=c.verified_by,
        verified_time=c.verified_time,
        task_id=c.task_id,
        phase_id=c.phase_id,
        project_id=c.project_id,
        created_time=c.created_time,
        updated_time=c.updated_time,
    )


def criteria_unmet_to_http(e: CriteriaUnmet) -> HTTPException:
    """409 Conflict carrying the gate's reason and the criteria still open."""
    return HTTPException(status_code=409, detail={
        "message": str(e),
        "open_criteria": [criterion_to_response(c).model_dump(mode="json") for c in e.open_criteria],
    })


class SWAPIService:

    def __init__(self, server, dpm_manager, prefix_tag="sw_api"):
        self.server = server
        self.prefix_tag = prefix_tag
        self.dpm_manager = dpm_manager
        self._router = APIRouter(tags=[prefix_tag])

    def become_router(self) -> APIRouter:
        r = self._router
        r.add_api_route("/{domain}/tasks/{task_id}/criteria", self.list_task_criteria,
                        methods=["GET"], response_model=list[CriterionResponse])
        r.add_api_route("/{domain}/tasks/{task_id}/criteria", self.create_task_criterion,
                        methods=["POST"], response_model=CriterionResponse, status_code=201)
        r.add_api_route("/{domain}/tasks/{task_id}/criteria.md", self.task_criteria_markdown,
                        methods=["GET"], response_class=PlainTextResponse)
        r.add_api_route("/{domain}/phases/{phase_id}/criteria", self.list_phase_criteria,
                        methods=["GET"], response_model=list[CriterionResponse])
        r.add_api_route("/{domain}/phases/{phase_id}/criteria", self.create_phase_criterion,
                        methods=["POST"], response_model=CriterionResponse, status_code=201)
        r.add_api_route("/{domain}/phases/{phase_id}/criteria.md", self.phase_criteria_markdown,
                        methods=["GET"], response_class=PlainTextResponse)
        r.add_api_route("/{domain}/projects/{project_id}/criteria", self.list_project_criteria,
                        methods=["GET"], response_model=list[CriterionResponse])
        r.add_api_route("/{domain}/projects/{project_id}/criteria", self.create_project_criterion,
                        methods=["POST"], response_model=CriterionResponse, status_code=201)
        r.add_api_route("/{domain}/criteria/{criterion_id}", self.get_criterion,
                        methods=["GET"], response_model=CriterionResponse)
        r.add_api_route("/{domain}/criteria/{criterion_id}", self.update_criterion,
                        methods=["PUT"], response_model=CriterionResponse)
        r.add_api_route("/{domain}/criteria/{criterion_id}", self.delete_criterion,
                        methods=["DELETE"], status_code=204)
        r.add_api_route("/{domain}/criteria/{criterion_id}/verify", self.verify_criterion,
                        methods=["POST"], response_model=CriterionResponse)
        r.add_api_route("/{domain}/phases/{phase_id}/story", self.get_story,
                        methods=["GET"], response_model=StoryResponse)
        r.add_api_route("/{domain}/phases/{phase_id}/story/status", self.update_story_status,
                        methods=["PUT"], response_model=StoryResponse)
        return r

    def _get_db(self, domain: str) -> ModelDB:
        return self.dpm_manager.get_db_for_domain(domain)

    def _get_criterion(self, db: ModelDB, criterion_id: int) -> CriterionRecord:
        c = db.sw_model_db.get_criterion_by_id(criterion_id)
        if not c:
            raise HTTPException(status_code=404, detail="Criterion not found")
        return c

    def _get_story(self, db: ModelDB, phase_id: int) -> StoryRecord:
        story = db.sw_model_db.get_story_for_phase(phase_id)
        if not story:
            raise HTTPException(status_code=404, detail="Story not found for phase")
        return story

    def _create(self, db: ModelDB, data: CriterionCreate, **owner) -> CriterionResponse:
        try:
            c = db.sw_model_db.add_criterion(data.text, position=data.position, **owner)
        except Exception as e:
            # invalid owner id or empty text: user input
            raise HTTPException(status_code=400, detail=str(e))
        return criterion_to_response(c)

    # ========================================================================
    # Criteria by owner
    # ========================================================================

    async def list_task_criteria(self, domain: str, task_id: int):
        db = self._get_db(domain)
        if not db.get_task_by_id(task_id):
            raise HTTPException(status_code=404, detail="Task not found")
        return [criterion_to_response(c) for c in db.sw_model_db.get_criteria_for_task(task_id)]

    async def create_task_criterion(self, domain: str, task_id: int, data: CriterionCreate):
        return self._create(self._get_db(domain), data, task_id=task_id)

    async def list_phase_criteria(self, domain: str, phase_id: int):
        db = self._get_db(domain)
        if not db.get_phase_by_id(phase_id):
            raise HTTPException(status_code=404, detail="Phase not found")
        return [criterion_to_response(c) for c in db.sw_model_db.get_criteria_for_phase(phase_id)]

    async def create_phase_criterion(self, domain: str, phase_id: int, data: CriterionCreate):
        return self._create(self._get_db(domain), data, phase_id=phase_id)

    async def list_project_criteria(self, domain: str, project_id: int):
        db = self._get_db(domain)
        if not db.get_project_by_id(project_id):
            raise HTTPException(status_code=404, detail="Project not found")
        return [criterion_to_response(c) for c in db.sw_model_db.get_criteria_for_project(project_id)]

    async def create_project_criterion(self, domain: str, project_id: int, data: CriterionCreate):
        return self._create(self._get_db(domain), data, project_id=project_id)

    # ========================================================================
    # Single criterion
    # ========================================================================

    async def get_criterion(self, domain: str, criterion_id: int):
        db = self._get_db(domain)
        return criterion_to_response(self._get_criterion(db, criterion_id))

    async def update_criterion(self, domain: str, criterion_id: int, data: CriterionUpdate):
        db = self._get_db(domain)
        c = self._get_criterion(db, criterion_id)
        if data.text is not None:
            if not data.text.strip():
                raise HTTPException(status_code=400, detail="criterion text cannot be empty")
            c.text = data.text
        if data.position is not None:
            c.position = data.position
        c.save()
        return criterion_to_response(c)

    async def delete_criterion(self, domain: str, criterion_id: int):
        db = self._get_db(domain)
        self._get_criterion(db, criterion_id).delete_from_db()

    async def verify_criterion(self, domain: str, criterion_id: int, data: CriterionVerify):
        db = self._get_db(domain)
        c = self._get_criterion(db, criterion_id)
        if data.status == CriterionStatus.PENDING:
            c.reset()
        else:
            if data.status == CriterionStatus.WAIVED and not data.evidence:
                raise HTTPException(status_code=400,
                                    detail="waiving a criterion requires evidence giving the reason")
            c.verify(data.status, method=data.method, evidence=data.evidence,
                     verified_by=data.verified_by)
        return criterion_to_response(c)

    # ========================================================================
    # Story status
    # ========================================================================

    def _story_response(self, story: StoryRecord) -> StoryResponse:
        reason = story.completion_block_reason
        return StoryResponse(
            story_id=story.story_id, # type: ignore
            phase_id=story.phase_id, # type: ignore
            name=story.name,
            status=story.status,
            guardrail_type=story.guardrail_type,
            can_complete=reason is None,
            completion_block_reason=reason,
        )

    async def get_story(self, domain: str, phase_id: int):
        db = self._get_db(domain)
        return self._story_response(self._get_story(db, phase_id))

    async def update_story_status(self, domain: str, phase_id: int, data: StoryStatusUpdate):
        db = self._get_db(domain)
        story = self._get_story(db, phase_id)
        if data.status not in db.valid_status_values:
            raise HTTPException(status_code=400, detail=f"Status not valid: {data.status}")
        story.status = data.status
        try:
            story.save()
        except CriteriaUnmet as e:
            raise criteria_unmet_to_http(e)
        return self._story_response(story)

    # ========================================================================
    # Prompt export
    # ========================================================================

    async def task_criteria_markdown(self, domain: str, task_id: int):
        md = task_criteria_markdown(self._get_db(domain), domain, task_id)
        if md is None:
            raise HTTPException(status_code=404, detail="Task not found")
        return md

    async def phase_criteria_markdown(self, domain: str, phase_id: int):
        md = phase_criteria_markdown(self._get_db(domain), domain, phase_id)
        if md is None:
            raise HTTPException(status_code=404, detail="Phase not found")
        return md
