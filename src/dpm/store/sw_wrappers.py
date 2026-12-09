from datetime import datetime
from typing import Optional
from sqlmodel import Session, col, select, func
from dpm.store.sw_models import GuardrailType, Vision, Subsystem, Deliverable, Epic, Story, SWTask
from dpm.store.sw_models import (Criterion, CriterionDeferral, CriterionStatus, VerifyMethod,
                                 CRITERIA_REQUIRED_GUARDRAILS)
from dpm.store.models import Project, Phase, Task
from dpm.store.domains import PMDBDomain
from dpm.store.wrappers import  ModelDB, ProjectRecord, PhaseRecord, TaskRecord


class CriteriaUnmet(Exception):
    """Raised when an item is marked done but its acceptance criteria do not allow it.
    This is a user-reportable condition: callers (API/UI) should catch it and show
    the message and the open criteria."""

    def __init__(self, message: str, open_criteria: list["CriterionRecord"]):
        super().__init__(message)
        self.open_criteria = open_criteria


class DeferralRefused(Exception):
    """Raised when a criterion can't be deferred or moved (it is already satisfied,
    there is no parent to defer to, the target is not a story, no reason given).
    User-reportable: callers should show the message."""


DEFERRABLE_STATUSES = (CriterionStatus.PENDING, CriterionStatus.FAIL)


class CriterionRecord:
    """Wrapper around Criterion model. Status changes go through verify()/reset()
    so that verification metadata stays consistent."""

    def __init__(self, model_db: ModelDB, criterion: Criterion):
        self.model_db = model_db
        self._criterion = criterion

    @property
    def criterion_id(self) -> Optional[int]:
        return self._criterion.id

    @property
    def text(self) -> str:
        return self._criterion.text

    @text.setter
    def text(self, value: str):
        self._criterion.text = value

    @property
    def position(self) -> float:
        return self._criterion.position

    @position.setter
    def position(self, value: float):
        self._criterion.position = value

    @property
    def status(self) -> CriterionStatus:
        return self._criterion.status

    @property
    def method(self) -> Optional[VerifyMethod]:
        return self._criterion.method

    @property
    def evidence(self) -> Optional[str]:
        return self._criterion.evidence

    @property
    def verified_by(self) -> Optional[str]:
        return self._criterion.verified_by

    @property
    def verified_time(self) -> Optional[datetime]:
        return self._criterion.verified_time

    @property
    def created_time(self) -> Optional[datetime]:
        return self._criterion.created_time

    @property
    def updated_time(self) -> Optional[datetime]:
        return self._criterion.updated_time

    @property
    def task_id(self) -> Optional[int]:
        return self._criterion.task_id

    @property
    def phase_id(self) -> Optional[int]:
        return self._criterion.phase_id

    @property
    def project_id(self) -> Optional[int]:
        return self._criterion.project_id

    @property
    def is_satisfied(self) -> bool:
        return self.status in (CriterionStatus.PASS, CriterionStatus.WAIVED)

    @property
    def owner_kind(self) -> str:
        """'task', 'phase' or 'project'."""
        if self.task_id is not None:
            return "task"
        if self.phase_id is not None:
            return "phase"
        return "project"

    @property
    def owner_id(self) -> int:
        owner_id = self.task_id if self.task_id is not None else (
            self.phase_id if self.phase_id is not None else self.project_id)
        assert owner_id is not None
        return owner_id

    @property
    def deferrals(self) -> list[CriterionDeferral]:
        """Every hop this criterion has made, oldest first."""
        return self.model_db.sw_model_db.get_deferrals(self.criterion_id)

    @property
    def is_deferred(self) -> bool:
        """Moved here from elsewhere because it couldn't be checked yet, and still open."""
        return not self.is_satisfied and bool(self.deferrals)

    def defer(self, reason: str, deferred_by: Optional[str] = None) -> "CriterionRecord":
        """Move this open criterion up to its owner's parent. See SWModelDB.defer_criterion."""
        assert self.criterion_id is not None
        moved = self.model_db.sw_model_db.defer_criterion(self.criterion_id, reason, deferred_by)
        self._criterion = moved._criterion
        return self

    def move_to_story(self, phase_id: int, reason: str,
                      deferred_by: Optional[str] = None) -> "CriterionRecord":
        """Move this open story-level criterion to another story."""
        assert self.criterion_id is not None
        moved = self.model_db.sw_model_db.move_criterion_to_story(
            self.criterion_id, phase_id, reason, deferred_by)
        self._criterion = moved._criterion
        return self

    def verify(self, status: CriterionStatus,
               method: Optional[VerifyMethod] = None,
               evidence: Optional[str] = None,
               verified_by: Optional[str] = None) -> "CriterionRecord":
        """Record a verification result. WAIVED requires evidence (the reason)."""
        if status == CriterionStatus.PENDING:
            raise Exception("use reset() to return a criterion to pending")
        if status == CriterionStatus.WAIVED and not evidence:
            raise Exception("waiving a criterion requires evidence giving the reason")
        self._criterion.status = status
        self._criterion.method = method
        self._criterion.evidence = evidence
        self._criterion.verified_by = verified_by
        self._criterion.verified_time = datetime.now()
        return self.save()

    def reset(self) -> "CriterionRecord":
        _clear_verification(self._criterion)
        return self.save()

    def __repr__(self):
        return f"criterion {self.criterion_id} [{self.status}] {self.text[:30]}"

    def __eq__(self, other):
        if other and self.criterion_id:
            if self.criterion_id == other.criterion_id:
                return True
        return False

    def save(self) -> "CriterionRecord":
        return self.model_db.sw_model_db.save_criterion_record(self)

    def delete_from_db(self):
        if self.criterion_id is not None:
            self.model_db.sw_model_db.delete_criterion_record(self)
            self._criterion.id = None


