"""Find screens implemented by several component pairs in one source folder."""
from __future__ import annotations

import re
from collections import defaultdict


def _key(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


def _label(value: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", " ", value).replace("_", " ").replace("-", " ").strip()


def catalog_label(directory: str, folder: str) -> str:
    """Use a dashboard's screen name rather than its implementation suffix."""
    if "/dashboard/" not in directory.lower() or not folder.lower().endswith("dashboard"):
        return _label(folder)
    name = _label(folder[:-len("dashboard")])
    # Some Angular folders are all lowercase, so their final descriptive word
    # has no case boundary (budgetanalysisdashboard, ctcstatusdashboard, ...).
    if " " not in name:
        for suffix in ("analysis", "status", "list", "stage", "order"):
            if name.lower().endswith(suffix) and len(name) > len(suffix):
                name = f"{name[:-len(suffix)]} {name[-len(suffix):]}"
                break
    return " ".join(word[:1].upper() + word[1:] for word in name.split())


def discover_sources(tree: list[str],
                     registered_dirs: set[str] | None = None,
                     ) -> dict[tuple[str, str], tuple[str, list[str], str, str]]:
    """Find parent folders with at least two immediate child component pairs.

    A parent with its own component pair is a normal screen and is resolved
    through that pair instead. The requested module and screen must match the
    candidate exactly before the resolver uses it.

    registered_dirs (the folders the form-viewer registry declares screens)
    separates a composite screen from a menu folder, which has the same shape
    in the source tree. A dashboard assembles its children into one screen, so
    its children are not screens themselves; a menu folder such as
    projects/inventory/master/itemmenu holds children that each ARE a screen.
    Without it every menu folder is reported as one screen and its real child
    screens are hidden behind it.
    """
    by_dir: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for path in tree:
        match = re.fullmatch(r"(.+)/([^/]+)\.component\.(ts|html)", path, re.I)
        if match:
            by_dir[match.group(1)][match.group(2)].add(match.group(3).lower())
    pairs = {directory: sorted(stem for stem, exts in stems.items() if {"ts", "html"} <= exts)
             for directory, stems in by_dir.items()}
    children: dict[str, list[tuple[str, str]]] = defaultdict(list)
    for directory, stems in pairs.items():
        if not stems or "/" not in directory:
            continue
        parent, child = directory.rsplit("/", 1)
        for stem in stems:
            children[parent].append((child, stem))

    found = {}
    for parent, components in children.items():
        parts = parent.split("/")
        # projects/<module>/<category> is a grouping folder, not a screen.
        if len(parts) < 4 or parts[0].lower() != "projects" or pairs.get(parent):
            continue
        if len({child for child, _stem in components}) < 2:
            continue
        # Outside /dashboard/ a child that is itself a registered screen marks
        # a menu folder: keep those children as screens and skip the parent.
        # Dashboards are always one screen, so they are judged by their folder
        # and not by their children (a dashboard may reuse a registered view).
        if (registered_dirs and "/dashboard/" not in parent.lower()
                and any(f"{parent}/{child}" in registered_dirs for child, _stem in components)):
            continue
        module, screen = parts[1], parts[-1]
        files = [f"{child}/{stem}.component.{ext}"
                 for child, stem in sorted(components) for ext in ("ts", "html")]
        key = (_key(module), _key(screen))
        if key not in found:
            found[key] = (parent, files, _label(module), _label(screen))
    return found
