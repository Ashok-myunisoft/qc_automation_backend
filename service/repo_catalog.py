from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from service.architecture_resolver import (
    LEGACY_REGRESSION_TESTING_PREFIX, REGRESSION_TESTING_PREFIX,
    _group_screen_folders, _normalize_module_text, _searchable_tree,
)
from service import composite_screens, source_screen_discovery

logger = logging.getLogger(__name__)

CACHE_SECONDS = 300
SOURCE_CACHE_SECONDS = 7 * 24 * 60 * 60
SOURCE_REFRESH_RETRY_SECONDS = 5 * 60
_lock = threading.Lock()
_async_lock: asyncio.Lock | None = None
_cache: dict = {"at": 0.0, "data": None, "paths": {}}   # "paths": {(module, screen): feature file path}


def module_label(folder: str) -> str:
    """'Skill_Management_Module' -> 'Skill Management'."""
    name = re.sub(r"[_\-]+", " ", folder).strip()
    name = re.sub(r"\s+Module$", "", name, flags=re.I).strip()
    return name or folder


def build_catalog(tree: list[str], paths_out: dict | None = None) -> list[dict]:
    """[{"module": "Skill Management", "screens": ["Skill Domain", ...]}] sorted by name.
    paths_out, when given, is filled with {(module, screen): feature file path} (used for scenario counts)."""
    prefix = ""
    scoped = _searchable_tree(tree)
    if scoped and scoped[0].startswith(REGRESSION_TESTING_PREFIX):
        prefix = REGRESSION_TESTING_PREFIX
    elif scoped and scoped[0].startswith(LEGACY_REGRESSION_TESTING_PREFIX):
        prefix = LEGACY_REGRESSION_TESTING_PREFIX
    folders = _group_screen_folders(scoped)

    first: dict[str, str] = {}                     # module label -> the module folder name
    for directory in folders:
        rest = directory[len(prefix):] if prefix and directory.startswith(prefix) else directory
        parts = [p for p in rest.split("/") if p]
        if len(parts) < 2:
            continue
        first.setdefault(module_label(parts[0]), parts[0])

    result = []
    for label in sorted(first, key=str.lower):
        norm = _normalize_module_text(label)
        names: dict[str, None] = {}
        for directory in sorted(folders):
            parts = directory.split("/")
            if any(_normalize_module_text(p) == norm for p in parts[:-1]):
                names.setdefault(parts[-1], None)
                if paths_out is not None:
                    paths_out.setdefault((label, parts[-1]), folders[directory]["feature"])
        if names:
            result.append({"module": label, "screens": sorted(names, key=str.lower)})
    return result


