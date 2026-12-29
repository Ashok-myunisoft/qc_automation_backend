"""Small, deterministic helpers for finding menu-hosted source screens."""

from __future__ import annotations

import json
import re
from collections import defaultdict


REGISTRY_PATH = "features/gbformviewer/gbformviewer.registry.json"
SOURCE_PROJECT_ALIASES = {"financial": "finance"}
SOURCE_PROJECT_LABELS = {"finance": "Financial"}


def normalize(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def project_key(module: str) -> str:
    name = normalize(module)
    return SOURCE_PROJECT_ALIASES.get(name, name)


def has_project_alias(module: str) -> bool:
    return normalize(module) in SOURCE_PROJECT_ALIASES


def project_tree(tree: list[str], module: str) -> list[str]:
    """Scope by the actual Angular project folder, not by incidental filenames."""
    key = project_key(module)
    return [p for p in tree if re.match(r"^projects/([^/]+)/", p, re.I)
            and normalize(p.split("/", 2)[1]) == key]


def _component_pairs(tree: list[str]) -> dict[str, set[str]]:
    parts: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for path in tree:
        m = re.match(r"^(.+)/([^/]+)\.component\.(ts|html)$", path, re.I)
        if m:
            parts[m.group(1)][normalize(m.group(2))].add(m.group(3).lower())
    return {directory: {stem for stem, extensions in stems.items() if {"ts", "html"} <= extensions}
            for directory, stems in parts.items()}


def registered_screen_dirs(tree: list[str], module: str, registry_text: str) -> tuple[list[str], list[str]]:
    """Resolve registered components to verified TS+HTML folders in this project.

    The registry is stronger screen evidence than an arbitrary component pair:
    report subviews and shared controls often have pairs but are not menu screens.
    Returns (unique folders, unmatched registry keys) for a completeness check.
    """
    try:
        registry = json.loads(registry_text)
    except (TypeError, ValueError):
        return [], ["registry is not valid JSON"]
    if not isinstance(registry, dict):
        return [], ["registry is not a JSON object"]

    project = project_key(module)
    pairs = _component_pairs(project_tree(tree, module))
    selected: dict[str, None] = {}
    unmatched: list[str] = []
    for key, item in registry.items():
        if not isinstance(item, dict) or normalize(item.get("remote")) != project:
            continue
        exposed = normalize(str(item.get("exposeKey") or "").rsplit("/", 1)[-1])
        if exposed.endswith("component"):
            exposed = exposed[:-len("component")]
        short_key = normalize(key)
        if short_key.startswith(project):
            short_key = short_key[len(project):]
        names = {n for n in (exposed, short_key) if n}
        if exposed.startswith(project):
            names.add(exposed[len(project):])

        matches = []
        for directory, stems in pairs.items():
            folder = normalize(directory.rsplit("/", 1)[-1])
            if not (names & (stems | {folder})):
                continue
            # Prefer the primary master/transaction screen to a same-named
            # report checklist component; never use a filename alone.
            area = directory.split("/")[2] if len(directory.split("/")) > 2 else ""
            area_rank = {"master": 4, "transaction": 4, "others": 3,
                         "dashboard": 2, "report": 1}.get(area, 0)
            name_rank = 2 if exposed in stems or exposed == folder else 1
            matches.append((area_rank, name_rank, directory))
        if not matches:
            unmatched.append(str(key))
            continue
        matches.sort(key=lambda row: (-row[0], -row[1], row[2]))
        if len(matches) > 1 and matches[0][:2] == matches[1][:2]:
            unmatched.append(str(key))  # ambiguous: do not guess
            continue
        selected[matches[0][2]] = None
    return sorted(selected), unmatched


def all_registered_screen_dirs(tree: list[str], registry_text: str | None) -> set[str]:
    """Every folder the registry declares a screen, across all source projects.

    registered_screen_dirs() answers one project at a time for the module list.
    Telling a composite screen from a menu folder needs the whole set, because
    the folders being judged belong to many projects.
    """
    if not registry_text:
        return set()
    projects = {path.split("/")[1] for path in tree
                if path.startswith("projects/") and path.count("/") > 1}
    found: set[str] = set()
    for project in projects:
        try:
            directories, _unmatched = registered_screen_dirs(tree, project, registry_text)
        except Exception:                      # one bad project must not lose the rest
            continue
        found.update(directories)
    return found
