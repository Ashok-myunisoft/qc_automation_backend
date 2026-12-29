import asyncio
import base64
import copy
import json
import logging
import os
import posixpath
import re
import time
from pathlib import Path
import logger_config
from fastapi import FastAPI, HTTPException, Response, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from service.auth_service import install_auth, ws_user
from service.discussion_service import router as discussion_router
from service.issue_service import router as issues_router
from service.notification_service import router as notifications_router
from service.roles_service import router as roles_router
from service import screen_history, source_tracking, support_service, console_service, announcement_service
from service.gitlab_service import GitLabService
from service.backend_context import (
    is_mm_module, is_mm_transaction_screen, fetch_mm_source_context, fetch_backend_context, MM_MAX_SOURCE_CHARS,
    fit_backend_files_to_budget,  # mmfix
)
from service.mm_test_data import find_mm_test_data  # mmfix2
from service.composite_business_context import find_composite_context, source_display_fields
from service.architecture_resolver import (
    build_new_path, ResolvedSource,
    resolve_existing_precise, resolve_module_screens_precise,
    resolve_source_screen_precise, resolve_source_module_screens_precise,
    resolve_source_screen_cross_module_exact, filter_tree_by_module,
)
from service.cypress_runner import run_cypress, CypressRunError, kill_process_tree
from Agents.project_analyze_agent import ProjectAnalysisAgent
from Agents.formjson_locator_agent import FormJsonLocatorAgent
from Agents.test_case_agent import TestCaseAgent
from Agents.script_generate_agent import ScriptGenerateAgent
from Agents.validate_agent import ValidateAgent
from Agents.append_agent import AppendAgent
from Agents.business_context_agent import BusinessContextAgent
from service import report_builder
from service import datacy_scan  # datacyscan
from service import step_checker
from service import script_builder
from service import expected_results
from service import feature_quality  # deterministic feature clean-up
from service import chunk_analysis
from service import screen_spec, value_gen  # screen spec (formjson + backend digest)
from service import screen_facts, feature_passes, coverage_loop, extended_steps  # topic passes, coverage loop, extended steps
from service import feature_fixer, template_steps, report_filter_generation  # code-only feature repair + report filters
from service import history_store, tracking_export, teams_notify, scenario_counts
from service import request_intent, append_editor, repo_catalog, source_screen_discovery, token_usage  # request classifier, optimised append editor, live module/screen list
from service import refine_engine  # universal refine box: router, free-form edit, deepen merge, undo
from service import job_manager
from service import job_store
from service.cypress_runner import clear_stash as clear_screenshot_stash

logger = logging.getLogger(__name__)

app = FastAPI()


@app.on_event("startup")
async def _prewarm_source_catalog():
    """Read the source repo tree in the background as soon as the server starts, so the first Generate
    does not have to wait for it (it is cached afterwards)."""
    async def _go():
        try:
            await repo_catalog.get_source_catalog_async(_source_gitlab_service, False)
        except Exception as e:
            logger.warning("could not pre-load the source module list: %s", e)
    asyncio.create_task(_go())

# QC login (ERP user check + token). Must be added BEFORE the CORS middleware below.
install_auth(app)
app.include_router(discussion_router)   # per-screen discussion (chat)
app.include_router(issues_router)       # issues raised to the QC team
app.include_router(notifications_router)  # bell icon: who gets told about issues
app.include_router(roles_router)  # Admin screen: who is an admin
app.include_router(screen_history.router)  # who generated / ran a screen, and when
app.include_router(support_service.router)  # Contact admin: chat between a user and the admins
app.include_router(console_service.router)  # Admins page: live runs, my work
app.include_router(announcement_service.router)  # Announcements: bell, popup, banner, expiry
app.include_router(source_tracking.router)  # has the source code of a screen changed since its tests were generated

# The history screen fetches these endpoints over HTTP rather than the
# existing WebSocket. The UI can be hosted from any origin.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

project_analysis_agent = ProjectAnalysisAgent()
formjson_locator_agent = FormJsonLocatorAgent()
test_case_agent        = TestCaseAgent()
script_generate_agent  = ScriptGenerateAgent()
validate_agent         = ValidateAgent()
append_agent           = AppendAgent()
business_context_agent = BusinessContextAgent()

# ProjectReader removed: it re-walked a temp dir with its own generic
# IGNORE_DIRS filtering (redundant with the file selection already done
# below), and its "target" ignore entry silently dropped this repo's real
# targetmaster screen folder. source_files is now built directly from the
# in-memory `fetched` dict instead.
# Use the default Windows event loop policy instead of explicitly setting the
# deprecated WindowsProactorEventLoopPolicy. On modern Python versions this is
# already the recommended loop implementation.

def _gitlab_service() -> GitLabService:
    return GitLabService()


_source_gitlab_instance: GitLabService | None = None


def _source_gitlab_service() -> GitLabService:
    # ONE shared instance: the source repo is big (a full tree read takes minutes), and every new
    # GitLabService starts with an empty tree cache. Sharing it means the module list, Generate and
    # Auto generate all reuse the same tree for an hour (the Refresh button on the list forces a re-read).
    global _source_gitlab_instance
    if _source_gitlab_instance is None:
        _source_gitlab_instance = GitLabService(env_prefix="SOURCE_GITLAB")
    return _source_gitlab_instance


source_tracking.configure(lambda: GitLabService(env_prefix="SOURCE_GITLAB"))   # a fresh client per check: safe to use from threads

_backend_gitlab_instance: GitLabService | None = None  # mmfix


def _backend_gitlab_service() -> GitLabService:
    # mmfix: reuse ONE instance so the (slow, ~5 min) backend repo tree listing
    # is cached for an hour instead of being re-downloaded on every Generate.
    global _backend_gitlab_instance
    if _backend_gitlab_instance is None:
        _backend_gitlab_instance = GitLabService(env_prefix="BACKEND_GITLAB")
    return _backend_gitlab_instance


_IMPORT_RE = re.compile(r"""from\s+['"]([^'"]+)['"]""")
_CUSTOM_COMPONENT_RE = re.compile(r"<\s*(gb-[a-zA-Z0-9-]+)\b", re.IGNORECASE)
_DATA_CY_BINDING_RE = re.compile(r"(?:\[attr\.data-cy\]|\[data-cy\]|data-cy)\b", re.IGNORECASE)
_MAX_IMPORT_DEPTH = 1
_MAX_EXTRA_FILES = 15
# A module can import many services and directives. For the one additional
# dependency level below, retain only a few component templates: they provide
# real DOM selectors without sending an unbounded library tree to the model.
_MAX_MODULE_COMPONENT_TEMPLATES = 5

# Hard ceiling on total source_files content sent to ProjectAnalysisAgent,
# in characters. This is the safety net for the case items 1-3 can't fully
# prevent on their own (an unusually large screen folder or import graph) —
# same "generous filter, but bail out before the LLM call blows up" pattern
# already used by architecture_resolver.filter_tree_by_module for the path
# list sent to ArchitectureAgent. Tune against the model's real context
# window; this is deliberately conservative.
_MAX_SOURCE_CHARS = 150_000

# Extensions ProjectAnalysisAgent actually gets value from. Kept in sync
# with what ProjectReader used to accept for source_files (SOURCE_EXTENSIONS
# minus the ones _fetch_source_project_context already excludes via
# _SKIP_SUFFIXES below, e.g. .spec.ts/.scss/.css/.json).
_ANALYSIS_EXTENSIONS = {".ts", ".js", ".tsx", ".jsx", ".html", ".xml", ".yaml", ".yml", ".cs", ".java", ".py"}

# Segments to strip when deriving the navigation_path fallback from
# primary_dir (see _derive_navigation_hint below and Step B of the
# analysis prompt). STRIP_ROOTS are repo/project-root-style segments;
# STRIP_ORG are purely organizational grouping folders that are never
# real menu names a user navigates through.
_NAV_STRIP_ROOTS = {"projects", "src", "app"}
_NAV_STRIP_ORG   = {"master", "transaction", "shared", "common", "module"}


def _derive_navigation_hint(primary_dir: str) -> list[str]:
    """Deterministically derives the navigation fallback segments from
    primary_dir, in Python, so ProjectAnalysisAgent never has to parse
    the raw string itself.

    This replaces the LLM's own segment-stripping judgment call for
    Step B of the analysis prompt (the folder-derived navigation_path
    fallback used when no real menu/routing source is found). That
    judgment call — parsing primary_dir AND deciding which segments are
    organizational vs. real — failed consistently (dropping the middle
    segment, e.g. "itemmenu") across 14+ independent chunk calls and
    multiple prompt rewrites. Doing the stripping here with a simple set
    lookup is deterministic and testable; the model's only remaining job
    is formatting this already-correct list into the JSON schema.

    For "projects/inventory/master/itemmenu/itemmaster" this returns
    ["inventory", "itemmenu", "itemmaster"].
    """
    parts = primary_dir.replace("\\", "/").strip("/").split("/")
    return [
        p for p in parts
        if p and p not in _NAV_STRIP_ROOTS and p not in _NAV_STRIP_ORG
    ]


def _resolve_import_to_tree_path(import_path: str, current_dir: str, tree_set: set) -> str | None:
    """Resolves a TS import specifier to a real file path in the repo tree.
    Handles both styles seen in this codebase:
      - relative ('./x', '../../lib/x') -> resolved against the importing
        file's own directory
      - bare, repo-root-relative specifiers (this project's Nx-style TS
        path mapping, e.g. 'libs/gbdirectives/src/lib/gb-form-controls.module',
        'features/gbdialogbox/gbdialogbox.component') -> tried directly
        against the tree, since these already read like real repo paths
    External packages (@angular/*, rxjs, etc.) simply won't match anything
    in the tree and are silently skipped — no explicit allow/deny list
    needed."""
    bases = [posixpath.normpath(posixpath.join(current_dir, import_path))] if import_path.startswith(".") else [import_path]
    for base in bases:
        for suffix in ("", ".ts", "/index.ts"):
            candidate = base + suffix
            if candidate in tree_set:
                return candidate
    return None


def _component_keywords_from_screen_html(html_contents: list[str]) -> set[str]:
    """Return component-name hints for custom controls actually used here.

    ``<gb-newpicklist>`` becomes both ``newpicklist`` and ``picklist`` so it
    can match this repository's ``gbpicklist.component.ts`` naming. These
    hints narrow the module-only second hop to components that can render the
    current screen, rather than spending its small cap on unrelated controls.
    """
    keywords: set[str] = set()
    for html in html_contents:
        for tag in _CUSTOM_COMPONENT_RE.findall(html or ""):
            name = tag.lower().replace("-", "")
            if not name.startswith("gb"):
                continue
            name = name[2:]
            if name:
                keywords.add(name)
                if name.startswith("new") and len(name) > 3:
                    keywords.add(name[3:])
    return keywords


def _component_path_matches_keywords(path: str, keywords: set[str]) -> bool:
    """Does a module import plausibly implement one screen custom tag?"""
    basename = path.rsplit("/", 1)[-1].lower()
    normalized = re.sub(r"[^a-z0-9]", "", basename)
    return any(keyword in normalized for keyword in keywords)


def _fetch_source_project_context(src: GitLabService, resolved: ResolvedSource,
                                   source_tree: list[str] | None = None) -> dict:
    _SKIP_SUFFIXES = (".spec.ts", ".scss", ".css", ".json")

    fetched: dict[str, str] = {}

    for filename in resolved.files:
        if filename.endswith(_SKIP_SUFFIXES):
            continue
        path = f"{resolved.dir}/{filename}"
        content = src.fetch_file(path)
        if content is None:
            logger.warning(
                "primary dir fetch returned None (404 or missing) for path=%r (branch=%r, env_prefix=%r)",
                path, src.branch, src._env_prefix,
            )
            continue
        fetched[path] = content

    logger.info(
        "primary dir %s: resolved.files=%d file(s) listed, %d successfully fetched: %s",
        resolved.dir, len(resolved.files or []), len(fetched), list(fetched.keys()),
    )

    if source_tree:
        tree_set = set(source_tree)
        extra_fetched = 0
        frontier = list(fetched.items())
        seen_paths = set(fetched.keys())
        screen_component_keywords = _component_keywords_from_screen_html([
            content for path, content in fetched.items()
            if path.startswith(f"{resolved.dir}/") and path.endswith(".html")
        ])

        for _ in range(_MAX_IMPORT_DEPTH):
            if extra_fetched >= _MAX_EXTRA_FILES or not frontier:
                break
            next_frontier = []
            for path, content in frontier:
                if not path.endswith(".ts"):
                    continue
                current_dir = path.rsplit("/", 1)[0] if "/" in path else ""
                for import_path in _IMPORT_RE.findall(content):
                    if extra_fetched >= _MAX_EXTRA_FILES:
                        break
                    resolved_ts = _resolve_import_to_tree_path(import_path, current_dir, tree_set)
                    if not resolved_ts or resolved_ts in seen_paths:
                        continue
                    # Prefer ONLY the .html sibling for a component import
                    # — that's where a data-cy binding actually lives,
                    # not the .ts logic file. Fetching the .ts too (and
                    # then following ITS imports) is what caused the
                    # depth-2 cascade blowing past the model's context
                    # window on screens with a large shared-lib surface.
                    # Only fall back to the .ts itself if there's no
                    # .html sibling (e.g. a service/module file, not a
                    # component) — and even then we don't recurse into
                    # it (see next_frontier below).
                    html_sibling = resolved_ts[:-3] + ".html" if resolved_ts.endswith(".ts") else None

                    fetched_html = False
                    if html_sibling and html_sibling not in seen_paths:
                        html_content = src.fetch_file(html_sibling)
                        if html_content is not None:
                            seen_paths.add(html_sibling)
                            fetched[html_sibling] = html_content
                            extra_fetched += 1
                            fetched_html = True

                    if not fetched_html and resolved_ts not in seen_paths:
                        ts_content = src.fetch_file(resolved_ts)
                        if ts_content is not None:
                            seen_paths.add(resolved_ts)
                            fetched[resolved_ts] = ts_content
                            extra_fetched += 1
                            # Only recurse into .ts files that had no
                            # .html sibling (services/modules) — a
                            # component's .ts logic isn't needed once
                            # we already have its template.
                            next_frontier.append((resolved_ts, ts_content))
            frontier = next_frontier

        # A screen commonly imports an Angular module (for example a picklist
        # module), while the real component template is imported by that
        # module. The normal one-level walk intentionally stops before that
        # second hop to avoid a dependency-tree explosion. Inspect only the
        # fetched module files here. Only consider component imports that
        # plausibly implement a custom tag found in THIS screen's HTML; this
        # captures the actual DOM selectors without spending the cap on every
        # generic control exported by a form-controls module.
        module_templates_fetched = 0
        module_component_ts_fetched = 0
        module_files = [
            (path, content)
            for path, content in fetched.items()
            if path.endswith(".module.ts")
        ]
        for module_path, module_content in module_files:
            if (
                extra_fetched >= _MAX_EXTRA_FILES
                or module_templates_fetched >= _MAX_MODULE_COMPONENT_TEMPLATES
            ):
                break
            module_dir = module_path.rsplit("/", 1)[0] if "/" in module_path else ""
            for import_path in _IMPORT_RE.findall(module_content):
                if (
                    extra_fetched >= _MAX_EXTRA_FILES
                    or module_templates_fetched >= _MAX_MODULE_COMPONENT_TEMPLATES
                ):
                    break
                component_ts = _resolve_import_to_tree_path(import_path, module_dir, tree_set)
                if (
                    not component_ts
                    or not component_ts.endswith(".ts")
                    or not _component_path_matches_keywords(component_ts, screen_component_keywords)
                ):
                    continue
                component_html = component_ts[:-3] + ".html"
                html_content = fetched.get(component_html)
                if component_html not in seen_paths and component_html in tree_set:
                    html_content = src.fetch_file(component_html)
                    if html_content is not None:
                        seen_paths.add(component_html)
                        fetched[component_html] = html_content
                        extra_fetched += 1
                        module_templates_fetched += 1

                # The template is the preferred source for rendered DOM
                # selectors. If it has no data-cy binding (or no template is
                # present), pull this one component's TS as a non-recursive
                # fallback: selector construction is sometimes defined there.
                if (
                    (html_content is None or not _DATA_CY_BINDING_RE.search(html_content))
                    and component_ts not in seen_paths
                    and extra_fetched < _MAX_EXTRA_FILES
                ):
                    ts_content = src.fetch_file(component_ts)
                    if ts_content is not None:
                        seen_paths.add(component_ts)
                        fetched[component_ts] = ts_content
                        extra_fetched += 1
                        module_component_ts_fetched += 1

        if extra_fetched:
            logger.info(
                "pulled in %d additional library file(s) referenced by %s "
                "(up to depth %d, including %d relevant module component template(s) "
                "and %d component TS fallback file(s))",
                extra_fetched, resolved.dir, _MAX_IMPORT_DEPTH,
                module_templates_fetched, module_component_ts_fetched,
            )

    # Build project_context directly from `fetched`, in insertion order —
    # screen's own files first (inserted above), then import-followed
    # extras — matching the ordering _enforce_source_char_budget expects
    # ("screen's own files first, then import-followed extras").
    source_files = []
    for path, content in fetched.items():
        suffix = "." + path.rsplit(".", 1)[-1].lower() if "." in path.rsplit("/", 1)[-1] else ""
        if suffix not in _ANALYSIS_EXTENSIONS:
            continue
        source_files.append({"path": path, "language": suffix, "content": content})

    return {
        "folder_structure": list(fetched.keys()),
        "package_json": "",
        "requirements_txt": "",
        "readme": "",
        "source_files": source_files,
        "primary_dir": resolved.dir,
        # Pre-computed, deterministic fallback navigation segments —
        # see _derive_navigation_hint's docstring. ProjectAnalysisAgent's
        # Step B now formats this array instead of parsing primary_dir
        # itself; it flows unchanged into every chunk call too, since
        # _run_analysis_with_chunking builds each chunk_context via
        # dict(project_context) (a shallow copy that keeps this key).
        "navigation_hint": _derive_navigation_hint(resolved.dir),
    }


def _enforce_source_char_budget(project_context: dict, limit: int = _MAX_SOURCE_CHARS) -> dict:
    """Hard safety net, run right before project_context is handed to
    ProjectAnalysisAgent. Keeps files (in their existing order — screen's
    own files first, then import-followed extras) until the running total
    would exceed `limit`, then drops the rest and logs it. This is what
    actually prevents a context_length_exceeded 400 from OpenAI on an
    outlier screen (unusually large folder or import graph) — the fetch-time
    filtering in _fetch_source_project_context reduces the average case but
    can't bound the worst case on its own.

    NOTE: this "keep in order until it stops fitting, then skip-and-continue"
    logic is fine for the normal (non-MM) path, where files are usually
    comparably sized. It is NOT used for MM screens — see
    _enforce_mm_source_char_budget below — because on an MM screen the
    single largest file (gbmaterialmanagementgrid.component.ts) is also the
    ONLY place grid columns like ItemCode/ItemName are defined (confirmed
    in prod logs 2026-10-07), so letting two much-smaller .html files fill
    the budget ahead of it — which this size-based skip-and-continue logic
    allows, even with .ts files listed first — silently guts the analysis
    every time that one file happens not to fit."""
    files = project_context.get("source_files", []) or []
    total = 0
    kept = []
    dropped = []
    for f in files:
        size = len(f.get("content", "") or "")
        if kept and total + size > limit:
            dropped.append(f.get("path", "?"))
            continue
        kept.append(f)
        total += size

    if dropped:
        logger.warning(
            "project_context source_files trimmed to stay under %d char budget "
            "(%d file(s) dropped, %d kept, ~%d chars used): %s",
            limit, len(dropped), len(kept), total, dropped,
        )

    project_context["source_files"] = kept
    return project_context


def _enforce_mm_source_char_budget(project_context: dict, limit: int = None) -> dict:
    """MM-specific budget enforcement. Unlike _enforce_source_char_budget,
    this does NOT let file size/order determine what gets dropped — it
    guarantees BOTH .ts files survive in full, unconditionally, since
    together they're the only place real field/grid data exists for MM
    screens (the .html files bind everything dynamically from arrays built
    in the .ts — confirmed by direct grep: ItemCode/ItemName appear 26x in
    gbmaterialmanagementgrid.component.ts and 0x in either .html file).
    Only .html files are ever eligible to be dropped here. If the two .ts
    files alone already exceed `limit`, both are still kept in full (a
    screen with no grid data at all is a worse outcome than one slightly
    over budget) and a warning is logged so this gets noticed rather than
    silently degrading output quality."""
    limit = limit or MM_MAX_SOURCE_CHARS
    files = project_context.get("source_files", []) or []

    ts_files = [f for f in files if f.get("path", "").lower().endswith(".ts")]
    other_files = [f for f in files if not f.get("path", "").lower().endswith(".ts")]

    ts_total = sum(len(f.get("content", "") or "") for f in ts_files)
    if ts_total > limit:
        logger.warning(
            "MM .ts files alone (~%d chars) exceed the %d char budget — "
            "keeping both in full anyway (grid data is non-negotiable for "
            "MM screens); all .html files will be dropped this run. "
            "Consider raising MM_MAX_SOURCE_CHARS if this becomes common.",
            ts_total, limit,
        )
        kept = ts_files
        dropped = [f.get("path", "?") for f in other_files]
    else:
        remaining = limit - ts_total
        kept = list(ts_files)
        dropped = []
        total = ts_total
        for f in other_files:
            size = len(f.get("content", "") or "")
            if total + size > limit:
                dropped.append(f.get("path", "?"))
                continue
            kept.append(f)
            total += size

    if dropped:
        logger.warning(
            "MM project_context source_files trimmed to stay near %d char budget "
            "(%d file(s) dropped — .html only, both .ts always kept in full, "
            "%d kept, ~%d chars used): %s",
            limit, len(dropped), len(kept),
            sum(len(f.get("content", "") or "") for f in kept), dropped,
        )

    project_context["source_files"] = kept
    return project_context



def _extract_source_hints(project_context: dict, limit: int = 30) -> list[str]:
    """Pulls candidate identifiers out of the already-fetched Angular source
    for BusinessContextAgent to start from — API route fragments and form
    field names tend to survive table/column renames better than a screen's
    display name does (see prompts/business_context_prompt.txt). This is a
    best-effort regex scan, not a real TS/HTML parser — good enough as a
    starting signal, not treated as ground truth by the agent itself."""
    route_re = re.compile(r"""['"`]/api/([A-Za-z0-9_/-]+)['"`]""")
    field_re = re.compile(r"""(?:formControlName|data-cy|\[data-cy\])\s*=\s*['"]([A-Za-z0-9_]+)['"]""")

    hints: list[str] = []
    seen = set()
    for f in project_context.get("source_files", []):
        content = f.get("content", "")
        for pattern in (route_re, field_re):
            for m in pattern.finditer(content):
                val = m.group(1)
                if val and val not in seen:
                    seen.add(val)
                    hints.append(val)
                if len(hints) >= limit:
                    return hints
    return hints


