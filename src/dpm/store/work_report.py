"""Import a report returned by an LLM worker for a work package.

Three steps, so nothing the model says is written without a human decision:

1. parse_report(text): tolerant parse of the report format requested in the
   package (local models drift on formatting).
2. review_report(db, parsed): match each proposed result to its criterion and
   flag anything that should not be accepted blindly.
3. apply_decisions(db, decisions, ...): record only the results the reviewer
   accepted, as verified_by "llm:<model> (accepted by <reviewer>)".
"""
import json
import re
from dataclasses import dataclass, field
from typing import Optional

from sqlmodel import Session, select

from dpm.store.wrappers import ModelDB
from dpm.store.sw_models import CriterionStatus, VerifyMethod, WorkReportLog
from dpm.store.sw_wrappers import CriterionRecord
from dpm.store.work_package import get_package_log

PACKAGE_ID_RE = re.compile(r"\bWP-[\w.-]+?-\d{8}-\d{6}\b")
HEADING_RE = re.compile(r"^\s*#{1,6}\s+(.*?)\s*$")
CRITERION_HEADING_RE = re.compile(r"^\**\s*C(\d+)\b")
FIELD_RE = re.compile(r"^\s*(?:[-*]\s*)?\**(status|method|evidence)\**\s*:\s*\**\s*(.*?)\s*$",
                      re.IGNORECASE)

STATUS_WORDS = {
    "pass": CriterionStatus.PASS, "passed": CriterionStatus.PASS, "passes": CriterionStatus.PASS,
    "fail": CriterionStatus.FAIL, "failed": CriterionStatus.FAIL, "fails": CriterionStatus.FAIL,
    "waived": CriterionStatus.WAIVED, "waive": CriterionStatus.WAIVED,
}
APPLICABLE = (CriterionStatus.PASS, CriterionStatus.FAIL, CriterionStatus.WAIVED)


class ReportApplyError(Exception):
    """User-reportable: the accepted decisions can't be applied as given."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def _status(word: str) -> Optional[CriterionStatus]:
    return STATUS_WORDS.get(word.strip().strip("*`_ .").lower())


def _method(word: str) -> Optional[VerifyMethod]:
    key = re.sub(r"[\s-]+", "_", word.strip().strip("*`_ .").lower())
    for m in VerifyMethod:
        if m.value == key:
            return m
    return None


@dataclass
class ReportEntry:
    criterion_id: int
    status_text: str = ""
    method_text: str = ""
    evidence: str = ""

    @property
    def status(self) -> Optional[CriterionStatus]:
        return _status(self.status_text)

    @property
    def method(self) -> Optional[VerifyMethod]:
        return _method(self.method_text) if self.method_text else None


@dataclass
class ParsedReport:
    text: str
    package_id: Optional[str]
    entries: list[ReportEntry]
    questions: list[str]
    problems: list[str]


def parse_report(text: str) -> ParsedReport:
    """Parse the report format requested in a work package. Never raises on
    malformed input; problems are collected for display instead."""
    lines = [ln for ln in text.splitlines() if not ln.strip().startswith("```")]
    package_id = None
    for ln in lines:
        m = HEADING_RE.match(ln)
        if m and m.group(1).lower().startswith("report"):
            found = PACKAGE_ID_RE.search(m.group(1))
            if found:
                package_id = found.group(0)
                break
    if package_id is None:
        found = PACKAGE_ID_RE.search(text)
        package_id = found.group(0) if found else None

    entries: dict[int, ReportEntry] = {}
    questions: list[str] = []
    problems: list[str] = []
    current: Optional[ReportEntry] = None
    in_questions = False
    last_field = None
    for ln in lines:
        heading = HEADING_RE.match(ln)
        if heading:
            title = heading.group(1)
            cm = CRITERION_HEADING_RE.match(title)
            in_questions = title.strip("* ").lower().startswith("question")
            last_field = None
            if cm:
                cid = int(cm.group(1))
                if cid in entries:
                    problems.append(f"C{cid} reported more than once; using the last one")
                current = ReportEntry(criterion_id=cid)
                entries[cid] = current
            else:
                current = None
            continue
        if in_questions:
            item = ln.strip().lstrip("-*").strip()
            if item and item.lower().rstrip(".") not in ("none", "n/a", "<anything ambiguous, or 'none'>"):
                questions.append(item)
            continue
        if current is None:
            continue
        fm = FIELD_RE.match(ln)
        if fm:
            key, value = fm.group(1).lower(), fm.group(2)
            last_field = key
            if key == "status":
                current.status_text = value
            elif key == "method":
                current.method_text = value
            else:
                current.evidence = value
        elif last_field == "evidence" and ln.strip():
            current.evidence = f"{current.evidence}\n{ln.strip()}".strip()

    for e in entries.values():
        if not e.status_text:
            problems.append(f"C{e.criterion_id}: no status given")
        elif e.status is None:
            problems.append(f"C{e.criterion_id}: unrecognized status '{e.status_text}'")
        if e.method_text and e.method is None:
            problems.append(f"C{e.criterion_id}: unrecognized method '{e.method_text}'")
    if not entries:
        problems.append("no criterion results found (expected headings like '## C12')")
    if package_id is None:
        problems.append("no package id found; cannot check results against the exported package")
    return ParsedReport(text=text, package_id=package_id,
                        entries=sorted(entries.values(), key=lambda e: e.criterion_id),
                        questions=questions, problems=problems)


@dataclass
class ReviewItem:
    entry: ReportEntry
    criterion: Optional[CriterionRecord]
    owner_label: str = ""
    errors: list[str] = field(default_factory=list)
    """Reasons the result cannot be applied as proposed."""
    warnings: list[str] = field(default_factory=list)
    """Reasons a human should look before accepting; such items start unchecked."""

    @property
    def criterion_id(self) -> int:
        return self.entry.criterion_id

    @property
    def default_accept(self) -> bool:
        return not self.errors and not self.warnings


@dataclass
class Review:
    report: ParsedReport
    items: list[ReviewItem]
    package_found: bool
    not_reported: list[CriterionRecord]
    """Criteria of the package's work tasks the report did not mention."""

    @property
    def package_id(self) -> Optional[str]:
        return self.report.package_id


