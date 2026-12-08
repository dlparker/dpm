"""Export a scoped "work package" of SW stories/tasks/criteria as a single markdown file.

The package is the only thing an LLM worker sees: anything not included does not
exist for it, and it has no way to write back.  Items are split into:

- Work: tasks the LLM is asked to implement, with their acceptance criteria.
- Context: read-only background (epic, story, blockers, sibling tasks) that
  must not be implemented.

A YAML front-matter manifest records the package id and each criterion's
updated_time, so a returned report can later be checked for staleness.
"""
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from sqlmodel import Session, select

from dpm.markdown_text import shift_headings
from dpm.store.wrappers import ModelDB, TaskRecord
from dpm.store.sw_models import (CRITERIA_REQUIRED_GUARDRAILS, CriterionStatus, GuardrailType,
                                  WorkPackageLog)
from dpm.store.sw_wrappers import CriterionRecord, StoryRecord

STATUS_MARK = {
    CriterionStatus.PENDING: "[ ]",
    CriterionStatus.PASS: "[x]",
    CriterionStatus.FAIL: "[!]",
    CriterionStatus.WAIVED: "[~]",
}

DONE = "Done"


class PackageNotReady(Exception):
    """User-reportable: a work item lacks the criteria its guardrail requires."""

    def __init__(self, problems: list[str]):
        super().__init__("work package not ready:\n  " + "\n  ".join(problems))
        self.problems = problems


class PackageEmpty(Exception):
    """User-reportable: the selection produced no work tasks."""


@dataclass
class WorkPackageSpec:
    task_ids: list[int] = field(default_factory=list)
    """Tasks to implement."""
    story_ids: list[int] = field(default_factory=list)
    """Stories (phase ids): every unfinished task becomes work, story criteria are included."""
    context_task_ids: list[int] = field(default_factory=list)
    """Extra tasks to show as read-only context."""
    goal: Optional[str] = None
    out_of_scope: list[str] = field(default_factory=list)
    include_notes: bool = False
    """Notes often hold unrefined ideas, so they are excluded unless asked for."""
    force: bool = False
    """Export even if a work task lacks criteria its guardrail requires."""


@dataclass
class WorkPackage:
    package_id: str
    markdown: str
    work_task_ids: list[int]
    criterion_ids: list[int]
    warnings: list[str]
    criteria_text: dict[int, str] = field(default_factory=dict)
    exported_time: Optional[datetime] = None

    @property
    def approx_tokens(self) -> int:
        return len(self.markdown) // 4


def _criteria_lines(criteria: list[CriterionRecord]) -> list[str]:
    if not criteria:
        return ["(none defined)"]
    lines = []
    for c in criteria:
        line = f"- {STATUS_MARK[c.status]} **C{c.criterion_id}**: {c.text}"
        if c.status != CriterionStatus.PENDING:
            details = [str(d) for d in (c.status, c.method, c.evidence) if d]
            line += f"  \n  _currently {' / '.join(details)}_"
        if c.is_deferred:
            line += f"  \n  _deferred, not testable yet ({c.deferrals[-1].reason}); do not attempt or report it_"
        lines.append(line)
    return lines


DESCRIPTION_TOP_LEVEL = 4
"""Descriptions sit under ### item headings, so their headings start at ####."""


def _indent(text: Optional[str]) -> list[str]:
    if not text or not text.strip():
        return []
    return [shift_headings(text, DESCRIPTION_TOP_LEVEL).strip(), ""]


def _story_order(db: ModelDB, story_id: int, task_ids: list[int]) -> list[int]:
    order = [t.task_id for t in db.get_tasks_by_phase_id(story_id)]
    return sorted(task_ids, key=lambda tid: order.index(tid) if tid in order else len(order))