def _build_locator_map(project_analysis: dict) -> dict[str, str]:
    """Distills the full project_analysis JSON (from ProjectAnalysisAgent)
    down to a small name -> real, verified locator lookup — just
    {name: data-cy value}, nothing else from that larger structure. Handed
    to ScriptGenerateAgent so it can use an already-confirmed selector
    instead of guessing one from the name that ended up quoted in the
    Gherkin.

    Walks FOUR sources within each page, all of which carry real
    per-element locators in ProjectAnalysisAgent's schema:
      - forms[].fields[]                          (field-level inputs)
      - business_actions[]                        (Save/Delete/Print/etc. buttons)
      - tables[].row_actions[] / toolbar_actions[] (grid row + toolbar buttons)
      - dialogs[].confirm_button / cancel_button   (dialog action buttons)

    Confirmed necessary for report/view screens (e.g. PaySlip) that have
    grids and buttons but no input form fields at all — walking only
    forms[].fields[] silently returns an empty map for those screens even
    when ProjectAnalysisAgent found real locators for their buttons/grids.

    Fields are keyed by BOTH label and control_name (not guaranteed which
    one TestCaseAgent quotes in a given step); actions/buttons are keyed
    by their action_name, since that's the only name Gherkin steps refer
    to them by (e.g. 'I click the "Get Payslip" button')."""
    locator_map: dict[str, str] = {}

    def _best_locator(obj: dict) -> str | None:
        # ProjectAnalysisAgent's structured automation contract is the
        # authoritative source.  A verified data-cy value has already been
        # traced through any shared component by the analysis agent, so never
        # replace it with a legacy display field such as preferred_locator.
        automation_locator = obj.get("automation_locator")
        if isinstance(automation_locator, dict):
            strategy = (automation_locator.get("strategy") or "").lower()
            value = automation_locator.get("value")
            if (
                automation_locator.get("verified") is True
                and strategy == "data_cy"
                and value
                and value != "Unknown"
            ):
                return value

            # A structured result was supplied, but it is either not proven
            # or it uses another locator strategy.  This string-only map is
            # advertised to ScriptGenerateAgent as data-cy values, therefore
            # it must not silently reinterpret an id/CSS/text locator as
            # data-cy.  The full automation contract still carries that
            # non-data-cy locator with its correct strategy.
            return None

        locator = (
            obj.get("data_cy")
            or obj.get("preferred_locator")
            or obj.get("id")
            or obj.get("name")
        )
        return locator if locator and locator != "Unknown" else None

    for module in project_analysis.get("modules", []) or []:
        for page in module.get("pages", []) or []:
            # --- form fields ---
            for form in page.get("forms", []) or []:
                for field in form.get("fields", []) or []:
                    locator = _best_locator(field)
                    if not locator:
                        continue
                    for key in (field.get("label"), field.get("control_name"), field.get("data_cy")):
                        if key and key != "Unknown":
                            locator_map[key] = locator

            # --- page-level business actions (Save, Delete, Print, Get Payslip, ...) ---
            for action in page.get("business_actions", []) or []:
                if not isinstance(action, dict):
                    continue  # tolerate older analyses that still emit bare strings
                locator = _best_locator(action)
                name = action.get("action_name")
                if locator and name and name != "Unknown":
                    locator_map[name] = locator

            # --- table/grid row + toolbar actions ---
            for table in page.get("tables", []) or []:
                if not isinstance(table, dict):
                    continue
                for action in (table.get("row_actions") or []) + (table.get("toolbar_actions") or []):
                    if not isinstance(action, dict):
                        continue
                    locator = _best_locator(action)
                    name = action.get("action_name")
                    if locator and name and name != "Unknown":
                        locator_map[name] = locator

            # --- dialog confirm/cancel buttons ---
            for dialog in page.get("dialogs", []) or []:
                if not isinstance(dialog, dict):
                    continue
                for button_key, fallback_name in (("confirm_button", "Confirm"), ("cancel_button", "Cancel")):
                    button = dialog.get(button_key)
                    if not isinstance(button, dict):
                        continue
                    locator = _best_locator(button)
                    if locator:
                        name = dialog.get("trigger_action") or dialog.get("dialog_type") or fallback_name
                        locator_map.setdefault(f"{name} {fallback_name}", locator)
                        locator_map.setdefault(fallback_name, locator)

    return locator_map


def _build_automation_contract(project_analysis: dict) -> dict:
    """Build the compact source-derived UI contract consumed by the script
    generator. It preserves selector strategy and interaction details that a
    name-to-data-cy map cannot represent, without forwarding the entire
    architecture analysis or raw source text a second time."""
    modules = project_analysis.get("modules") or []
    page = ((modules[0].get("pages") or [{}])[0] if modules else {})

    field_keys = (
        "field_key", "label", "control_name", "component_kind",
        "component_category", "data_cy", "id", "name", "required",
        "readonly", "disabled", "hidden", "visibility_condition",
        "automation_locator", "automation_interaction", "source_evidence",
    )
    action_keys = (
        "action_name", "data_cy", "id", "preferred_locator",
        "automation_locator", "source_evidence",
    )

    fields = []
    for form in page.get("forms") or []:
        for field in form.get("fields") or []:
            if isinstance(field, dict):
                fields.append({
                    "context": "form",
                    "form_name": form.get("form_name"),
                    **{key: field.get(key) for key in field_keys if key in field},
                })

    # Repeating controls are not part of forms[].fields[]. Retaining them is
    # essential for scripts that add, edit, or remove a grid row.
    for loop in page.get("loops") or []:
        for field in loop.get("fields") or []:
            if isinstance(field, dict):
                fields.append({
                    "context": "loop",
                    "loop_type": loop.get("loop_type"),
                    "index_variable": loop.get("index_variable"),
                    **{key: field.get(key) for key in field_keys if key in field},
                })

    def action_contract(action: dict) -> dict:
        return {key: action.get(key) for key in action_keys if key in action}

    tables = []
    for table in page.get("tables") or []:
        if not isinstance(table, dict):
            continue
        tables.append({
            "grid_name": table.get("grid_name"),
            "automation_locator": table.get("automation_locator"),
            "row_identity": table.get("row_identity"),
            "column_details": table.get("column_details") or [],
            "row_actions": [action_contract(a) for a in table.get("row_actions") or [] if isinstance(a, dict)],
            "toolbar_actions": [action_contract(a) for a in table.get("toolbar_actions") or [] if isinstance(a, dict)],
        })

    return {
        "navigation_entry_type": page.get("navigation_entry_type"),
        "navigation_path": page.get("navigation_path") or [],
        "screen_sections": page.get("screen_sections") or [],
        "fields": fields,
        "business_actions": [action_contract(a) for a in page.get("business_actions") or [] if isinstance(a, dict)],
        "tables": tables,
        "dialogs": page.get("dialogs") or [],
        "automation_readiness": page.get("automation_readiness") or {},
        "unresolved": project_analysis.get("unresolved") or [],
    }


async def send_log(ws: WebSocket, text: str, tone: str = "secondary"):
    await ws.send_json({"type": "log", "text": text, "tone": tone})
    # Let the ASGI server flush this event before the caller starts more work.
    await asyncio.sleep(0)

async def send_status(ws: WebSocket, phase: str):
    await ws.send_json({"type": "status", "phase": phase})

async def send_error(ws: WebSocket, message: str):
    await ws.send_json({"type": "error", "message": message})
async def send_artifacts(ws: WebSocket, session: dict, validation: dict | None = None):
    if session.get("scope") == "module" and session.get("screens"):
        screens = session["screens"]
        await ws.send_json({
            "type":   "artifacts",
            "scope":  "module",
            "module": session.get("module"),
            "screens": [
                {
                    "name":         s["resolved"].dir,
                    "feature_file": s["feature"],
                    "script":       s["script"],
                    "resolved_path": s["resolved"].feature_path,
                    "module":       s.get("module", session.get("module")),
                    "moduleIndex":  s.get("moduleIndex"),
                    "approved":     bool(s.get("pushed")),
                }
                for s in screens
            ],
            "origin":  session.get("origin"),
            "exists":  bool(session.get("pushed")),
        })
        return

    resolved = session.get("resolved")
    await ws.send_json({
        "type":          "artifacts",
        "scope":         "screen",
        "feature_file":  session.get("feature"),
        "script":        session.get("script"),
        "validation":    validation,
        "origin":        session.get("origin"),
        "resolved_path": resolved.feature_path if resolved else None,
        "confidence":    resolved.confidence   if resolved else None,
        "ambiguous":     resolved.ambiguous    if resolved else False,
        "exists":        bool(session.get("pushed")),
    })


# ----------------------------------------------------------------------
# Whole-module FETCH across a QUEUE of modules — reads existing files for
# every module in one shot. No conflicts are possible on a fetch (it only
# reads), so this can run straight through with no discovery/confirm step
# and produce one merged screen list.
# ----------------------------------------------------------------------
async def handle_fetch_module_queue(ws: WebSocket, session: dict, msg: dict):
    modules = [m.strip() for m in (msg.get("modules") or []) if m.strip()]
    if not modules:
        await send_error(ws, "at least one module is required.")
        return

    session["module"], session["scope"] = modules[0], "module"
    session["origin"] = "fetch"

    await send_status(ws, "resolving")

    try:
        gl   = await asyncio.to_thread(_gitlab_service)  # loopfix
        tree = await asyncio.to_thread(gl.get_repo_tree)
    except Exception as e:
        await send_error(ws, f"gitlab connection failed: {e}")
        return

    all_screens = []
    module_batches: dict[str, list] = {}

    for module in modules:
        await send_log(ws, f"[{module}] scanning for screens...", "secondary")
        candidates = await resolve_module_screens_precise(tree, module)
        if not candidates:
            await send_log(ws, f"[{module}] no screens found — skipping.", "danger")
            continue

        module_screens = []
        for c in candidates:
            try:
                feature_content = await asyncio.to_thread(gl.fetch_file, c.feature_path)
                script_content  = await asyncio.to_thread(gl.fetch_file, c.script_path)
            except Exception as e:
                await send_log(ws, f"[{module}] [{c.dir}] gitlab fetch failed: {e} — skipping.", "danger")
                continue
            if feature_content is None or script_content is None:
                await send_log(ws, f"[{module}] [{c.dir}] couldn't read both files — skipping.", "danger")
                continue
            entry = {"resolved": c, "feature": feature_content, "script": script_content,
                     "module": module, "moduleIndex": len(module_screens), "pushed": True}
            module_screens.append(entry)

        if module_screens:
            module_batches[module] = module_screens
            all_screens.extend(module_screens)
            await send_log(ws, f"[{module}] fetched {len(module_screens)} screen(s).", "success")

    if not all_screens:
        await send_log(ws, "no screens found across the queued modules.", "danger")
        await send_status(ws, "not_found")
        return

    session["screens"] = all_screens
    session["module_batches"] = module_batches
    session["pushed"] = True
    session.pop("feature", None)
    session.pop("script", None)
    session.pop("resolved", None)

    await send_log(ws, f"fetched {len(all_screens)} screen(s) across {len(module_batches)} module(s) — review below, then Run.", "success")
    await send_artifacts(ws, session)
    await send_status(ws, "awaiting_review")


async def handle_fetch(ws: WebSocket, session: dict, msg: dict):
    module = (msg.get("module") or "").strip()
    screen = (msg.get("screen") or "").strip()
    scope  = (msg.get("scope") or "screen").strip()

    if not module:
        await send_error(ws, "module is required.")
        return
    if scope == "screen" and not screen:
        await send_error(ws, "module and screen are required.")
        return

    session["module"], session["screen"], session["scope"] = module, screen, scope
    session["origin"] = "fetch"

    await send_status(ws, "resolving")
    await send_log(ws, "reading gitlab repo structure...", "secondary")

    try:
        gl   = await asyncio.to_thread(_gitlab_service)  # loopfix
        tree = await asyncio.to_thread(gl.get_repo_tree)
    except Exception as e:
        await send_error(ws, f"gitlab connection failed: {e}")
        return

    await send_log(ws, f"scanned {len(tree)} files — looking for {module} / {screen}...", "secondary")

    resolved = await resolve_existing_precise(tree, module, screen)
    if resolved is None:
        await send_log(ws, f"Not present: no screen folder named '{screen}' under module '{module}'. Use Generate to create it.", "danger")
        await send_status(ws, "not_found")
        return

    if resolved.ambiguous:
        await send_log(ws, f"more than one close match ({resolved.resolved_by}) — picked {resolved.dir}. Double-check.", "accent")
    else:
        await send_log(ws, f"matched {resolved.dir} via {resolved.resolved_by}", "success")

    try:
        feature_content = await asyncio.to_thread(gl.fetch_file, resolved.feature_path)
        script_content  = await asyncio.to_thread(gl.fetch_file, resolved.script_path)
    except Exception as e:
        await send_error(ws, f"gitlab fetch failed: {e}")
        return

    if feature_content is None or script_content is None:
        await send_log(ws, "matched folder but couldn't read both files — use generate instead.", "danger")
        await send_status(ws, "not_found")
        return

    session["feature"] = feature_content
    session["script"]  = script_content
    session["resolved"] = resolved
    session["pushed"]   = True
    session.pop("screens", None)

    await send_log(ws, "fetched — review below, then Run.", "success")
    await send_artifacts(ws, session)
    await send_status(ws, "awaiting_review")


async def _check_output_existing(out_gl: GitLabService, out_tree, module: str, screen_name: str):
    """Returns (resolved, existed, existing_feature, existing_script).
    existing_feature/script are None whenever existed is False — including
    the case where a matching folder was found but its files couldn't be
    read, since that shouldn't block the generate pipeline."""
    resolved = await resolve_existing_precise(out_tree, module, screen_name) if out_tree is not None else None
    if resolved is None:
        return build_new_path(module, screen_name, out_tree), False, None, None
    try:
        existing_feature = await asyncio.to_thread(out_gl.fetch_file, resolved.feature_path)
        existing_script  = await asyncio.to_thread(out_gl.fetch_file, resolved.script_path)
    except Exception:
        existing_feature = existing_script = None
    if existing_feature is None or existing_script is None:
        return resolved, False, None, None
    return resolved, True, existing_feature, existing_script


async def _append_define_steps(sentences: list[str], script: str, previous_error: str = "") -> str:
    """Used by the append editor only when a new step sentence has no definition yet."""
    return await script_generate_agent.generate_extended_steps(sentences, script, [], {}, previous_error=previous_error)


@token_usage.screen_scoped("label")
async def _append_one_screen(existing_feature: str, existing_script: str,
                              append_request: str, label: str | None = None) -> dict | None:
    """Applies a free-text request (scenario, test-data change, comment line) to one screen's existing
    feature/script through service/append_editor.py. Most edits never call the model.
    Returns {feature_file, script, summary, skipped?} on success, or {"error": ...}."""
    try:
        plan = await request_intent.classify(append_request, append_agent.classify_text)
        result = await append_editor.apply_items(
            existing_feature, existing_script, plan.actionable,
            describe_fn=append_agent.describe_scenario, define_fn=_append_define_steps,
        )
    except Exception as e:
        logger.exception("append pipeline failed for %s", label)
        return {"error": str(e)}
    hints = [f'"{i.raw.strip()[:60]}": a priority hint only steers generation - nothing to add or change in existing files'
             for i in plan.items if i.type == request_intent.PRIORITY_HINT and not i.unclear]
    problems = plan.unclear_messages() + result.skipped
    if not result.changed:
        return {"error": " | ".join(problems + hints) or "nothing in that request could be applied."}
    out = {"feature_file": result.feature, "script": result.script, "summary": result.summary()}
    if problems:
        out["skipped"] = problems
    return out


async def _enforce_user_requirements(ws: WebSocket, tag: str, plan, feature: str, script: str) -> tuple[str, str]:
    """After generation: every scenario / value the user asked for must really be in the files.
    Anything missing is inserted by the append editor (comment lines too - always by code, never by the model)."""
    items = plan.actionable
    if not items:
        return feature, script
    try:
        result = await append_editor.apply_items(
            feature, script, items, describe_fn=append_agent.describe_scenario,
            define_fn=_append_define_steps, only_missing=True,
        )
    except WebSocketDisconnect:
        raise
    except Exception as e:
        logger.exception("%scould not apply the user's requirements", tag)
        await send_log(ws, f"{tag}your requested scenarios / values could not be checked ({e}).", "danger")
        return feature, script
    if result.present:
        await send_log(ws, f"{tag}{len(result.present)} item(s) of your request were already in the generated feature.", "secondary")
    for m in result.applied:
        await send_log(ws, f"{tag}your request - {m}", "success")
    for m in result.skipped:
        await send_log(ws, f"{tag}your request - skipped {m}", "muted" if "priority hint" in m else "danger")
    return result.feature, result.script


async def _run_test_cases_with_chunking(
    project_analysis: dict, user_request: str, business_context: dict | None,
    tag: str, ws: WebSocket, extended: bool = False, requirements: str = "",
) -> str:
    """Mirrors _run_analysis_with_chunking's rationale, one stage later in
    the pipeline. A tabbed screen's merged project_analysis correctly
    carries every tab's fields/screen_sections/business_actions (after the
    chunk_analysis.py merge fix), but a single TestCaseAgent call still
    can't reliably turn all of that into one complete Gherkin feature file
    — confirmed on Item Master, where only a handful of the 14 tabs' worth
    of scenarios came back despite the input JSON genuinely containing all
    14 screen_sections. Exactly like the analysis stage, no prompt wording
    fixes an LLM silently under-delivering on a call that's too large; this
    has to be a code-level split.

    Case A (screen_sections empty — a direct/non-tabbed screen):
    completely unchanged single-call behavior, zero extra cost.

    Case B (screen_sections non-empty): one call for the shared/header-
    level scenarios (fields not tied to any tab, plus business_actions,
    dialogs, tables, loops), then one call PER TAB producing just that
    tab's Rule: block, then all of it concatenated into a single feature
    file — chunking is invisible to ScriptGenerateAgent, which receives
    one ordinary feature file exactly as before."""
    if not chunk_analysis.should_chunk_test_cases(project_analysis):
        if chunk_analysis.should_split_direct_test_cases(project_analysis):
            # Big direct screen: full Save/form coverage will not fit in one response,
            # so generate it theme by theme and merge the Examples tables.
            labels = chunk_analysis.focus_pass_labels()
            await send_log(
                ws, f"{tag}large screen — generating scenarios in {len(labels)} passes...", "secondary",
            )
            texts = []
            for i, label in enumerate(labels):
                await send_log(ws, f"{tag}generating scenarios pass {i + 1}/{len(labels)}: '{label}'...", "secondary")
                raw = await test_case_agent.generate_test_cases(
                    project_analysis=project_analysis,
                    user_request=chunk_analysis.build_focus_test_case_request(user_request, i),
                    business_context=business_context, extended=extended,
                    requirements=requirements if i == 0 else "",   # hard requirements go in ONCE
                )
                texts.append(raw if i == 0 else chunk_analysis.strip_to_scenarios(raw))
            merged = chunk_analysis.merge_test_case_chunks(texts[0], texts[1:])
            counts = chunk_analysis.count_scenarios(merged)
            await send_log(
                ws,
                f"{tag}merged {len(labels)} passes: {counts['outlines']} scenario outline(s), "
                f"{counts['example_rows']} example row(s).",
                "secondary",
            )
            return merged
        return await test_case_agent.generate_test_cases(
            project_analysis=project_analysis, user_request=user_request,
            business_context=business_context, extended=extended, requirements=requirements,
        )

    modules = project_analysis.get("modules") or []
    page = (modules[0].get("pages") or [{}])[0] if modules else {}
    sections = page.get("screen_sections") or []

    await send_log(
        ws, f"{tag}tabbed screen detected ({len(sections)} section(s)) — generating scenarios per tab...",
        "secondary",
    )

    shared_analysis = chunk_analysis.build_shared_test_case_analysis(project_analysis)
    shared_request = chunk_analysis.build_shared_test_case_request(user_request)
    shared_text = await test_case_agent.generate_test_cases(
        project_analysis=shared_analysis, user_request=shared_request,
        business_context=business_context, extended=extended, requirements=requirements,   # once, with the shared call
    )

    rule_texts = []
    for i, section in enumerate(sections, start=1):
        label = section.get("section_label") or f"Section {i}"
        await send_log(ws, f"{tag}generating scenarios {i}/{len(sections)}: '{label}'...", "secondary")
        section_analysis = chunk_analysis.build_section_test_case_analysis(project_analysis, section)
        section_request = chunk_analysis.build_section_test_case_request(user_request, label)
        raw = await test_case_agent.generate_test_cases(
            project_analysis=section_analysis, user_request=section_request,
            business_context=business_context, extended=extended,
        )
        rule_texts.append(chunk_analysis.strip_to_rule_block(raw, label))

    merged = chunk_analysis.merge_test_case_chunks(shared_text, rule_texts)
    counts = chunk_analysis.count_scenarios(merged)
    await send_log(
        ws,
        f"{tag}merged {len(sections)} tab(s) of scenarios into one feature file "
        f"({counts['outlines']} scenario outline(s), {counts['example_rows']} example row(s)).",
        "secondary",
    )
    return merged


# ---------------------------------------------------------------------------
# Deterministic step check (service/step_checker.py) — no AI. Catches the
# defects the AI validate agent keeps missing: undefined / ambiguous steps,
# quotes inside Examples cells, empty picklist cells, missing Examples columns.
# Everything here is written to the BACKEND log only (nothing is sent to the
# browser's Run log). It never blocks generation: every failure path falls
# back to "carry on with what we have".
# ---------------------------------------------------------------------------
_STEP_CHECK_LOG_LIMIT = 25


def _safe_step_check(feature: str, script: str):
    """Returns the findings list, or None if the checker itself crashed."""
    try:
        return step_checker.check_steps(feature, script)
    except Exception:
        logger.exception("step checker crashed - skipping it")
        return None


