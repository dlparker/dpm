from pathlib import Path
from dataclasses import dataclass, field
import os
import uuid
import time
import json
import logging
from typing import Optional
from contextlib import asynccontextmanager

from fastapi import FastAPI

from jinja2_fragments.fastapi import Jinja2Blocks
from jinja2 import Environment, ChoiceLoader, FileSystemLoader  # For multiple directories
from jinja2 import Environment, FileSystemLoader, select_autoescape

from dpm.store.domains import DPMManager
from dpm.top_error import TopLevelCallback

from dpm.fastapi.ops import ServerOps
from dpm.fastapi.dpm.api_router import PMDBAPIService
from dpm.fastapi.dpm.ui_router import PMDBUIRouter
from dpm.fastapi.dpm.ui_crud_router import PMDBCrudRouter
from dpm.fastapi.dpm.ui_kanban_router import PMDBKanbanRouter
from dpm.fastapi.dpm.ui_notes_router import PMDBNotesRouter
from dpm.fastapi.sw.ui_router import SWUIRouter
from dpm.fastapi.sw.api_router import SWAPIService
from dpm.fastapi.sw.ui_criteria_router import SWCriteriaRouter
from dpm.fastapi.sw.ui_report_router import SWReportRouter
from dpm.fastapi.sw.ui_kanban_router import SWKanbanRouter
from dpm.fastapi.standalone.ui_router import UIRouter
from dpm.fastapi.standalone.api_router import TAPAPIService, TAPFocus

logger = logging.getLogger("dpm fastapi server")

app_root = Path(__file__).parent.resolve()
template_paths = {
    'standalone': str(app_root / "standalone" / "templates"),
    'dpm': str(app_root / "dpm"/ "templates"),
    'sw': str(app_root / "sw" / "templates"),
}

class DPMServer(ServerOps):

    def __init__(self, config_path: Path):
        self.config_path = config_path
        self.dpm_manager = DPMManager(config_path)
        self.background_error_dict = None
        self.error_callback = None

        # Set up Jinja2 templates
        env = Environment(
            loader=ChoiceLoader([
                FileSystemLoader(template_paths['standalone']),  # Standalone base.html, etc.
                FileSystemLoader(template_paths['dpm']),
                FileSystemLoader(template_paths['sw']),
            ]),
            autoescape=select_autoescape("html", "jinja2"),
            # Optional: add other env settings like trim_blocks=True, lstrip_blocks=True
        )
        #self.templates = Jinja2Templates(env=env)
        self.templates = Jinja2Blocks(env=env)
        self.pmdb_service = PMDBAPIService(self, self.dpm_manager)
        self.sw_api_service = SWAPIService(self, self.dpm_manager)
        self.pmui_router = PMDBUIRouter(self, self.dpm_manager)
        self.pmui_crud_router = PMDBCrudRouter(self, self.dpm_manager)
        self.pmui_kanban_router = PMDBKanbanRouter(self, self.dpm_manager)
        self.pmui_notes_router = PMDBNotesRouter(self, self.dpm_manager)
        self.sw_ui_router = SWUIRouter(self, self.dpm_manager)
        self.sw_kanban_router = SWKanbanRouter(self, self.dpm_manager)
        self.sw_criteria_router = SWCriteriaRouter(self, self.dpm_manager)
        self.sw_report_router = SWReportRouter(self, self.dpm_manager)
        self.main_router = UIRouter(self, self.dpm_manager)
        self.tap_service = TAPAPIService(self, self.dpm_manager)
        self.tap_focus: Optional[TAPFocus] = None
        self.title = "DPM"
        self.description = "Task management "
        self.api_version =  "0.1.0"
        self.app = FastAPI(title=self.title,
                           description=self.description,
                           version=self.api_version,
                           lifespan=self.lifespan)
        self.app.include_router(self.main_router.become_router())
        self.app.include_router(self.pmui_crud_router.become_router())
        self.app.include_router(self.pmui_kanban_router.become_router())
        self.app.include_router(self.pmui_notes_router.become_router())
        self.app.include_router(self.sw_kanban_router.become_router())
        self.app.include_router(self.sw_criteria_router.become_router())
        self.app.include_router(self.sw_report_router.become_router())
        self.app.include_router(self.sw_ui_router.become_router())
        self.app.include_router(self.pmui_router.become_router())
        self.app.include_router(self.pmdb_service.become_router(), prefix="/api")
        self.app.include_router(self.sw_api_service.become_router(), prefix="/api")
        self.app.include_router(self.tap_service.become_router(), prefix="/tap/api")

    async def shutdown(self):
        await self.dpm_manager.shutdown()
        
    @asynccontextmanager
    async def lifespan(self, app: FastAPI):
        """Application lifespan handler for startup/shutdown."""
        # Startup
        yield
        # Shutdown
        await self.shutdown()

    def get_error_callback(self):
        if not self.error_callback:
            self.error_callback = ErrorCallback(self)
        return self.error_callback

            
class ErrorCallback(TopLevelCallback):

    def __init__(self, server):
        self.server = server
        
    async def on_error(self, error_dict: dict):
        self.server.background_error_dict = error_dict
        
