import asyncio
import logging
import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from Agents.architecture_agent import ArchitectureAgent
from service import composite_screens, source_screen_discovery

logger = logging.getLogger(__name__)

_architecture_agent = ArchitectureAgent()

MIN_CONFIDENCE = 0.55
MIN_MODULE_CONFIDENCE = 0.5
MIN_AGENT_CONFIDENCE = 0.6
AMBIGUITY_MARGIN = 0.08
MODULE_HIT_THRESHOLD = 0.75

_MODULE_STOPWORDS = {"module", "the", "and"}

REGRESSION_TESTING_PREFIX = "Regression-Testing/"
LEGACY_REGRESSION_TESTING_PREFIX = "cypress/src/features/Regression-Testing/"


def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _normalize_module_text(text: str) -> str:
    words = re.split(r"[^a-zA-Z0-9]+", text.strip().lower())
    return "".join(w for w in words if w and w not in _MODULE_STOPWORDS)


def _pascal(text: str) -> str:
    words = re.split(r"[\s_-]+", text.strip())
    return "".join(w[:1].upper() + w[1:] for w in words if w)


def _similarity(a: str, b: str) -> float:
    return SequenceMatcher(None, a, b).ratio()


def _searchable_tree(tree: list[str]) -> list[str]:
    scoped = [p for p in tree if p.startswith(REGRESSION_TESTING_PREFIX)]
    if scoped:
        return scoped

    legacy_scoped = [p for p in tree if p.startswith(LEGACY_REGRESSION_TESTING_PREFIX)]
    return legacy_scoped if legacy_scoped else tree

@dataclass
class ResolvedFeature:
    dir: str            # the screen's folder
    feature_path: str   # full path to the .feature file
    script_path: str    # full path to the paired script file
    slug: str            # filesystem-safe screen identifier (folder's own name), used to name the isolated local run folder — never a repo path
    confidence: float
    ambiguous: bool
    resolved_by: str = "fuzzy"  # "agent" or "fuzzy"


def _group_screen_folders(tree: list[str]) -> dict[str, dict]:
    """Every folder containing >=1 .feature file, with the .feature path and
    every candidate script path (.js/.cy.js, excluding the feature itself)
    directly inside it."""
    folders: dict[str, dict] = {}
    for path in tree:
        if "/" not in path:
            continue
        directory, filename = path.rsplit("/", 1)
        if filename.endswith(".feature"):
            folders.setdefault(directory, {"feature": None, "scripts": []})
            folders[directory]["feature"] = path
        elif filename.endswith(".cy.js") or filename.endswith(".js"):
            folders.setdefault(directory, {"feature": None, "scripts": []})
            folders[directory]["scripts"].append(path)

    return {d: v for d, v in folders.items() if v["feature"] is not None and v["scripts"]}


def _pick_script(scripts: list[str], screen: str) -> str:
    """Most screens have exactly one script in their folder. If there's ever
    more than one, pick the one whose filename best matches the screen name."""
    if len(scripts) == 1:
        return scripts[0]
    screen_norm = _normalize(screen)
    scored = sorted(
        scripts,
        key=lambda p: _similarity(_normalize(p.rsplit("/", 1)[-1].rsplit(".", 1)[0]), screen_norm),
        reverse=True,
    )
    return scored[0]


def resolve_existing(tree: list[str], module: str, screen: str) -> ResolvedFeature | None:
    """Fuzzy matcher: finds the screen folder whose path contains the given
    module (anywhere in the path) and whose folder name / feature filename
    best matches the given screen — independent of folder depth."""
    module_norm = _normalize_module_text(module)
    screen_norm = _normalize(screen)

    scored = []
    for directory, info in _group_screen_folders(_searchable_tree(tree)).items():
        parts = directory.split("/")
        module_hit = any(_similarity(_normalize_module_text(p), module_norm) > MODULE_HIT_THRESHOLD for p in parts)
        if not module_hit:
            continue

        screen_folder = parts[-1]
        feature_stem = info["feature"].rsplit("/", 1)[-1][: -len(".feature")]
        score = max(
            _similarity(_normalize(screen_folder), screen_norm),
            _similarity(_normalize(feature_stem), screen_norm),
        )
        scored.append((score, directory, info))

    if not scored:
        return None

    scored.sort(key=lambda t: t[0], reverse=True)
    best_score, best_dir, best_info = scored[0]
    if best_score < MIN_CONFIDENCE:
        return None

    ambiguous = len(scored) > 1 and (best_score - scored[1][0]) < AMBIGUITY_MARGIN
    script_path = _pick_script(best_info["scripts"], screen)

    return ResolvedFeature(
        dir=best_dir,
        feature_path=best_info["feature"],
        script_path=script_path,
        slug=best_dir.rsplit("/", 1)[-1],
        confidence=round(best_score, 3),
        ambiguous=ambiguous,
    )