def _log_step_findings(tag: str, findings, heading: str) -> None:
    logger.warning("%sstep check %s: %d finding(s), %d critical",
                   tag, heading, len(findings), step_checker.critical_count(findings))
    for f in findings[:_STEP_CHECK_LOG_LIMIT]:
        where = f" [{f.scenario}]" if f.scenario else ""
        logger.warning("%sstep check (%s) %s (fix in %s)%s: %s | %s",
                       tag, f.severity, f.kind, f.fix_in or "?", where, f.detail, f.hint)
    if len(findings) > _STEP_CHECK_LOG_LIMIT:
        logger.warning("%sstep check: ...and %d more finding(s).", tag, len(findings) - _STEP_CHECK_LOG_LIMIT)


async def _step_check_and_repair(tag: str, test_cases: str, generated_script: str,
                                 automation_contract: dict | None,
                                 controls: dict | None = None, script_locked: bool = False, extended: bool = False):
    """Runs the step checker on the generated pair, logs every finding to the
    backend log, and - only when there are critical findings - makes ONE repair
    attempt per agent (test_case_agent for feature defects, script_generate_agent
    for script defects), re-checking after each. A repair is kept only if it
    strictly reduces the number of critical findings (and, for a script, leaves
    the QC template untouched; for a feature, keeps every Scenario Outline).
    The reason for every rejected repair is logged.
    Returns (test_cases, generated_script, findings, repaired_parts)."""
    repaired_parts: list[str] = []
    findings = _safe_step_check(test_cases, generated_script)
    if findings is None:
        return test_cases, generated_script, [], repaired_parts
    if not findings:
        logger.info("%sstep check: every feature step matches exactly one step definition.", tag)
        return test_cases, generated_script, findings, repaired_parts

    _log_step_findings(tag, findings, "initial")

    if script_locked:
        # The script is built by code and has exactly one definition per step
        # sentence. A step with no definition therefore means the FEATURE used a
        # sentence outside the fixed vocabulary - fix the feature, never the script.
        for f in findings:
            if f.fix_in == step_checker.FIX_SCRIPT and f.kind == "undefined_step":
                f.fix_in = step_checker.FIX_FEATURE
                f.hint = ("no step definition matches this text - rewrite it using ONLY the sentences "
                          "from the fixed step vocabulary (keep the same meaning)")

    if step_checker.has_critical(findings):
        # 1) feature-side defects -> test_case_agent
        feature_side = [f for f in findings if f.fix_in == step_checker.FIX_FEATURE and f.severity != step_checker.MINOR]
        if feature_side:
            try:
                new_feature = await test_case_agent.repair_test_cases(
                    test_cases, step_checker.format_for_prompt(feature_side), extended=extended,
                )
                if controls is not None:
                    new_feature = script_builder.normalize_feature(new_feature, controls)
                after = _safe_step_check(new_feature, generated_script)
                reasons = []
                if after is None:
                    reasons.append("checker crashed on the repaired feature")
                else:
                    if "Feature:" not in new_feature:
                        reasons.append("repaired text has no 'Feature:' line")
                    old_n, new_n = step_checker.count_outlines(test_cases), step_checker.count_outlines(new_feature)
                    if new_n < old_n:
                        reasons.append(f"scenario outlines dropped {old_n} -> {new_n}")
                    if step_checker.critical_count(after) >= step_checker.critical_count(findings):
                        reasons.append(f"critical findings not reduced ({step_checker.critical_count(findings)} -> {step_checker.critical_count(after)})")
                if not reasons:
                    logger.info("%sstep check: feature repaired (%d -> %d critical).", tag,
                                step_checker.critical_count(findings), step_checker.critical_count(after))
                    test_cases, findings = new_feature, after
                    repaired_parts.append("feature")
                else:
                    logger.warning("%sstep check: feature repair rejected - %s", tag, "; ".join(reasons))
                    if after:
                        _log_step_findings(tag, after, "of the rejected feature repair")
            except Exception as e:
                logger.warning("%sstep check: feature repair failed (%s) - keeping the original feature.", tag, e)

        # 2) script-side defects -> script_generate_agent (re-evaluated after the feature repair)
        script_side = [f for f in findings if f.fix_in == step_checker.FIX_SCRIPT and f.severity != step_checker.MINOR]
        if script_locked and script_side:
            logger.warning("%sstep check: %d script-side finding(s) left alone - the script is code-built and locked.",
                           tag, len(script_side))
        elif script_side and step_checker.has_critical(script_side):
            try:
                new_script = await script_generate_agent.repair_script(
                    generated_script, test_cases, step_checker.format_for_prompt(script_side), automation_contract,
                )
                after = _safe_step_check(test_cases, new_script)
                reasons = []
                if new_script == generated_script:
                    reasons.append("the agent returned the script unchanged")
                if not step_checker.qc_template_intact(generated_script, new_script):
                    reasons.append("the QC template block was altered or lost")
                if after is None:
                    reasons.append("checker crashed on the repaired script")
                elif step_checker.critical_count(after) >= step_checker.critical_count(findings):
                    reasons.append(f"critical findings not reduced ({step_checker.critical_count(findings)} -> {step_checker.critical_count(after)})")
                if not reasons:
                    logger.info("%sstep check: script repaired (%d -> %d critical).", tag,
                                step_checker.critical_count(findings), step_checker.critical_count(after))
                    generated_script, findings = new_script, after
                    repaired_parts.append("script")
                else:
                    logger.warning("%sstep check: script repair rejected - %s", tag, "; ".join(reasons))
                    if after:
                        _log_step_findings(tag, after, "of the rejected script repair")
            except Exception as e:
                logger.warning("%sstep check: script repair failed (%s) - keeping the original script.", tag, e)

        _log_step_findings(tag, findings, f"after repair attempt (repaired: {repaired_parts or 'nothing'})")

    return test_cases, generated_script, findings, repaired_parts


def _merge_step_findings(validation: dict | None, findings, repaired_parts: list[str]) -> dict:
    """Adds the step-checker findings to the validate agent's result (same
    "findings" shape) without removing anything the AI reported."""
    result = dict(validation) if isinstance(validation, dict) else {}
    result["findings"] = list(result.get("findings") or []) + step_checker.findings_to_validation_entries(findings)
    result["step_checker"] = {
        "total": len(findings),
        "critical": step_checker.critical_count(findings),
        "auto_repaired": repaired_parts,
    }
    if step_checker.has_critical(findings):
        result["overall_verdict"] = "fail"
    elif findings and result.get("overall_verdict") in (None, "pass"):
        result["overall_verdict"] = "pass_with_warnings"
    return result


async def _add_extended_steps(ws: WebSocket, tag: str, test_cases: str, base_script: str, project_context: dict,
                              project_analysis: dict) -> str:
    """Definitions for the steps the code-built script lacks (screens with a formjson spec).
    1) the fixed, code-written definitions (service/template_steps.py) are added first - no AI involved;
    2) only what is still undefined goes to the agent, in small batches of 4 sentences, and every accepted
       batch is kept even when a later one is rejected (one bad batch no longer loses the others).
    Each block is guarded (template intact, no duplicates, node --check, no network/storage)."""
    try:
        missing = extended_steps.undefined_steps(test_cases, base_script)
        # a sentence outside the vocabulary never gets a definition: the feature is repaired instead
        missing, _not_vocab = extended_steps.split_by_vocabulary(missing)
        for _bad in _not_vocab:
            logger.warning("%sstep not in the vocabulary - no definition written for it: %s", tag, _bad)
        if _not_vocab:
            await send_log(ws, f"{tag}{len(_not_vocab)} step sentence(s) are not in the step vocabulary - no definition is written for them (see the backend log).", "muted")
        if not missing:
            return base_script
        source_files = project_context.get("source_files") or []
        behavior = (project_analysis.get("behavior") or {}) if isinstance(project_analysis, dict) else {}
        if not behavior:
            from service import screen_behavior
            behavior = screen_behavior.extract_behavior(source_files)
        behavior = dict(behavior)
        pages = list(script_builder._pages(project_analysis))
        if pages and pages[0].get("live_views"):
            behavior["live_views"] = pages[0]["live_views"]
        script = base_script

        # 1) fixed definitions
        try:
            block, covered = template_steps.build_block(
                behavior, missing, project_analysis.get("screen_spec") if isinstance(project_analysis, dict) else None)
            if block:
                assembled, problems = await asyncio.to_thread(extended_steps.assemble, script, block, covered)
                if assembled:
                    script = assembled
                    await send_log(ws, f"{tag}{len(covered)} extended step definition(s) added from the fixed templates.", "success")
                else:
                    logger.error("%sfixed extended steps rejected: %s", tag, "; ".join(problems))
                    await send_log(ws, f"{tag}fixed extended step definitions rejected ({'; '.join(problems)[:160]}) - asking the agent instead.", "danger")
        except Exception:
            logger.exception("%sfixed extended steps failed - falling back to the agent", tag)

        # 2) whatever is still undefined: the agent, a few sentences at a time
        left, _ = extended_steps.split_by_vocabulary(extended_steps.undefined_steps(test_cases, script))
        if left:
            await send_log(ws, f"{tag}writing {len(left)} extended step definition(s) with the agent...", "secondary")
        for start in range(0, len(left), 4):
            batch = left[start:start + 4]
            error = ""
            for attempt in (1, 2):
                block = await script_generate_agent.generate_extended_steps(
                    batch, script, source_files, behavior, previous_error=error)
                assembled, problems = await asyncio.to_thread(extended_steps.assemble, script, block, batch)
                if assembled:
                    script = assembled
                    break
                error = "; ".join(problems)
                logger.warning("%sextended steps attempt %d rejected: %s", tag, attempt, error)
            else:
                logger.error("%sextended step batch rejected twice - those steps stay undefined (%s)", tag, error)
                await send_log(ws, f"{tag}extended step definitions rejected ({error[:160]}) - those steps stay undefined and are reported by the step checker.", "danger")
        return script
    except Exception:
        logger.exception("%sextended steps failed - keeping the base script", tag)
    return base_script