class _Builder:

    def __init__(self, db: ModelDB, domain: str, spec: WorkPackageSpec, now: datetime):
        self.db = db
        self.sw = db.sw_model_db
        self.domain = domain
        self.spec = spec
        self.now = now
        self.warnings: list[str] = []
        self.criteria: dict[int, CriterionRecord] = {}
        self.lines: list[str] = []

    def task(self, task_id: int) -> TaskRecord:
        task = self.db.get_task_by_id(task_id)
        if not task:
            raise PackageEmpty(f"no task with id {task_id} in domain '{self.domain}'")
        return task

    def story(self, phase_id: int) -> StoryRecord:
        story = self.sw.get_story_for_phase(phase_id)
        if not story:
            raise PackageEmpty(f"no story with id {phase_id} in domain '{self.domain}'")
        return story

    def guardrail(self, task_id: int) -> Optional[GuardrailType]:
        swtask = self.sw.get_swtask_for_task(task_id)
        return swtask.guardrail_type if swtask else None

    def collect(self) -> tuple[list[int], list[int]]:
        """Returns (work task ids, story ids involved), in a stable order."""
        work: list[int] = []
        for sid in self.spec.story_ids:
            self.story(sid)
            for t in self.db.get_tasks_by_phase_id(sid):
                tid = t.task_id
                assert tid is not None
                if t.status != DONE and tid not in work:
                    work.append(tid)
        for tid in self.spec.task_ids:
            task = self.task(tid)
            if task.status == DONE:
                self.warnings.append(f"task T{tid} '{task.name}' is already Done")
            if tid not in work:
                work.append(tid)
        if not work:
            raise PackageEmpty("selection contains no unfinished tasks")
        stories: list[int] = list(self.spec.story_ids)
        for tid in work:
            pid = self.task(tid).phase_id
            if pid and pid not in stories and self.sw.get_story_for_phase(pid):
                stories.append(pid)
        return work, stories

    def check_ready(self, work: list[int]):
        problems = []
        for tid in work:
            task = self.task(tid)
            gr = self.guardrail(tid)
            if self.sw.get_criteria_for_task(tid):
                continue
            msg = f"task T{tid} '{task.name}' has no acceptance criteria"
            if gr in CRITERIA_REQUIRED_GUARDRAILS:
                problems.append(f"{msg} (required for {gr} guardrail)")
            else:
                self.warnings.append(msg)
        if problems and not self.spec.force:
            raise PackageNotReady(problems)
        self.warnings.extend(problems)

    def add_criteria(self, criteria: list[CriterionRecord]) -> list[str]:
        for c in criteria:
            assert c.criterion_id is not None
            self.criteria[c.criterion_id] = c
        return _criteria_lines(criteria)

    def notes(self, notes) -> list[str]:
        if not self.spec.include_notes or not notes:
            return []
        out = ["Notes (background, may be unrefined; do not treat as requirements):", ""]
        for n in notes:
            title = f"**{n.title}**: " if n.title else ""
            out.append(f"- {title}{n.body.strip()}")
        return out + [""]

    def render_work_task(self, tid: int):
        task = self.task(tid)
        gr = self.guardrail(tid)
        self.lines += [f"### Task T{tid}: {task.name}", ""]
        meta = f"Status: {task.status}"
        if gr:
            meta += f" · Guardrail: {gr}"
        self.lines += [meta, ""]
        self.lines += _indent(task.description)
        self.lines += self.notes(self.db.get_notes_for_task(task))
        blockers = task.get_blockers(only_not_done=False)
        if blockers:
            self.lines += ["Depends on: " + ", ".join(
                f"T{b.task_id} '{b.name}' ({b.status})" for b in blockers), ""]
        self.lines += ["Acceptance criteria:", ""]
        self.lines += self.add_criteria(self.sw.get_criteria_for_task(tid))
        self.lines.append("")

    def render_story_context(self, sid: int, work: list[int]):
        story = self.story(sid)
        self.lines += [f"### Story S{sid}: {story.name}", ""]
        self.lines += [f"Status: {story.status} · Guardrail: {story.guardrail_type}", ""]
        self.lines += _indent(story.description)
        self.lines += self.notes(self.db.get_notes_for_phase(story))
        self.lines += ["Story acceptance criteria (verified at story level; your work "
                       "should not break them):", ""]
        self.lines += self.add_criteria(story.criteria)
        self.lines.append("")
        others = [t for t in self.db.get_tasks_by_phase_id(sid) if t.task_id not in work]
        if others:
            self.lines += ["Other tasks in this story (not part of this package):", ""]
            self.lines += [f"- T{t.task_id} ({t.status}): {t.name}" for t in others]
            self.lines.append("")

    def render_epics(self, stories: list[int]):
        seen = set()
        for sid in stories:
            pid = self.story(sid).project_id
            epic = self.sw.get_epic_for_project(pid)
            if not epic or epic.epic_id in seen:
                continue
            seen.add(epic.epic_id)
            project = epic.project
            self.lines += [f"### Epic E{pid}: {project.name}", "",
                           f"Guardrail: {epic.guardrail_type}", ""]
            self.lines += _indent(project.description)
            self.lines += self.notes(self.db.get_notes_for_project(project))

    def render_context_tasks(self, work: list[int]):
        ids = [tid for tid in self.spec.context_task_ids if tid not in work]
        for tid in work:
            for b in self.task(tid).get_blockers(only_not_done=False):
                if b.task_id not in ids and b.task_id not in work:
                    ids.append(b.task_id)
        for tid in ids:
            task = self.task(tid)
            self.lines += [f"### Task T{tid}: {task.name} ({task.status})", ""]
            self.lines += _indent(task.description)
            crit = self.sw.get_criteria_for_task(tid)
            if crit:
                self.lines += ["Its criteria:", ""] + self.add_criteria(crit) + [""]

    def build(self) -> WorkPackage:
        work, stories = self.collect()
        self.check_ready(work)
        package_id = f"WP-{self.domain}-{self.now.strftime('%Y%m%d-%H%M%S')}"

        body: list[str] = []
        self.lines = body
        if self.spec.goal:
            body += ["## Goal", "", self.spec.goal.strip(), ""]
        body += ["## Work (implement this)", ""]
        # group work tasks by story order so related tasks read together
        for sid in stories:
            in_story = [t for t in work if self.task(t).phase_id == sid]
            for tid in _story_order(self.db, sid, in_story):
                self.render_work_task(tid)
        for tid in work:
            if self.task(tid).phase_id not in stories:
                self.render_work_task(tid)

        body += ["## Context (read only, do not implement)", ""]
        self.render_epics(stories)
        for sid in stories:
            self.render_story_context(sid, work)
        self.render_context_tasks(work)

        body += ["## Out of scope", ""]
        if self.spec.out_of_scope:
            body += [f"- {item}" for item in self.spec.out_of_scope]
        body += ["- Anything not listed under Work, including the other tasks named above.", ""]

        body += ["## Instructions", "",
                 "- Implement only the Work tasks. Use Context to understand intent, not as a to-do list.",
                 "- Do not invent requirements. If a criterion is ambiguous or seems wrong, "
                 "say so under Questions instead of guessing.",
                 "- Acceptance criteria are fixed; do not reword them.",
                 "- Criteria marked _deferred_ are still required but can't be checked yet "
                 "(they wait on later work). Do not attempt or report them.",
                 "- Legend: [ ] pending, [x] pass, [!] fail, [~] waived.",
                 "",
                 "## Report format", "",
                 "Finish with a report in exactly this form, one block per Work criterion "
                 "(omit story criteria unless you checked them):",
                 "",
                 "```",
                 f"# Report {package_id}",
                 "## C<id>",
                 "status: pass | fail",
                 "method: test | manual | llm_review | inspection",
                 "evidence: <test name, file:line, or what you checked>",
                 "",
                 "## Questions",
                 "- <anything ambiguous, or 'none'>",
                 "```",
                 ""]

        front = ["---",
                 f"package_id: {package_id}",
                 f"domain: {self.domain}",
                 f"exported: {self.now.isoformat(timespec='seconds')}",
                 f"work_tasks: [{', '.join(str(t) for t in work)}]",
                 f"stories: [{', '.join(str(s) for s in stories)}]",
                 "criteria:" if self.criteria else "criteria: {}"]
        for cid in sorted(self.criteria):
            c = self.criteria[cid]
            stamp = (c.updated_time or c.created_time)
            front.append(f"  {cid}: {stamp.isoformat(timespec='seconds') if stamp else 'null'}")
        front += ["---", "", f"# Work package {package_id}", ""]
        return WorkPackage(package_id=package_id,
                           markdown="\n".join(front + body),
                           work_task_ids=work,
                           criterion_ids=sorted(self.criteria),
                           warnings=self.warnings,
                           criteria_text={cid: c.text for cid, c in self.criteria.items()},
                           exported_time=self.now)


