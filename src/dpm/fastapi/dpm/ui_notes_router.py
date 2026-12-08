from __future__ import annotations

import logging
from urllib.parse import quote

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, Response
from typing import Optional

from dpm.fastapi.filters import install_filters
from dpm.fastapi.ops import ServerOps
from dpm.store.wrappers import MAX_NOTE_FILE_BYTES, ModelDB, NoteFileRejected
from dpm.store.domains import DPMManager

logger = logging.getLogger("PMDBNotesRouter")


class PMDBNotesRouter:
    """Router for notes modal UI — create, edit, update, delete notes on entities."""

    def __init__(self, server: ServerOps, dpm_manager: DPMManager) -> None:
        self.server = server
        self.dpm_manager = dpm_manager
        self.templates = server.templates
        install_filters(self.templates)

    def _get_db(self, domain: str) -> ModelDB:
        return self.dpm_manager.get_db_for_domain(domain)

    def _get_entity_and_notes(self, db: ModelDB, note_type: str, entity_id: int):
        """Return (entity_name, notes_list) for the given note_type/entity_id."""
        if note_type == "project":
            entity = db.get_project_by_id(entity_id)
            if not entity:
                raise HTTPException(status_code=404, detail="Project not found")
            return entity.name, db.get_notes_for_project(entity)
        elif note_type == "phase":
            entity = db.get_phase_by_id(entity_id)
            if not entity:
                raise HTTPException(status_code=404, detail="Phase not found")
            return entity.name, db.get_notes_for_phase(entity)
        elif note_type == "task":
            entity = db.get_task_by_id(entity_id)
            if not entity:
                raise HTTPException(status_code=404, detail="Task not found")
            return entity.name, db.get_notes_for_task(entity)
        else:
            raise HTTPException(status_code=400, detail=f"Invalid note_type: {note_type}")

    def become_router(self) -> APIRouter:
        router = APIRouter()

        @router.get("/{domain}/notes-modal/{note_type}/{entity_id}",
                    response_class=HTMLResponse,
                    name="pm:notes-modal")
        async def notes_modal(request: Request,
                               domain: str,
                               note_type: str,
                               entity_id: int) -> Response:
            db = self._get_db(domain)
            entity_name, notes = self._get_entity_and_notes(db, note_type, entity_id)
            context = {
                "request": request,
                "domain": domain,
                "note_type": note_type,
                "entity_id": entity_id,
                "entity_name": entity_name,
                "notes": notes,
            }
            return self.templates.TemplateResponse("pm_notes_modal.html", context)

        @router.post("/{domain}/notes/{note_type}/{entity_id}",
                     response_class=HTMLResponse,
                     name="pm:note-create")
        async def note_create(request: Request,
                               domain: str,
                               note_type: str,
                               entity_id: int,
                               body: str = Form(""),
                               title: Optional[str] = Form(default=None),
                               file: Optional[UploadFile] = File(default=None)) -> Response:
            db = self._get_db(domain)
            kwargs: dict = {}
            if note_type == "project":
                kwargs["project_id"] = entity_id
            elif note_type == "phase":
                kwargs["phase_id"] = entity_id
            elif note_type == "task":
                kwargs["task_id"] = entity_id
            else:
                raise HTTPException(status_code=400, detail=f"Invalid note_type: {note_type}")
            error = None
            file_name = file_data = None
            if file is not None and file.filename:
                # read one byte past the limit so an oversize file is detected, not truncated
                file_name, file_data = file.filename, await file.read(MAX_NOTE_FILE_BYTES + 1)
            if file_data is None and not body.strip():
                error = "A note needs some text or an attached file"
            else:
                try:
                    db.add_note(body=body, title=title or None, file_name=file_name,
                                file_data=file_data, **kwargs)
                except NoteFileRejected as e:
                    error = f"File not attached: {e}"
            _, notes = self._get_entity_and_notes(db, note_type, entity_id)
            context = {
                "request": request,
                "domain": domain,
                "note_type": note_type,
                "entity_id": entity_id,
                "notes": notes,
                "error": error,
            }
            return self.templates.TemplateResponse("pm_notes_list.html", context)

        @router.get("/{domain}/note-file/{file_id}", name="pm:note-file")
        async def note_file(domain: str, file_id: int) -> Response:
            """The attached file. Recognized images are shown inline; anything else is
            sent as a download so it can't run as a page in this site."""
            found = self._get_db(domain).get_note_file_data(file_id)
            if found is None:
                raise HTTPException(status_code=404, detail="File not found")
            info, data = found
            disposition = "inline" if info.is_image else "attachment"
            media_type = info.content_type if info.is_image else "application/octet-stream"
            return Response(data, media_type=media_type, headers={
                "Content-Disposition": f"{disposition}; filename*=UTF-8''{quote(info.filename)}",
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'",
            })

        @router.get("/{domain}/note/{note_id}/edit",
                    response_class=HTMLResponse,
                    name="pm:note-edit")
        async def note_edit(request: Request,
                             domain: str,
                             note_id: int,
                             note_type: str,
                             entity_id: int) -> Response:
            db = self._get_db(domain)
            note = db.get_note_by_id(note_id)
            if not note:
                raise HTTPException(status_code=404, detail="Note not found")
            context = {
                "request": request,
                "domain": domain,
                "note": note,
                "note_type": note_type,
                "entity_id": entity_id,
            }
            return self.templates.TemplateResponse("pm_note_edit_row.html", context)

        @router.get("/{domain}/note/{note_id}",
                    response_class=HTMLResponse,
                    name="pm:note-view")
        async def note_view(request: Request,
                             domain: str,
                             note_id: int,
                             note_type: str,
                             entity_id: int) -> Response:
            db = self._get_db(domain)
            note = db.get_note_by_id(note_id)
            if not note:
                raise HTTPException(status_code=404, detail="Note not found")
            context = {
                "request": request,
                "domain": domain,
                "note": note,
                "note_type": note_type,
                "entity_id": entity_id,
            }
            return self.templates.TemplateResponse("pm_note_row.html", context)

        @router.post("/{domain}/note/{note_id}",
                     response_class=HTMLResponse,
                     name="pm:note-update")
        async def note_update(request: Request,
                               domain: str,
                               note_id: int,
                               body: str = Form(""),
                               title: Optional[str] = Form(default=None),
                               note_type: str = Form(...),
                               entity_id: int = Form(...)) -> Response:
            db = self._get_db(domain)
            note = db.get_note_by_id(note_id)
            if not note:
                raise HTTPException(status_code=404, detail="Note not found")
            if body.strip() or note.file is not None:
                note.body = body
                note.title = title or None
                note.save()
            context = {
                "request": request,
                "domain": domain,
                "note": note,
                "note_type": note_type,
                "entity_id": entity_id,
            }
            return self.templates.TemplateResponse("pm_note_row.html", context)

        @router.delete("/{domain}/note/{note_id}",
                       response_class=HTMLResponse,
                       name="pm:note-delete")
        async def note_delete(request: Request,
                               domain: str,
                               note_id: int,
                               note_type: str,
                               entity_id: int) -> Response:
            db = self._get_db(domain)
            note = db.get_note_by_id(note_id)
            if not note:
                raise HTTPException(status_code=404, detail="Note not found")
            note.delete_from_db()
            _, notes = self._get_entity_and_notes(db, note_type, entity_id)
            context = {
                "request": request,
                "domain": domain,
                "note_type": note_type,
                "entity_id": entity_id,
                "notes": notes,
            }
            return self.templates.TemplateResponse("pm_notes_list.html", context)

        return router