@token_usage.screen_scoped("screen_name")
async def _generate_one_screen(ws: WebSocket, src: GitLabService, module: str,
                                screen_name: str, resolved_source: ResolvedSource,
                                user_request: str, label: str | None = None,
                                source_tree: list[str] | None = None, deepen: str = "") -> dict | None:
    """Runs the analysis -> test-case -> script -> validate pipeline for one
    resolved source screen. Returns {feature, script, validation} or None on
    failure (caller decides whether that's fatal or skip-and-continue).
    source_tree: the FULL, unfiltered source tree (not the module-filtered
    one — see _fetch_source_project_context's docstring for why), passed
    through so it can follow local imports into the shared libs/ folder.
    Callers without a tree handy just omit it; behavior degrades
    gracefully to screen-only."""
    tag = f"[{label}] " if label else ""
    # The user's request is split ONCE: priority hints travel through every tab / pass call as before; scenarios,
    # test data and comment lines become hard requirements added exactly once (and checked after generation).
    _default_request = f"Generate Cypress tests for the {screen_name} screen in the {module} module."
    _plan = request_intent.Plan()
    if (user_request or "").strip() and user_request.strip() != _default_request:
        try:
            _plan = await request_intent.classify(user_request, append_agent.classify_text)
        except Exception:
            logger.exception("%srequest classifier failed - treating the whole request as a priority hint", tag)
    for _m in _plan.unclear_messages():
        await send_log(ws, f"{tag}{_m}", "danger")
    if _plan.items:
        await send_log(ws, f"{tag}your request: {_plan.summary()}.", "secondary")
        user_request = _plan.priority_text(_default_request)
    _requirements = _plan.requirements_text()
    if deepen:   # Refine box -> "not satisfied / generate again": one extra hard-requirements block (see service/refine_engine.py)
        _requirements = (_requirements + "\n\n" if _requirements else "") + deepen
    # Detect MM module screens — these 5 modules share one component file.
    # Skip ArchitectureAgent folder lookup and fetch the 4 fixed files directly.
    is_mm_screen = is_mm_transaction_screen(module, screen_name)
    try:
        await send_log(ws, f"{tag}fetching source files...", "secondary")
        # GitLab file reads are synchronous. Keep them off the WebSocket event
        # loop so this progress message reaches the browser immediately.
        if is_mm_screen:
            project_context = await asyncio.to_thread(
                fetch_mm_source_context, src, module, screen_name, source_tree,
            )
        else:
            project_context = await asyncio.to_thread(
                _fetch_source_project_context, src, resolved_source, source_tree,
            )
        # Repository folders locate the component and FormJSON; they do not
        # define the ERP menu. The live data-cy scan resolves menu groups.
        project_context["navigation_hint"] = [module, screen_name]
        # remember what the source looked like for this generation; saved when the tests are pushed (source_tracking.py)
        source_tracking.remember_pending(module, screen_name, project_context.get("source_files") or [])
        # screenspec: build the screen spec by code (formjson + rendered HTML + labels + calculated fields + the entity's
        # backend files). Every normal (non-MM) screen; no formjson or any problem -> carry on with the normal analysis.
        screen_spec_data = None
        screen_spec_backend_ok = False
        if not is_mm_screen:
            try:
                _spec_backend = None
                try:
                    _spec_backend = await asyncio.to_thread(_backend_gitlab_service)
                except Exception as _be0:
                    logger.warning("%sbackend repository unavailable for the screen spec (%s) - frontend spec only", tag, _be0)
                screen_spec_data = await asyncio.to_thread(
                    screen_spec.build_screen_spec, src, project_context.get("primary_dir") or resolved_source.dir,
                    project_context.get("source_files", []), source_tree, _spec_backend,
                )
                if not screen_spec_data:
                    locator_context = screen_spec.formjson_locator_context(
                        project_context.get("source_files", []),
                        project_context.get("primary_dir") or resolved_source.dir,
                        source_tree,
                    )
                    if locator_context:
                        await send_log(ws, f"{tag}formjson was not found by the standard path - locating a moved formjson...", "secondary")
                        candidate_path = await formjson_locator_agent.locate(locator_context)
                        if candidate_path:
                            screen_spec_data = await asyncio.to_thread(
                                screen_spec.build_screen_spec, src,
                                project_context.get("primary_dir") or resolved_source.dir,
                                project_context.get("source_files", []), source_tree, _spec_backend,
                                candidate_path,
                            )
                            if screen_spec_data:
                                await send_log(ws, f"{tag}moved formjson verified at {screen_spec_data['formjson_path']}.", "success")
                            else:
                                await send_log(ws, f"{tag}formjson locator suggestion did not match this screen or was invalid - using the normal analysis.", "muted")
                        else:
                            await send_log(ws, f"{tag}no valid moved formjson was identified - using the normal analysis.", "muted")
                    else:
                        await send_log(ws, f"{tag}no formjson found for this screen - using the normal analysis.", "muted")
                if screen_spec_data:
                    screen_spec_data["screen_name"] = screen_name
                    screen_spec_backend_ok = bool(screen_spec_data.get("backend"))
                    project_context["screen_spec"] = screen_spec.compact(screen_spec_data)
                    await send_log(ws, f"{tag}{screen_spec.summary_line(screen_spec_data)}.", "secondary")
            except WebSocketDisconnect:
                raise
            except Exception as _spec_err:
                logger.exception("%sscreen spec failed - continuing without it", tag)
                screen_spec_data = None
                screen_spec_backend_ok = False
                project_context.pop("screen_spec", None)
                await send_log(ws, f"{tag}screen spec skipped ({_spec_err}) - using the normal analysis.", "muted")

        # MM screens use a dedicated budget function, not the generic one.
        # Confirmed in prod logs 2026-10-07 (second occurrence, AFTER the
        # .ts-first ordering fix): the size-based skip-and-continue logic in
        # _enforce_source_char_budget still let both .html files fill the
        # budget ahead of gbmaterialmanagementgrid.component.ts once that
        # single file's real size pushed the running total past the limit —
        # ordering alone wasn't enough, since a dropped item doesn't stop
        # later, smaller items from still being kept. _enforce_mm_source_char_budget
        # fixes this by making both .ts files unconditional and only .html
        # eligible to be dropped.
        if is_mm_screen:
            project_context = _enforce_mm_source_char_budget(project_context)
        else:
            project_context = _enforce_source_char_budget(project_context)
        await send_log(
            ws,
            f"{tag}using {len(project_context.get('source_files', []))} source file(s) for analysis...",
            "secondary",
        )
        logger.info(
            "%sanalysis input primary_dir=%s source_files=%d sample=%s",
            tag,
            project_context.get("primary_dir"),
            len(project_context.get("source_files", [])),
            [f.get("path") for f in project_context.get("source_files", [])[:5]],
        )

        # mmfix: load the C# backend files BEFORE analysis (for MM AND regular screens).
        # The old code fetched them AFTER analysis had already run, so no AI step ever saw them.
        is_composite_screen = resolved_source.resolved_by.startswith("composite-folder")
        source_hints = _extract_source_hints(project_context)
        if is_composite_screen:
            source_hints = list(dict.fromkeys(source_display_fields(
                project_context.get("source_files") or []) + source_hints))[:30]
        try:
            backend_src = await asyncio.to_thread(_backend_gitlab_service)
            backend_files = [] if screen_spec_backend_ok else await asyncio.to_thread(
                fetch_backend_context, backend_src, screen_name, source_hints, is_mm_screen,
            )
            backend_files = fit_backend_files_to_budget(
                project_context, backend_files,
                limit=MM_MAX_SOURCE_CHARS if is_mm_screen else _MAX_SOURCE_CHARS,
            )
            if backend_files:
                project_context["source_files"].extend(backend_files)
                await send_log(ws, f"{tag}added {len(backend_files)} backend file(s) to the analysis input.", "secondary")
            elif not screen_spec_backend_ok:
                await send_log(ws, f"{tag}no backend files matched (or no room in the size budget) - analysing frontend only.", "muted")
        except WebSocketDisconnect:
            raise  # loopfix: the browser is gone - not a backend-fetch problem
        except Exception as _be:
            logger.warning("%sbackend context fetch failed: %s - continuing without it", tag, _be)
            await send_log(ws, f"{tag}backend context unavailable ({_be}) - analysing frontend only.", "muted")

        _bypass, _bypass_why = screen_facts.bypass_applies(screen_spec_data, is_mm_screen)
        project_analysis = None
        if _bypass:
            try:
                project_analysis = screen_facts.build_analysis_from_spec(screen_spec_data, project_context, module, screen_name)
                await send_log(ws, f"{tag}analysis agent skipped ({_bypass_why}) - built the analysis from the screen spec.", "secondary")
            except Exception as _fe:
                logger.exception("%scode-built analysis failed - using the analysis agent", tag)
                project_analysis = None
                await send_log(ws, f"{tag}code-built analysis failed ({_fe}) - running the analysis agent instead.", "muted")
        else:
            logger.info("%sanalysis agent path (%s)", tag, _bypass_why)
        if project_analysis is None:
            await send_log(ws, f"{tag}running project analysis agent...", "secondary")
            project_analysis = await project_analysis_agent.analyze(
                project_context=project_context, user_request=user_request,
            )
        if not is_mm_screen and isinstance(project_analysis, dict) and "error" not in project_analysis:
            project_analysis["create_form_confirmed"] = screen_facts.create_form_confirmed(
                screen_spec_data, project_context.get("source_files") or [],
                project_context.get("primary_dir") or "")
            if project_analysis["create_form_confirmed"] is False:
                from service import screen_behavior
                project_analysis["behavior"] = screen_behavior.extract_behavior(
                    project_context.get("source_files") or [])
        # datacyscan: read the real data-cy values from the running app (normal
        # AND MM screens) and merge them into the analysis. Best-effort: any
        # problem is logged as one line and generation continues as before.
        try:
            await datacy_scan.scan_and_merge(
                project_analysis, module, screen_name,
                lambda text, tone="secondary": send_log(ws, f"{tag}{text}", tone),
                is_mm=is_mm_screen,
                source_files=project_context.get("source_files") or [],
            )
        except WebSocketDisconnect:
            raise
        except Exception as _se:
            logger.warning("%sdata-cy scan failed unexpectedly: %s", tag, _se)
            await send_log(ws, f"{tag}data-cy scan skipped ({_se}) - generating without it.", "muted")
        _scanned_page = next(script_builder._pages(project_analysis), {})
        _dashboard_source = "/dashboard/" in str(project_context.get("primary_dir") or "").lower().replace("\\", "/")
        if _scanned_page.get("live_filter_scan_failed"):
            raise ValueError("the live report filter controls could not be verified; retry the scan before generating dashboard tests")
        _filter_rows = (_scanned_page.get("live_filter") or {}).get("criteria") or []
        _non_date_rows = [row for row in _filter_rows if isinstance(row, dict)
                          and row.get("rendered") and str(row.get("type") or "").upper() != "DATE"]
        if (_dashboard_source and _non_date_rows
                and not any(row.get("data_cy") for row in _non_date_rows)
                and not (_scanned_page.get("live_search") or _scanned_page.get("live_views"))):
            raise ValueError("the report filter rendered non-date controls, but none has a verified selector; "
                             "dashboard tests cannot be generated from date controls alone")
        if (project_analysis.get("create_form_confirmed") is False and _dashboard_source
                and not (report_filter_generation.available(project_analysis)
                         or _scanned_page.get("live_search") or _scanned_page.get("live_views"))):
            raise ValueError("the live dashboard controls could not be verified; retry the scan before generating tests")
        logger.info("%sanalysis output=%s", tag, project_analysis)

        if report_filter_generation.available(project_analysis):
            _criteria = (_scanned_page.get("live_filter") or {}).get("criteria") or []
            await send_log(ws, f"{tag}checking rendered report pickers against DB context...", "secondary")
            _db_filter_candidates = await business_context_agent.find_filter_context(
                module, screen_name, _criteria)
            _matched, _fallback = report_filter_generation.attach_db_candidates(
                project_analysis, _db_filter_candidates)
            await send_log(ws, f"{tag}report filter values: {_matched} live value(s) matched DB; "
                               f"{_fallback} DB candidate(s) available for runtime option checks.", "secondary")
        _filter_feature = report_filter_generation.build_feature(project_analysis, screen_name)
        _filter_only = bool(_filter_feature and not _requirements
                            and not _scanned_page.get("live_search") and not _scanned_page.get("live_views"))
        if _filter_only:
            business_context = None
            await send_log(ws, f"{tag}report filter values use live picker evidence and verified DB candidates; "
                               "no report-result sample records are needed for these scenarios.", "secondary")
        else:
            await send_log(ws, f"{tag}looking up real test data ({len(source_hints)} hint(s) from source)...", "secondary")
            # The screen's component folder and its picklist lookup fields let the
            # DB agent resolve each picklist to a real value via the screen table's
            # foreign keys instead of best-effort guessing from source hints alone.
            _component = (resolved_source.dir.rsplit("/", 1)[-1]
                          if resolved_source and resolved_source.dir else "")
            _lookup_fields = screen_spec.lookup_fields(screen_spec_data)
            # Where each field really reads from, per the screen's own backend
            # query - lets the DB agent resolve fields whose name matches no table.
            _table_map = ((screen_spec_data or {}).get("backend") or {}).get("table_map") or ""
            _field_columns = ((screen_spec_data or {}).get("backend") or {}).get("field_columns") or {}
            if _lookup_fields:
                await send_log(ws, f"{tag}{len(_lookup_fields)} picklist lookup field(s) to resolve from the DB.", "secondary")
            if is_mm_screen:  # mmfix2: fixed lookup list instead of letting the AI hunt (and invent values)
                business_context_result = await asyncio.to_thread(find_mm_test_data, module, screen_name)
            elif is_composite_screen and project_analysis.get("create_form_confirmed") is False:
                composite_result = await asyncio.to_thread(
                    find_composite_context, screen_name, source_hints)
                if composite_result:
                    business_context_result, table_name = composite_result
                    await send_log(ws, f"{tag}business context: source display field verified in {table_name} for this composite screen.", "secondary")
                else:
                    business_context_result = await business_context_agent.find_context(
                        module, screen_name, source_hints, component=_component, lookup_fields=_lookup_fields,
                        table_map=_table_map, field_columns=_field_columns)
            else:
                business_context_result = await business_context_agent.find_context(
                    module, screen_name, source_hints, component=_component, lookup_fields=_lookup_fields,
                        table_map=_table_map, field_columns=_field_columns)
            if "error" in business_context_result:
                suffix = (" — no verified records; read-only search examples require real data."
                          if is_composite_screen and project_analysis.get("create_form_confirmed") is False
                          else " — using placeholder values.")
                await send_log(ws, f"{tag}business context: {business_context_result['error']}{suffix}", "muted")
                business_context = None
            else:
                preview = ", ".join(f"{k}={v!r}" for k, v in list(business_context_result.items())[:3])
                await send_log(ws, f"{tag}business context found: {preview} — spot-check one of these against the DB if unsure.", "success")
                business_context = business_context_result

        if screen_spec_data and isinstance(project_analysis, dict) and "error" not in project_analysis:
            try:
                _sync = screen_spec.sync_spec_with_analysis(screen_spec_data, project_analysis)
                if _sync.get("scan_worked"):
                    await send_log(ws, f"{tag}live page check: {len(_sync['on_page'])} field(s) confirmed on the page"
                                       + (f", {len(_sync['not_on_page'])} not on it ({', '.join(_sync['not_on_page'][:6])})." if _sync["not_on_page"] else "."), "secondary")
                else:
                    await send_log(ws, f"{tag}live page check unavailable (the scan did not resolve the page) - using the formjson only.", "muted")
                _pool = value_gen.build_value_pool(screen_spec_data, business_context)
                _scenario_plan = value_gen.build_scenario_plan(screen_spec_data, _pool)
                project_analysis["screen_spec"] = screen_spec_data
                project_analysis["value_pool"] = _pool
                project_analysis["scenario_plan"] = _scenario_plan
                await send_log(ws, f"{tag}scenario plan: {len(_scenario_plan)} planned row(s) from {len(_pool)} field(s) with real values.", "secondary")
            except WebSocketDisconnect:
                raise
            except Exception:
                logger.exception("%svalue pool / scenario plan failed - generating without them", tag)
                for _k in ("screen_spec", "value_pool", "scenario_plan"):
                    project_analysis.pop(_k, None)

        _page = next(script_builder._pages(project_analysis), {})
        if _filter_only:
            await send_log(ws, f"{tag}building report-filter scenarios from the live scan "
                               f"({len(report_filter_generation.verified_controls(project_analysis))} verified controls, "
                               f"{len(report_filter_generation.selectable_controls(project_analysis))} with an exact live or DB-backed value).",
                           "secondary")
            if not report_filter_generation.selectable_controls(project_analysis):
                _filter_rows = (_page.get("live_filter") or {}).get("criteria") or []
                _had_choices = any(row.get("option_available") for row in _filter_rows if isinstance(row, dict))
                _reason = ("picklist options were seen, but no exact selected display value was captured"
                           if _had_choices else "no exact option value was available from the live picklists or DB context")
                await send_log(ws, f"{tag}{_reason}; value-selection and Apply scenarios were omitted.", "secondary")
        else:
            await send_log(ws, f"{tag}running test case agent...", "secondary")
        _pass_info = None
        test_cases = _filter_feature if _filter_only else None
        _use_passes, _passes_why = feature_passes.applies(project_analysis.get("screen_spec") if isinstance(project_analysis, dict) else None, is_mm_screen)
        if _use_passes and not project_analysis.get("create_form_confirmed"):
            _use_passes, _passes_why = False, "no source-confirmed create form"
        if _use_passes and isinstance(project_analysis, dict) and "error" not in project_analysis:
            try:
                async def _plog(text, _t=tag):
                    await send_log(ws, f"{_t}{text}", "secondary")
                test_cases, _pass_info = await feature_passes.run(
                    test_case_agent, project_context, project_analysis, project_analysis["screen_spec"],
                    business_context, user_request, _plog, requirements=_requirements)
                async def _gap(gaps, current, _i=_pass_info):
                    return await feature_passes.gap_fill(test_case_agent, _i["prefix"], _i["facts"], _i["ledger"], gaps, current,
                                                         _i.get("update_pool_text", ""))
                test_cases, _cov_report = await coverage_loop.run_loop(
                    _pass_info["facts"], test_cases, _gap,
                    lambda cur, new: chunk_analysis.merge_test_case_chunks(cur, [new]) if new.strip() else cur, _plog)
            except WebSocketDisconnect:
                raise
            except Exception as _pe:
                logger.exception("%sfeature passes failed - using the single-call path", tag)
                await send_log(ws, f"{tag}topic passes failed ({_pe}) - using the normal test case generation.", "muted")
                test_cases, _pass_info = None, None
        else:
            logger.info("%sfeature passes not used (%s)", tag, _passes_why)
        # Read-only lists need the list/search/view assertions even when there is no FormJSON.
        _extended = _pass_info is not None or bool(
            isinstance(project_analysis, dict) and not is_mm_screen and
            (project_analysis.get("screen_spec") or project_analysis.get("create_form_confirmed") is False))
        if test_cases is None:
            _why = _passes_why if not _use_passes else "the topic passes failed"
            logger.info("%susing the single-call/chunked generation (%s)", tag, _why)
            await send_log(ws, f"{tag}using the normal single-call test case generation ({_why}).", "muted")
            test_cases = await _run_test_cases_with_chunking(
                project_analysis=project_analysis, user_request=user_request,
                business_context=business_context, tag=tag, ws=ws, extended=_extended, requirements=_requirements,
            )

        # A successful selector scan cannot turn display-only data into editable form controls.
        # Repair the agent output once; never present unsupported dashboard steps as ready.
        test_cases = feature_quality.normalize_read_only_search_steps(test_cases, project_analysis)
        _read_only_issues = feature_quality.read_only_findings(
            test_cases, project_analysis, project_context.get("source_files") or [], business_context)
        if _read_only_issues:
            await send_log(ws, f"{tag}read-only screen check found {len(_read_only_issues)} unsupported step(s); repairing...", "muted")
            repaired = await test_case_agent.repair_test_cases(
                test_cases, "\n".join(f"- {issue}" for issue in _read_only_issues), extended=_extended)
            repaired = feature_quality.normalize_read_only_search_steps(repaired, project_analysis)
            remaining = feature_quality.read_only_findings(
                repaired, project_analysis, project_context.get("source_files") or [], business_context)
            if "Feature:" in repaired and "Scenario Outline" in repaired and not remaining:
                test_cases = repaired
            else:
                fallback = None if _requirements else feature_quality.build_read_only_search_fallback(
                    project_analysis, business_context, screen_name)
                if not fallback:
                    fallback = _filter_feature if not _requirements else None
                if fallback and not feature_quality.read_only_findings(
                        fallback, project_analysis, project_context.get("source_files") or [], business_context):
                    test_cases = fallback
                    await send_log(ws, f"{tag}the read-only agent output was still invalid; built "
                                   + ("list-search scenarios from verified controls and business-context names."
                                      if "I search the list" in fallback else
                                      "report-filter scenarios from the live scan."), "secondary")
                else:
                    raise ValueError("read-only scenarios could not be verified: "
                                     + "; ".join((remaining or _read_only_issues)[:3]))

        # screenspec: how many of the page's fields the scenarios really use (one repair pass when a field is unused).
        # Runs before the verification below, so any repaired rows are verified too.
        if (not _filter_only and screen_spec_data and isinstance(project_analysis, dict)
                and project_analysis.get("screen_spec")):
            try:
                _cov = screen_spec.coverage_report(test_cases, screen_spec_data)
                await send_log(
                    ws, f"{tag}field coverage: {len(_cov['used'])}/{_cov['total']} page field(s) used in the scenarios"
                        + (f" (missing: {', '.join(_cov['missing'])})." if _cov["missing"] else "."),
                    "secondary" if not _cov["missing"] else "muted",
                )
                _calc_names = {f["name"] for f in screen_spec_data["fields"] if f.get("readonly") or f.get("calculated")}
                _fill = [n for n in _cov["missing"] if n not in _calc_names]   # calculated / read-only fields are never filled
                if _fill:
                    _findings = "\n".join(
                        f"- the field '{n}' is on the page but never used in any scenario: add it to the Examples "
                        f"tables (with a value from the Project Analysis) and to the steps." for n in _fill)
                    _repaired = await test_case_agent.repair_test_cases(test_cases, _findings, extended=_extended)
                    _cov2 = screen_spec.coverage_report(_repaired, screen_spec_data)
                    if "Feature:" in _repaired and len(_cov2["missing"]) < len(_cov["missing"]):
                        test_cases = _repaired
                        await send_log(ws, f"{tag}coverage repair: {len(_cov2['used'])}/{_cov2['total']} page field(s) used now.", "secondary")
                    else:
                        await send_log(ws, f"{tag}coverage repair did not help - kept the first version.", "muted")
            except WebSocketDisconnect:
                raise
            except Exception:
                logger.exception("%scoverage check failed - keeping the feature as generated", tag)

        # Every ExpectedResult must be a message that really belongs to this screen;
        # rows that cannot be verified are removed (see service/expected_results.py).
        try:
            test_cases, _er_report = expected_results.verify_feature(test_cases, project_analysis, screen_name)
            for _c, _e in _er_report["dropped"]:
                logger.warning("%sdropped row (unverified expected message): condition=%r expected=%r", tag, _c, _e)
            if _er_report["dropped"]:
                _er_preview = "; ".join(f'{c or "row"}: "{e}"' for c, e in _er_report["dropped"][:3])
                await send_log(
                    ws,
                    f"{tag}removed {len(_er_report['dropped'])} test row(s) whose expected message could not be "
                    f"verified for this screen ({_er_preview}{' ...' if len(_er_report['dropped']) > 3 else ''}).",
                    "secondary",
                )
            elif _er_report["note"]:
                await send_log(ws, f"{tag}{_er_report['note']}.", "muted")
        except WebSocketDisconnect:
            raise
        except Exception:
            logger.exception("%sexpected-result check failed - keeping the feature as generated", tag)

        # Deterministic clean-up of the generated feature (service/feature_quality.py): real field
        # labels in messages, correct "field missing" rows, no duplicate rows, update / delete
        # scenarios that use records this file created, delete split into confirm / cancel.
        # Best-effort: on any problem the feature is kept exactly as it was.
        try:
            _fq_controls = script_builder.controls_from_analysis(project_analysis)
            if _extended:
                test_cases, _fq_report = feature_passes.refine_protecting_extended(
                    test_cases, lambda _t: feature_quality.refine_feature(_t, project_analysis, _fq_controls))
            else:
                test_cases, _fq_report = feature_quality.refine_feature(test_cases, project_analysis, _fq_controls)
            for _fq_note in _fq_report["notes"]:
                await send_log(ws, f"{tag}{_fq_note}.", "secondary")
        except WebSocketDisconnect:
            raise
        except Exception:
            logger.exception("%sfeature clean-up failed - keeping the feature as generated", tag)

        # Code-only repair of what the passes cannot see of each other (service/feature_fixer.py): unique record
        # codes, "new record field" steps, rows the screen cannot run, delete order, rebuilt open-existing / list
        # scenarios. It needs the extended step vocabulary, so it runs for every screen that has a formjson spec.
        _fixer_unresolved_assertions = []
        _fixer_unresolved_actions = []
        if _extended and not _filter_only:
            try:
                from service import screen_behavior as _screen_behavior
                _ff_behavior = (project_analysis.get("behavior") if isinstance(project_analysis, dict) else None) \
                    or _screen_behavior.extract_behavior(project_context.get("source_files") or [])
                test_cases, _ff_report = feature_fixer.fix_feature(
                    test_cases, project_analysis, _ff_behavior, script_builder.controls_from_analysis(project_analysis))
                _fixer_unresolved_assertions = _ff_report.get("unresolved_assertions") or []
                _fixer_unresolved_actions = _ff_report.get("unresolved_actions") or []
                for _ff_note in _ff_report["notes"][:25]:
                    await send_log(ws, f"{tag}{_ff_note}.", "secondary")
                if len(_ff_report["notes"]) > 25:
                    await send_log(ws, f"{tag}... and {len(_ff_report['notes']) - 25} more fix(es) - see the backend log.", "muted")
                for _ff_note in _ff_report["notes"]:
                    logger.info("%sfeature fixer: %s", tag, _ff_note)
                if _fixer_unresolved_assertions or _fixer_unresolved_actions:
                    await send_log(ws, f"{tag}{len(_fixer_unresolved_assertions)} assertion(s) and {len(_fixer_unresolved_actions)} action(s) could not be translated and need review in the validation results.", "danger")
            except WebSocketDisconnect:
                raise
            except Exception:
                logger.exception("%sfeature fixer failed - keeping the feature as it was", tag)

        if _filter_feature and not _filter_only:
            test_cases, _removed_filter = report_filter_generation.merge_feature(test_cases, _filter_feature)
            await send_log(ws, f"{tag}added verified report-filter scenarios"
                               + (f"; removed {_removed_filter} unsupported or action-only draft outline(s)"
                                  if _removed_filter else "") + ".", "secondary")

        test_cases, added_views = feature_quality.add_verified_view_scenarios(test_cases, project_analysis)
        if added_views:
            await send_log(ws, f"{tag}added view scenarios from source-backed controls verified by the live scan: "
                           + ", ".join(added_views) + ".", "secondary")

        automation_contract = _build_automation_contract(project_analysis)
        # The script is built by code from the verified (scan-merged) data-cy values -
        # see service/script_builder.py. The feature is first made to use the step
        # sentence that matches each field's real control type, so the two files agree.
        controls = script_builder.controls_from_analysis(project_analysis)
        script_locked = False
        generated_script = ""
        try:
            test_cases = script_builder.normalize_feature(test_cases, controls)
            generated_script = script_builder.build_script(project_analysis)
            if _filter_feature:
                generated_script = report_filter_generation.add_script_steps(generated_script, project_analysis)
            script_locked = True
            if _extended:
                generated_script = await _add_extended_steps(
                    ws, tag, test_cases, generated_script, project_context, project_analysis)
            kinds: dict[str, int] = {}
            for info in controls.values():
                kinds[info["kind"]] = kinds.get(info["kind"], 0) + 1
            summary = ", ".join(f"{n} {k}" for k, n in sorted(kinds.items())) or "none"
            live_search = next((page.get("live_search") for page in script_builder._pages(project_analysis)
                                if isinstance(page.get("live_search"), dict) and page["live_search"].get("data_cy")), None)
            search_note = " and 1 verified list search control" if live_search else ""
            live_views = next((page.get("live_views") for page in script_builder._pages(project_analysis)
                               if isinstance(page.get("live_views"), dict) and page["live_views"]), None)
            view_note = f" and {len(live_views)} verified view control(s)" if live_views else ""
            filter_note = (f" and {len(report_filter_generation.verified_controls(project_analysis))} verified report filter control(s)"
                           if _filter_feature else "")
            await send_log(ws, f"{tag}script built from {len(controls)} verified form control(s) ({summary}){search_note}{view_note}{filter_note}.", "success")
            if not controls and not live_search and not live_views and not _filter_feature:
                await send_log(ws, f"{tag}no verified data-cy found for this screen - field steps will use the QC naming convention.", "muted")
        except Exception:
            if _filter_feature:
                raise  # verified filter steps must never fall back to guessed agent locators
            logger.exception("%sscript builder failed - falling back to the script agent", tag)
            await send_log(ws, f"{tag}code-built script failed - falling back to the script agent...", "muted")
        if not script_locked:
            locator_map = _build_locator_map(project_analysis)
            await send_log(ws, f"{tag}running script generate agent ({len(locator_map)} known locator(s))...", "secondary")
            generated_script = await script_generate_agent.generate_script(
                test_cases=test_cases,
                locator_map=locator_map,
                automation_contract=automation_contract,
            )
            # the AI-written script can leave out a button step: make the feature use the exact
            # button sentences and add any definition that is missing
            try:
                test_cases = script_builder.normalize_button_steps(test_cases)
                generated_script = script_builder.ensure_button_steps(test_cases, generated_script)
            except Exception:
                logger.exception("%sbutton step safety net failed - keeping the script as generated", tag)

        test_cases, generated_script, step_findings, step_repaired = await _step_check_and_repair(
            tag, test_cases, generated_script, automation_contract,
            controls=controls if script_locked else None, script_locked=script_locked, extended=_extended,
        )
        if _filter_feature and step_checker.has_critical(step_findings):
            raise ValueError("verified report-filter steps did not match the generated script")

        # scenarios / values / comment lines the user asked for: make sure they are really in the files
        test_cases, generated_script = await _enforce_user_requirements(ws, tag, _plan, test_cases, generated_script)

        report_filter_generation.validate_feature(test_cases, project_analysis)

        test_cases = feature_quality.normalize_read_only_search_steps(test_cases, project_analysis)
        _read_only_issues = feature_quality.read_only_findings(
            test_cases, project_analysis, project_context.get("source_files") or [], business_context)
        if _read_only_issues:
            raise ValueError(
                "read-only screen checks failed after feature refinement: "
                + "; ".join(_read_only_issues[:3]))

        await send_log(ws, f"{tag}running validate agent...", "secondary")
        validation_result = await validate_agent.validate(
            test_cases=test_cases, generated_script=generated_script,
        )
        validation_result = _merge_step_findings(validation_result, step_findings, step_repaired)
        if _fixer_unresolved_assertions or _fixer_unresolved_actions:
            for item in _fixer_unresolved_assertions[:20]:
                validation_result.setdefault("findings", []).append({
                    "severity": "major", "area": "assertions",
                    "scenario_or_step": item["scenario"],
                    "description": f"An assertion was removed because no supported step matched: {item['step']}",
                    "recommendation": "Add a supported assertion for this scenario before relying on its result.",
                })
            for item in _fixer_unresolved_actions[:20]:
                validation_result.setdefault("findings", []).append({
                    "severity": "major", "area": "actions",
                    "scenario_or_step": item["scenario"],
                    "description": f"An action was removed because no supported step matched: {item['step']}",
                    "recommendation": "Add a supported action step for this scenario before relying on its result.",
                })
            if validation_result.get("overall_verdict") in (None, "pass"):
                validation_result["overall_verdict"] = "pass_with_warnings"
    except WebSocketDisconnect:
        logger.warning("%sclient disconnected during generation - stopping", tag)
        raise
    except Exception as e:
        logger.exception("generate pipeline failed for %s", screen_name)
        await send_log(ws, f"{tag}generation failed: {e}", "danger")
        return None

    return {"feature": test_cases, "script": generated_script, "validation": validation_result}


async def handle_generate(ws: WebSocket, session: dict, msg: dict):
    """Single-screen generate — UNCHANGED. The conflict popup
    (Replace/Append/Cancel) still applies here, since this is a single,
    supervised, foreground action a person is actively watching."""
    module       = (msg.get("module")  or "").strip()
    screen       = (msg.get("screen")  or "").strip()
    scope        = (msg.get("scope")   or "screen").strip()
    user_request = (msg.get("request") or "").strip()

    if not module:
        await send_error(ws, "module is required.")
        return
    if not screen:
        await send_error(ws, "module and screen are required.")
        return

    session["module"], session["screen"], session["scope"] = module, screen, "screen"
    session["origin"] = "generate"
    session["gen_mode"] = "new"
    session["pushed"] = False
    session.pop("pending_generate", None)

    await send_status(ws, "resolving")

    await send_log(ws, "checking the QC repo for existing tests...", "secondary")
    out_tree = None
    out_gl   = None
    try:
        # Tree listing is paginated and can be slow for a large repository.
        # A worker thread keeps the WebSocket responsive while it runs.
        out_gl   = await asyncio.to_thread(_gitlab_service)
        out_tree = await asyncio.to_thread(out_gl.get_repo_tree)
    except Exception as e:
        await send_log(ws, f"could not check output repo ({e}) — will resolve path on approve.", "muted")

    resolved_output = None
    existed = False
    existing_feature = existing_script = None
    if out_tree is not None:
        resolved_output, existed, existing_feature, existing_script = await _check_output_existing(out_gl, out_tree, module, screen)

    if existed:
        session["pending_generate"] = {
            "module": module, "screen": screen, "scope": "screen", "user_request": user_request,
            "resolved_output": resolved_output,
            "existing_feature": existing_feature, "existing_script": existing_script,
        }
        await send_log(ws, f"existing tests found at {resolved_output.dir} — choose Replace or Append before continuing.", "accent")
        await send_log(ws, "checking whether the source code changed since these tests were generated...", "secondary")
        source_check = await asyncio.to_thread(source_tracking.check, module, screen)
        await ws.send_json({
            "type": "conflict",
            "scope": "screen",
            "conflicts": [{"name": screen, "existing_feature": existing_feature, "existing_script": existing_script,
                           "source_check": source_check}],
            "new_count": 0,
        })
        await send_status(ws, "awaiting_conflict")
        return

    await send_log(ws, "reading source repo structure...", "secondary")
    try:
        src      = await asyncio.to_thread(_source_gitlab_service)
        src_tree = await asyncio.to_thread(src.get_repo_tree)
    except Exception as e:
        await send_error(ws, f"source gitlab connection failed: {e}")
        return

    await send_log(ws, f"scanned {len(src_tree)} source files — looking for {module} / {screen}...", "secondary")

    filtered_src_tree = filter_tree_by_module(src_tree, module)
    # MM modules share one component — skip ArchitectureAgent folder lookup.
    # resolved_source is unused for these; _generate_one_screen detects the
    # module and fetches the 4 fixed files directly via fetch_mm_source_context.
    if is_mm_transaction_screen(module, screen):
        resolved_source = None
        await send_log(ws, f"MM module detected — using shared materialmanagement component for {module} / {screen}.", "secondary")
    else:
        resolved_source = (resolve_source_screen_cross_module_exact(src_tree, module, screen)
                           if is_mm_module(module) else None)
        if resolved_source is None:
            resolved_source = await resolve_source_screen_precise(filtered_src_tree, module, screen)
        if resolved_source is None:
            resolved_source = resolve_source_screen_cross_module_exact(src_tree, module, screen)
        if resolved_source is None:
            await send_log(ws, f"no source files found for '{module} / {screen}' in the source repo.", "danger")
            await send_status(ws, "not_found")
            return
        if resolved_source.ambiguous:
            await send_log(ws, f"more than one close match ({resolved_source.resolved_by}) — picked {resolved_source.dir}. Double-check.", "accent")
        else:
            await send_log(ws, f"matched source {resolved_source.dir} via {resolved_source.resolved_by}", "success")

    user_request = user_request or f"Generate Cypress tests for the {screen} screen in the {module} module."

    outcome = await _generate_one_screen(ws, src, module, screen, resolved_source, user_request, source_tree=src_tree)
    if outcome is None:
        await send_error(ws, "generation failed.")
        return

    session["feature"] = outcome["feature"]
    session["script"]  = outcome["script"]
    session.pop("screens", None)

    resolved = resolved_output or build_new_path(module, screen)
    await send_log(ws, f"new screen — will create at {resolved.dir} on approve.", "secondary")
    session["resolved"] = resolved

    await send_log(ws, "generated — review below.", "success")
    await send_artifacts(ws, session, validation=outcome["validation"])
    await send_status(ws, "awaiting_approval")