def _module_matches_exactly(parts: list[str], module_norm: str) -> bool:
    return bool(module_norm) and any(_normalize_module_text(p) == module_norm for p in parts)


def resolve_existing_exact(tree: list[str], module: str, screen: str) -> ResolvedFeature | None:
    module_norm = _normalize_module_text(module)
    screen_norm = _normalize(screen)
    if not module_norm or not screen_norm:
        return None

    hits = []
    for directory, info in _group_screen_folders(_searchable_tree(tree)).items():
        parts = directory.split("/")
        if not _module_matches_exactly(parts[:-1], module_norm):
            continue
        feature_stem = info["feature"].rsplit("/", 1)[-1][: -len(".feature")]
        if _normalize(parts[-1]) == screen_norm or _normalize(feature_stem) == screen_norm:
            hits.append((directory, info))

    if not hits:
        return None

    hits.sort(key=lambda t: t[0])
    best_dir, best_info = hits[0]
    return ResolvedFeature(
        dir=best_dir,
        feature_path=best_info["feature"],
        script_path=_pick_script(best_info["scripts"], screen),
        slug=best_dir.rsplit("/", 1)[-1],
        confidence=1.0,
        ambiguous=len(hits) > 1,
        resolved_by="exact",
    )


def resolve_module_screens_exact(tree: list[str], module: str) -> list[ResolvedFeature]:
    """Every screen folder under a path segment that IS the given module."""
    module_norm = _normalize_module_text(module)
    results = []
    for directory, info in _group_screen_folders(_searchable_tree(tree)).items():
        parts = directory.split("/")
        if not _module_matches_exactly(parts[:-1], module_norm):
            continue
        screen_name = parts[-1]
        results.append(ResolvedFeature(
            dir=directory,
            feature_path=info["feature"],
            script_path=_pick_script(info["scripts"], screen_name),
            slug=screen_name,
            confidence=1.0,
            ambiguous=False,
            resolved_by="exact",
        ))
    results.sort(key=lambda r: r.dir)
    return results


def resolve_module_screens(tree: list[str], module: str) -> list[ResolvedFeature]:
    """Every screen folder anywhere under a path matching the given module."""
    module_norm = _normalize_module_text(module)
    results = []
    for directory, info in _group_screen_folders(_searchable_tree(tree)).items():
        parts = directory.split("/")
        module_hit = any(_similarity(_normalize_module_text(p), module_norm) > MODULE_HIT_THRESHOLD for p in parts)
        if not module_hit:
            continue

        screen_name = directory.rsplit("/", 1)[-1]
        results.append(ResolvedFeature(
            dir=directory,
            feature_path=info["feature"],
            script_path=_pick_script(info["scripts"], screen_name),
            slug=screen_name,
            confidence=1.0,
            ambiguous=False,
        ))

    results.sort(key=lambda r: r.dir)
    return results


def _valid_feature_candidate(tree_set: set[str], directory: str, feature_path: str, script_path: str) -> bool:
    if not directory or not feature_path or not script_path:
        return False
    if feature_path not in tree_set or script_path not in tree_set:
        return False
    if feature_path.rsplit("/", 1)[0] != directory:
        return False
    if script_path.rsplit("/", 1)[0] != directory:
        return False
    if not feature_path.endswith(".feature"):
        return False
    if script_path == feature_path:
        return False
    if not (script_path.endswith(".js") or script_path.endswith(".cy.js")):
        return False
    return True


