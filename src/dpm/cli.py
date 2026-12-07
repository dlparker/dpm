"""Command line access to DPM for LLM workflows.

    dpm tree [-d DOMAIN] [--all]
    dpm export [-d DOMAIN] --story ID | --task ID [...] [-o FILE]
    dpm review REPORT.md [--model NAME] [--apply] [--accept IDS]

The config file comes from --config or $DPM_CONFIG.  If --domain is omitted and
the config has exactly one software-mode domain, that domain is used.
"""
import argparse
import os
import sys
from pathlib import Path
from typing import Optional

from dpm.store.domains import DomainCatalog, DomainMode, PMDBDomain
from dpm.store.sw_models import CRITERIA_REQUIRED_GUARDRAILS
from dpm.store.work_package import (PackageEmpty, PackageNotReady, WorkPackageSpec,
                                    export_work_package)
from dpm.store.work_report import (Decision, Review, ReportApplyError, apply_decisions,
                                   last_model_name, parse_report, review_report)

CLI_REVIEWER = "human:cli"


class UsageError(Exception):
    """User-reportable problem with arguments or config."""


def resolve_domain(config: Optional[Path], domain: Optional[str]) -> PMDBDomain:
    if config is None:
        env = os.environ.get("DPM_CONFIG")
        if not env:
            raise UsageError("no config: pass --config or set DPM_CONFIG")
        config = Path(env)
    if not config.exists():
        raise UsageError(f"config file {config} not found")
    catalog = DomainCatalog.from_json_config(config.resolve())
    if domain:
        if domain not in catalog.pmdb_domains:
            raise UsageError(f"no domain '{domain}'; have: {', '.join(catalog.pmdb_domains)}")
        found = catalog.pmdb_domains[domain]
    else:
        sw = [d for d in catalog.pmdb_domains.values() if d.domain_mode == DomainMode.SOFTWARE]
        if len(sw) != 1:
            raise UsageError("pass --domain; software domains are: "
                             + (", ".join(d.name for d in sw) or "(none)"))
        found = sw[0]
    if found.domain_mode != DomainMode.SOFTWARE:
        raise UsageError(f"domain '{found.name}' is not a software-mode domain")
    return found


def _ac(criteria, guardrail) -> str:
    if criteria:
        done = sum(1 for c in criteria if c.is_satisfied)
        return f"AC {done}/{len(criteria)}"
    return "no AC" if guardrail in CRITERIA_REQUIRED_GUARDRAILS else ""


def cmd_tree(domain: PMDBDomain, show_all: bool, out) -> None:
    db = domain.db
    sw = db.sw_model_db
    for epic in sw.get_epics():
        print(f"E{epic.project_id} {epic.name} [{epic.guardrail_type}]", file=out)
        for story in sw.get_stories(epic):
            if story.status == "Done" and not show_all:
                continue
            ac = _ac(story.criteria, story.guardrail_type)
            print(f"  S{story.phase_id} {story.name} ({story.status}) {ac}".rstrip(), file=out)
            for t in sw.get_swtasks(story=story):
                if t.status == "Done" and not show_all:
                    continue
                ac = _ac(t.criteria, t.guardrail_type)
                print(f"    T{t.task_id} {t.name} ({t.status}) {ac}".rstrip(), file=out)
        for t in sw.get_swtasks(epic=epic):
            if t.phase_id is None and (show_all or t.status != "Done"):
                ac = _ac(t.criteria, t.guardrail_type)
                print(f"  T{t.task_id} {t.name} ({t.status}) {ac}  (no story)".rstrip(), file=out)


def print_review(review: Review, accepted: set[int], out) -> None:
    pkg = review.package_id or "(unknown package)"
    found = "" if review.package_found else "  [not found in this domain]"
    print(f"Report for {pkg}{found}", file=out)
    for p in review.report.problems:
        print(f"  problem: {p}", file=out)
    for item in review.items:
        e = item.entry
        mark = "ERROR " if item.errors else ("accept" if item.criterion_id in accepted else "skip  ")
        proposal = e.status_text or "?"
        if e.method_text:
            proposal += f" / {e.method_text}"
        print(f"[{mark}] C{item.criterion_id} {item.owner_label}: {proposal}", file=out)
        if item.criterion:
            print(f"         {item.criterion.text}", file=out)
        if e.evidence:
            print("         evidence: " + e.evidence.replace("\n", "\n                   "), file=out)
        for msg in item.errors:
            print(f"         ✗ {msg}", file=out)
        for msg in item.warnings:
            print(f"         ! {msg}", file=out)
    for c in review.not_reported:
        print(f"[ n/a  ] C{c.criterion_id}: not reported: {c.text}", file=out)
    if review.report.questions:
        print("Questions from the model:", file=out)
        for q in review.report.questions:
            print(f"  - {q}", file=out)