async def handle_generate_decision(ws: WebSocket, session: dict, msg: dict):
    """Only reachable from the single-screen conflict popup now."""
    pending = session.get("pending_generate")
    if not pending:
        await send_error(ws, "nothing waiting on a replace/append decision.")
        return

    decision       = (msg.get("decision") or "").strip().lower()
    append_request = (msg.get("append_request") or "").strip()

    if decision not in ("replace", "append"):
        await send_error(ws, "decision must be 'replace' or 'append'.")
        return
    if decision == "append" and not append_request:
        await send_error(ws, "describe what you want to add.")
        return

    session["gen_mode"] = decision          # "replace" or "append" - used for the screen's history line
    module       = pending["module"]
    user_request = pending["user_request"]
    screen          = pending["screen"]
    resolved_output = pending["resolved_output"]
    validation      = None

    await send_status(ws, "resolving")

    if decision == "replace":
        try:
            src      = await asyncio.to_thread(_source_gitlab_service)  # loopfix: was blocking the event loop for minutes -> ping timeout -> socket closed
            src_tree = await asyncio.to_thread(src.get_repo_tree)
        except Exception as e:
            await send_error(ws, f"source gitlab connection failed: {e}")
            session.pop("pending_generate", None)
            return

        await send_log(ws, f"scanned {len(src_tree)} source files — looking for {module} / {screen}...", "secondary")
        filtered_src_tree = filter_tree_by_module(src_tree, module)
        if is_mm_transaction_screen(module, screen):
            resolved_source = None
            await send_log(ws, f"MM module detected — using shared materialmanagement component for {module} / {screen}.", "secondary")
        else:
            resolved_source = (resolve_source_screen_cross_module_exact(src_tree, module, screen)
                               if is_mm_module(module) else None)
            if resolved_source is None:
                resolved_source = await resolve_source_screen_precise(filtered_src_tree, module, screen)
            if resolved_source is None:
                resolved_source = resolve_source_screen_cross_module_exact(src_tree, module, screen)
            if resolved_source is None:
                await send_error(ws, f"no source files found for '{module} / {screen}' in the source repo.")
                session.pop("pending_generate", None)
                return
            if resolved_source.ambiguous:
                await send_log(ws, f"more than one close match ({resolved_source.resolved_by}) — picked {resolved_source.dir}. Double-check.", "accent")
            else:
                await send_log(ws, f"matched source {resolved_source.dir} via {resolved_source.resolved_by}", "success")

        request = user_request or f"Generate Cypress tests for the {screen} screen in the {module} module."
        outcome = await _generate_one_screen(ws, src, module, screen, resolved_source, request, source_tree=src_tree)
        if outcome is None:
            await send_error(ws, "generation failed.")
            session.pop("pending_generate", None)
            return
        session["feature"] = outcome["feature"]
        session["script"]  = outcome["script"]
        validation = outcome["validation"]
        await send_log(ws, f"will replace existing tests at {resolved_output.dir} on approve.", "secondary")
    else:
        await send_log(ws, "appending to existing tests...", "accent")
        result = await _append_one_screen(
            pending["existing_feature"], pending["existing_script"], append_request, label=f"{module}/{screen}",
        )
        if not result or "error" in result:
            await send_error(ws, f"could not apply that addition — {result.get('error') if result else 'unknown error'}")
            session.pop("pending_generate", None)
            return
        session["feature"] = result["feature_file"]
        session["script"]  = result["script"]
        await send_log(ws, result.get("summary", "addition applied"), "success")
        for _m in result.get("skipped") or []:
            await send_log(ws, f"skipped {_m}", "danger")

    session["resolved"] = resolved_output
    session.pop("screens", None)
    session.pop("pending_generate", None)

    await send_log(ws, "ready — review below.", "success")
    await send_artifacts(ws, session, validation=validation)
    await send_status(ws, "awaiting_approval")


# ----------------------------------------------------------------------
# Whole-module GENERATE — unattended two-step flow.
#
# Step 1: "discover" resolves every screen across every queued module and
#   checks the QC repo for which ones already have tests. Nothing is
#   generated yet — this is a fast, read-only pass so the person can see
#   what a sweep is about to do before committing to it.
#
# Step 2: "start_sweep" runs the actual generation for everything found
#   in step 1, straight through with no per-screen or per-module pause:
#   existing screens are auto-replaced (no Replace/Append/Cancel prompt),
#   new screens are generated fresh. Ends in ONE merged screen list
#   across every module, ready for per-screen Approve & Push.
# ----------------------------------------------------------------------
async def handle_discover(ws: WebSocket, session: dict, msg: dict):
    modules = [m.strip() for m in (msg.get("modules") or []) if m.strip()]
    user_request = (msg.get("request") or "").strip()

    if not modules:
        await send_error(ws, "at least one module is required.")
        return

    session["scope"] = "module"
    session["origin"] = "generate"
    session["pushed"] = False
    session.pop("pending_generate", None)
    session.pop("screens", None)
    session.pop("module_batches", None)

    await send_status(ws, "resolving")

    await send_log(ws, "checking the QC repo for existing tests...", "secondary")
    out_tree = None
    out_gl   = None
    try:
        out_gl   = await asyncio.to_thread(_gitlab_service)
        out_tree = await asyncio.to_thread(out_gl.get_repo_tree)
    except Exception as e:
        await send_log(ws, f"could not check output repo ({e}) — every screen will be treated as new.", "muted")

    try:
        src      = await asyncio.to_thread(_source_gitlab_service)
        src_tree = await asyncio.to_thread(src.get_repo_tree)
    except Exception as e:
        await send_error(ws, f"source gitlab connection failed: {e}")
        return

    per_module = {}
    summary_modules = []
    grand_total = grand_new = grand_existing = 0

    for module in modules:
        await send_log(ws, f"[{module}] scanning source repo for screens...", "secondary")
        filtered_src_tree = filter_tree_by_module(src_tree, module)
        candidates = await resolve_source_module_screens_precise(filtered_src_tree, module, src)
        if not candidates:
            reason = ("registered source screens could not be verified (check the component registry and source tree)"
                      if source_screen_discovery.has_project_alias(module) else "no source screens found")
            await send_log(ws, f"[{module}] {reason} — skipping.", "danger")
            summary_modules.append({"module": module, "total": 0, "new": 0, "existing": 0, "screens": []})
            continue

        fresh = []
        conflicts = {}
        screen_summaries = []
        for c in candidates:
            screen_name = c.dir.rsplit("/", 1)[-1]
            if out_tree is not None:
                resolved, existed, ef, es = await _check_output_existing(out_gl, out_tree, module, screen_name)
            else:
                resolved, existed, ef, es = build_new_path(module, screen_name), False, None, None
            screen_summaries.append({"name": screen_name, "existing": existed})
            if existed:
                conflicts[screen_name] = {"resolved": resolved, "existing_feature": ef, "existing_script": es, "source": c}
            else:
                # Keep the tree-aware path resolved here (build_new_path saw out_tree),
                # so the sweep reuses the existing module folder instead of re-deriving it.
                fresh.append((screen_name, c, resolved))

        per_module[module] = {"fresh": fresh, "conflicts": conflicts, "candidates": candidates}
        new_count = len(fresh)
        existing_count = len(conflicts)
        summary_modules.append({
            "module": module, "total": new_count + existing_count,
            "new": new_count, "existing": existing_count, "screens": screen_summaries,
        })
        grand_total += new_count + existing_count
        grand_new += new_count
        grand_existing += existing_count
        await send_log(
            ws,
            f"[{module}] {new_count + existing_count} screen(s) — {new_count} new, {existing_count} existing.",
            "success",
        )

    if grand_total == 0:
        await send_log(ws, "no screens found across the queued modules.", "danger")
        await send_status(ws, "not_found")
        return

    session["pending_sweep"] = {"modules": modules, "user_request": user_request, "per_module": per_module}

    await ws.send_json({
        "type": "discovery",
        "modules": summary_modules,
        "grand": {"total": grand_total, "new": grand_new, "existing": grand_existing},
    })
    await send_status(ws, "awaiting_sweep_confirm")


async def handle_start_sweep(ws: WebSocket, session: dict, msg: dict):
    """Runs the unattended sweep. `decision` controls what happens to
    screens that already have existing tests (mdata["conflicts"]):
      - "replace" (default): regenerate from source and overwrite, same
        as before.
      - "append": apply ONE instruction (append_request) to every
        conflicting screen's existing feature/script via the append
        agent — the same instruction is reused across all of them,
        since there's no one there to type a per-screen note overnight.
    New screens (mdata["fresh"]) are always generated fresh either way.
    Still fully unattended: no per-screen or per-module pause regardless
    of decision."""
    pending = session.get("pending_sweep")
    if not pending:
        await send_error(ws, "nothing queued for a sweep — run Discover first.")
        return

    decision       = (msg.get("decision") or "replace").strip().lower()
    append_request = (msg.get("append_request") or "").strip()
    if decision not in ("replace", "append"):
        await send_error(ws, "decision must be 'replace' or 'append'.")
        return
    if decision == "append" and not append_request:
        await send_error(ws, "describe what should be added to the existing screens.")
        return

    modules      = pending["modules"]
    user_request = pending["user_request"]
    per_module   = pending["per_module"]

    if decision == "append":
        total_fresh = sum(len(per_module.get(m, {}).get("fresh", [])) for m in modules)
        if total_fresh > 0:
            await send_error(
                ws,
                f"{total_fresh} screen(s) in this sweep are new and have no existing tests to "
                f"append to — use Replace instead, or re-run Discover after narrowing the queue "
                f"to modules where every screen already has tests.",
            )
            return

    session.pop("pending_sweep", None)
    await send_status(ws, "running")

    try:
        src = await asyncio.to_thread(_source_gitlab_service)
    except Exception as e:
        await send_error(ws, f"source gitlab connection failed: {e}")
        return

    all_screens: list = []
    module_batches: dict[str, list] = {}

    for module in modules:
        mdata = per_module.get(module)
        if not mdata:
            continue

        module_screens = []

        for screen_name, c, resolved in mdata["fresh"]:
            screen_request = user_request or f"Generate Cypress tests for the {screen_name} screen in the {module} module."
            outcome = await _generate_one_screen(ws, src, module, screen_name, c, screen_request, label=f"{module}/{screen_name}")
            if outcome is None:
                continue
            await send_log(ws, f"[{module}/{screen_name}] new — will create at {resolved.dir}.", "secondary")
            module_screens.append({
                "resolved": resolved, "feature": outcome["feature"], "script": outcome["script"],
                "module": module, "moduleIndex": len(module_screens), "pushed": False,
            })

        for screen_name, c in mdata["conflicts"].items():
            if decision == "replace":
                screen_request = user_request or f"Generate Cypress tests for the {screen_name} screen in the {module} module."
                outcome = await _generate_one_screen(ws, src, module, screen_name, c["source"], screen_request, label=f"{module}/{screen_name}")
                if outcome is None:
                    continue
                await send_log(ws, f"[{module}/{screen_name}] existing tests found — auto-replacing at {c['resolved'].dir}.", "secondary")
                module_screens.append({
                    "resolved": c["resolved"], "feature": outcome["feature"], "script": outcome["script"],
                    "module": module, "moduleIndex": len(module_screens), "pushed": False,
                })
            else:
                await send_log(ws, f"[{module}/{screen_name}] appending to existing tests...", "secondary")
                result = await _append_one_screen(c["existing_feature"], c["existing_script"], append_request, label=f"{module}/{screen_name}")
                if not result or "error" in result:
                    await send_log(ws, f"[{module}/{screen_name}] append failed — {result.get('error') if result else 'unknown error'} — skipping.", "danger")
                    continue
                await send_log(ws, f"[{module}/{screen_name}] {result.get('summary', 'appended')}", "success")
                for _m in result.get("skipped") or []:
                    await send_log(ws, f"[{module}/{screen_name}] skipped {_m}", "danger")
                module_screens.append({
                    "resolved": c["resolved"], "feature": result["feature_file"], "script": result["script"],
                    "module": module, "moduleIndex": len(module_screens), "pushed": False,
                })

        if module_screens:
            module_batches[module] = module_screens
            all_screens.extend(module_screens)
            await send_log(ws, f"[{module}] {len(module_screens)} screen(s) ready.", "success")
        else:
            await send_log(ws, f"[{module}] no screens could be generated.", "danger")

    if not all_screens:
        await send_log(ws, "sweep finished — nothing could be generated across the queued modules.", "danger")
        await send_status(ws, "not_found")
        return

    session["screens"] = all_screens
    session["module_batches"] = module_batches
    session.pop("feature", None)
    session.pop("script", None)
    session.pop("resolved", None)

    await send_log(
        ws,
        f"sweep complete — {len(all_screens)} screen(s) across {len(module_batches)} module(s). "
        f"Review each below and Approve & Push individually.",
        "success",
    )
    await send_artifacts(ws, session)
    await send_status(ws, "awaiting_approval")


async def handle_approve(ws: WebSocket, session: dict, msg: dict | None = None):
    """Approves and pushes to GitLab.

    Module scope is now PER SCREEN: msg.module + msg.index identify
    exactly one screen inside session["module_batches"][module] (or
    session["screens"] if module_batches isn't populated, e.g. the older
    single-batch fetch path). Only that one screen is pushed; the rest of
    the merged list is untouched and stays available for its own
    Approve & Push later. This replaces the old whole-module-at-once push.
    """
    msg = msg or {}

    if session.get("scope") == "module" and (session.get("screens") or session.get("module_batches")):
        target_module = msg.get("module") or session.get("module")
        batches = session.get("module_batches") or {}
        screens_list = batches.get(target_module) if target_module in batches else session.get("screens")

        if not screens_list:
            await send_error(ws, f"no fetched/generated screens found for module '{target_module}'.")
            return

        index = msg.get("index")
        if not isinstance(index, int) or index < 0 or index >= len(screens_list):
            await send_error(ws, "no screen selected to approve — pick one from the list first.")
            return

        entry = screens_list[index]
        if isinstance(msg.get("feature"), str):
            entry["feature"] = msg["feature"]
        # msg["script"] is deliberately ignored: the script is built by code and is not editable.

        resolved = entry["resolved"]
        await send_status(ws, "running")
        try:
            gl = _gitlab_service()
            gl.create_or_update_file(
                resolved.feature_path, entry["feature"],
                commit_message=f"QC: add/update feature file for {target_module}/{resolved.slug}",
            )
            gl.create_or_update_file(
                resolved.script_path, entry["script"],
                commit_message=f"QC: add/update cypress script for {target_module}/{resolved.slug}",
            )
        except Exception as e:
            await send_error(ws, f"gitlab push failed: {e}")
            return

        entry["pushed"] = True
        await send_log(ws, f"pushed {target_module}/{resolved.slug} to gitlab.", "success")
        await _log_screen_push(session, target_module, resolved.slug)
        await send_artifacts(ws, session)
        await send_status(ws, "awaiting_approval" if any(not s.get("pushed") for s in screens_list) else "awaiting_review")
        return

    if not session.get("feature") or not session.get("script") or not session.get("resolved"):
        await send_error(ws, "nothing to approve — generate something first.")
        return

    edited_feature = msg.get("feature")
    # msg["script"] is deliberately ignored: the script is built by code and is not editable.
    if isinstance(edited_feature, str):
        session["feature"] = edited_feature

    resolved = session["resolved"]
    await send_status(ws, "running")

    try:
        gl = _gitlab_service()
        gl.create_or_update_file(
            resolved.feature_path, session["feature"],
            commit_message=f"QC: add/update feature file for {session.get('module')}/{session.get('screen')}",
        )
        gl.create_or_update_file(
            resolved.script_path, session["script"],
            commit_message=f"QC: add/update cypress script for {session.get('module')}/{session.get('screen')}",
        )
    except Exception as e:
        await send_error(ws, f"gitlab push failed: {e}")
        return

    session["pushed"] = True
    await send_log(ws, f"pushed to gitlab at {resolved.dir}", "success")
    await _log_screen_push(session, session.get("module") or "", session.get("screen") or getattr(resolved, "slug", ""))
    await send_artifacts(ws, session)
    await send_status(ws, "awaiting_review")


async def handle_approve_all(ws: WebSocket, session: dict, msg: dict | None = None):
    """Bulk counterpart to handle_approve — pushes EVERY not-yet-pushed
    screen across every module in the merged sweep list, one after
    another, using whatever content is currently in each entry (any
    inline edits already saved via a prior single-screen edit are
    included since they're written straight into the entry, same as the
    per-screen approve path). Only meaningful in module scope."""
    if session.get("scope") != "module" or not session.get("screens"):
        await send_error(ws, "nothing to approve — generate or fetch a module first.")
        return

    screens_list = session["screens"]
    pending = [s for s in screens_list if not s.get("pushed")]
    if not pending:
        await send_error(ws, "everything has already been pushed.")
        return

    await send_status(ws, "running")
    try:
        gl = _gitlab_service()
    except Exception as e:
        await send_error(ws, f"gitlab connection failed: {e}")
        return

    pushed_count = 0
    for entry in pending:
        resolved = entry["resolved"]
        module   = entry.get("module") or session.get("module")
        try:
            gl.create_or_update_file(
                resolved.feature_path, entry["feature"],
                commit_message=f"QC: add/update feature file for {module}/{resolved.slug}",
            )
            gl.create_or_update_file(
                resolved.script_path, entry["script"],
                commit_message=f"QC: add/update cypress script for {module}/{resolved.slug}",
            )
        except Exception as e:
            await send_log(ws, f"[{module}/{resolved.slug}] push failed: {e} — skipping.", "danger")
            continue
        entry["pushed"] = True
        pushed_count += 1
        await send_log(ws, f"[{module}/{resolved.slug}] pushed.", "success")
        await _log_screen_push(session, module, resolved.slug)

    await send_log(ws, f"pushed {pushed_count}/{len(pending)} screen(s) to gitlab.", "success")
    await send_artifacts(ws, session)
    await send_status(ws, "awaiting_approval" if any(not s.get("pushed") for s in screens_list) else "awaiting_review")


async def handle_reject_screen(ws: WebSocket, session: dict, msg: dict):
    """Drops ONE screen from the merged sweep list — msg.module +
    msg.index identify it the same way handle_approve does. The rest of
    the list, and their pushed/unpushed state, is untouched. If that was
    the last screen left, the session falls back to idle/not_found the
    same way an empty sweep result would."""
    if session.get("scope") != "module" or not session.get("screens"):
        await send_error(ws, "nothing to reject.")
        return

    target_module = msg.get("module") or session.get("module")
    batches = session.get("module_batches") or {}
    screens_list = batches.get(target_module) if target_module in batches else session.get("screens")
    index = msg.get("index")

    if not screens_list or not isinstance(index, int) or index < 0 or index >= len(screens_list):
        await send_error(ws, "no screen selected to reject.")
        return

    removed = screens_list.pop(index)
    # Re-number moduleIndex for the remaining entries in this module's
    # batch so future approve/reject-by-index calls still line up.
    for i, s in enumerate(screens_list):
        s["moduleIndex"] = i

    # session["screens"] is the flat merged view across all modules —
    # remove the same object from there too if it's a different list.
    flat = session.get("screens")
    if flat is not None and flat is not screens_list and removed in flat:
        flat.remove(removed)

    if not session.get("screens"):
        await send_log(ws, "rejected — no screens left in the list.", "muted")
        session.pop("screens", None)
        session.pop("module_batches", None)
        await send_status(ws, "not_found")
        return

    await send_log(ws, f"rejected {target_module}/{removed['resolved'].slug} — removed from the list.", "muted")
    await send_artifacts(ws, session)
    await send_status(ws, "awaiting_approval" if any(not s.get("pushed") for s in session["screens"]) else "awaiting_review")


async def _fetch_shared_fixtures(ws: WebSocket) -> dict:
    fixtures = {}
    try:
        # GitLab calls are synchronous; keep them off the event loop so logs keep streaming.
        out_gl = await asyncio.to_thread(_gitlab_service)
        content = await asyncio.to_thread(out_gl.fetch_file, "fixtures/validation-error-message.json")
        if content:
            fixtures["validation-error-message.json"] = content
    except Exception as e:
        await send_log(
            ws,
            f"could not fetch shared fixtures from the QC repo ({e}) — "
            f"screens using cy.fixture() may fail.",
            "muted",
        )
    return fixtures


