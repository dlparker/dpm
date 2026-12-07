"""Talk And Point (TAP) focus API.

TAP lets the voice side of the assistant (Gibbon) learn which task the user is
looking at, so spoken commands like "mark this done" have a target. The host
server (DPMServer or VBoss) owns the focus as `server.tap_focus`; mount this
router under /tap/api.
"""
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

from fastapi import APIRouter
from pydantic import BaseModel

from dpm.store.domains import DPMManager


@dataclass
class TAPFocus:
    state: dict = field(default_factory=dict)
    focus_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    create_time: float = field(default_factory=time.time)


class TAPFocusResponse(BaseModel):
    task_id: Optional[int] = None
    uuid: str


class TAPAPIService:

    def __init__(self, server, dpm_manager: DPMManager, prefix_tag="tap_api"):
        self.server = server
        self.dpm_manager = dpm_manager
        self.prefix_tag = prefix_tag
        self._router = APIRouter(tags=[prefix_tag])

    def become_router(self) -> APIRouter:
        """Return a router with all routes bound to this instance."""
        self._router.add_api_route("/tap_focus/set_task", self.set_tap_task, methods=["GET"],
                                   response_model=TAPFocusResponse)
        self._router.add_api_route("/tap_focus", self.get_tap_focus, methods=["GET"],
                                   response_model=TAPFocusResponse)
        return self._router

    def get_focus(self, task_id: int = 1) -> TAPFocus:
        """The current focus, created on the default domain (pointing at task_id)
        if there is none yet."""
        focus: Optional[TAPFocus] = self.server.tap_focus
        if focus is None:
            domain = self.dpm_manager.get_default_domain()
            focus = self.server.tap_focus = TAPFocus(
                state=dict(domain=domain, url_name="pm:", task_id=task_id))
        return focus

    async def get_tap_focus(self) -> TAPFocusResponse:
        focus = self.get_focus()
        return TAPFocusResponse(task_id=focus.state['task_id'], uuid=focus.focus_id)

    async def set_tap_task(self, task_id: int) -> TAPFocusResponse:
        focus = self.get_focus(task_id=task_id)
        focus.state['task_id'] = task_id
        return TAPFocusResponse(task_id=focus.state['task_id'], uuid=focus.focus_id)