def build_work_package(db: ModelDB, domain: str, spec: WorkPackageSpec,
                       now: Optional[datetime] = None) -> WorkPackage:
    """Build a markdown work package. Raises PackageEmpty or PackageNotReady
    (both user-reportable) when the selection can't be exported."""
    return _Builder(db, domain, spec, now or datetime.now()).build()


def get_package_log(db: ModelDB, package_id: str) -> Optional[WorkPackageLog]:
    with Session(db.engine) as session:
        return session.exec(select(WorkPackageLog).where(
            WorkPackageLog.package_id == package_id)).first()


def recent_package_logs(db: ModelDB, limit: int = 20) -> list[WorkPackageLog]:
    with Session(db.engine) as session:
        return list(session.exec(select(WorkPackageLog).order_by(
            WorkPackageLog.exported_time.desc()).limit(limit)).all())  # type: ignore


def export_work_package(db: ModelDB, domain: str, spec: WorkPackageSpec,
                        now: Optional[datetime] = None) -> WorkPackage:
    """Build a package and record it, so a returned report can be checked against
    what the model saw. Package ids are unique per domain database."""
    now = (now or datetime.now()).replace(microsecond=0)
    while True:
        package = build_work_package(db, domain, spec, now=now)
        if get_package_log(db, package.package_id) is None:
            break
        now += timedelta(seconds=1)
    with Session(db.engine) as session:
        session.add(WorkPackageLog(package_id=package.package_id,
                                   exported_time=now,
                                   work_task_ids=json.dumps(package.work_task_ids),
                                   criteria_snapshot=json.dumps(package.criteria_text),
                                   markdown=package.markdown))
        session.commit()
    return package