def get_catalog(gl_factory: Callable, force: bool = False) -> dict:
    """{"modules": [...], "generated_at": iso, "cached": bool}. Raises on a GitLab failure (nothing cached then)."""
    with _lock:
        now = time.time()
        if not force and _cache["data"] is not None and now - _cache["at"] < CACHE_SECONDS:
            return {**_cache["data"], "cached": True}
        gl = gl_factory()
        tree = gl.get_repo_tree(force_refresh=True)
        paths: dict = {}
        data = {
            "modules": build_catalog(tree, paths),
            "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        _cache["at"], _cache["data"], _cache["paths"] = now, data, paths
        logger.info("repo catalog: %d module(s), %d screen(s)", len(data["modules"]),
                    sum(len(m["screens"]) for m in data["modules"]))
        return {**data, "cached": False}


def feature_paths() -> dict:
    """{(module, screen): feature file path} of the last QC catalog that was read."""
    return dict(_cache.get("paths") or {})


async def get_catalog_async(gl_factory: Callable, force: bool = False) -> dict:
    global _async_lock
    if _async_lock is None:
        _async_lock = asyncio.Lock()
    async with _async_lock:        # two browsers opening at once share one GitLab read
        return await asyncio.to_thread(get_catalog, gl_factory, force)


# ----------------------------------------------------------------------
# SOURCE catalog - the module -> screens list read from the SOURCE (Angular) repo.
# Used by Generate / Auto generate: a screen can be generated before it has any test in the QC repo,
# so the QC list above (only screens that already have a feature + script) would hide exactly the
# screens that need generating.
#
# A source screen candidate is a folder that directly holds a component HTML+TS pair under
# projects/<project>/. Supporting folders are skipped. For aliased, menu-hosted projects such
# as Financial -> finance, the registry narrows ordinary components; dashboard entry
# components and composite dashboards are kept because the form-viewer registry omits them.
# The five Material-Management modules instead use config/mm_screen_mapping.json.
# ----------------------------------------------------------------------
SOURCE_PROJECT_RE = re.compile(r"(?:^|/)projects/([^/]+)/")
# projects that are the app shell / host, not a module with screens of its own (edit if needed)
SOURCE_EXCLUDED_PROJECTS = {"gbhost"}
# folder names that hold supporting code, never a screen of their own
SOURCE_SKIP_SEGMENTS = {
    "shared", "common", "service", "services", "model", "models", "directive", "directives",
    "pipe", "pipes", "dialog", "dialogs", "popup", "popups", "assets", "public", "node_modules",
    "environments", "guards", "interceptors",
}
_MM_MAPPING_PATH = Path(__file__).resolve().parent.parent / "config" / "mm_screen_mapping.json"

_source_cache: dict = {"at": 0.0, "data": None}
_source_lock = threading.Lock()
_source_async_lock: asyncio.Lock | None = None
_source_refresh_task: asyncio.Task | None = None
_source_retry_after = 0.0
_SOURCE_CACHE_PATH = Path(__file__).resolve().parent.parent / "cache" / "source_repo_catalog.json"
_SOURCE_CACHE_VERSION = 10  # one entry per MM module: mapped transactions merged into the discovered module


def _source_identity() -> str:
    return ":".join((
        os.getenv("SOURCE_GITLAB_URL", "https://gitlab.com").strip().rstrip("/"),
        os.getenv("SOURCE_GITLAB_PROJECT_ID", ""),
        os.getenv("SOURCE_GITLAB_BRANCH", "main"),
    ))


def _load_source_cache() -> None:
    """Restore the last source catalog after a backend restart."""
    if _source_cache["data"] is not None:
        return
    try:
        payload = json.loads(_SOURCE_CACHE_PATH.read_text(encoding="utf-8"))
        data = payload.get("data")
        if (payload.get("version") != _SOURCE_CACHE_VERSION or payload.get("source") != _source_identity()
                or not isinstance(data, dict) or not isinstance(data.get("modules"), list)
                or not isinstance(data.get("generated_at"), str)):
            return
        _source_cache["at"] = float(payload["at"])
        _source_cache["data"] = data
    except (OSError, ValueError, TypeError, KeyError):
        return


def _save_source_cache() -> None:
    """Write a complete snapshot so readers never observe a partial catalog."""
    try:
        _SOURCE_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        temporary = _SOURCE_CACHE_PATH.with_suffix(".tmp")
        temporary.write_text(json.dumps({
            "version": _SOURCE_CACHE_VERSION, "source": _source_identity(),
            "at": _source_cache["at"], "data": _source_cache["data"],
        }, ensure_ascii=False), encoding="utf-8")
        temporary.replace(_SOURCE_CACHE_PATH)
    except OSError as e:
        logger.warning("could not persist source catalog: %s", e)


def _source_snapshot() -> tuple[dict | None, bool]:
    if _source_cache["data"] is None:
        with _source_lock:
            _load_source_cache()
    data = _source_cache["data"]
    stale = time.time() - _source_cache["at"] >= SOURCE_CACHE_SECONDS
    return data, stale


def _humanize(folder: str) -> str:
    """'target-master' -> 'Target Master'."""
    words = [w for w in re.split(r"[\s_\-]+", folder.strip()) if w]
    return " ".join(w[:1].upper() + w[1:] for w in words) or folder


def _mm_modules() -> dict[str, list[str]]:
    """{'Sales': ['Proforma Invoice', ...], ...} from config/mm_screen_mapping.json."""
    try:
        with open(_MM_MAPPING_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        logger.warning("could not read the MM screen mapping: %s", e)
        return {}
    out: dict[str, list[str]] = {}
    for key, screens in data.items():
        if key.startswith("_") or not isinstance(screens, dict):
            continue
        names: dict[str, str] = {}
        for name in screens:
            normalized = source_screen_discovery.normalize(name)
            label = _humanize(name)
            # The mapping can contain spelling aliases for one class, such as
            # "purchaseorder" and "purchase order". Show one picker entry.
            if normalized not in names or label.count(" ") > names[normalized].count(" "):
                names[normalized] = label
        out[key.strip().capitalize()] = sorted(names.values(), key=str.lower)
    return out


def build_source_catalog(tree: list[str], qc_modules: list[dict] | None = None,
                         registry_text: str | None = None) -> list[dict]:
    """[{"module": "Inventory", "screens": ["Item Master", ...]}] sorted by name.

    qc_modules (the QC catalog, when already cached) is only used to reuse its module / screen
    spelling for names that match, so a generated screen lands next to the existing tests."""
    qc_module_label: dict[str, str] = {}
    qc_screen_label: dict[tuple[str, str], str] = {}
    for m in qc_modules or []:
        mk = source_screen_discovery.project_key(_normalize_module_text(m["module"]))
        qc_module_label[mk] = m["module"]
        for sc in m.get("screens") or []:
            qc_screen_label[(mk, re.sub(r"[^a-z0-9]", "", sc.lower()))] = sc

    # The host keeps its user-facing module labels in icon filenames. Reuse
    # those labels when they match a source project exactly after normalization.
    icon_labels: dict[str, str] = {}
    for path in tree:
        if path.startswith("projects/gbhost/public/moduleicons/") and path.lower().endswith((".svg", ".png")):
            label = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
            icon_labels.setdefault(source_screen_discovery.normalize(label), label)

    files_by_dir: dict[str, set[str]] = {}
    for path in tree:
        if "/" not in path:
            continue
        directory, filename = path.rsplit("/", 1)
        if filename.endswith(".component.html") or filename.endswith(".component.ts"):
            files_by_dir.setdefault(directory, set()).add(filename.rsplit(".", 1)[-1])

    mm = _mm_modules()
    mm_keys = {_normalize_module_text(k) for k in mm}

    modules: dict[str, dict[str, str]] = {}        # normalised module -> {normalised screen: label}
    labels: dict[str, str] = {}
    for directory, exts in files_by_dir.items():
        if not {"html", "ts"} <= exts:             # needs BOTH the markup and the component class
            continue
        m = SOURCE_PROJECT_RE.search(directory + "/")
        if not m or m.group(1).lower() in SOURCE_EXCLUDED_PROJECTS:
            continue
        rest = (directory + "/")[m.end():].strip("/").split("/")   # folders below projects/<project>/
        rest = [r for r in rest if r]
        if not rest or any(p.lower() in SOURCE_SKIP_SEGMENTS for p in rest):
            continue
        mkey = _normalize_module_text(m.group(1))
        # Only an MM module's /transaction/ folder is taken from the mapping
        # instead (those screens share one BIZTRANSACTIONCLASS-driven component,
        # so there is no per-screen folder to discover here). Its /master/,
        # /report/ and /dashboard/ folders are ordinary screens and must still
        # go through normal discovery, or they never appear anywhere.
        if not mkey or (mkey in mm_keys and rest[0].lower() == "transaction"):
            continue
        labels.setdefault(mkey, qc_module_label.get(mkey) or icon_labels.get(mkey)
                          or source_screen_discovery.SOURCE_PROJECT_LABELS.get(mkey)
                          or _humanize(module_label(m.group(1))))
        skey = re.sub(r"[^a-z0-9]", "", rest[-1].lower())
        modules.setdefault(mkey, {}).setdefault(skey, qc_screen_label.get((mkey, skey)) or _humanize(rest[-1]))

    # A direct dashboard entry has a component pair named for its folder.
    # A differently named pair in that folder can be a shared child component.
    dashboard_entries: dict[str, dict[str, str]] = {}
    tree_paths = set(tree)
    for directory in files_by_dir:
        parts = directory.split("/")
        if len(parts) != 4 or parts[0].lower() != "projects" or parts[2].lower() != "dashboard":
            continue
        folder = parts[-1]
        if (f"{directory}/{folder}.component.ts" not in tree_paths
                or f"{directory}/{folder}.component.html" not in tree_paths):
            continue
        mkey = _normalize_module_text(parts[1])
        # Already scoped to parts[2] == "dashboard" above, so this is never an
        # MM module's /transaction/ folder - the MM mapping skip does not apply.
        key = source_screen_discovery.normalize(folder)
        default_label = (f"{composite_screens.catalog_label(directory, folder)} Dashboard"
                         if folder.lower().endswith("dashboard") else _humanize(folder))
        label = qc_screen_label.get((mkey, key)) or default_label
        dashboard_entries.setdefault(mkey, {})[key] = label

    # A screen may be implemented by child components without a parent pair.
    # The registry separates those from menu folders, whose children are each
    # a screen and must stay in the list instead of the folder that holds them.
    registered_dirs = source_screen_discovery.all_registered_screen_dirs(tree, registry_text)
    for (mkey, skey), (directory, _files, composite_module_label, screen_label) in composite_screens.discover_sources(tree, registered_dirs).items():
        # Same scoping as the direct-component loop above: only an MM module's
        # own /transaction/ folder is excluded (covered by the MM mapping instead).
        dir_parts = directory.split("/")
        if mkey in mm_keys and len(dir_parts) > 2 and dir_parts[2].lower() == "transaction":
            continue
        labels[mkey] = (qc_module_label.get(mkey) or icon_labels.get(mkey)
                        or source_screen_discovery.SOURCE_PROJECT_LABELS.get(mkey)
                        or composite_module_label)
        label = (qc_screen_label.get((mkey, skey))
                 or composite_screens.catalog_label(directory, screen_label))
        modules.setdefault(mkey, {})[skey] = label
        if "/dashboard/" in directory.lower():
            dashboard_entries.setdefault(mkey, {})[skey] = label
        for path in _files:
            child = path.split("/", 1)[0]
            modules[mkey].pop(re.sub(r"[^a-z0-9]", "", child.lower()), None)

    # For aliased, menu-hosted projects, the registry provides a safer list
    # of ordinary components than every pair (many finance report subviews
    # are not screens). Keep dashboard entry components and composites too.
    if registry_text:
        for alias, project in source_screen_discovery.SOURCE_PROJECT_ALIASES.items():
            directories, unmatched = source_screen_discovery.registered_screen_dirs(
                tree, alias, registry_text)
            if directories and not unmatched and project in modules:
                registered = {
                    re.sub(r"[^a-z0-9]", "", d.rsplit("/", 1)[-1].lower()):
                    qc_screen_label.get((project, re.sub(r"[^a-z0-9]", "", d.rsplit("/", 1)[-1].lower())))
                    or _humanize(d.rsplit("/", 1)[-1])
                    for d in directories
                }
                # The form-viewer registry does not register these dashboards.
                registered_labels = {source_screen_discovery.normalize(name) for name in registered.values()}
                for key, name in dashboard_entries.get(project, {}).items():
                    if key not in registered and source_screen_discovery.normalize(name) not in registered_labels:
                        registered[key] = name
                        registered_labels.add(source_screen_discovery.normalize(name))
                modules[project] = registered
                labels[project] = (qc_module_label.get(project)
                                   or source_screen_discovery.SOURCE_PROJECT_LABELS.get(project, labels[project]))
            elif directories or unmatched:
                logger.warning("source catalog registry incomplete for %s: %d folders, %d unmatched",
                               alias, len(directories), len(unmatched))

    # An MM module's transaction screens share one component, so they have no
    # folder to discover and come from the mapping instead - but they belong to
    # the SAME module as its discovered master/report/dashboard screens. Adding
    # them to the module dict keyed by module (rather than appending a second
    # row) keeps one entry per module by construction, and collapses spellings
    # that differ between the two sources ("JobWork" / "Jobwork").
    for label, screens in mm.items():
        mkey = _normalize_module_text(label)
        if not mkey:
            continue
        labels.setdefault(mkey, qc_module_label.get(mkey) or icon_labels.get(mkey) or label)
        for screen in screens:
            modules.setdefault(mkey, {}).setdefault(source_screen_discovery.normalize(screen), screen)

    result = [{"module": labels[k], "screens": sorted(v.values(), key=str.lower)} for k, v in modules.items() if v]
    # A menu may expose a master owned by another source project. Include it
    # only while its declared component pair exists in this source tree.
    try:
        with open(_MM_MAPPING_PATH, "r", encoding="utf-8") as f:
            menu_screens = json.load(f).get("_meta", {}).get("cross_module_menu_screens", {})
    except (OSError, ValueError):
        menu_screens = {}
    paths = set(tree)
    for name, info in menu_screens.items():
        wanted = source_screen_discovery.normalize(name)
        component_found = any(
            path.endswith(".component.ts")
            and source_screen_discovery.normalize(path.rsplit("/", 1)[-1].removesuffix(".component.ts")) == wanted
            and path.removesuffix(".ts") + ".html" in paths
            for path in paths
        )
        if not component_found:
            continue
        for module in info.get("modules") or []:
            target = next((item for item in result if _normalize_module_text(item["module"]) == _normalize_module_text(module)), None)
            if not target:
                continue
            # Normal discovery may already list this folder under a plainer
            # label (e.g. "Itemparty"); the mapping's spaced label matches the
            # live menu, so replace any same-screen entry rather than duplicate.
            target["screens"] = [s for s in target["screens"]
                                 if source_screen_discovery.normalize(s) != wanted]
            target["screens"].append(_humanize(name))
            target["screens"].sort(key=str.lower)
    result.sort(key=lambda r: r["module"].lower())
    return result


def get_source_catalog(gl_factory: Callable, force: bool = False) -> dict:
    """Read source modules and screens, retaining the last good snapshot on errors."""
    with _source_lock:
        _load_source_cache()
        now = time.time()
        if not force and _source_cache["data"] is not None and now - _source_cache["at"] < SOURCE_CACHE_SECONDS:
            return {**_source_cache["data"], "cached": True}
        try:
            gl = gl_factory()
            tree = gl.get_repo_tree(force_refresh=force)
            registry_text = None
            if source_screen_discovery.REGISTRY_PATH in tree:
                try:
                    registry_text = gl.fetch_file(source_screen_discovery.REGISTRY_PATH)
                except Exception:
                    logger.exception("source catalog registry could not be read")
            data = {
                "modules": build_source_catalog(tree, registry_text=registry_text),
                "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            if not data["modules"]:
                raise ValueError("source repository returned no modules")
        except Exception as e:
            if _source_cache["data"] is None:
                raise
            logger.warning("source catalog refresh failed; serving saved catalog: %s", e)
            return {**_source_cache["data"], "cached": True, "stale": True, "refresh_error": str(e)}
        _source_cache["at"], _source_cache["data"] = time.time(), data
        _save_source_cache()
        logger.info("source catalog: %d module(s), %d screen(s)", len(data["modules"]),
                    sum(len(m["screens"]) for m in data["modules"]))
        return {**data, "cached": False, "stale": False}


async def get_source_catalog_async(gl_factory: Callable, force: bool = False) -> dict:
    global _source_async_lock, _source_refresh_task
    if _source_async_lock is None:
        _source_async_lock = asyncio.Lock()
    async with _source_async_lock:
        saved, stale = _source_snapshot()
        if saved is not None and not force:
            if (stale and time.time() >= _source_retry_after
                    and (_source_refresh_task is None or _source_refresh_task.done())):
                _source_refresh_task = asyncio.create_task(asyncio.to_thread(get_source_catalog, gl_factory, True))
                _source_refresh_task.add_done_callback(_log_source_refresh)
            return {**saved, "cached": True, "stale": stale,
                    "refreshing": bool(stale and _source_refresh_task and not _source_refresh_task.done())}
        if force and _source_refresh_task is not None and not _source_refresh_task.done():
            return await _source_refresh_task
        return await asyncio.to_thread(get_source_catalog, gl_factory, force)


def _log_source_refresh(task: asyncio.Task) -> None:
    global _source_retry_after
    try:
        result = task.result()
        if result.get("refresh_error"):
            _source_retry_after = time.time() + SOURCE_REFRESH_RETRY_SECONDS
            logger.warning("background source catalog refresh failed: %s", result["refresh_error"])
        else:
            _source_retry_after = 0.0
    except Exception:
        _source_retry_after = time.time() + SOURCE_REFRESH_RETRY_SECONDS
        logger.exception("background source catalog refresh failed")