def _delete_criteria(session: Session, where):
    """Delete the matching criteria and their deferral history (not committed)."""
    for c in session.exec(select(Criterion).where(where)).all():
        for d in session.exec(select(CriterionDeferral).where(CriterionDeferral.criterion_id == c.id)).all():
            session.delete(d)
        session.flush()
        session.delete(c)


def _clear_verification(criterion: Criterion):
    criterion.status = CriterionStatus.PENDING
    criterion.method = None
    criterion.evidence = None
    criterion.verified_by = None
    criterion.verified_time = None


def _criteria_block_reason(criteria: list[CriterionRecord],
                           guardrail_type: Optional[GuardrailType]) -> Optional[str]:
    """Return why these criteria prevent completion, or None if they don't."""
    open_items = [c for c in criteria if not c.is_satisfied]
    if open_items:
        return f"{len(open_items)} of {len(criteria)} acceptance criteria not passed or waived"
    if not criteria and guardrail_type in CRITERIA_REQUIRED_GUARDRAILS:
        return f"{guardrail_type} items require at least one acceptance criterion"
    return None


class VisionRecord(ProjectRecord):

    def __init__(self, model_db: ModelDB, vision: Vision):
        super().__init__(model_db=model_db, project=vision.project)
        self._vision = vision

    @property
    def vision_id(self):
        return self._vision.id

class SubsystemRecord(ProjectRecord):

    def __init__(self, model_db: ModelDB, subsystem: Subsystem):
        super().__init__(model_db=model_db, project=subsystem.project)
        self._subsystem = subsystem

    @property
    def subsystem_id(self):
        return self._subsystem.id


class DeliverableRecord(ProjectRecord):

    def __init__(self, model_db: ModelDB, deliverable: Deliverable):
        super().__init__(model_db=model_db, project=deliverable.project)
        self._deliverable = deliverable

    @property
    def deliverable_id(self):
        return self._deliverable.id

class EpicRecord(ProjectRecord):

    def __init__(self, model_db: ModelDB, epic: Epic):
        super().__init__(model_db=model_db, project=epic.project)
        self._epic = epic

    @property
    def epic_id(self) -> int:
        return self._epic.id # type: ignore

    @property
    def guardrail_type(self) -> GuardrailType:
        return self._epic.guardrail_type

    @guardrail_type.setter
    def guardrail_type(self, value: GuardrailType):
        self._epic.guardrail_type = value

    @property
    def project(self) -> ProjectRecord:
        project = self.model_db.get_project_by_id(self.project_id)
        assert project is not None, f"epic {self.epic_id} has no project row"
        return project

    @property
    def project_model(self) -> Project:
        return self.project._project

    def save(self):
        super().save()
        with Session(self.model_db.engine) as session:
            epic = session.exec(select(Epic).where(Epic.id == self._epic.id)).first()
            if epic:
                epic.guardrail_type = self._epic.guardrail_type
                session.add(epic)
                session.commit()
                session.refresh(epic)
                self._epic = epic


class StoryRecord(PhaseRecord):

    def __init__(self, model_db: ModelDB, story: Story):
        super().__init__(model_db=model_db, phase=story.phase)
        self._story = story

    @property
    def story_id(self):
        return self._story.id

    @property
    def guardrail_type(self) -> GuardrailType:
        return self._story.guardrail_type

    @guardrail_type.setter
    def guardrail_type(self, value: GuardrailType):
        self._story.guardrail_type = value

    @property
    def criteria(self) -> list[CriterionRecord]:
        return self.model_db.sw_model_db.get_criteria_for_phase(self.phase_id)

    def add_criterion(self, text: str, position: Optional[float] = None) -> CriterionRecord:
        return self.model_db.sw_model_db.add_criterion(text, phase_id=self.phase_id, position=position)

    @property
    def status(self) -> str:
        return self._story.status

    @status.setter
    def status(self, value: str):
        if value not in self.model_db.valid_status_values:
            raise Exception(f"Status not valid: {value}")
        self._story.status = value

    @property
    def completion_block_reason(self) -> Optional[str]:
        """None if the story may be marked Done, otherwise why not. That requires
        all its tasks Done and its own criteria satisfied (subject to the
        guardrail rule requiring at least one criterion)."""
        tasks = self.model_db.get_tasks_by_phase_id(self.phase_id)
        not_done = [t for t in tasks if t.status != 'Done']
        if not_done:
            return f"{len(not_done)} of {len(tasks)} tasks not done"
        return _criteria_block_reason(self.criteria, self.guardrail_type)

    @property
    def can_complete(self) -> bool:
        return self.completion_block_reason is None

    def save(self):
        with Session(self.model_db.engine) as session:
            stored = session.exec(select(Story).where(Story.id == self._story.id)).first()
            was_done = stored is not None and stored.status == 'Done'
        if self._story.status == 'Done' and not was_done:
            reason = self.completion_block_reason
            if reason:
                raise CriteriaUnmet(f"cannot mark story '{self.name}' Done: {reason}",
                                    [c for c in self.criteria if not c.is_satisfied])
        result = super().save()
        with Session(self.model_db.engine) as session:
            story = session.exec(select(Story).where(Story.id == self._story.id)).first()
            if story:
                story.guardrail_type = self._story.guardrail_type
                story.status = self._story.status
                session.add(story)
                session.commit()
                session.refresh(story)
                self._story = story
        return result

