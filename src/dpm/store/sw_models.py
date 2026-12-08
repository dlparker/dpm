from datetime import datetime
from pydantic import NaiveDatetime  # naive local times; SQLModel>=0.0.47 otherwise requires tz-aware
from enum import StrEnum, auto
from typing import Optional, TYPE_CHECKING
from sqlmodel import SQLModel, Field, Relationship
if TYPE_CHECKING:
    from dpm.store.models import Project, Phase, Task

class GuardrailType(StrEnum):
    PRODUCTION = auto()
    MVP = auto()
    PROTOTYPE = auto()
    POC = auto()
    STUDY = auto()
    RESEARCH = auto()

class Vision(SQLModel, table=True):
    __table_args__ = {'sqlite_autoincrement': True}
    id: Optional[int] = Field(default=None, primary_key=True)

    project_id: int = Field(foreign_key="project.id", unique=True, nullable=False)
    project: "Project" = Relationship(back_populates="vision")

class Subsystem(SQLModel, table=True):
    __table_args__ = {'sqlite_autoincrement': True}
    id: Optional[int] = Field(default=None, primary_key=True)

    project_id: int = Field(foreign_key="project.id", unique=True, nullable=False)
    project: "Project" = Relationship(back_populates="subsystem")
    
class Deliverable(SQLModel, table=True):
    __table_args__ = {'sqlite_autoincrement': True}
    id: Optional[int] = Field(default=None, primary_key=True)

    project_id: int = Field(foreign_key="project.id", unique=True, nullable=False)
    project: "Project" = Relationship(back_populates="deliverable")
    
class Epic(SQLModel, table=True):
    __table_args__ = {'sqlite_autoincrement': True}
    id: Optional[int] = Field(default=None, primary_key=True)
    project_id: int = Field(foreign_key="project.id", unique=True, nullable=False)
    guardrail_type: GuardrailType =  Field(default=GuardrailType.PRODUCTION)

    project: "Project" = Relationship(back_populates="epic")

class Story(SQLModel, table=True):
    __table_args__ = {'sqlite_autoincrement': True}
    id: Optional[int] = Field(default=None, primary_key=True)
    phase_id: int = Field(foreign_key="phase.id", unique=True, nullable=False)
    guardrail_type: GuardrailType =  Field(default=GuardrailType.PRODUCTION)
    status: str = Field(default="ToDo")  # same values as Task.status; see SWModelDB.migrate

    phase: "Phase" = Relationship(back_populates="story")


class SWTask(SQLModel, table=True):
    __table_args__ = {'sqlite_autoincrement': True}
    id: Optional[int] = Field(default=None, primary_key=True)
    task_id: int = Field(foreign_key="task.id", unique=True, nullable=False)
    guardrail_type: GuardrailType =  Field(default=GuardrailType.PRODUCTION)

    task: "Task" = Relationship(back_populates="sw_task")
    



# Guardrail levels at which a task or story cannot be completed without
# at least one acceptance criterion.
CRITERIA_REQUIRED_GUARDRAILS = (GuardrailType.PRODUCTION, GuardrailType.MVP)


class CriterionStatus(StrEnum):
    PENDING = auto()
    PASS = auto()
    FAIL = auto()
    WAIVED = auto()


class VerifyMethod(StrEnum):
    TEST = auto()         # automated test, evidence is the test id
    MANUAL = auto()       # a human exercised the behavior
    LLM_REVIEW = auto()   # a separate model/context judged the result
    INSPECTION = auto()   # code or document read-through


class Criterion(SQLModel, table=True):
    """An acceptance criterion: a precise pass/fail statement of what must be
    true for the owning item to be done. Exactly one of task_id, phase_id,
    project_id is set."""
    __table_args__ = {'sqlite_autoincrement': True}
    id: Optional[int] = Field(default=None, primary_key=True)
    text: str
    position: float = Field(default=1.0)
    status: CriterionStatus = Field(default=CriterionStatus.PENDING)
    method: Optional[VerifyMethod] = None
    evidence: Optional[str] = None
    verified_by: Optional[str] = None
    verified_time: Optional[NaiveDatetime] = None
    created_time: Optional[NaiveDatetime] = Field(default_factory=datetime.now)
    updated_time: Optional[NaiveDatetime] = Field(default_factory=datetime.now)

    task_id: Optional[int] = Field(default=None, foreign_key="task.id", index=True)
    phase_id: Optional[int] = Field(default=None, foreign_key="phase.id", index=True)
    project_id: Optional[int] = Field(default=None, foreign_key="project.id", index=True)


class CriterionDeferral(SQLModel, table=True):
    """One hop of a deferred criterion: it was still true that the item had to
    satisfy it, but it could not be checked yet, so it moved to another owner
    (up to the parent, or sideways to another story). Owners are recorded as
    kind ('task', 'phase', 'project') plus id, with the owner's name at the time
    so the history reads correctly even after the source is deleted."""
    id: Optional[int] = Field(default=None, primary_key=True)
    criterion_id: int = Field(foreign_key="criterion.id", index=True)
    from_kind: str
    from_id: int
    from_name: str
    to_kind: str
    to_id: int
    to_name: str
    reason: str
    deferred_by: Optional[str] = None
    deferred_time: NaiveDatetime = Field(default_factory=datetime.now)


class WorkPackageLog(SQLModel, table=True):
    """A work package exported for an LLM worker, kept so a returned report can be
    checked against what the model actually saw."""
    id: Optional[int] = Field(default=None, primary_key=True)
    package_id: str = Field(index=True, unique=True)
    exported_time: NaiveDatetime
    work_task_ids: str          # JSON list of task ids
    criteria_snapshot: str      # JSON {criterion_id: text} at export time
    markdown: str


class WorkReportLog(SQLModel, table=True):
    """A report returned by an LLM worker and imported through review."""
    id: Optional[int] = Field(default=None, primary_key=True)
    package_id: Optional[str] = Field(default=None, index=True)
    model: str
    imported_time: NaiveDatetime = Field(default_factory=datetime.now)
    applied_criteria: str       # JSON list of criterion ids whose results were accepted
    markdown: str