def _feature_from_agent_result(result: dict) -> ResolvedFeature | None:
    directory    = result.get("dir")
    feature_path = result.get("feature_path")
    script_path  = result.get("script_path")
    confidence   = result.get("confidence")

    if not isinstance(confidence, (int, float)) or confidence < MIN_AGENT_CONFIDENCE:
        return None

    return ResolvedFeature(
        dir=directory,
        feature_path=feature_path,
        script_path=script_path,
        slug=directory.rsplit("/", 1)[-1],
        confidence=round(float(confidence), 3),
        ambiguous=bool(result.get("ambiguous", False)),
        resolved_by="agent",
    )


async def resolve_existing_precise(tree: list[str], module: str, screen: str) -> ResolvedFeature | None:
    resolved = resolve_existing_exact(tree, module, screen)
    if resolved is None:
        logger.info("no exact folder for module=%r screen=%r -- reporting not found", module, screen)
    else:
        logger.info("exact match module=%r screen=%r -> %s", module, screen, resolved.dir)
    return resolved


async def resolve_module_screens_precise(tree: list[str], module: str) -> list[ResolvedFeature]:
    results = resolve_module_screens_exact(tree, module)
    logger.info("exact module match module=%r -> %d screen(s)", module, len(results))
    return results


def _existing_module_folder(tree: list[str], module_norm: str) -> str | None:
    """The exact spelling of a module folder already in the repo that matches
    `module_norm`, or None. Two spellings of the same module normalize equal
    (e.g. 'CRM-Sales' and 'CRMSales'), so when both exist we prefer the one
    that keeps a word separator (the human-authored folder) over a collapsed
    one, then the one holding more screens. Without this, a new screen for an
    existing module is named by `_pascal`, which drops the hyphen and spawns a
    duplicate module folder."""
    if not module_norm:
        return None
    scoped = _searchable_tree(tree)
    if scoped and scoped[0].startswith(REGRESSION_TESTING_PREFIX):
        prefix = REGRESSION_TESTING_PREFIX
    elif scoped and scoped[0].startswith(LEGACY_REGRESSION_TESTING_PREFIX):
        prefix = LEGACY_REGRESSION_TESTING_PREFIX
    else:
        prefix = ""

    counts: dict[str, int] = {}
    for directory in _group_screen_folders(scoped):
        rest = directory[len(prefix):] if prefix and directory.startswith(prefix) else directory
        parts = [p for p in rest.split("/") if p]
        if len(parts) < 2:
            continue
        folder = parts[0]
        if _normalize_module_text(folder) == module_norm:
            counts[folder] = counts.get(folder, 0) + 1
    if not counts:
        return None

    def rank(name: str) -> tuple:
        stem = re.sub(r"[_\-]?module$", "", name, flags=re.I)
        has_separator = bool(re.search(r"[\s_-]", stem))
        return (has_separator, counts[name], name)

    return max(counts, key=rank)


def build_new_path(module: str, screen: str, tree: list[str] | None = None) -> ResolvedFeature:
    module_folder = _existing_module_folder(tree, _normalize_module_text(module)) if tree else None
    if not module_folder:
        module_folder = f"{_pascal(module)}_Module"
    screen_name = _pascal(screen)
    directory = f"Regression-Testing/{module_folder}/{screen_name}"

    return ResolvedFeature(
        dir=directory,
        feature_path=f"{directory}/{screen_name}.feature",
        script_path=f"{directory}/{screen_name}.js",
        slug=screen_name,
        confidence=1.0,
        ambiguous=False,
    )


@dataclass
class ResolvedSource:
    dir: str
    files: list[str]
    confidence: float
    ambiguous: bool
    resolved_by: str = "fuzzy"


def _group_by_dir(tree: list[str]) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {}
    for path in tree:
        if "/" not in path:
            continue
        directory, filename = path.rsplit("/", 1)
        groups.setdefault(directory, []).append(filename)
    return groups


def resolve_source_screen_component_exact(tree: list[str], module: str, screen: str) -> ResolvedSource | None:
    """Prefer a real component pair named for the screen, wherever it lives in the module."""
    owner = source_screen_discovery.project_key(module)
    wanted = _normalize(screen)
    matches = []
    for directory, files in _group_by_dir(tree).items():
        parts = directory.split("/")
        if len(parts) < 3 or parts[0].lower() != "projects" or _normalize(parts[1]) != owner:
            continue
        names = set(files)
        if any(_normalize(name.removesuffix(".component.ts")) == wanted
               and name.removesuffix(".ts") + ".html" in names
               for name in files if name.endswith(".component.ts")):
            matches.append((directory, files))
    if len(matches) != 1:
        return None
    directory, files = matches[0]
    return ResolvedSource(dir=directory, files=files, confidence=1.0,
                          ambiguous=False, resolved_by="exact-component")