class SWTaskRecord(TaskRecord):

    def __init__(self, model_db: ModelDB, swtask: SWTask):
        super().__init__(model_db=model_db, task=swtask.task)
        self._swtask = swtask

    @property
    def swtask_id(self):
        return self._swtask.id

    @property
    def guardrail_type(self) -> GuardrailType:
        return self._swtask.guardrail_type

    @guardrail_type.setter
    def guardrail_type(self, value: GuardrailType):
        self._swtask.guardrail_type = value

    @property
    def criteria(self) -> list[CriterionRecord]:
        return self.model_db.sw_model_db.get_criteria_for_task(self.task_id)

    def add_criterion(self, text: str, position: Optional[float] = None) -> CriterionRecord:
        return self.model_db.sw_model_db.add_criterion(text, task_id=self.task_id, position=position)

    @property
    def completion_block_reason(self) -> Optional[str]:
        """None if the task may be marked Done, otherwise why not."""
        return self.model_db.sw_model_db._task_block_reason(self.task_id)[0] # type: ignore

    def save(self):
        result = super().save()
        with Session(self.model_db.engine) as session:
            swtask = session.exec(select(SWTask).where(SWTask.id == self._swtask.id)).first()
            if swtask:
                swtask.guardrail_type = self._swtask.guardrail_type
                session.add(swtask)
                session.commit()
                session.refresh(swtask)
                self._swtask = swtask
        return result