async def handle_set_env(ws: WebSocket, session: dict, msg: dict):
    base_url  = (msg.get("baseUrl")  or "").strip()
    db_name   = (msg.get("dbName")   or "").strip()
    user_name = (msg.get("userName") or "").strip()
    password  = msg.get("password") or ""

    missing = [name for name, val in (
        ("baseUrl", base_url), ("dbName", db_name),
        ("userName", user_name), ("password", password),
    ) if not val]
    if missing:
        await send_error(ws, f"test environment config incomplete — missing: {', '.join(missing)}.")
        return

    session["test_env"] = {
        "baseUrl": base_url, "dbName": db_name,
        "userName": user_name, "password": password,
    }
    await send_log(ws, f"test environment set — {base_url} (db={db_name}, user={user_name}).", "success")
    await ws.send_json({
        "type":     "env_set",
        "baseUrl":  base_url,
        "dbName":   db_name,
        "userName": user_name,
    })

# chg-patch-applied
async def handle_run(ws: WebSocket, session: dict):
    if not session.get("test_env"):
        await send_error(
            ws,
            "no test environment set — set baseUrl / db / username / password before running.",
        )
        await send_status(ws, "awaiting_review")  # frontend: re-enable the Run button
        return

    if session.get("scope") == "module" and session.get("screens"):
        screens = session["screens"]

        if (session.get("origin") == "generate" or any(s.get("modified") for s in screens)) and not all(s.get("pushed") for s in screens):
            await send_error(ws, "approve & push every screen before running.")
            await send_status(ws, "awaiting_approval")  # frontend: re-enable the Run button
            return

        clear_screenshot_stash()
        session["run_results"] = []

        await send_status(ws, "running")
        await send_log(ws, f"cypress: running {len(screens)} screen(s) across the merged list...", "secondary")

        fixtures = await _fetch_shared_fixtures(ws)

        summary = []
        stats_by_label: dict = {}
        for i, s in enumerate(screens, start=1):
            resolved = s["resolved"]
            slug     = resolved.slug
            label    = f"{s.get('module', '')}/{resolved.dir}" if s.get("module") else resolved.dir

            await send_log(ws, f"[{i}/{len(screens)}] {label} — preparing workspace...", "secondary")
            await send_log(ws, f"[{i}/{len(screens)}] {label} — starting run...", "secondary")

            try:
                async for kind, payload, tone in run_cypress(
                    session,
                    s["feature"],
                    s["script"],
                    slug,
                    fixtures=fixtures,
                    test_env=session["test_env"],
                ):
                    if kind == "log":
                        await send_log(ws, f"[{label}] {payload}", tone or "secondary")
                    elif kind == "exit":
                        passed = payload == 0
                        summary.append((label, passed, payload))
                        tone_ = "success" if passed else "danger"
                        await send_log(ws, f"[{label}] run finished (exit {payload}{' - all scenarios passed' if passed else ''})", "success" if passed else "secondary")
                    elif kind == "result":
                        session.setdefault("run_results", []).append(payload)
                        stats_by_label[label] = payload.get("stats")
            except CypressRunError as e:
                summary.append((label, False, None))
                await send_log(ws, f"[{label}] run error: {e}", "danger")
                continue
            except asyncio.CancelledError:
                await send_log(ws, "run cancelled.", "muted")
                raise

        passed_count = sum(1 for _, p, _ in summary if p)
        await send_log(ws, f"module run complete: {passed_count}/{len(summary)} screens passed.",
                       "success" if passed_count == len(summary) else "accent")
        await _record_history(
            session,
            "generate" if session.get("origin") == "generate" else "fetch",
            session.get("run_results") or [],
        )
        await send_status(ws, "done")
        await ws.send_json({
            "type":    "module_result",
            "results": [{"name": name, "passed": p, "exit_code": ec, "stats": stats_by_label.get(name)} for name, p, ec in summary],
        })
        return

    if not session.get("feature") or not session.get("script") or not session.get("resolved"):
        await send_error(ws, "nothing to run yet — fetch or generate first.")
        await send_status(ws, "awaiting_review")  # frontend: re-enable the Run button
        return

    if (session.get("origin") == "generate" or session.get("modified")) and not session.get("pushed"):
        await send_error(ws, "approve the generated / edited files before running.")
        await send_status(ws, "awaiting_approval")  # frontend: re-enable the Run button
        return

    resolved = session["resolved"]
    slug     = resolved.slug

    clear_screenshot_stash()
    session["run_results"] = []

    await send_status(ws, "running")
    await send_log(ws, "cypress: preparing workspace...", "secondary")
    await send_log(ws, "cypress: starting run...", "secondary")

    fixtures = await _fetch_shared_fixtures(ws)

    try:
        async for kind, payload, tone in run_cypress(
            session,
            session["feature"],
            session["script"],
            slug,
            fixtures=fixtures,
            test_env=session["test_env"],
        ):
            if kind == "log":
                await send_log(ws, payload, tone or "secondary")
            elif kind == "exit":
                passed = payload == 0
                await send_status(ws, "done")
                await ws.send_json({"type": "result", "passed": passed, "exit_code": payload})
            elif kind == "result":
                session.setdefault("run_results", []).append(payload)
                await ws.send_json({"type": "run_stats", "stats": payload.get("stats")})
    except CypressRunError as e:
        await send_error(ws, str(e))
    except asyncio.CancelledError:
        await send_log(ws, "run cancelled.", "muted")
        raise

    await _record_history(
        session,
        "generate" if session.get("origin") == "generate" else "fetch",
        session.get("run_results") or [],
    )


async def handle_report(ws: WebSocket, session: dict):
    run_results = session.get("run_results") or []
    if not run_results:
        await send_error(ws, "no run data yet — run something first.")
        return

    module = session.get("module") or ""
    xlsx_bytes = await asyncio.to_thread(report_builder.build_report_xlsx, module, run_results, _run_meta(session))
    filename = f"qc-report-{module or 'run'}.xlsx".replace(" ", "_")
    content_b64 = await asyncio.to_thread(lambda: base64.b64encode(xlsx_bytes).decode("ascii"))
    await ws.send_json({
        "type":            "report",
        "content_base64":  content_b64,
        "filename":        filename,
        "mime":            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    })


async def handle_screenshots(ws: WebSocket, session: dict):
    run_results = session.get("run_results") or []
    if not run_results:
        await send_error(ws, "no run data yet — run something first.")
        return

    module = session.get("module") or ""
    html = await asyncio.to_thread(report_builder.build_screenshots_html, module, run_results)
    filename = f"qc-screenshots-{module or 'run'}.html".replace(" ", "_")
    await ws.send_json({
        "type":     "screenshots",
        "html":     html,
        "filename": filename,
    })


# ----------------------------------------------------------------------
# UNATTENDED AUTO-RUN — one trigger, whole pipeline, no human input.
#
#   discover -> generate (new AND existing, existing always REPLACED)
#   -> auto-approve + push to GitLab -> Cypress run on everything that was
#   pushed -> Excel report + screenshots built.
#
# Works for one screen or for a queue of modules. Failures are
# skip-and-continue at every stage: a screen that fails to generate, push
# or run is logged and the rest of the batch carries on. Progress goes
# through the same send_log lines as Fetch/Generate/Run, and the results
# land in the session exactly like a manual sweep + approve + run would
# leave them, so the existing Run / Report / Screenshots buttons keep
# working afterward. The manual flow above is not touched.
# ----------------------------------------------------------------------
async def _notify_teams(ws: WebSocket, notify: bool, card: dict | None) -> None:
    """Post a finished run to Teams - only when the user switched it on for this run. Never breaks the run."""
    if not notify or card is None:
        return
    try:
        if not teams_notify.is_configured():
            await send_log(ws, "Teams message skipped: the Teams link (TEAMS_WEBHOOK_URL) is not set on the server.", "muted")
            return
        ok, detail = await asyncio.to_thread(teams_notify.send_card, card)
        if ok:
            await send_log(ws, "result sent to Teams.", "success")
        else:
            await send_log(ws, f"could not send the result to Teams: {detail}", "danger")
    except Exception:
        logger.exception("teams notification crashed")


async def _auto_push_entry(ws: WebSocket, out_gl: GitLabService, entry: dict,
                           module: str, label: str, attempts: int = 3) -> bool:
    """Pushes one generated screen (feature + script) to the QC repo.
    Retries a couple of times since this runs with nobody watching and a
    transient GitLab hiccup shouldn't cost a whole screen."""
    resolved = entry["resolved"]
    last_error: Exception | None = None
    for attempt in range(1, attempts + 1):
        try:
            await asyncio.to_thread(
                out_gl.create_or_update_file,
                resolved.feature_path, entry["feature"],
                f"QC: add/update feature file for {module}/{resolved.slug}",
            )
            await asyncio.to_thread(
                out_gl.create_or_update_file,
                resolved.script_path, entry["script"],
                f"QC: add/update cypress script for {module}/{resolved.slug}",
            )
            entry["pushed"] = True
            await send_log(ws, f"[{label}] auto-approved and pushed to gitlab at {resolved.dir}.", "success")
            return True
        except Exception as e:
            last_error = e
            logger.warning("auto-run push attempt %d/%d failed for %s: %s", attempt, attempts, label, e)
            if attempt < attempts:
                await asyncio.sleep(2 * attempt)
    logger.error("auto-run push failed for %s: %s", label, last_error)
    await send_log(ws, f"[{label}] push failed: {last_error} — this screen will not be run.", "danger")
    return False


async def handle_auto_run(ws: WebSocket, session: dict, msg: dict):
    scope        = (msg.get("scope") or "module").strip().lower()
    user_request = (msg.get("request") or "").strip()

    single_screen = None
    screen_pairs: list[tuple[str, str]] = []     # scope "screens": an exact list of (module, screen) - used by "Regenerate changed" on the Tracking page
    if scope == "screens":
        for it in msg.get("items") or []:
            m_ = str((it or {}).get("module") or "").strip()
            s_ = str((it or {}).get("screen") or "").strip()
            if m_ and s_ and (m_, s_) not in screen_pairs:
                screen_pairs.append((m_, s_))
        if not screen_pairs:
            await send_error(ws, "no screens were chosen.")
            await send_status(ws, "idle")
            return
        modules = list(dict.fromkeys(m_ for m_, _ in screen_pairs))
    elif scope == "screen":
        module = (msg.get("module") or "").strip()
        single_screen = (msg.get("screen") or "").strip()
        if not module or not single_screen:
            await send_error(ws, "module and screen are required.")
            await send_status(ws, "idle")
            return
        modules = [module]
    else:
        scope = "module"
        modules = list(dict.fromkeys(m.strip() for m in (msg.get("modules") or []) if m and m.strip()))
        if not modules:
            await send_error(ws, "at least one module is required.")
            await send_status(ws, "idle")
            return

    # Fresh slate — same keys a manual "reject"/"terminate" clears.
    for key in ("pending_generate", "pending_sweep", "screens", "module_batches",
                "run_results", "feature", "script", "resolved"):
        session.pop(key, None)
    session["scope"]  = "module"
    session["origin"] = "generate"
    session["pushed"] = False
    session["module"] = ", ".join(modules)
    session["screen"] = single_screen
    clear_screenshot_stash()

    await send_status(ws, "auto_running")
    if screen_pairs:
        await send_log(
            ws,
            f"regenerating {len(screen_pairs)} screen(s) whose source code changed — generate and push will follow with no prompts (nothing is run).",
            "accent",
        )
    elif single_screen:
        await send_log(
            ws,
            f"auto generate started for {modules[0]} / {single_screen} — generate and push will follow with no prompts (nothing is run).",
            "accent",
        )
    else:
        await send_log(
            ws,
            f"auto generate started for {len(modules)} module(s) — generate and push will follow with no prompts (nothing is run).",
            "accent",
        )

    all_screens: list = []
    module_batches: dict[str, list] = {}
    notify = bool(msg.get("notify"))              # "send the result to Teams" switch, chosen per run
    started_at = time.monotonic()
    total = 0
    gen_failed_labels: list[str] = []

    def _gen_card() -> dict:
        pushed_n = sum(1 for x in all_screens if x.get("pushed"))
        push_failed = [f"{x.get('module')}/{x['resolved'].slug}" for x in all_screens if not x.get("pushed")]
        return teams_notify.generate_card(
            modules=modules, total=total, generated=len(all_screens), pushed=pushed_n,
            gen_failed=gen_failed_labels, push_failed=push_failed,
            elapsed_seconds=time.monotonic() - started_at,
        )

    try:
        # ---------------- connect to both repos ----------------
        await send_log(ws, "checking the QC repo for existing tests...", "secondary")
        try:
            out_gl   = await asyncio.to_thread(_gitlab_service)
            out_tree = await asyncio.to_thread(out_gl.get_repo_tree)
        except Exception as e:
            await send_error(ws, f"QC repo gitlab connection failed: {e} — nothing to push to, auto generate stopped.")
            await send_status(ws, "idle")
            return

        await send_log(ws, "reading source repo structure...", "secondary")
        try:
            src      = await asyncio.to_thread(_source_gitlab_service)
            src_tree = await asyncio.to_thread(src.get_repo_tree)
        except Exception as e:
            await send_error(ws, f"source gitlab connection failed: {e} — auto generate stopped.")
            await send_status(ws, "idle")
            return
        await send_log(ws, f"scanned {len(src_tree)} source files.", "secondary")

        # ---------------- discover every screen in the queue ----------------
        jobs: list[dict] = []
        _plan = screen_pairs if screen_pairs else [(m_, single_screen) for m_ in modules]
        for module, item_screen in _plan:
            filtered_src_tree = filter_tree_by_module(src_tree, module)

            if item_screen:
                if is_mm_transaction_screen(module, item_screen):
                    resolved_source = None
                    await send_log(ws, f"[{module}] MM module detected — using shared materialmanagement component.", "secondary")
                else:
                    resolved_source = (resolve_source_screen_cross_module_exact(src_tree, module, item_screen)
                                       if is_mm_module(module) else None)
                    if resolved_source is None:
                        resolved_source = await resolve_source_screen_precise(filtered_src_tree, module, item_screen)
                    if resolved_source is None:
                        resolved_source = resolve_source_screen_cross_module_exact(src_tree, module, item_screen)
                    if resolved_source is None:
                        await send_log(ws, f"[{module}] no source files found for '{item_screen}' — skipping.", "danger")
                        continue
                    if resolved_source.ambiguous:
                        await send_log(ws, f"[{module}] more than one close match ({resolved_source.resolved_by}) — picked {resolved_source.dir}.", "accent")
                    else:
                        await send_log(ws, f"[{module}] matched source {resolved_source.dir} via {resolved_source.resolved_by}", "success")
                candidates = [(item_screen, resolved_source)]
            else:
                await send_log(ws, f"[{module}] scanning source repo for screens...", "secondary")
                found = await resolve_source_module_screens_precise(filtered_src_tree, module, src)
                if not found:
                    reason = ("registered source screens could not be verified (check the component registry and source tree)"
                              if source_screen_discovery.has_project_alias(module) else "no source screens found")
                    await send_log(ws, f"[{module}] {reason} — skipping.", "danger")
                    continue
                candidates = [(c.dir.rsplit("/", 1)[-1], c) for c in found]

            new_count = existing_count = 0
            for screen_name, c in candidates:
                try:
                    resolved_out, existed, _ef, _es = await _check_output_existing(out_gl, out_tree, module, screen_name)
                except Exception as e:
                    logger.warning("auto-run existing-check failed for %s/%s: %s", module, screen_name, e)
                    resolved_out, existed = build_new_path(module, screen_name), False
                jobs.append({
                    "module": module, "screen_name": screen_name,
                    "source": c, "resolved": resolved_out, "existed": existed,
                })
                if existed:
                    existing_count += 1
                else:
                    new_count += 1
            await send_log(
                ws,
                f"[{module}] {new_count + existing_count} screen(s) — {new_count} new, {existing_count} existing (will be replaced).",
                "success",
            )

        if not jobs:
            await send_log(ws, "no screens found across the queued modules — nothing to do.", "danger")
            await send_status(ws, "not_found")
            return

        # ---------------- generate + auto-approve/push, screen by screen ----------------
        total = len(jobs)
        gen_failed = 0
        await send_log(ws, f"generating and pushing {total} screen(s)...", "accent")

        for i, job in enumerate(jobs, start=1):
            module      = job["module"]
            screen_name = job["screen_name"]
            label       = f"{module}/{screen_name}"
            await send_log(
                ws,
                f"[{i}/{total}] {label} — {'replacing existing tests' if job['existed'] else 'new screen'}...",
                "accent",
            )

            screen_request = user_request or f"Generate Cypress tests for the {screen_name} screen in the {module} module."
            try:
                outcome = await _generate_one_screen(
                    ws, src, module, screen_name, job["source"], screen_request,
                    label=label, source_tree=src_tree,
                )
            except Exception as e:
                logger.exception("auto-run generate crashed for %s", label)
                await send_log(ws, f"[{label}] generation failed: {e}", "danger")
                outcome = None

            if outcome is None:
                gen_failed += 1
                gen_failed_labels.append(label)
                await send_log(ws, f"[{label}] skipped — nothing generated, moving on.", "danger")
                continue

            batch = module_batches.setdefault(module, [])
            entry = {
                "resolved": job["resolved"], "feature": outcome["feature"], "script": outcome["script"],
                "module": module, "moduleIndex": len(batch), "pushed": False,
            }
            batch.append(entry)
            all_screens.append(entry)

            await _auto_push_entry(ws, out_gl, entry, module, label)

        pushed_screens = [s for s in all_screens if s.get("pushed")]
        await send_log(
            ws,
            f"generate + push finished — {len(pushed_screens)}/{total} screen(s) pushed"
            + (f", {gen_failed} failed to generate" if gen_failed else "")
            + (f", {len(all_screens) - len(pushed_screens)} failed to push" if len(all_screens) > len(pushed_screens) else "")
            + ".",
            "success" if len(pushed_screens) == total else "accent",
        )
        await _notify_teams(ws, notify, _gen_card())

        if not all_screens:
            await send_log(ws, "auto generate finished — nothing could be generated.", "danger")
            await send_status(ws, "not_found")
            return

        # Same session shape a manual sweep + approve leaves behind, so the
        # existing Run / Report / Screenshots buttons work on this result.
        session["screens"]        = all_screens
        session["module_batches"] = module_batches
        session["pushed"]         = len(pushed_screens) == len(all_screens)

        if not pushed_screens:
            await send_log(ws, "nothing was pushed — review the generated screens and Approve & push them.", "danger")
            await send_artifacts(ws, session)
            await send_status(ws, "awaiting_approval")
            return

        # Auto generate stops here: generated and pushed, NOT run. Running is the separate "Auto run" tab
        # (all screens of a module) or the Run button on this review screen.
        await send_log(
            ws,
            "auto generate complete — nothing was run. Use Run to run these screens now, or the Auto run tab later.",
            "success",
        )
        session["_history_saved"] = True  # nothing to record in History; tells the background job it ended cleanly
        await send_artifacts(ws, session)
        await send_status(ws, "awaiting_review" if len(pushed_screens) == len(all_screens) else "awaiting_approval")

    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.exception("auto generate stopped unexpectedly")
        await send_error(ws, f"auto generate stopped unexpectedly: {e}")
        if all_screens:
            session["screens"]        = all_screens
            session["module_batches"] = module_batches
            await send_artifacts(ws, session)
            await send_status(
                ws,
                "awaiting_review" if all(s.get("pushed") for s in all_screens) else "awaiting_approval",
            )
        else:
            await send_status(ws, "idle")


# ----------------------------------------------------------------------
# REFINE - the universal box, at the review stage (after Generate AND after Fetch).
#
# websocket message:
#   {"action": "refine", "text": "<anything>", "module": "<m>", "index": <moduleIndex>, "feature": "<edited text, optional>",
#    "script": "<edited script text, optional>"}
#   {"action": "refine_undo", "module": "<m>", "index": <moduleIndex>}      (steps back one refine)
#   {"action": "refine_stop"}                                               (stops a refine that is still working)
# "module" + "index" are only needed for a module list (same meaning as in "approve").
#
# What the text may be (service/refine_engine.py):
#   * pasted scenario / "use X for Field" / "add a comment ..."  -> applied by code (service/append_editor.py), no model
#   * any other change ("add boundary tests for Amount", "more rows in the negative scenario", "rename ...", "remove ...")
#       -> EDIT: the model returns block operations, code checks and applies each one (failed ones go back to the model)
#   * "not satisfied / generate again / more coverage / more test data" -> DEEPEN: the screen is generated again in a thorough
#       mode and the new scenarios / rows are MERGED into the existing files (nothing is thrown away)
#   * a change to the Cypress script ("change the selector of Amount", "add a wait before save") -> SCRIPT: the model returns exact
#       find / replace operations, code checks (text exists once, valid JavaScript, step checker not worse) and applies them
#   * a question ("what does this cover?", "explain the save step", "what is missing?") -> answered in the box, files untouched
#   * a request that cannot be done without one missing detail -> the box asks ONE short question, files untouched
# The box keeps the last turns of each screen (session["refine_chat"]) so follow-ups like "do the same for Quantity" work.
# Replies carry "refine_progress" lines while working and a "diff" of what changed when it is done.
# Every change keeps a snapshot so the user can Undo. An edited screen is marked modified (pushed=False) so Approve & push and
# Run work on it exactly as after Generate.
# ----------------------------------------------------------------------
def _review_phase(session: dict) -> str:
    if session.get("scope") == "module" and session.get("screens"):
        return "awaiting_approval" if any(not s.get("pushed") for s in session["screens"]) else "awaiting_review"
    return "awaiting_review" if session.get("pushed") else "awaiting_approval"


async def _refine_target(ws: WebSocket, session: dict, msg: dict):
    """-> (holder, label, position, module, screen_name) or None (an error has been sent)."""
    if session.get("scope") == "module" and session.get("screens"):
        target_module = msg.get("module") or session.get("module")
        batches = session.get("module_batches") or {}
        screens_list = batches.get(target_module) if target_module in batches else session.get("screens")
        index = msg.get("index")
        if not screens_list or not isinstance(index, int) or index < 0 or index >= len(screens_list):
            await send_error(ws, "pick the screen you want to edit first.")
            return None
        holder = screens_list[index]
        label = f"{holder.get('module') or target_module}/{holder['resolved'].slug}"
        position = next((i for i, s in enumerate(session["screens"]) if s is holder), 0)
        module = holder.get("module") or target_module or ""
        screen_name = holder["resolved"].dir.rsplit("/", 1)[-1]
        return holder, label, position, module, screen_name
    if session.get("feature") and session.get("script"):
        return session, f"{session.get('module')}/{session.get('screen')}", 0, session.get("module") or "", session.get("screen") or ""
    await send_error(ws, "nothing to edit yet - fetch or generate a screen first.")
    return None