def resolve_source_screen_component_near(tree: list[str], module: str, screen: str) -> ResolvedSource | None:
    """Resolve a minor screen-name spelling difference to one direct component pair."""
    owner, wanted = source_screen_discovery.project_key(module), _normalize(screen)
    scored = []
    for directory, files in _group_by_dir(tree).items():
        parts = directory.split("/")
        if len(parts) < 3 or parts[0].lower() != "projects" or _normalize(parts[1]) != owner:
            continue
        names = set(files)
        for name in files:
            if not name.endswith(".component.ts") or name.removesuffix(".ts") + ".html" not in names:
                continue
            score = _similarity(wanted, _normalize(name.removesuffix(".component.ts")))
            if score >= 0.92:
                scored.append((score, directory, files))
    scored.sort(key=lambda hit: hit[0], reverse=True)
    if not scored or (len(scored) > 1 and scored[0][0] - scored[1][0] < 0.08):
        return None
    score, directory, files = scored[0]
    return ResolvedSource(dir=directory, files=files, confidence=round(score, 3),
                          ambiguous=False, resolved_by="component-near-match")


def resolve_source_screen_cross_module_exact(tree: list[str], module: str, screen: str) -> ResolvedSource | None:
    """Use a unique exact component pair when a menu module imports another project's screen."""
    wanted = _normalize(screen)
    owner = _normalize(module)
    matches = []
    for directory, files in _group_by_dir(tree).items():
        parts = directory.split("/")
        if len(parts) < 4 or parts[0].lower() != "projects" or _normalize(parts[1]) == owner:
            continue
        if _normalize(parts[-1]) != wanted:
            continue
        stems = {filename.rsplit(".component.", 1)[0] for filename in files
                 if filename.endswith((".component.ts", ".component.html"))}
        if any(_normalize(stem) == wanted and
               {f"{stem}.component.ts", f"{stem}.component.html"} <= set(files) for stem in stems):
            matches.append((directory, files))
    if len(matches) != 1:
        return None
    directory, files = matches[0]
    return ResolvedSource(dir=directory, files=files, confidence=1.0,
                          ambiguous=True, resolved_by="exact-cross-module")


CROSS_MODULE_MARGIN = 0.15  # how much better the module-agnostic pick must
                             # score before we trust it over a module-scoped
                             # one — this is a deliberately high bar, since
                             # ignoring the module_hit gate risks pulling in
                             # an unrelated same-named screen from a totally
                             # different feature area. Only worth it when the
                             # improvement is decisive, not marginal.


def _best_by_screen_name_only(tree: list[str], screen: str) -> tuple[float, str, list[str]] | None:
    """Ignores the module entirely — scores every directory in the tree by
    how well its LAST segment matches the screen name. Exists because some
    real repos implement a module's screen inside a *different* project
    folder (e.g. an ESS screen whose actual source lives under hrms/, since
    HRMS owns the underlying employee data and ESS just surfaces it) — a
    module-scoped search can never find that, no matter how good the
    screen-name matching is, because it never even looks at that path."""
    screen_norm = _normalize(screen)
    scored = []
    for directory, files in _group_by_dir(tree).items():
        if not files:
            continue
        screen_folder = directory.rsplit("/", 1)[-1]
        score = _similarity(_normalize(screen_folder), screen_norm)
        scored.append((score, directory, files))
    if not scored:
        return None
    scored.sort(key=lambda t: t[0], reverse=True)
    return scored[0]