def cmd_review(domain: PMDBDomain, path: Path, model: Optional[str], apply: bool,
               force_ids: list[int], out, err) -> int:
    if not path.exists():
        raise UsageError(f"report file {path} not found")
    db = domain.db
    review = review_report(db, parse_report(path.read_text()))
    by_id = {i.criterion_id: i for i in review.items}
    for cid in force_ids:
        if cid not in by_id:
            raise UsageError(f"--accept C{cid}: not in the report")
        if by_id[cid].errors:
            raise UsageError(f"--accept C{cid}: cannot apply ({'; '.join(by_id[cid].errors)})")
    accepted = {i.criterion_id for i in review.items if i.default_accept} | set(force_ids)
    print_review(review, accepted, out)
    if not apply:
        print(f"{len(accepted)} result(s) would be applied; rerun with --apply "
              f"(use --accept IDS to include flagged ones)", file=err)
        return 0
    model_name = model or last_model_name(db)
    if not model_name:
        raise UsageError("pass --model to say which model produced the report")
    decisions = []
    for item in review.items:
        if item.criterion_id in accepted:
            e = item.entry
            assert e.status is not None
            decisions.append(Decision(item.criterion_id, e.status, e.method, e.evidence))
    applied = apply_decisions(db, decisions, model_name, CLI_REVIEWER, review.report)
    print(f"applied {len(applied)} result(s) as llm:{model_name}", file=err)
    return 0


def _ids(values: list[str]) -> list[int]:
    """Accept 12, T12, S12 and comma lists."""
    out = []
    for v in values:
        for part in v.split(","):
            part = part.strip().lstrip("TtSsEeCc")
            if not part.isdigit():
                raise UsageError(f"bad id '{v}'")
            out.append(int(part))
    return out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dpm", description="DPM command line")
    parser.add_argument("-c", "--config", type=Path, help="config file (default: $DPM_CONFIG)")
    parser.add_argument("-d", "--domain", help="domain name (default: the only software domain)")
    sub = parser.add_subparsers(dest="command", required=True)

    tree = sub.add_parser("tree", help="list epics, stories and tasks with ids")
    tree.add_argument("--all", action="store_true", help="include Done stories and tasks")

    exp = sub.add_parser("export", help="export a markdown work package for an LLM")
    exp.add_argument("-s", "--story", action="append", default=[],
                     help="story id; its unfinished tasks become work (repeatable)")
    exp.add_argument("-t", "--task", action="append", default=[],
                     help="task id to implement (repeatable, comma lists ok)")
    exp.add_argument("-x", "--context", action="append", default=[],
                     help="extra task id to include as read-only context")
    exp.add_argument("-g", "--goal", help="one-paragraph goal for this package")
    exp.add_argument("--out-of-scope", action="append", default=[], metavar="TEXT",
                     help="explicit exclusion (repeatable)")
    exp.add_argument("--notes", action="store_true", help="include notes (excluded by default)")
    exp.add_argument("--force", action="store_true",
                     help="export even if required criteria are missing")
    exp.add_argument("-o", "--output", type=Path, help="write to file instead of stdout")

    rev = sub.add_parser("review", help="review (and optionally apply) a report from an LLM")
    rev.add_argument("report", type=Path, help="report markdown file")
    rev.add_argument("-m", "--model", help="model that wrote the report (default: last used)")
    rev.add_argument("--apply", action="store_true", help="record the accepted results")
    rev.add_argument("--accept", action="append", default=[], metavar="IDS",
                     help="also accept these flagged criterion ids (e.g. C12,C14)")
    return parser


def run(argv: Optional[list[str]] = None, out=sys.stdout, err=sys.stderr) -> int:
    args = build_parser().parse_args(argv)
    try:
        domain = resolve_domain(args.config, args.domain)
        if args.command == "tree":
            cmd_tree(domain, args.all, out)
            return 0
        if args.command == "review":
            return cmd_review(domain, args.report, args.model, args.apply,
                              _ids(args.accept), out, err)
        spec = WorkPackageSpec(task_ids=_ids(args.task),
                               story_ids=_ids(args.story),
                               context_task_ids=_ids(args.context),
                               goal=args.goal,
                               out_of_scope=args.out_of_scope,
                               include_notes=args.notes,
                               force=args.force)
        if not spec.task_ids and not spec.story_ids:
            raise UsageError("export needs at least one --story or --task")
        package = export_work_package(domain.db, domain.name, spec)
    except (UsageError, PackageEmpty, ReportApplyError) as e:
        print(f"dpm: {e}", file=err)
        return 2
    except PackageNotReady as e:
        print(f"dpm: {e}\n(add criteria, or use --force)", file=err)
        return 3
    for w in package.warnings:
        print(f"warning: {w}", file=err)
    if args.output:
        args.output.write_text(package.markdown + "\n")
        dest = str(args.output)
    else:
        print(package.markdown, file=out)
        dest = "stdout"
    print(f"{package.package_id}: {len(package.work_task_ids)} task(s), "
          f"{len(package.criterion_ids)} criteria, ~{package.approx_tokens} tokens -> {dest}",
          file=err)
    return 0


def main():
    sys.exit(run())


if __name__ == "__main__":
    main()