async def _deepen_source(session: dict, module: str, screen_name: str):
    """(src gitlab service, source tree, resolved source or None for MM modules) - the source tree is cached for 10 minutes."""
    cache = session.get("src_cache")
    if cache and time.monotonic() - cache["at"] < 600:
        src, src_tree = cache["src"], cache["tree"]
    else:
        src = await asyncio.to_thread(_source_gitlab_service)
        src_tree = await asyncio.to_thread(src.get_repo_tree)
        session["src_cache"] = {"at": time.monotonic(), "src": src, "tree": src_tree}
    if is_mm_transaction_screen(module, screen_name):
        return src, src_tree, None
    resolved_source = (resolve_source_screen_cross_module_exact(src_tree, module, screen_name)
                       if is_mm_module(module) else None)
    if resolved_source is None:
        resolved_source = await resolve_source_screen_precise(filter_tree_by_module(src_tree, module), module, screen_name)
    if resolved_source is None:
        resolved_source = resolve_source_screen_cross_module_exact(src_tree, module, screen_name)
    return src, src_tree, resolved_source


async def _deepen_holder(ws: WebSocket, session: dict, holder: dict, label: str, module: str, screen_name: str,
                         focus_text: str):
    """Generates the screen again in thorough mode and merges the NEW scenarios / rows into the existing files.
    Returns (ApplyResult, stats) or (None, error text). Nothing existing is removed."""
    if not module or not screen_name:
        return None, "the module / screen name is not known for this screen - use Generate for it first"
    await send_log(ws, f"[{label}] going deeper: reading the source again and generating more scenarios and test data...", "accent")
    try:
        src, src_tree, resolved_source = await _deepen_source(session, module, screen_name)
    except WebSocketDisconnect:
        raise
    except Exception as e:
        return None, f"could not read the source repository ({e})"
    if not is_mm_transaction_screen(module, screen_name) and resolved_source is None:
        return None, f"no source files found for '{module} / {screen_name}' in the source repo"
    directive = refine_engine.deepen_directive(holder["feature"], focus_text)
    default_request = f"Generate Cypress tests for the {screen_name} screen in the {module} module."
    coverage_loop.set_extra_rounds(2)
    try:
        outcome = await _generate_one_screen(ws, src, module, screen_name, resolved_source, default_request,
                                             label=label, source_tree=src_tree, deepen=directive)
    finally:
        coverage_loop.set_extra_rounds(0)
    if outcome is None or not (outcome.get("feature") or "").strip():
        return None, "the thorough generation failed - the existing files were not touched"
    await send_log(ws, f"[{label}] merging the new scenarios and data rows into the existing files...", "secondary")
    res = append_editor.ApplyResult(holder["feature"], holder["script"])
    stats = await refine_engine.merge_new_feature(res, outcome["feature"], _append_define_steps)
    return res, stats


async def _refine_progress(ws: WebSocket, text: str):
    """A short 'what I am doing now' line shown in the Refine box while it works (the log keeps the long version)."""
    await ws.send_json({"type": "refine_progress", "text": text})


async def handle_refine(ws: WebSocket, session: dict, msg: dict):
    text = (msg.get("text") or "").strip()
    if not text:
        await send_error(ws, "type what you want first - anything about the scenarios, test data or script of this screen.")
        return
    target = await _refine_target(ws, session, msg)
    if target is None:
        return
    holder, label, position, module, screen_name = target
    if isinstance(msg.get("feature"), str) and msg["feature"].strip():
        holder["feature"] = msg["feature"]          # the user's own unsaved-to-backend edits are the base
    if isinstance(msg.get("script"), str) and msg["script"].strip():
        holder["script"] = msg["script"]            # ... the hand-edited script too (it used to be dropped)

    session["refine_task"] = asyncio.current_task() # lets "refine_stop" cancel exactly this request
    session.pop("refine_stop_requested", None)
    await send_status(ws, "resolving")
    telemetry_screen_token = token_usage.set_screen(screen_name)
    pre = refine_engine.capture(holder)
    history = refine_engine.chat_text(session, label)
    applied: list[str] = []
    skipped: list[str] = []
    answers: list[str] = []
    changed = False
    stopped = False

    def take(res) -> bool:
        """Adopts an ApplyResult into the holder. True when the files changed."""
        nonlocal changed
        applied.extend(res.applied)
        skipped.extend(res.skipped)
        if res.feature != holder["feature"] or res.script != holder["script"]:
            holder["feature"], holder["script"] = res.feature, res.script
            holder["pushed"] = False
            holder["modified"] = True
            changed = True
            return True
        return False

    try:
        await send_log(ws, f"[{label}] reading your request...", "secondary")
        await _refine_progress(ws, "reading your request...")
        # 1) what code can do without any model: pasted scenarios, "use X for Field", comment lines
        plan = request_intent.parse(text)
        rest_pieces: list[str] = []
        for it in plan.items:
            if it.type in (request_intent.FULL_SCENARIO, request_intent.TEST_DATA, request_intent.COMMENT) and not it.unclear:
                res = await append_editor.apply_items(holder["feature"], holder["script"], [it],
                                                      describe_fn=append_agent.describe_scenario, define_fn=_append_define_steps)
                if res.changed:
                    take(res)
                    for m in res.applied:
                        await send_log(ws, f"[{label}] {m}", "success")
                elif it.type == request_intent.TEST_DATA:
                    rest_pieces.append(it.raw)          # maybe not a value change at all - the router decides
                else:
                    skipped.extend(res.skipped)
                    for m in res.skipped:
                        await send_log(ws, f"[{label}] skipped {m}", "danger")
            else:
                rest_pieces.append(it.raw)
        rest_text = "\n".join(p for p in rest_pieces if p.strip())

        # 2) everything else: route, then edit / script edit / question / clarify / deepen
        if rest_text.strip():
            jobs = await refine_engine.route(rest_text, append_agent.route_request, history)
            await send_log(ws, f"[{label}] understood: " + ", ".join(j["intent"].lower() for j in jobs) + ".", "secondary")
            await _refine_progress(ws, "understood: " + ", ".join(j["intent"].lower() for j in jobs))
            for job in jobs:
                if job["intent"] == refine_engine.QUESTION:
                    await _refine_progress(ws, "reading the files to answer...")
                    try:
                        qctx = refine_engine.answer_context(holder["feature"], holder["script"], job["text"])
                        ans = await append_agent.answer_question(job["text"], qctx["overview"], qctx["feature"], qctx["script"],
                                                                 history, qctx["fields"], qctx["messages"])
                    except Exception as e:
                        ans = f"I could not answer that ({e})."
                    answers.append(ans)
                    await send_log(ws, f"[{label}] {ans}", "accent")
                elif job["intent"] == refine_engine.CLARIFY:
                    answers.append(job["text"])
                    await send_log(ws, f"[{label}] {job['text']}", "accent")
                elif job["intent"] == refine_engine.EDIT:
                    await send_log(ws, f"[{label}] editing: {job['text'][:90]}", "secondary")
                    await _refine_progress(ws, f"editing the scenarios: {job['text'][:70]}")
                    res = await refine_engine.freeform_edit(holder["feature"], holder["script"], job["text"],
                                                            append_agent.edit_feature, _append_define_steps)
                    take(res)
                    for m in res.applied:
                        await send_log(ws, f"[{label}] {m}", "success")
                    for m in res.skipped:
                        await send_log(ws, f"[{label}] could not do: {m}", "danger")
                elif job["intent"] == refine_engine.SCRIPT:
                    await send_log(ws, f"[{label}] editing the script: {job['text'][:90]}", "secondary")
                    await _refine_progress(ws, f"editing the script: {job['text'][:70]}")
                    res = await refine_engine.freeform_script_edit(holder["feature"], holder["script"], job["text"],
                                                                   append_agent.edit_script)
                    take(res)
                    for m in res.applied:
                        await send_log(ws, f"[{label}] {m}", "success")
                    for m in res.skipped:
                        await send_log(ws, f"[{label}] could not do: {m}", "danger")
                else:
                    await _refine_progress(ws, "going deeper: reading the source and generating more (this can take a few minutes)...")
                    res, info = await _deepen_holder(ws, session, holder, label, module, screen_name, job["text"])
                    if res is None:
                        skipped.append(info)
                        await send_log(ws, f"[{label}] {info}", "danger")
                    else:
                        res.applied = []          # one summary line is enough; the per-scenario list stays in the backend log
                        take(res)
                        summary = f"deeper run added {info['scenarios']} new scenario(s) and {info['rows']} data row(s) in total"
                        if info["scenarios"] == 0 and info["rows"] == 0:
                            summary = "the deeper run found nothing new to add (the screen looks fully covered by what the app can see)"
                        applied.append(summary)
                        skipped.extend(info["skipped"][:8])
                        await send_log(ws, f"[{label}] {summary}.", "success" if (info["scenarios"] or info["rows"]) else "muted")
                        for m in info["skipped"][:8]:
                            await send_log(ws, f"[{label}] {m}", "muted")
        if changed:
            refine_engine.push_snapshot(session, holder, pre)
            await send_log(ws, f"[{label}] edited - Approve and push to save it to GitLab, then Run. (Undo is available.)", "accent")
        elif not answers:
            await send_log(ws, f"[{label}] nothing was changed.", "muted")
    except WebSocketDisconnect:
        raise
    except asyncio.CancelledError:
        coverage_loop.set_extra_rounds(0)
        if not session.pop("refine_stop_requested", False):
            raise                                   # a Terminate (or a shutdown), not the Stop button: behave as before
        stopped = True
        _me = asyncio.current_task()
        if _me is not None:
            _me.uncancel()                          # the Stop request is handled; the task carries on to send its reply
        skipped.append("stopped by you - whatever was not finished was not applied")
        if changed:
            refine_engine.push_snapshot(session, holder, pre)
        await send_log(ws, f"[{label}] stopped.", "muted")
    except Exception as e:
        logger.exception("refine failed for %s", label)
        if changed:
            refine_engine.push_snapshot(session, holder, pre)
        await send_error(ws, f"could not finish that request: {e}")

    try:
        refine_engine.push_chat(session, label, text, refine_engine.result_summary(applied, skipped, answers))
    except Exception:
        logger.warning("could not remember this refine turn", exc_info=True)
    try:
        diff = refine_engine.diff_payload(pre, holder) if changed else {}
    except Exception:
        logger.warning("could not build the change diff", exc_info=True)
        diff = {}

    async def _finish():
        await send_artifacts(ws, session)
        await ws.send_json({"type": "refine_done", "index": position, "changed": changed,
                            "applied": applied, "skipped": skipped, "answers": answers,
                            "can_undo": refine_engine.can_undo(session, holder), "diff": diff, "stopped": stopped})
        await send_status(ws, _review_phase(session))

    try:
        await asyncio.shield(_finish())             # a late Stop click must not leave the box waiting for its reply
    finally:
        token_usage.reset_screen(telemetry_screen_token)


async def handle_refine_undo(ws: WebSocket, session: dict, msg: dict):
    target = await _refine_target(ws, session, msg)
    if target is None:
        return
    holder, label, position, _module, _screen = target
    ok = refine_engine.undo(session, holder)
    if ok:
        await send_log(ws, f"[{label}] undone - the previous version is back. Approve and push to save it.", "accent")
    else:
        await send_log(ws, f"[{label}] nothing to undo.", "muted")
    await send_artifacts(ws, session)
    await ws.send_json({"type": "refine_done", "index": position, "changed": ok,
                        "applied": ["undone: the previous version is back"] if ok else [], "skipped": [], "answers": [],
                        "can_undo": refine_engine.can_undo(session, holder), "undo": True})
    await send_status(ws, _review_phase(session))


# ----------------------------------------------------------------------
# CATALOG — QC tests are cached in memory for 5 minutes. Source component screens are
# saved for 7 days and served immediately while an expired list refreshes.
#   websocket: {"action": "list_catalog", "refresh": false, "kind": "qc" | "source"}   (kind defaults to "qc")
#   reply:     {"type": "catalog", "kind": "qc" | "source", "modules": [{"module": "Skill Management", "screens": ["Skill Domain", ...]}],
#               "generated_at": "<iso>", "cached": true|false}   (on failure: modules [] plus "error")
#   HTTP:      GET /api/catalog?refresh=false  (same JSON without "type")
# ----------------------------------------------------------------------
async def handle_list_catalog(ws: WebSocket, session: dict, msg: dict):
    # kind "source" = the SOURCE repo list (Generate / Auto generate: screens that may have no test yet);
    # anything else = the QC repo list (Fetch / Auto run: screens that already have tests).
    kind = "source" if msg.get("kind") == "source" else "qc"
    try:
        if kind == "source":
            data = await repo_catalog.get_source_catalog_async(_source_gitlab_service, bool(msg.get("refresh")))
        else:
            data = await repo_catalog.get_catalog_async(_gitlab_service, bool(msg.get("refresh")))
        await ws.send_json({"type": "catalog", "kind": kind, **data})
    except WebSocketDisconnect:
        raise
    except Exception as e:
        logger.warning("could not read the %s module list: %s", kind, e)
        where = "source repo" if kind == "source" else "QC repo"
        await ws.send_json({"type": "catalog", "kind": kind, "modules": [], "error": f"could not read the module list from the {where}: {e}"})


@app.get("/api/catalog")
async def api_catalog(refresh: bool = False, kind: str = "qc"):
    try:
        if kind == "source":
            return await repo_catalog.get_source_catalog_async(_source_gitlab_service, refresh)
        return await repo_catalog.get_catalog_async(_gitlab_service, refresh)
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"could not read the module list from the {'source' if kind == 'source' else 'QC'} repo: {e}")


# ----------------------------------------------------------------------
# OVERNIGHT RUN — RUN ONLY. Takes every screen of the chosen module(s) from the live QC repo, fetches the
# existing feature + script of each and runs them one after another. It never generates, appends or modifies
# anything, and it never pushes.
#
# Why a new handler and not "auto_run + run_only": handle_auto_run is one 300-line generate -> push -> run pipeline,
# so a flag would touch every stage of it. This handler reuses the same pieces (resolve_module_screens_precise,
# gl.fetch_file, run_cypress, history_store, report_builder, the job manager) in one short loop - the smaller change.
#
# websocket message:
#   {"action": "overnight_run", "modules": ["Skill Management", "ESS"]}      (needs the test environment to be set)
# messages back (besides the usual log / status / error):
#   log lines "[3/12] running: <module>/<screen>" and "[3/12] <module>/<screen> PASSED|FAILED|skipped ..."
#   {"type": "overnight_summary", "modules": [...], "total": 12, "passed": 9, "failed": 2, "skipped": 1,
#    "elapsed_seconds": 5400, "combined_run_id": 57, "items": [{"module", "screen", "status": "passed|failed|error|skipped",
#                                         "exit_code", "reason", "run_id"}]}      run_id -> /api/history/{run_id}/report
#   combined_run_id = the ONE whole-run report (all screens together): /api/history/{combined_run_id}/report and /screenshots
#   {"type": "module_result", "results": [...]}   (same shape the other module runs send)
# One screen failing, erroring or timing out never stops the rest. Terminate stops the whole run.
# ----------------------------------------------------------------------
_OVERNIGHT_SCREEN_TIMEOUT = max(0, int(os.getenv("OVERNIGHT_SCREEN_TIMEOUT_MINUTES", "45"))) * 60


def _fmt_duration(seconds: float) -> str:
    seconds = int(seconds)
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h}h {m:02d}m {s:02d}s" if h else f"{m}m {s:02d}s"


async def _save_overnight_history(module: str, screen: str, run_results: list[dict], meta: dict | None = None) -> int | None:
    """One History row per screen, so each screen has its own report + screenshots link."""
    try:
        xlsx_bytes = await asyncio.to_thread(report_builder.build_report_xlsx, module, run_results, meta)
        shots_html = await asyncio.to_thread(report_builder.build_screenshots_html, module, run_results)
        base = f"{module}-{screen}".replace(" ", "_").replace("/", "_")
        return await asyncio.to_thread(
            history_store.save_run,
            source="overnight_run", module=module, screen=screen, run_results=run_results,
            report_filename=f"qc-report-{base}.xlsx", report_xlsx=xlsx_bytes,
            screenshots_filename=f"qc-screenshots-{base}.html", screenshots_html=shots_html,
            meta=meta,
        )
    except Exception:
        logger.exception("could not save the overnight run of %s/%s to history", module, screen)
        return None


async def handle_overnight_run(ws: WebSocket, session: dict, msg: dict):
    modules = list(dict.fromkeys(m.strip() for m in (msg.get("modules") or []) if isinstance(m, str) and m.strip()))
    if not modules:
        await send_error(ws, "pick at least one module for the overnight run.")
        await send_status(ws, "idle")
        return
    if not session.get("test_env"):
        await send_error(ws, "no test environment set - set baseUrl / db / username / password before starting the overnight run.")
        await send_status(ws, "idle")
        return

    for key in ("pending_generate", "pending_sweep", "screens", "module_batches", "run_results", "feature", "script", "resolved"):
        session.pop(key, None)
    session["scope"], session["origin"], session["pushed"] = "module", "fetch", True
    session["module"], session["screen"] = ", ".join(modules), ""
    clear_screenshot_stash()

    await send_status(ws, "auto_running")
    await send_log(ws, f"overnight run started for {len(modules)} module(s) - RUN ONLY: nothing is generated, appended, "
                       f"changed or pushed.", "accent")
    started = time.monotonic()

    try:
        gl = await asyncio.to_thread(_gitlab_service)
        tree = await asyncio.to_thread(gl.get_repo_tree)
    except Exception as e:
        await send_error(ws, f"gitlab connection failed: {e} - overnight run stopped.")
        await send_status(ws, "idle")
        return

    # Optional {"screens": [{"module": "...", "screen": "..."}]} (sent by the Tracking page): run only these
    # screens of the chosen modules. Without it every screen of every module is run, as before.
    wanted: dict[str, set[str]] = {}
    for pick in (msg.get("screens") or []):
        if isinstance(pick, dict) and pick.get("module") and pick.get("screen"):
            wanted.setdefault(history_store.track_key(pick["module"]), set()).add(history_store.track_key(pick["screen"]))

    notify = bool(msg.get("notify"))                # "send the result to Teams" switch, chosen per run
    run_label = "Selected screens run" if wanted else "Auto run"

    jobs: list[tuple[str, object]] = []
    items: list[dict] = []
    for module in modules:
        candidates = await resolve_module_screens_precise(tree, module)
        chosen = wanted.get(history_store.track_key(module))
        if candidates and chosen is not None:
            candidates = [c for c in candidates if history_store.track_key(c.dir.rsplit("/", 1)[-1]) in chosen]
        if not candidates:
            await send_log(ws, f"[{module}] no screens found in the QC repo - skipped.", "danger")
            items.append({"module": module, "screen": "", "status": "skipped", "exit_code": None,
                          "reason": "no screens found in the QC repo", "run_id": None})
            continue
        await send_log(ws, f"[{module}] {len(candidates)} screen(s) found.", "success")
        jobs.extend((module, c) for c in candidates)

    total = len(jobs)
    history_saved = False
    all_results: list[dict] = []          # every screen's run data, for the one whole-run report at the end
    done = 0
    if total:
        await send_log(ws, f"cypress: overnight run - {total} screen(s) one after another...", "accent")
        fixtures = await _fetch_shared_fixtures(ws)
    try:
        for i, (module, c) in enumerate(jobs, start=1):
            screen = c.dir.rsplit("/", 1)[-1]
            label = f"{module}/{screen}"
            item = {"module": module, "screen": screen, "status": "", "exit_code": None, "reason": "", "run_id": None}
            items.append(item)
            await send_log(ws, f"[{i}/{total}] running: {label}", "accent")
            try:
                feature = await asyncio.to_thread(gl.fetch_file, c.feature_path)
                script = await asyncio.to_thread(gl.fetch_file, c.script_path)
            except Exception as e:
                item.update(status="error", reason=f"gitlab fetch failed: {e}")
                await send_log(ws, f"[{i}/{total}] {label} could not be read: {e} - moving on.", "danger")
                done += 1
                continue
            if feature is None or script is None:
                item.update(status="skipped", reason="not present")
                await send_log(ws, f"[{i}/{total}] {label} skipped: not present (no feature or no script).", "muted")
                done += 1
                continue

            run_results: list[dict] = []
            box = {"exit": None}

            async def _one(_label=label, _slug=c.slug, _feature=feature, _script=script):
                async for kind, payload, tone in run_cypress(
                    session, _feature, _script, _slug, fixtures=fixtures, test_env=session["test_env"],
                ):
                    if kind == "log":
                        await send_log(ws, f"[{_label}] {payload}", tone or "secondary")
                    elif kind == "exit":
                        box["exit"] = payload
                    elif kind == "result":
                        run_results.append(payload)

            try:
                await asyncio.wait_for(_one(), timeout=_OVERNIGHT_SCREEN_TIMEOUT or None)
                if box["exit"] is None:
                    item.update(status="error", reason="the run produced no result")
                else:
                    item.update(status="passed" if box["exit"] == 0 else "failed", exit_code=box["exit"])
            except asyncio.TimeoutError:
                proc = session.get("process")
                if proc is not None:
                    kill_process_tree(proc)
                    session["process"] = None
                item.update(status="failed", reason=f"timed out after {_OVERNIGHT_SCREEN_TIMEOUT // 60} minute(s)")
            except CypressRunError as e:
                item.update(status="error", reason=str(e)[:300])
            except Exception as e:
                logger.exception("overnight run crashed on %s", label)
                item.update(status="error", reason=f"{type(e).__name__}: {e}"[:300])

            if run_results:
                item["stats"] = run_results[-1].get("stats")
                all_results.extend(run_results)
                item["run_id"] = await _save_overnight_history(module, screen, run_results, _run_meta(session))
                history_saved = history_saved or item["run_id"] is not None
            done += 1
            tone = "success" if item["status"] == "passed" else "danger"
            extra = f" - {item['reason']}" if item["reason"] else ""
            await send_log(ws, f"[{i}/{total}] {label} {item['status'].upper()}"
                               + (f" (exit {item['exit_code']})" if item["exit_code"] is not None else "") + extra, tone)
    except asyncio.CancelledError:
        await send_log(ws, f"overnight run terminated after {done} of {total} screen(s).", "muted")
        raise

    # ONE whole-run report across every screen (same Excel + screenshots as a normal run), saved to History too.
    combined_run_id = None
    if all_results:
        session["run_results"] = all_results
        try:
            whole = ", ".join(modules)
            xlsx_bytes = await asyncio.to_thread(report_builder.build_report_xlsx, whole, all_results, _run_meta(session))
            shots_html = await asyncio.to_thread(report_builder.build_screenshots_html, whole, all_results)
            base = "overnight-" + whole.replace(" ", "_").replace("/", "_").replace(",", "")
            combined_run_id = await asyncio.to_thread(
                history_store.save_run,
                source="overnight_run", module=whole, screen=f"All screens ({len(all_results)})",
                run_results=all_results,
                report_filename=f"qc-report-{base}.xlsx", report_xlsx=xlsx_bytes,
                screenshots_filename=f"qc-screenshots-{base}.html", screenshots_html=shots_html,
                meta=_run_meta(session),
            )
            history_saved = history_saved or combined_run_id is not None
            await send_log(ws, f"whole-run report ready ({len(xlsx_bytes) // 1024} KB Excel + screenshots compilation) - "
                               f"download it from the summary below or from History.", "success")
        except Exception as e:
            logger.exception("could not build the whole-run overnight report")
            await send_log(ws, f"whole-run report could not be built: {e} - each screen's own report is still in History.", "danger")
    session["_history_saved"] = history_saved
    passed = sum(1 for it in items if it["status"] == "passed")
    failed = sum(1 for it in items if it["status"] in ("failed", "error"))
    skipped = sum(1 for it in items if it["status"] == "skipped")
    # "completed" = the screen's run went to the end and executed test cases (some may have failed). That is normal in QC.
    completed = sum(1 for it in items if it["status"] in ("passed", "failed") and ((it.get("stats") or {}).get("tests") or 0) > 0)
    run_errors = sum(1 for it in items if it["status"] in ("passed", "failed", "error")) - completed
    elapsed = time.monotonic() - started
    await send_log(
        ws,
        f"overnight run complete: {completed} completed, {run_errors} could not run, {skipped} skipped of {len(items)} - "
        f"total time {_fmt_duration(elapsed)}. Every screen's own report and the whole-run report are in History.",
        "success" if run_errors == 0 else "accent",
    )
    await ws.send_json({
        "type": "overnight_summary", "modules": modules, "total": len(items),
        "passed": passed, "failed": failed, "skipped": skipped, "completed": completed, "run_errors": run_errors,
        "elapsed_seconds": int(elapsed), "items": items, "combined_run_id": combined_run_id,
    })
    await ws.send_json({
        "type": "module_result",
        "results": [{"name": f"{it['module']}/{it['screen']}", "passed": it["status"] == "passed", "exit_code": it["exit_code"], "stats": it.get("stats")}
                    for it in items if it["status"] in ("passed", "failed", "error")],
    })
    await send_status(ws, "done")
    await _notify_teams(ws, notify, teams_notify.run_card(
        label=run_label, modules=modules, items=items, elapsed_seconds=elapsed, combined_run_id=combined_run_id,
        list_screens=bool(wanted)))


