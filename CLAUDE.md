# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

DPM (Dependency-aware Project Management) is a research project for a voice-controlled UI for project management. It provides hierarchical task management with dependency tracking (blockers), multi-domain support, and a kanban board interface.

## Commands

```bash
# Run all tests (includes coverage)
pytest tests

# Run a single test file
pytest tests/test_models.py

# Run a single test
pytest tests/test_models.py::test_task_crud_1

# Run with debugger on failure
pytest tests --pdb

# Type checking
pyright src/

# Run standalone server
uvicorn dpm.fastapi.server:app

# CLI (config from -c or $DPM_CONFIG; -d DOMAIN if more than one software domain)
dpm tree [--all]                              # epics > stories > tasks with ids and AC counts
dpm export -s S12 | -t T41,T42 [-x T38] [-g GOAL] [--out-of-scope TEXT] [--notes] [--force] [-o FILE]
dpm review REPORT.md [--apply] [-m MODEL] [--accept C12,C14]
dpm describe E5 notes.org [--drop-title]     # set a description from org (via pandoc) or .md; '-' = stdin
dpm describe T41 [--to org]                   # print a description (as markdown, or converted to org)
```

Package management uses **uv**. Build system is **hatchling**.

## Architecture

### Dual-mode FastAPI structure (important)

The FastAPI components are split into `dpm/` and `standalone/` under `src/dpm/fastapi/`. This is intentional — the `dpm/` routers (API + UI) are designed to be embedded as a component in a larger FastAPI application alongside other components. The `standalone/` routers provide the home page and base templates only needed when DPM runs as its own server. `DPMServer` in `server.py` wires both together for standalone use.

NOTE!: no elements that are required in the `dpm/` or `sw/` subtrees of the fastapi source should rely on any element in the `standalone/` subtree since the later is not used when the dpm components are embedded in the external code. Pay attention to this as you have made this error before.

The `ServerOps` protocol in `ops.py` defines the interface that routers expect from their host server (currently just `templates: Jinja2Blocks`). This allows the dpm routers to work with any server that satisfies the protocol.

### Store layer: Models → Wrappers → Domains

Three tiers in `src/dpm/store/`:

1. **`models.py`** — SQLModel definitions: `Project`, `Phase`, `Task`, `Blocker`. SQLite with `PRAGMA foreign_keys=ON`. All names have a `name_lower` field for case-insensitive uniqueness.

2. **`wrappers.py`** — Business logic wrappers: `ProjectRecord`, `PhaseRecord`, `TaskRecord`, `ModelDB`. Wrappers hold a reference to `ModelDB` and their underlying model. `ModelDB` is the main CRUD interface — it manages the SQLAlchemy engine/session and provides all query methods. Phases use a linked-list ordering pattern (`follows`/`follower`).

3. **`domains.py`** — Multi-domain management: `DomainCatalog` loads a JSON config pointing to multiple independent SQLite databases (one `ModelDB` per domain). `DPMManager` sits on top, tracking "last accessed" domain/project/phase/task and persisting this state to `.dpm_state.json`.

### Software taxonomy overlay

`sw_models.py` and `sw_wrappers.py` define an overlay that maps software engineering terminology onto the generic model:

- Vision → Project, Subsystem → Project (hierarchical), Deliverable → Project
- Epic → Project (with `GuardrailType`), Story → Phase, SWTask → Task
- `GuardrailType` enum: PRODUCTION, MVP, PROTOTYPE, POC, STUDY, RESEARCH
- `DomainMode.SOFTWARE` activates this overlay for a domain
- `SWModelDB` wraps `ModelDB` and adds the SW-specific creation methods
- `SWModelDB.migrate()` runs on every `ModelDB.open()`; put schema/data fixes for existing databases there (new tables need nothing, `create_all` adds them)

### Acceptance criteria and story status

- `Criterion` (in `sw_models.py`) belongs to exactly one task, story (phase) or project, and has status pending/pass/fail/waived plus method, evidence and `verified_by`. Waived requires evidence.
- Completion gate: moving a task or story to Done raises `CriteriaUnmet` (user-reportable; the UI and API turn it into a message or a 409) unless all its criteria pass or are waived. PRODUCTION and MVP guardrails (`CRITERIA_REQUIRED_GUARDRAILS`) also require at least one criterion. A story also needs all its tasks Done.
- Reopen rules: changing a criterion of a Done item, or adding an unfinished task to a Done story, sets it back to `Doing`. Editing criterion text clears its verification.
- `Story.status` is a real column, using the same values as `Task.status` (`ToDo`, `Doing`, `Done`).
- Deferral: a pending or failed criterion that must hold but can't be checked yet can be deferred (reason required) up to its owner's parent (task → story, or its project if it has no story; story → epic; project → parent project), or moved from one story to another. It stays open there, so the new owner can't be Done until it is resolved. Each hop is a `CriterionDeferral` row (`criterion.deferrals`, `is_deferred`); a refusal raises user-reportable `DeferralRefused`. Exports mark deferred criteria "do not attempt", and report review flags results for them. Epic and higher pages show their criteria read-only (`sw_project_criteria.html`).
- `verified_by` conventions: `human:ui`, and `llm:<model> (accepted by human:ui|human:cli)` for imported LLM results.