def resolve_source_screen(tree: list[str], module: str, screen: str) -> ResolvedSource | None:
    module_norm = _normalize(module)
    screen_norm = _normalize(screen)

    scored: list[tuple[float, str, list[str]]] = []
    for directory, files in _group_by_dir(tree).items():
        parts = directory.split("/")
        module_hit = any(_similarity(_normalize(p), module_norm) > MODULE_HIT_THRESHOLD for p in parts)
        if not module_hit or not files:
            continue
        screen_folder = parts[-1]
        score = _similarity(_normalize(screen_folder), screen_norm)
        scored.append((score, directory, files))

    scored.sort(key=lambda t: t[0], reverse=True)
    module_scoped_best = scored[0] if scored else None

    cross_module_best = _best_by_screen_name_only(tree, screen)

    if cross_module_best and (
        module_scoped_best is None
        or cross_module_best[0] - module_scoped_best[0] >= CROSS_MODULE_MARGIN
    ):
        best_score, best_dir, best_files = cross_module_best
        if best_score < MIN_CONFIDENCE:
            return None
        logger.info(
            "resolve_source_screen: cross-module match for module=%r screen=%r -> %r "
            "(score %.3f beat module-scoped %s by >= %.2f)",
            module, screen, best_dir, best_score,
            f"{module_scoped_best[0]:.3f}" if module_scoped_best else "None",
            CROSS_MODULE_MARGIN,
        )
        return ResolvedSource(
            dir=best_dir, files=best_files, confidence=round(best_score, 3),
            ambiguous=True,  # crossed module boundaries — always worth a human glance
            resolved_by="fuzzy-cross-module",
        )

    if module_scoped_best is None:
        return None

    best_score, best_dir, best_files = module_scoped_best
    if best_score < MIN_CONFIDENCE:
        return None

    ambiguous = len(scored) > 1 and (best_score - scored[1][0]) < AMBIGUITY_MARGIN

    return ResolvedSource(
        dir=best_dir,
        files=best_files,
        confidence=round(best_score, 3),
        ambiguous=ambiguous,
    )


def resolve_source_module_screens(tree: list[str], module: str) -> list[ResolvedSource]:
    module_norm = _normalize(module)
    results: list[ResolvedSource] = []
    for directory, files in _group_by_dir(tree).items():
        parts = directory.split("/")
        module_hit = any(_similarity(_normalize(p), module_norm) > MODULE_HIT_THRESHOLD for p in parts)
        if not module_hit or not files:
            continue
        results.append(ResolvedSource(dir=directory, files=files, confidence=1.0, ambiguous=False))

    results.sort(key=lambda r: r.dir)
    return results


def _source_from_agent_result(dirs_to_files: dict[str, list[str]], result: dict) -> ResolvedSource | None:
    directory  = result.get("dir")
    confidence = result.get("confidence")

    if not directory or directory not in dirs_to_files:
        return None
    if not isinstance(confidence, (int, float)) or confidence < MIN_AGENT_CONFIDENCE:
        return None

    return ResolvedSource(
        dir=directory,
        files=dirs_to_files[directory],
        confidence=round(float(confidence), 3),
        ambiguous=bool(result.get("ambiguous", False)),
        resolved_by="agent",
    )


def filter_tree_by_module(tree: list[str], module: str, min_results: int = 20) -> list[str]:
    module_norm = _normalize_module_text(module)
    if not module_norm:
        return tree

    # The live module may be labelled Financial while its Angular project is
    # projects/finance. Prefer a real project folder over incidental filename
    # matches such as financialstatementdesigner.
    project_files = (source_screen_discovery.project_tree(tree, module)
                     if source_screen_discovery.has_project_alias(module) else [])
    if project_files:
        logger.info("module filter for %r matched source project %r (%d path(s))",
                    module, source_screen_discovery.project_key(module), len(project_files))
        return project_files

    filtered = []
    for path in tree:
        for part in re.split(r"[/\\]", path):
            part_norm = _normalize_module_text(part)
            if not part_norm:
                continue
            if module_norm in part_norm or part_norm in module_norm:
                filtered.append(path)
                break

    if len(filtered) < min_results:
        logger.info(
            "module filter for %r only kept %d/%d path(s) -- below safety threshold, "
            "falling back to the full tree instead of risking a missed match",
            module, len(filtered), len(tree),
        )
        return tree

    logger.info("module filter for %r kept %d/%d path(s) before sending to the agent", module, len(filtered), len(tree))
    return filtered