# ----------------------------------------------------------------------
# RUN HISTORY — SQL Server persistence and GET endpoints for the History UI.
# ----------------------------------------------------------------------
def _clear_stash_if_idle() -> None:
    """Wipe the screenshots stash only when no background run is using it.

    A reopened UI can press Terminate/Reject while a run from a closed tab is
    still going; that must not delete the running job's screenshots."""
    if not job_manager.any_active():
        clear_screenshot_stash()


def _apply_run_edits(session: dict, msg: dict) -> None:
    """Fetched screens only: use the user's edited feature text for THIS run.

    Run-only edits (e.g. commented-out scenarios): the text is placed on the in-memory
    session entry that Cypress reads, but nothing is pushed to GitLab and the screen is
    not marked modified, so no Approve & push is required. Generated screens are ignored
    here - they must go through Approve & push as before.
    """
    edits = msg.get("edits")
    if session.get("origin") != "fetch" or not isinstance(edits, list):
        return
    for e in edits:
        if not isinstance(e, dict):
            continue
        feature = e.get("feature")
        if not isinstance(feature, str) or not feature.strip():
            continue
        if session.get("scope") == "module" and session.get("screens"):
            target_module = e.get("module") or session.get("module")
            batches = session.get("module_batches") or {}
            screens_list = batches.get(target_module) if target_module in batches else session.get("screens")
            index = e.get("index")
            if not screens_list or not isinstance(index, int) or index < 0 or index >= len(screens_list):
                continue
            screens_list[index]["feature"] = feature
        elif session.get("feature"):
            session["feature"] = feature


def _run_row_info(session: dict) -> tuple[str, str]:
    """Module and screen text for a History/job row, from the current session."""
    module = session.get("module") or ""
    screen = session.get("screen") or ""
    if not screen:
        names = []
        for s in session.get("screens") or []:
            resolved = s.get("resolved")
            names.append(str(getattr(resolved, "slug", "") or getattr(resolved, "dir", "") or ""))
        if not names and session.get("resolved") is not None:
            resolved = session["resolved"]
            names.append(str(getattr(resolved, "slug", "") or getattr(resolved, "dir", "") or ""))
        screen = ", ".join(n for n in names if n)
    return module, screen


def _run_meta(session: dict) -> dict:
    """Who is running and against which environment. The password is never included."""
    user = session.get("user") or {}
    env = session.get("test_env") or {}
    return {
        "run_by_code": user.get("userCode"), "run_by_name": user.get("userName") or user.get("userCode"),
        "env_base_url": env.get("baseUrl"), "env_db": env.get("dbName"), "env_user": env.get("userName"),
    }


_PUSH_LABEL = {
    "new": "Generated the tests (new screen) and pushed them to the repo",
    "replace": "Regenerated the tests - replaced the old ones",
    "append": "Added scenarios to the existing tests",
}


async def _log_screen_push(session: dict, module: str, screen: str) -> None:
    """One line in the screen's history: who pushed generated tests, and how."""
    mode = session.get("gen_mode") if session.get("origin") == "generate" else None
    label = _PUSH_LABEL.get(mode) or ("Edited the tests and pushed them to the repo" if session.get("origin") == "fetch"
                                      else "Generated / updated the tests and pushed them to the repo")
    await asyncio.to_thread(screen_history.log_event, module, screen, "generated", session.get("user"), label)
    # the source fingerprint taken while generating becomes "the source these tests were made from"
    pairs = [(m, sc) for m in (module, session.get("module")) for sc in (screen, session.get("screen"))]
    await asyncio.to_thread(source_tracking.commit_pending, pairs, session.get("user"))


async def _record_history(session: dict, source: str, run_results: list[dict],
                          xlsx_bytes: bytes | None = None, shots_html: str | None = None) -> None:
    """Persist one completed run without allowing storage errors to break it."""
    if not run_results:
        return

    try:
        module = session.get("module") or ""
        if xlsx_bytes is None:
            xlsx_bytes = await asyncio.to_thread(report_builder.build_report_xlsx, module, run_results, _run_meta(session))
        if shots_html is None:
            shots_html = await asyncio.to_thread(report_builder.build_screenshots_html, module, run_results)
        screen = session.get("screen") or ", ".join(
            str(result.get("slug")) for result in run_results if result.get("slug")
        )
        base = (module or "run").replace(" ", "_")
        run_id = await asyncio.to_thread(
            history_store.save_run,
            source=source,
            module=module,
            screen=screen,
            run_results=run_results,
            report_filename=f"qc-report-{base}.xlsx",
            report_xlsx=xlsx_bytes,
            screenshots_filename=f"qc-screenshots-{base}.html",
            screenshots_html=shots_html,
            meta=_run_meta(session),
        )
        logger.info("run saved to SQL Server history (id=%s, source=%s)", run_id, source)
        session["_history_saved"] = True  # tells the background job its result is on the shelf
    except Exception:
        logger.exception("could not save run to SQL Server history")


@app.get("/api/history")
async def api_history_list(limit: int = 200):
    items = await asyncio.to_thread(history_store.list_runs, min(max(limit, 1), 500))
    return {"items": items}


@app.get("/api/tracking")
async def api_tracking():
    """Last-run time of every module / screen that has ever been run (for the Tracking page and the pick lists)."""
    try:
        return await asyncio.to_thread(history_store.get_last_runs)
    except Exception as e:
        logger.exception("could not read last-run tracking")
        raise HTTPException(status_code=502, detail=f"could not read run tracking: {e}")


@app.get("/api/scenario-counts")
async def api_scenario_counts(refresh: bool = False):
    """Scenario count of every QC screen: {"counts": {"module|screen": n}, "status": "loading"|"ready", "done", "total"}.
    The counts are read from the feature files in the background; poll until status is "ready"."""
    try:
        await repo_catalog.get_catalog_async(_gitlab_service, False)   # makes sure the screen -> file list is there (cached)
        return await asyncio.to_thread(scenario_counts.snapshot, _gitlab_service, repo_catalog.feature_paths(), refresh)
    except Exception as e:
        logger.exception("could not read scenario counts")
        raise HTTPException(status_code=502, detail=f"could not read scenario counts: {e}")


@app.get("/api/notify/status")
async def api_notify_status():
    """Is the Teams link set on the server? (the screen disables the Teams switch when it is not)"""
    return {"configured": teams_notify.is_configured()}


@app.post("/api/tracking/export")
async def api_tracking_export(payload: dict):
    """Excel file of the rows the Tracking page is showing: {"rows": [...], "summary": {...}}."""
    rows = payload.get("rows")
    if not isinstance(rows, list):
        raise HTTPException(status_code=400, detail="rows must be a list")
    summary = payload.get("summary") if isinstance(payload.get("summary"), dict) else {}
    try:
        data = await asyncio.to_thread(tracking_export.build_tracking_xlsx, [r for r in rows if isinstance(r, dict)], summary)
    except Exception as e:
        logger.exception("could not build the tracking export")
        raise HTTPException(status_code=500, detail=f"could not build the export: {e}")
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": 'attachment; filename="qc-tracking.xlsx"'},
    )


@app.get("/api/jobs")
async def api_jobs_list():
    """Runs that are queued, running, or recently failed (for the History page)."""
    try:
        items = await asyncio.to_thread(job_store.list_jobs)
    except Exception:
        logger.exception("could not list jobs")
        items = []
    return {"items": items}


@app.post("/api/jobs/{job_id}/cancel")
async def api_jobs_cancel(job_id: int):
    """Cancel a queued/running job. The run is discarded, nothing is saved."""
    cancelled = job_manager.cancel_job(job_id)
    if not cancelled:
        # Not running on this server (already finished, or its server died):
        # just remove the stale slip so it stops showing in History.
        try:
            await asyncio.to_thread(job_store.delete_job, job_id)
        except Exception:
            logger.exception("could not delete job row %s", job_id)
    return {"cancelled": cancelled}


@app.get("/api/history/{run_id}")
async def api_history_get(run_id: int):
    run = await asyncio.to_thread(history_store.get_run, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="history entry not found")
    return run


@app.delete("/api/history/{run_id}")
async def api_history_delete(run_id: int):
    """Permanently remove one run (and its report/screenshots) from History."""
    deleted = await asyncio.to_thread(history_store.delete_run, run_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="history entry not found")
    return {"deleted": True, "id": run_id}


@app.get("/api/history/{run_id}/report")
async def api_history_report(run_id: int):
    found = await asyncio.to_thread(history_store.get_report, run_id)
    if not found:
        raise HTTPException(status_code=404, detail="report not found")
    filename, data = found
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.get("/api/history/{run_id}/screenshots")
async def api_history_screenshots(run_id: int):
    found = await asyncio.to_thread(history_store.get_screenshots, run_id)
    if not found:
        raise HTTPException(status_code=404, detail="screenshots not found")
    _, html_text = found
    return Response(content=html_text, media_type="text/html; charset=utf-8")


def _session_job_active(session: dict) -> bool:
    job = session.get("job")
    return job is not None and job.active


# ----------------------------------------------------------------------
# Connection resilience
#
# A browser connection can drop for reasons that have nothing to do with the
# container being up (wifi / VPN change, laptop sleep, a proxy idle timeout...).
# The UI therefore reconnects on its own and sends the same client id (?cid=)
# every time. A session is kept for a while after its socket drops, so the
# reconnected browser gets the same session back (generated files waiting for
# approval, run results, an in-flight run) instead of an empty one.
# ----------------------------------------------------------------------
_SESSIONS: dict[str, dict] = {}
_SESSION_TTL_SECONDS = 30 * 60


def _new_session() -> dict:
    return {
        "module": None, "screen": None, "origin": None,
        "feature": None, "script": None, "resolved": None,
        "pushed": False, "process": None, "pending_generate": None,
        "pending_sweep": None,
        "current_task": None,
        "job": None,
        "test_env": None,
        "ws": None,
        "user": None,
        "last_seen": time.monotonic(),
    }


def _prune_sessions() -> None:
    now = time.monotonic()
    for cid, sess in list(_SESSIONS.items()):
        if sess.get("ws") is not None or _session_job_active(sess):
            continue
        if now - sess.get("last_seen", now) > _SESSION_TTL_SECONDS:
            _SESSIONS.pop(cid, None)


# Logs a warning whenever something blocks the event loop for more than a couple of seconds.
# A blocked loop cannot answer WebSocket keepalive pings, which is one way a connection gets
# closed. The log line is the signal to go and find the blocking call.
_loop_monitor_task: asyncio.Task | None = None


async def _loop_lag_monitor():
    interval = 1.0
    while True:
        started = time.monotonic()
        await asyncio.sleep(interval)
        lag = time.monotonic() - started - interval
        if lag > 2.0:
            logger.warning("event loop was blocked for %.1fs - WebSocket pings could not be answered "
                           "during this time; a synchronous call is running inside async code", lag)


def _ensure_loop_monitor() -> None:
    global _loop_monitor_task
    if _loop_monitor_task is None or _loop_monitor_task.done():
        _loop_monitor_task = asyncio.create_task(_loop_lag_monitor())


@app.websocket("/ws/qc")
async def qc_session(websocket: WebSocket):
    await websocket.accept()
    user = ws_user(websocket)
    if user is None:
        await websocket.close(code=4401)   # not logged in
        return
    _ensure_loop_monitor()
    _prune_sessions()

    cid = (websocket.query_params.get("cid") or "").strip()[:64]
    session = _SESSIONS.get(cid) if cid else None
    # a session belongs to one person - nobody can take over someone else's session id
    if session is not None and (session.get("user") or {}).get("userCode") != user["userCode"]:
        session = None
    fresh = session is None
    if session is None:
        session = _new_session()
        if cid:
            _SESSIONS[cid] = session
    else:
        # Same browser coming back. If the server still thinks the old socket is open
        # (half-dead connection), drop it so only one connection owns the session.
        old = session.get("ws")
        if old is not None and old is not websocket:
            try:
                await old.close(code=4000)
            except Exception:
                pass
    session["ws"] = websocket
    session["user"] = user
    session["last_seen"] = time.monotonic()

    job = session.get("job")
    try:
        await websocket.send_json({
            "type": "resumed",
            "fresh": fresh,
            "job_active": bool(job is not None and job.active),
            "replaying": job.socket.pending() if job is not None else 0,
        })
        if job is not None:
            job.socket.detach()                 # buffer anything new until the replay is done
            await job.socket.attach(websocket)  # replay what the browser missed, then go live
    except Exception:
        logger.info("qc session: could not finish resume handshake", exc_info=True)

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except ValueError:
                await send_error(websocket, "invalid message (not JSON) - ignored.")
                continue
            if not isinstance(msg, dict):
                await send_error(websocket, "invalid message (expected an object) - ignored.")
                continue
            action = msg.get("action")
            session["last_seen"] = time.monotonic()

            if action == "ping":
                # UI heartbeat: keeps idle proxies from closing the socket and lets the UI
                # notice a dead connection quickly.
                await websocket.send_json({"type": "pong"})

            elif action == "set_env":
                session["current_task"] = asyncio.create_task(handle_set_env(websocket, session, msg))

            elif action == "fetch":
                session["current_task"] = asyncio.create_task(handle_fetch(websocket, session, msg))

            elif action == "fetch_module_queue":
                session["current_task"] = asyncio.create_task(handle_fetch_module_queue(websocket, session, msg))

            elif action == "generate":
                session["current_task"] = asyncio.create_task(handle_generate(websocket, session, msg))

            elif action == "discover":
                session["current_task"] = asyncio.create_task(handle_discover(websocket, session, msg))

            elif action == "start_sweep":
                session["current_task"] = asyncio.create_task(handle_start_sweep(websocket, session, msg))

            elif action == "generate_decision":
                session["current_task"] = asyncio.create_task(handle_generate_decision(websocket, session, msg))

            elif action == "auto_run":
                if _session_job_active(session):
                    await send_error(websocket, "A run is already in progress for this session, so this request was ignored. Wait for it to finish or click Terminate.")
                else:
                    scope_ = (msg.get("scope") or "module").strip().lower()
                    if scope_ == "screen":
                        job_module = (msg.get("module") or "").strip()
                        job_screen = (msg.get("screen") or "").strip()
                    elif scope_ == "screens":
                        job_module = ", ".join(dict.fromkeys(str((i or {}).get("module") or "").strip() for i in (msg.get("items") or []) if (i or {}).get("module")))
                        job_screen = ""
                    else:
                        job_module = ", ".join(dict.fromkeys(m.strip() for m in (msg.get("modules") or []) if m and m.strip()))
                        job_screen = ""
                    job = job_manager.start_job(
                        session=session, ws=websocket, source="auto_run",
                        module=job_module, screen=job_screen, queued_phase="auto_running",
                        runner=lambda jws, _msg=msg: handle_auto_run(jws, session, _msg),
                        dedupe_key="|".join([scope_, job_module, job_screen, ";".join(sorted(
                            f"{(i or {}).get('module', '')}/{(i or {}).get('screen', '')}" for i in (msg.get("items") or [])))]),
                    )
                    session["job"] = job
                    session["current_task"] = job.task

            elif action == "refine":
                if _session_job_active(session):
                    await send_error(websocket, "A run is already in progress for this session, so this request was ignored. Wait for it to finish or click Terminate.")
                else:
                    session["current_task"] = asyncio.create_task(handle_refine(websocket, session, msg))

            elif action == "refine_stop":
                task = session.get("refine_task")
                if task is not None and not task.done():
                    session["refine_stop_requested"] = True
                    task.cancel()

            elif action == "refine_undo":
                if _session_job_active(session):
                    await send_error(websocket, "A run is already in progress for this session, so this request was ignored. Wait for it to finish or click Terminate.")
                else:
                    session["current_task"] = asyncio.create_task(handle_refine_undo(websocket, session, msg))

            elif action == "list_catalog":
                # its own task: Terminate (which cancels current_task) must not cancel a module-list read
                session["catalog_task"] = asyncio.create_task(handle_list_catalog(websocket, session, msg))

            elif action == "overnight_run":
                if _session_job_active(session):
                    await send_error(websocket, "A run is already in progress for this session, so this request was ignored. Wait for it to finish or click Terminate.")
                else:
                    job_modules = ", ".join(dict.fromkeys(m.strip() for m in (msg.get("modules") or []) if isinstance(m, str) and m.strip()))
                    job = job_manager.start_job(
                        session=session, ws=websocket, source="overnight_run",
                        module=job_modules, screen="", queued_phase="auto_running",
                        runner=lambda jws, _msg=msg: handle_overnight_run(jws, session, _msg),
                        dedupe_key=",".join(sorted(job_modules.split(", "))),
                    )
                    session["job"] = job
                    session["current_task"] = job.task

            elif action == "approve":
                session["current_task"] = asyncio.create_task(handle_approve(websocket, session, msg))

            elif action == "approve_all":
                session["current_task"] = asyncio.create_task(handle_approve_all(websocket, session, msg))

            elif action == "reject_screen":
                session["current_task"] = asyncio.create_task(handle_reject_screen(websocket, session, msg))

            elif action == "reject":
                session["feature"] = None
                session["script"]  = None
                session["resolved"] = None
                session["pushed"]  = False
                session.pop("screens", None)
                session.pop("module_batches", None)
                session.pop("pending_generate", None)
                session.pop("pending_sweep", None)
                session.pop("run_results", None)
                _clear_stash_if_idle()
                await send_log(websocket, "rejected — nothing pushed.", "muted")
                await send_status(websocket, "idle")

            elif action == "run":
                if _session_job_active(session):
                    await send_error(websocket, "A run is already in progress for this session, so this request was ignored. Wait for it to finish or click Terminate.")
                else:
                    _apply_run_edits(session, msg)
                    job_module, job_screen = _run_row_info(session)
                    job = job_manager.start_job(
                        session=session, ws=websocket,
                        source="generate" if session.get("origin") == "generate" else "fetch",
                        module=job_module, screen=job_screen, queued_phase="running",
                        runner=lambda jws: handle_run(jws, session),
                    )
                    session["job"] = job
                    session["current_task"] = job.task

            elif action == "report":
                session["current_task"] = asyncio.create_task(handle_report(websocket, session))

            elif action == "screenshots":
                session["current_task"] = asyncio.create_task(handle_screenshots(websocket, session))

            elif action == "terminate":
                task = session.get("current_task")
                cancelled = False
                if task is not None and not task.done():
                    task.cancel()
                    cancelled = True
                proc = session.get("process")
                if proc is not None:
                    kill_process_tree(proc)
                    session["process"] = None
                    cancelled = True
                session["feature"] = None
                session["script"]  = None
                session["resolved"] = None
                session["pushed"]  = False
                session.pop("screens", None)
                session.pop("module_batches", None)
                session.pop("pending_generate", None)
                session.pop("pending_sweep", None)
                session.pop("run_results", None)
                _clear_stash_if_idle()
                await send_log(
                    websocket,
                    "terminated — cancelled the in-progress run." if cancelled else "nothing in progress to terminate.",
                    "muted",
                )
                await send_status(websocket, "idle")

            else:
                await send_error(websocket, f"unknown action: {action}")

    except WebSocketDisconnect:
        if session.get("ws") is not websocket:
            # A newer connection from the same browser has already taken this session over.
            logger.info("qc session: superseded socket closed")
            return
        session["ws"] = None
        session["last_seen"] = time.monotonic()
        logger.info("qc session disconnected")
        job = session.get("job")
        if job is not None and job.active:
            # A run / auto-run is in flight: let it finish in the backend.
            job.detach()
        elif session.get("process") is not None:
            try:
                kill_process_tree(session["process"])
            except ProcessLookupError:
                pass