### Descriptions are markdown (`src/dpm/markdown_text.py`)

Project, phase and task descriptions are stored as GitHub-flavored markdown. They're usually written in org mode and converted with pandoc (`dpm describe`); the org source is not stored. Templates use `|markdown` for full rendering (headings shifted so the shallowest is `<h3>`, raw HTML escaped, unsafe links refused) and `|md_summary` for one-line previews in lists. Every DPM router installs these filters on the host's template environment (`fastapi/filters.py`), so embedding apps need no setup. Styles for rendered descriptions live in `dpm/templates/_markdown_styles.html`, included by `pm_sb_base.html`. Markdown exports (work packages, criteria `prompt.md`) shift description headings below their own section headings with `shift_headings()`.

### Note files

A note can carry one attached file (`NoteFile`, bytes stored in the domain's SQLite database, 25 MB cap, `NoteFileRejected` is user-reportable); its body is then an optional caption. Uploads go through the notes modal (`ui_notes_router.py`, served at `pm:note-file`). Only files whose bytes are PNG/JPEG/GIF/WebP (`sniff_image_type`) get an image content type and render inline; everything else, SVG included, is served as a download, so uploads can't run as pages. Work package exports ignore attachments.

### LLM work packages (`store/work_package.py`, `store/work_report.py`)

LLM workers get read-only, scoped context as a markdown file rather than access to DPM.

- `export_work_package()` builds a package with these sections: front-matter manifest, Work, Context (read only), Out of scope, Instructions, Report format. It also logs the package to `WorkPackageLog`, including each criterion's wording at export time.
- A work task with no criteria refuses export (`PackageNotReady`) when its guardrail requires criteria; `force` overrides. Notes are excluded unless asked for.
- `parse_report()` reads the report the model returns. It is tolerant and never raises on bad input.
- `review_report()` flags results a human should check: criterion reworded since export, would replace a human verification, no evidence, not in the package, unknown id.
- `apply_decisions()` validates every decision first, records only the accepted ones, and logs the report to `WorkReportLog`.

### CLI (`src/dpm/cli.py`)

Entry point `dpm = "dpm.cli:main"`. It uses `DomainCatalog` directly, with no server. `run(argv, out, err)` returns an exit code, which makes it testable: 2 for usage or input errors, 3 for a package that isn't ready.

### REST API (`fastapi/dpm/api_router.py`)

`PMDBAPIService` provides domain-scoped CRUD endpoints under `/api/{domain}/`. Uses Pydantic models (`ProjectCreate`, `TaskUpdate`, etc.) for request validation. Supports project/phase/task CRUD plus blocker dependency management.

### UI (`fastapi/dpm/ui_router.py`)

`PMDBUIRouter` serves HTMX-driven HTML using Jinja2 templates with `jinja2-fragments` for partial page updates. Tailwind CSS + daisyUI for styling. Kanban board with drag-and-drop task movement between phases/statuses.

### TAP focus (`fastapi/dpm/tap_api_router.py`)

`TAPAPIService` implements Talk And Point: it records which task the user is focused on, so voice commands routed by Gibbon have a target. The host server holds the focus as `server.tap_focus` (a `TAPFocus`) and mounts the router at `/tap/api`. Both `DPMServer` and VBoss use it, so it lives in `dpm/` rather than `standalone/`.

### SW routers (`fastapi/sw/`)

An embedding app must mount all of these. `DPMServer` mounts them for standalone use.

| Router | File | Mount | Purpose |
|---|---|---|---|
| `SWUIRouter` | `ui_router.py` | `/sw` | SW detail pages, edit/create modals (story status select, Done-gate errors) |
| `SWKanbanRouter` | `ui_kanban_router.py` | `/sw` | SW kanban; AC badges; refused Done moves snap back with a toast |
| `SWCriteriaRouter` | `ui_criteria_router.py` | `/sw` | Criteria panel/modal: add, edit, verify, delete, `prompt.md` export |
| `SWReportRouter` | `ui_report_router.py` | `/sw` | `/sw/{domain}/reports`: import an LLM report, review, apply; package/import history |
| `SWAPIService` | `api_router.py` | `/api` | REST for criteria (`/api/{domain}/tasks/{id}/criteria`, `criteria/{cid}/verify`, ...) and story status |

`criteria_markdown.py` renders criteria as markdown and is shared by the API and UI, so neither depends on the other being mounted.

## Test Patterns

Tests use `tmp_path` fixtures for isolated SQLite databases. API tests create a `DPMServer` with a temporary config and use FastAPI's `TestClient`. The `conftest.py` configures `ipdb` as the default debugger for `breakpoint()` and `--pdb`.

Async mode is set to `auto` in pytest.ini (`asyncio_mode = auto`).

## Key Dependencies

- Python >= 3.12
- FastAPI, SQLModel (SQLAlchemy + Pydantic), Jinja2 + jinja2-fragments
- Dev: pytest, pytest-asyncio, pytest-cov, httpx2 (for Starlette's TestClient), ipdb