def _owner_label(db: ModelDB, c: CriterionRecord) -> str:
    if c.task_id is not None:
        task = db.get_task_by_id(c.task_id)
        return f"T{c.task_id} {task.name}" if task else f"T{c.task_id}"
    if c.phase_id is not None:
        phase = db.get_phase_by_id(c.phase_id)
        return f"S{c.phase_id} {phase.name}" if phase else f"S{c.phase_id}"
    return f"project {c.project_id}"


def review_report(db: ModelDB, report: ParsedReport) -> Review:
    sw = db.sw_model_db
    log = get_package_log(db, report.package_id) if report.package_id else None
    snapshot: dict[int, str] = {}
    work_tasks: list[int] = []
    if log:
        snapshot = {int(k): v for k, v in json.loads(log.criteria_snapshot).items()}
        work_tasks = json.loads(log.work_task_ids)
    elif report.package_id:
        report.problems.append(f"package {report.package_id} was not exported from this domain")

    items = []
    for entry in report.entries:
        c = sw.get_criterion_by_id(entry.criterion_id)
        item = ReviewItem(entry=entry, criterion=c)
        items.append(item)
        if c is None:
            item.errors.append("no such criterion (deleted, or a made-up id)")
            continue
        item.owner_label = _owner_label(db, c)
        if entry.status is None:
            item.errors.append("status missing or not pass/fail/waived")
        elif entry.status == CriterionStatus.WAIVED and not entry.evidence:
            item.errors.append("waived without a reason")
        if entry.method_text and entry.method is None:
            item.warnings.append(f"unrecognized method '{entry.method_text}'")
        if not entry.evidence and entry.status != CriterionStatus.WAIVED:
            item.warnings.append("no evidence given")
        if log:
            if entry.criterion_id not in snapshot:
                item.warnings.append("not part of this package")
            elif snapshot[entry.criterion_id] != c.text:
                item.warnings.append("criterion was reworded after export; "
                                     "the model checked the old wording")
        if c.status != CriterionStatus.PENDING and c.verified_by \
                and not c.verified_by.startswith("llm:"):
            item.warnings.append(f"would replace {c.status} recorded by {c.verified_by}")

    reported = {e.criterion_id for e in report.entries}
    not_reported = []
    for tid in work_tasks:
        for c in sw.get_criteria_for_task(tid):
            if c.criterion_id not in reported:
                not_reported.append(c)
    return Review(report=report, items=items, package_found=log is not None,
                  not_reported=not_reported)


@dataclass
class Decision:
    criterion_id: int
    status: CriterionStatus
    method: Optional[VerifyMethod]
    evidence: str


def apply_decisions(db: ModelDB, decisions: list[Decision], model: str, reviewer: str,
                    report: Optional[ParsedReport] = None) -> list[CriterionRecord]:
    """Record accepted results. Everything is validated first, so a bad decision
    applies nothing. Logs the report with the ids that were applied."""
    sw = db.sw_model_db
    model = model.strip() or "unknown"
    problems = []
    targets = []
    for d in decisions:
        c = sw.get_criterion_by_id(d.criterion_id)
        if c is None:
            problems.append(f"C{d.criterion_id} does not exist")
        elif d.status not in APPLICABLE:
            problems.append(f"C{d.criterion_id}: status must be pass, fail or waived")
        elif d.status == CriterionStatus.WAIVED and not d.evidence.strip():
            problems.append(f"C{d.criterion_id}: waiving requires a reason in evidence")
        else:
            targets.append((c, d))
    if problems:
        raise ReportApplyError(problems)
    verified_by = f"llm:{model} (accepted by {reviewer})"
    applied = [c.verify(d.status, method=d.method, evidence=d.evidence.strip() or None,
                        verified_by=verified_by)
               for c, d in targets]
    if report is not None:
        with Session(db.engine) as session:
            session.add(WorkReportLog(package_id=report.package_id, model=model,
                                      applied_criteria=json.dumps([d.criterion_id for d in decisions]),
                                      markdown=report.text))
            session.commit()
    return applied


def recent_report_logs(db: ModelDB, limit: int = 20) -> list[WorkReportLog]:
    with Session(db.engine) as session:
        return list(session.exec(select(WorkReportLog).order_by(
            WorkReportLog.imported_time.desc()).limit(limit)).all())  # type: ignore


def last_model_name(db: ModelDB) -> str:
    logs = recent_report_logs(db, limit=1)
    return logs[0].model if logs else ""