async def resolve_source_screen_precise(tree: list[str], module: str, screen: str) -> ResolvedSource | None:
    direct = resolve_source_screen_component_exact(tree, module, screen)
    if direct:
        return direct
    composites = composite_screens.discover_sources(tree)
    owner, wanted = source_screen_discovery.project_key(module), _normalize(screen)
    composite = composites.get((owner, wanted))
    composite_method = "composite-folder"
    if not composite:
        labelled = [item for (project, _name), item in composites.items()
                    if project == owner and _normalize(composite_screens.catalog_label(item[0], item[3])) == wanted]
        if len(labelled) == 1:
            composite = labelled[0]
            composite_method = "composite-menu-label"
    if composite:
        directory, files, _module_label, _screen_label = composite
        return ResolvedSource(dir=directory, files=files, confidence=1.0,
                              ambiguous=False, resolved_by=composite_method)
    near_direct = resolve_source_screen_component_near(tree, module, screen)
    if near_direct:
        return near_direct
    # Menu labels and repository folders sometimes differ by one character.
    # Accept only a strong, unique match inside the selected source module.
    nearby = sorted(((_similarity(wanted, name), item) for (project, name), item in composites.items()
                     if project == owner), key=lambda hit: hit[0], reverse=True)
    if nearby and nearby[0][0] >= 0.92 and (len(nearby) == 1 or nearby[0][0] - nearby[1][0] >= 0.08):
        composite = nearby[0][1]
        composite_method = "composite-folder-near-match"
    if composite:
        directory, files, _module_label, _screen_label = composite
        return ResolvedSource(dir=directory, files=files, confidence=1.0,
                              ambiguous=False, resolved_by=composite_method)
    result = await _architecture_agent.resolve_screen(tree, module, screen, repo_kind="source")

    if "error" not in result:
        dirs_to_files = _group_by_dir(tree)
        resolved = _source_from_agent_result(dirs_to_files, result)
        if resolved is not None:
            logger.info(
                "architecture agent resolved source module=%r screen=%r -> dir=%r confidence=%.3f ambiguous=%s",
                module, screen, resolved.dir, resolved.confidence, resolved.ambiguous,
            )
            return resolved

    logger.info("architecture agent unusable for source %s/%s (%r) — falling back to fuzzy matcher", module, screen, result)
    return resolve_source_screen(tree, module, screen)


async def resolve_source_module_screens_precise(tree: list[str], module: str,
                                               source_client=None) -> list[ResolvedSource]:
    if source_screen_discovery.has_project_alias(module):
        # The menu-driven host's component registry is authoritative enough
        # to distinguish real registered screens from report subviews. Do not
        # accept an incomplete one-folder AI answer for an aliased module.
        if source_client is None:
            logger.warning("source registry client unavailable for module %r", module)
            return []
        try:
            registry_text = await asyncio.to_thread(
                source_client.fetch_file, source_screen_discovery.REGISTRY_PATH)
            directories, unmatched = source_screen_discovery.registered_screen_dirs(
                tree, module, registry_text)
        except Exception:
            logger.exception("source registry lookup failed for module %r", module)
            return []
        if unmatched or not directories:
            logger.warning("source registry incomplete for module %r: %d matched folders, unmatched=%s",
                           module, len(directories), unmatched[:10])
            return []
        dirs_to_files = _group_by_dir(tree)
        logger.info("source registry resolved module=%r -> %d screen folder(s)", module, len(directories))
        return [ResolvedSource(dir=d, files=dirs_to_files[d], confidence=1.0,
                               ambiguous=False, resolved_by="registry") for d in directories]

    result = await _architecture_agent.resolve_module(tree, module, repo_kind="source")

    if "error" not in result and isinstance(result.get("screens"), list) and result["screens"]:
        dirs_to_files = _group_by_dir(tree)
        resolved_list: list[ResolvedSource] = []
        for item in result["screens"]:
            resolved = _source_from_agent_result(dirs_to_files, item)
            if resolved is None:
                resolved_list = []
                break
            resolved_list.append(resolved)

        if resolved_list:
            resolved_list.sort(key=lambda r: r.dir)
            logger.info(
                "architecture agent resolved source module=%r -> %d screen(s): %s",
                module, len(resolved_list), [r.dir for r in resolved_list],
            )
            return resolved_list

    logger.info("architecture agent unusable for source module %s (%r) — falling back to fuzzy matcher", module, result)
    return resolve_source_module_screens(tree, module)