class SWModelDB:

    # Status an item drops back to when a criterion change means it is no longer done
    reopen_status = 'Doing'

    def __init__(self, model_db: ModelDB):
        self.model_db = model_db

    # Task status spellings written by older code, and their canonical values.
    # 'Blocked' is not a status: being blocked is derived from unfinished blockers.
    LEGACY_TASK_STATUS = {'Todo': 'ToDo', 'InProgress': 'Doing', 'Blocked': 'ToDo'}

    def migrate(self):
        """Fix existing databases: add columns create_all() won't add, rewrite
        legacy task status values, and put tasks in their story's project.
        Runs on every ModelDB.open()."""
        with self.model_db.engine.connect() as conn: # type: ignore
            cols = [row[1] for row in conn.exec_driver_sql("PRAGMA table_info(story)")]
            if "status" not in cols:
                conn.exec_driver_sql("ALTER TABLE story ADD COLUMN status VARCHAR NOT NULL DEFAULT 'ToDo'")
                conn.commit()
            changed = 0
            for old, new in self.LEGACY_TASK_STATUS.items():
                result = conn.exec_driver_sql("UPDATE task SET status = ? WHERE status = ?", (new, old))
                changed += result.rowcount
            # stories moved to another epic used to leave their tasks in the old
            # project, which made those tasks unsaveable
            result = conn.exec_driver_sql(
                "UPDATE task SET project_id = (SELECT project_id FROM phase WHERE phase.id = task.phase_id) "
                "WHERE phase_id IS NOT NULL AND project_id != "
                "(SELECT project_id FROM phase WHERE phase.id = task.phase_id)")
            changed += result.rowcount
            if changed:
                conn.commit()

    # --- Reopen on change ---

    def reopen_story_for_phase(self, phase_id: int):
        """If the story is Done, drop it back to the reopen status."""
        with Session(self.model_db.engine) as session:
            story = session.exec(select(Story).where(Story.phase_id == phase_id)).first()
            if story and story.status == 'Done':
                story.status = self.reopen_status
                session.add(story)
                session.commit()

    def _recheck_owner(self, task_id: Optional[int], phase_id: Optional[int]):
        """After a criterion change, reopen a Done owner whose criteria no longer
        allow it to be Done. Reopening a task also reopens its Done story."""
        if task_id is not None:
            task = self.model_db.get_task_by_id(task_id)
            if task and task.status == 'Done' and self._task_block_reason(task_id)[0]:
                task.status = self.reopen_status
                task.save()
        if phase_id is not None:
            story = self.get_story_for_phase(phase_id)
            if story and story.status == 'Done' and story.completion_block_reason:
                self.reopen_story_for_phase(phase_id)

    # --- Delete cascade helpers (idempotent) ---

    def delete_sw_overlay_for_project(self, project_id: int):
        with Session(self.model_db.engine) as session:
            for model_cls in (Vision, Subsystem, Deliverable, Epic):
                row = session.exec(select(model_cls).where(model_cls.project_id == project_id)).first()
                if row:
                    session.delete(row)
            _delete_criteria(session, Criterion.project_id == project_id)
            session.commit()

    def delete_sw_overlay_for_phase(self, phase_id: int):
        with Session(self.model_db.engine) as session:
            row = session.exec(select(Story).where(Story.phase_id == phase_id)).first()
            if row:
                session.delete(row)
            _delete_criteria(session, Criterion.phase_id == phase_id)
            session.commit()

    def delete_sw_overlay_for_task(self, task_id: int):
        with Session(self.model_db.engine) as session:
            row = session.exec(select(SWTask).where(SWTask.task_id == task_id)).first()
            if row:
                session.delete(row)
            _delete_criteria(session, Criterion.task_id == task_id)
            session.commit()

    # --- Acceptance criteria ---

    def add_criterion(self, text: str,
                      task_id: Optional[int] = None,
                      phase_id: Optional[int] = None,
                      project_id: Optional[int] = None,
                      position: Optional[float] = None) -> CriterionRecord:
        owners = [o for o in (task_id, phase_id, project_id) if o is not None]
        if len(owners) != 1:
            raise Exception("criterion must belong to exactly one of task, phase or project")
        if not text or not text.strip():
            raise Exception("criterion text cannot be empty")
        with Session(self.model_db.engine) as session:
            if task_id is not None:
                owner_cls, owner_id, col = Task, task_id, Criterion.task_id
            elif phase_id is not None:
                owner_cls, owner_id, col = Phase, phase_id, Criterion.phase_id
            else:
                owner_cls, owner_id, col = Project, project_id, Criterion.project_id
            if not session.exec(select(owner_cls).where(owner_cls.id == owner_id)).first():
                raise Exception(f"Invalid {owner_cls.__name__.lower()} id: {owner_id}")
            if position is None:
                max_pos = session.exec(select(func.max(Criterion.position)).where(col == owner_id)).first()
                position = (max_pos or 0.0) + 1.0
            criterion = Criterion(text=text, position=position,
                                  task_id=task_id, phase_id=phase_id, project_id=project_id)
            session.add(criterion)
            session.commit()
            session.refresh(criterion)
            record = CriterionRecord(self.model_db, criterion)
        # a new, unverified criterion means a Done owner is no longer done
        self._recheck_owner(task_id, phase_id)
        return record

    def get_criterion_by_id(self, criterion_id: int) -> Optional[CriterionRecord]:
        with Session(self.model_db.engine) as session:
            c = session.exec(select(Criterion).where(Criterion.id == criterion_id)).first()
            if c:
                return CriterionRecord(self.model_db, c)
            return None

    def _get_criteria(self, col, owner_id) -> list[CriterionRecord]:
        with Session(self.model_db.engine) as session:
            rows = session.exec(
                select(Criterion).where(col == owner_id).order_by(Criterion.position, Criterion.id) # type: ignore
            ).all()
            return [CriterionRecord(self.model_db, c) for c in rows]

    def get_criteria_for_task(self, task_id: Optional[int]) -> list[CriterionRecord]:
        return self._get_criteria(Criterion.task_id, task_id)

    def get_criteria_for_phase(self, phase_id: Optional[int]) -> list[CriterionRecord]:
        return self._get_criteria(Criterion.phase_id, phase_id)

    def get_criteria_for_project(self, project_id: int) -> list[CriterionRecord]:
        return self._get_criteria(Criterion.project_id, project_id)

    def save_criterion_record(self, record: CriterionRecord) -> CriterionRecord:
        if record.criterion_id is None:
            raise Exception("use add_criterion to create criteria")
        if not record.text or not record.text.strip():
            raise Exception("criterion text cannot be empty")
        if record.status == CriterionStatus.WAIVED and not record.evidence:
            raise Exception("waiving a criterion requires evidence giving the reason")
        with Session(self.model_db.engine) as session:
            c = session.exec(select(Criterion).where(Criterion.id == record.criterion_id)).first()
            if not c:
                raise Exception(f"Criterion {record.criterion_id} not found")
            src = record._criterion
            text_changed = c.text != src.text
            c.text = src.text
            c.position = src.position
            if text_changed:
                # a reworded criterion has not been verified as reworded
                _clear_verification(c)
            else:
                c.status = src.status
                c.method = src.method
                c.evidence = src.evidence
                c.verified_by = src.verified_by
                c.verified_time = src.verified_time
            c.updated_time = datetime.now()
            session.add(c)
            session.commit()
            session.refresh(c)
            record._criterion = c
        self._recheck_owner(record.task_id, record.phase_id)
        return record

    def delete_criterion_record(self, record: CriterionRecord):
        with Session(self.model_db.engine) as session:
            _delete_criteria(session, Criterion.id == record.criterion_id)
            session.commit()
        # deleting the last criterion can violate the guardrail rule
        self._recheck_owner(record.task_id, record.phase_id)

    # --- Deferral ---

    def get_deferrals(self, criterion_id: Optional[int]) -> list[CriterionDeferral]:
        with Session(self.model_db.engine) as session:
            return list(session.exec(
                select(CriterionDeferral)
                .where(CriterionDeferral.criterion_id == criterion_id)
                .order_by(CriterionDeferral.id)  # type: ignore
            ).all())

    def owner_label(self, kind: str, owner_id: int) -> str:
        """How the CLI and exports name an owner: T12 task, S3 story/phase, E5 epic, P2 other project."""
        if kind == "task":
            task = self.model_db.get_task_by_id(owner_id)
            return f"T{owner_id} {task.name if task else '(deleted)'}"
        if kind == "phase":
            phase = self.model_db.get_phase_by_id(owner_id)
            return f"S{owner_id} {phase.name if phase else '(deleted)'}"
        project = self.model_db.get_project_by_id(owner_id)
        prefix = "E" if self.get_epic_for_project(owner_id) else "P"
        return f"{prefix}{owner_id} {project.name if project else '(deleted)'}"

    def deferral_target(self, criterion: CriterionRecord) -> Optional[tuple[str, int]]:
        """The owner a criterion moves to when deferred: a task's story (or its project,
        if it has no story), a story's project, a project's parent project."""
        if criterion.task_id is not None:
            task = self.model_db.get_task_by_id(criterion.task_id)
            assert task is not None
            if task.phase_id is not None:
                return "phase", task.phase_id
            assert task.project_id is not None
            return "project", task.project_id
        if criterion.phase_id is not None:
            phase = self.model_db.get_phase_by_id(criterion.phase_id)
            assert phase is not None
            return "project", phase.project_id
        assert criterion.project_id is not None
        project = self.model_db.get_project_by_id(criterion.project_id)
        assert project is not None
        if project.parent_id is None:
            return None
        return "project", project.parent_id

    def defer_criterion(self, criterion_id: int, reason: str,
                        deferred_by: Optional[str] = None) -> CriterionRecord:
        """The criterion must still hold but can't be checked yet: move it, still open,
        to the parent of its owner. The parent can't be marked Done until it is
        resolved there or deferred again. Raises DeferralRefused."""
        criterion = self.get_criterion_by_id(criterion_id)
        if criterion is None:
            raise Exception(f"Criterion {criterion_id} not found")
        target = self.deferral_target(criterion)
        if target is None:
            raise DeferralRefused(
                f"C{criterion_id} is on a top-level project; there is nothing to defer it to")
        return self._relocate(criterion, target, reason, deferred_by)

    def move_criterion_to_story(self, criterion_id: int, phase_id: int, reason: str,
                                deferred_by: Optional[str] = None) -> CriterionRecord:
        """Move an open story-level criterion sideways to another story, typically the
        future story whose work will make it testable. Raises DeferralRefused."""
        criterion = self.get_criterion_by_id(criterion_id)
        if criterion is None:
            raise Exception(f"Criterion {criterion_id} not found")
        if criterion.phase_id is None:
            raise DeferralRefused(f"C{criterion_id} is not on a story; only story criteria can move to another story")
        if phase_id == criterion.phase_id:
            raise DeferralRefused(f"C{criterion_id} is already on that story")
        if self.get_story_for_phase(phase_id) is None:
            raise DeferralRefused(f"S{phase_id} is not a story")
        return self._relocate(criterion, ("phase", phase_id), reason, deferred_by)

    def _relocate(self, criterion: CriterionRecord, target: tuple[str, int], reason: str,
                  deferred_by: Optional[str]) -> CriterionRecord:
        if not reason or not reason.strip():
            raise DeferralRefused("deferring a criterion requires a reason (what it is waiting for)")
        if criterion.status not in DEFERRABLE_STATUSES:
            raise DeferralRefused(
                f"C{criterion.criterion_id} is {criterion.status.value}; only pending or failed criteria can be deferred")
        from_kind, from_id = criterion.owner_kind, criterion.owner_id
        to_kind, to_id = target
        old_task, old_phase = criterion.task_id, criterion.phase_id
        assert criterion.criterion_id is not None
        hop = CriterionDeferral(criterion_id=criterion.criterion_id,
                                from_kind=from_kind, from_id=from_id,
                                from_name=self.owner_label(from_kind, from_id),
                                to_kind=to_kind, to_id=to_id,
                                to_name=self.owner_label(to_kind, to_id),
                                reason=reason.strip(), deferred_by=deferred_by)
        with Session(self.model_db.engine) as session:
            c = session.exec(select(Criterion).where(Criterion.id == criterion.criterion_id)).one()
            col = getattr(Criterion, f"{to_kind}_id")
            max_pos = session.exec(select(func.max(Criterion.position)).where(col == to_id)).first()
            c.task_id = to_id if to_kind == "task" else None
            c.phase_id = to_id if to_kind == "phase" else None
            c.project_id = to_id if to_kind == "project" else None
            c.position = (max_pos or 0.0) + 1.0
            c.updated_time = datetime.now()
            session.add(c)
            session.add(hop)
            session.commit()
            session.refresh(c)
            moved = CriterionRecord(self.model_db, c)
        # the old owner may now be the wrong side of the guardrail rule (no criteria
        # left); the new owner has gained an open criterion, so a Done story reopens
        self._recheck_owner(old_task, old_phase)
        self._recheck_owner(moved.task_id, moved.phase_id)
        return moved

    def _task_block_reason(self, task_id: int) -> tuple[Optional[str], list[CriterionRecord]]:
        criteria = self.get_criteria_for_task(task_id)
        swtask = self.get_swtask_for_task(task_id)
        guardrail = swtask.guardrail_type if swtask else None
        return (_criteria_block_reason(criteria, guardrail),
                [c for c in criteria if not c.is_satisfied])

    def check_task_done_gate(self, task_id: int):
        """Raise CriteriaUnmet if the task's acceptance criteria don't allow it to be
        marked Done. Called from ModelDB.save_task_record on the transition to Done."""
        reason, open_items = self._task_block_reason(task_id)
        if reason:
            task = self.model_db.get_task_by_id(task_id)
            assert task is not None
            raise CriteriaUnmet(f"cannot mark task '{task.name}' Done: {reason}", open_items)

    # --- Lookup by SW ID ---

    def get_vision_by_id(self, vision_id: int) -> Optional[VisionRecord]:
        with Session(self.model_db.engine) as session:
            vision = session.exec(select(Vision).where(Vision.id == vision_id)).first()
            if vision:
                return VisionRecord(self.model_db, vision)
            return None

    def get_subsystem_by_id(self, subsystem_id: int) -> Optional[SubsystemRecord]:
        with Session(self.model_db.engine) as session:
            subsystem = session.exec(select(Subsystem).where(Subsystem.id == subsystem_id)).first()
            if subsystem:
                return SubsystemRecord(self.model_db, subsystem)
            return None

    def get_deliverable_by_id(self, deliverable_id: int) -> Optional[DeliverableRecord]:
        with Session(self.model_db.engine) as session:
            deliverable = session.exec(select(Deliverable).where(Deliverable.id == deliverable_id)).first()
            if deliverable:
                return DeliverableRecord(self.model_db, deliverable)
            return None

    def get_epic_by_id(self, epic_id: int) -> Optional[EpicRecord]:
        with Session(self.model_db.engine) as session:
            epic = session.exec(select(Epic).where(Epic.id == epic_id)).first()
            if epic:
                return EpicRecord(self.model_db, epic)
            return None

    def get_story_by_id(self, story_id: int) -> Optional[StoryRecord]:
        with Session(self.model_db.engine) as session:
            story = session.exec(select(Story).where(Story.id == story_id)).first()
            if story:
                return StoryRecord(self.model_db, story)
            return None

    def get_swtask_by_id(self, swtask_id: int) -> Optional[SWTaskRecord]:
        with Session(self.model_db.engine) as session:
            swtask = session.exec(select(SWTask).where(SWTask.id == swtask_id)).first()
            if swtask:
                return SWTaskRecord(self.model_db, swtask)
            return None

    # --- Lookup from base model ID ---

    def get_vision_for_project(self, project_id: int) -> Optional[VisionRecord]:
        with Session(self.model_db.engine) as session:
            vision = session.exec(select(Vision).where(Vision.project_id == project_id)).first()
            if vision:
                return VisionRecord(self.model_db, vision)
            return None

    def get_subsystem_for_project(self, project_id: int) -> Optional[SubsystemRecord]:
        with Session(self.model_db.engine) as session:
            subsystem = session.exec(select(Subsystem).where(Subsystem.project_id == project_id)).first()
            if subsystem:
                return SubsystemRecord(self.model_db, subsystem)
            return None

    def get_deliverable_for_project(self, project_id: int) -> Optional[DeliverableRecord]:
        with Session(self.model_db.engine) as session:
            deliverable = session.exec(select(Deliverable).where(Deliverable.project_id == project_id)).first()
            if deliverable:
                return DeliverableRecord(self.model_db, deliverable)
            return None

    def get_epic_for_project(self, project_id: int) -> Optional[EpicRecord]:
        with Session(self.model_db.engine) as session:
            epic = session.exec(select(Epic).where(Epic.project_id == project_id)).first()
            if epic:
                return EpicRecord(self.model_db, epic)
            return None

    def get_story_for_phase(self, phase_id: int) -> Optional[StoryRecord]:
        with Session(self.model_db.engine) as session:
            story = session.exec(select(Story).where(Story.phase_id == phase_id)).first()
            if story:
                return StoryRecord(self.model_db, story)
            return None

    def get_swtask_for_task(self, task_id: int) -> Optional[SWTaskRecord]:
        with Session(self.model_db.engine) as session:
            swtask = session.exec(select(SWTask).where(SWTask.task_id == task_id)).first()
            if swtask:
                return SWTaskRecord(self.model_db, swtask)
            return None

    # --- List queries ---

    def get_visions(self) -> list[VisionRecord]:
        with Session(self.model_db.engine) as session:
            visions = session.exec(select(Vision).order_by(col(Vision.id))).all()
            return [VisionRecord(self.model_db, v) for v in visions]

    def get_subsystems(self, vision: Optional[VisionRecord] = None) -> list[SubsystemRecord]:
        with Session(self.model_db.engine) as session:
            if vision:
                # Subsystems whose Project.parent_id == vision.project_id
                stmt = select(Subsystem).join(Project, col(Subsystem.project_id) == col(Project.id)).where(
                    Project.parent_id == vision.project_id
                ).order_by(col(Subsystem.id))
            else:
                stmt = select(Subsystem).order_by(col(Subsystem.id))
            subsystems = session.exec(stmt).all()
            return [SubsystemRecord(self.model_db, s) for s in subsystems]

    def get_deliverables(self, parent: Optional[ProjectRecord] = None) -> list[DeliverableRecord]:
        with Session(self.model_db.engine) as session:
            if parent:
                stmt = select(Deliverable).join(Project, col(Deliverable.project_id) == col(Project.id)).where(
                    Project.parent_id == parent.project_id
                ).order_by(col(Deliverable.id))
            else:
                stmt = select(Deliverable).order_by(col(Deliverable.id))
            deliverables = session.exec(stmt).all()
            return [DeliverableRecord(self.model_db, d) for d in deliverables]

    def get_epics(self, parent: Optional[ProjectRecord] = None) -> list[EpicRecord]:
        with Session(self.model_db.engine) as session:
            if parent:
                stmt = select(Epic).join(Project, col(Epic.project_id) == col(Project.id)).where(
                    Project.parent_id == parent.project_id
                ).order_by(col(Epic.id))
            else:
                stmt = select(Epic).order_by(col(Epic.id))
            epics = session.exec(stmt).all()
            return [EpicRecord(self.model_db, e) for e in epics]

    def get_stories(self, epic: Optional[EpicRecord] = None) -> list[StoryRecord]:
        with Session(self.model_db.engine) as session:
            if epic:
                # Stories whose Phase.project_id == epic.project_id
                stmt = select(Story).join(Phase, col(Story.phase_id) == col(Phase.id)).where(
                    Phase.project_id == epic.project_id
                ).order_by(col(Story.id))
            else:
                stmt = select(Story).order_by(col(Story.id))
            stories = session.exec(stmt).all()
            return [StoryRecord(self.model_db, s) for s in stories]

    def get_swtasks(self, story: Optional[StoryRecord] = None,
                    epic: Optional[EpicRecord] = None) -> list[SWTaskRecord]:
        with Session(self.model_db.engine) as session:
            if story:
                stmt = select(SWTask).join(Task, col(SWTask.task_id) == col(Task.id)).where(
                    Task.phase_id == story.phase_id
                ).order_by(col(SWTask.id))
            elif epic:
                stmt = select(SWTask).join(Task, col(SWTask.task_id) == col(Task.id)).where(
                    Task.project_id == epic.project_id
                ).order_by(col(SWTask.id))
            else:
                stmt = select(SWTask).order_by(col(SWTask.id))
            swtasks = session.exec(stmt).all()
            return [SWTaskRecord(self.model_db, t) for t in swtasks]

    # --- Type detection ---

    def get_sw_type(self, project_id: int) -> Optional[str]:
        with Session(self.model_db.engine) as session:
            if session.exec(select(Vision).where(Vision.project_id == project_id)).first():
                return "Vision"
            if session.exec(select(Subsystem).where(Subsystem.project_id == project_id)).first():
                return "Subsystem"
            if session.exec(select(Deliverable).where(Deliverable.project_id == project_id)).first():
                return "Deliverable"
            if session.exec(select(Epic).where(Epic.project_id == project_id)).first():
                return "Epic"
            return None

    def get_sw_phase_type(self, phase_id: int) -> Optional[str]:
        with Session(self.model_db.engine) as session:
            if session.exec(select(Story).where(Story.phase_id == phase_id)).first():
                return "Story"
            return None

    def get_sw_task_type(self, task_id: int) -> Optional[str]:
        with Session(self.model_db.engine) as session:
            if session.exec(select(SWTask).where(SWTask.task_id == task_id)).first():
                return "SWTask"
            return None

    # --- Wrap utility ---

    def wrap_project(self, project_record: ProjectRecord):
        pid = project_record.project_id
        with Session(self.model_db.engine) as session:
            vision = session.exec(select(Vision).where(Vision.project_id == pid)).first()
            if vision:
                return VisionRecord(self.model_db, vision)
            subsystem = session.exec(select(Subsystem).where(Subsystem.project_id == pid)).first()
            if subsystem:
                return SubsystemRecord(self.model_db, subsystem)
            deliverable = session.exec(select(Deliverable).where(Deliverable.project_id == pid)).first()
            if deliverable:
                return DeliverableRecord(self.model_db, deliverable)
            epic = session.exec(select(Epic).where(Epic.project_id == pid)).first()
            if epic:
                return EpicRecord(self.model_db, epic)
        return project_record

    # --- Factory methods ---

    def add_proj_base(self, domain: PMDBDomain, name: str,
                 description: Optional[str] = None,
                 parent_id: Optional[int] = None):
        with Session(self.model_db.engine) as session:
            existing = session.exec(select(Project).where(Project.name_lower == name.lower())).first()
            if existing:
                raise Exception(f"Already have a project named {name}")
            if parent_id:
                p_proj = session.exec(select(Project).where(Project.id == parent_id)).first()
                if not p_proj:
                    raise Exception(f"Invalid parent id supplied")
            project = Project(
                name=name,
                name_lower=name.lower(),
                description=description or "",
                parent_id=parent_id
            )
            session.add(project)
            session.commit()
            session.refresh(project)
        return project

    def add_vision(self, domain: PMDBDomain, name: str,
                 description: Optional[str] = None) -> VisionRecord:
        project = self.add_proj_base(domain, name, description)
        with Session(self.model_db.engine) as session:
            vision = Vision(project_id=project.id) # type: ignore
            session.add(vision)
            session.commit()
            session.refresh(vision)
            return VisionRecord(self.model_db, vision)

    def add_subsystem(self, domain: PMDBDomain, name: str,
                      description: Optional[str] = None,
                      vision: Optional[VisionRecord] = None) -> SubsystemRecord:
        parent_id = None
        if vision:
            parent_id = vision.project_id
        project = self.add_proj_base(domain, name, description, parent_id)
        with Session(self.model_db.engine) as session:
            subsystem = Subsystem(project_id=project.id) # type: ignore
            session.add(subsystem)
            session.commit()
            session.refresh(subsystem)
            return SubsystemRecord(self.model_db, subsystem)

    def add_deliverable(self, domain: PMDBDomain, name: str,
                        description: Optional[str] = None,
                        vision: Optional[VisionRecord] = None,
                        subsystem: Optional[SubsystemRecord] = None) -> DeliverableRecord:
        parent_id = None
        if subsystem:
            parent_id = subsystem.project_id
        elif vision:
            parent_id = vision.project_id
        project = self.add_proj_base(domain, name, description, parent_id)
        with Session(self.model_db.engine) as session:
            deliverable = Deliverable(project_id=project.id) # type: ignore
            session.add(deliverable)
            session.commit()
            session.refresh(deliverable)
            return DeliverableRecord(self.model_db, deliverable)

    def add_epic(self, domain: PMDBDomain, name: str,
                 description: Optional[str] = None,
                 vision: Optional[VisionRecord] = None,
                 subsystem: Optional[SubsystemRecord] = None,
                 deliverable: Optional[DeliverableRecord] = None,
                 guardrail_type: Optional[GuardrailType] = None) -> EpicRecord:

        parent_id = None
        if deliverable:
            parent_id = deliverable.project_id
        elif subsystem:
            parent_id = subsystem.project_id
        elif vision:
            parent_id = vision.project_id
        project = self.add_proj_base(domain, name, description, parent_id)
        gt = guardrail_type or GuardrailType.PRODUCTION
        with Session(self.model_db.engine) as session:
            epic = Epic(project_id=project.id, guardrail_type=gt) # type: ignore
            session.add(epic)
            session.commit()
            session.refresh(epic)
            return EpicRecord(self.model_db, epic)

    def add_story(self, domain: PMDBDomain, name: str,
                  description: Optional[str] = None,
                  vision: Optional[VisionRecord] = None,
                  subsystem: Optional[SubsystemRecord] = None,
                  deliverable: Optional[DeliverableRecord] = None,
                  epic: Optional[EpicRecord] = None,
                  guardrail_type: Optional[GuardrailType] = None) -> StoryRecord:

        project_id = None
        if epic:
            project_id = epic.project_id
        elif deliverable:
            project_id = deliverable.project_id
        elif subsystem:
            project_id = subsystem.project_id
        elif vision:
            project_id = vision.project_id
        if project_id is None:
            raise Exception(f"cannot add story '{name}' without an Epic, Deliverable, Subsystem of Vision to hang it on")

        # Inherit guardrail_type from epic if not provided
        if guardrail_type is None and epic:
            gt = epic.guardrail_type
        elif guardrail_type is not None:
            gt = guardrail_type
        else:
            gt = GuardrailType.PRODUCTION

        with Session(self.model_db.engine) as session:
            existing = session.exec(select(Phase).where(Phase.name_lower == name.lower())).first()
            if existing:
                raise Exception(f"Already have a phase named {name}")
            p_proj = session.exec(select(Project).where(Project.id == project_id)).first()
            if not p_proj:
                raise Exception(f"Invalid project id supplied")
            phase = Phase(
                name=name,
                name_lower=name.lower(),
                description=description or "",
                project_id=project_id
            )
            session.add(phase)
            session.commit()
            session.refresh(phase)
        with Session(self.model_db.engine) as session:
            story = Story(phase_id=phase.id, guardrail_type=gt) # type: ignore
            session.add(story)
            session.commit()
            session.refresh(story)
            return StoryRecord(self.model_db, story)


    def add_task(self,
                 domain: PMDBDomain,
                 name: str,
                 description: Optional[str] = None,
                 vision: Optional[VisionRecord] = None,
                 subsystem: Optional[SubsystemRecord] = None,
                 deliverable: Optional[DeliverableRecord] = None,
                 epic: Optional[EpicRecord] = None,
                 story: Optional[StoryRecord] = None,
                 guardrail_type: Optional[GuardrailType] = None,
                 ) -> SWTaskRecord:

        project_id = None
        phase_id = None
        if story:
            project_id = story.project_id
            phase_id = story.phase_id
        elif epic:
            project_id = epic.project_id
        elif deliverable:
            project_id = deliverable.project_id
        elif subsystem:
            project_id = subsystem.project_id
        elif vision:
            project_id = vision.project_id
        if project_id is None:
            raise Exception(f"cannot add task '{name}' without a Story, Epic, Deliverable, Subsystem or Vision to hang it on")

        # Inherit guardrail_type: story > epic > PRODUCTION
        if guardrail_type is not None:
            gt = guardrail_type
        elif story:
            gt = story.guardrail_type
        elif epic:
            gt = epic.guardrail_type
        else:
            gt = GuardrailType.PRODUCTION

        with Session(self.model_db.engine) as session:
            existing = session.exec(select(Task).where(Task.name_lower == name.lower())).first()
            if existing:
                raise Exception(f"Already have a task named {name}")
            p_proj = session.exec(select(Project).where(Project.id == project_id)).first()
            if not p_proj:
                raise Exception(f"Invalid project id supplied")
            if phase_id:
                phase = session.exec(select(Phase).where(Phase.id == phase_id)).first()
                if not phase:
                    raise Exception(f"Invalid phase id supplied")
            task = Task(name=name,
                        name_lower=name.lower(),
                        status="ToDo",
                        description=description or "",
                        project_id=project_id,
                        phase_id=phase_id
                        )
            session.add(task)
            session.commit()
            session.refresh(task)
        with Session(self.model_db.engine) as session:
            swtask = SWTask(task_id=task.id, guardrail_type=gt) # type: ignore
            session.add(swtask)
            session.commit()
            session.refresh(swtask)
            record = SWTaskRecord(self.model_db, swtask)
        if phase_id:
            # a new task in a Done story means the story is no longer done
            self.reopen_story_for_phase(phase_id)
        return record
