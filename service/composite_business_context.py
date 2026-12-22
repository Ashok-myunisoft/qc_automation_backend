"""Source-backed, read-only test data lookup for composite list screens."""

from __future__ import annotations

import logging
import re

from service import db_service

logger = logging.getLogger(__name__)


def _norm(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", str(value or "").lower())


def source_display_fields(source_files: list[dict]) -> list[str]:
    """Find displayed Name/Code identifiers in child templates, not file names."""
    fields: list[str] = []
    for source in source_files:
        if not str(source.get("path") or "").lower().endswith(".html"):
            continue
        for match in re.finditer(r"\b([A-Z][A-Za-z0-9_]*(?:Name|Code))\b",
                                 str(source.get("content") or "")):
            name = match.group(1)
            if name not in fields:
                fields.append(name)
    return fields


def find_composite_context(screen: str, source_hints: list[str]) -> tuple[dict, str] | None:
    """Return real names only when the source field and database table agree.

    Directory/list/dashboard names are stripped to identify the displayed
    entity. Uncertain matches defer to the existing context agent; no values
    are inferred from the screen name alone.
    """
    entity = re.sub(r"(?:directory|dashboard|list|grid|report|overview|screen)$", "", _norm(screen))
    if not entity:
        return None
    name_field = next((hint for hint in source_hints if _norm(hint) == entity + "name"), None)
    if not name_field:
        return None
    try:
        matches = db_service.search_tables_by_column(name_field, 200)
        candidates = []
        for match in matches:
            table, column = str(match.get("table") or ""), str(match.get("column") or "")
            if _norm(column) != _norm(name_field):
                continue
            if re.search(r"dump|backup|archive|history|version|temp|test", table, re.I):
                continue
            normalized = _norm(table)
            # Require an entity table, not an unrelated table with the same column.
            if normalized == "m" + entity:
                rank = 3
            elif normalized == entity:
                rank = 2
            else:
                continue
            candidates.append((rank, table, column))
        candidates.sort(key=lambda item: (-item[0], item[1]))
        if not candidates or (len(candidates) > 1 and candidates[0][0] == candidates[1][0]):
            return None
        _, table, column = candidates[0]
        schema = db_service.describe_table(table)
        if not any(_norm(c.get("name")) == _norm(column) for c in schema.get("columns") or []):
            return None
        values = [str(value).strip() for value in db_service.get_sample_values(table, column, 10)
                  if value is not None and str(value).strip()]
        if not values:
            return None
        return {column: values}, table
    except Exception as exc:
        logger.warning("Composite business context lookup failed for %s: %s", screen, exc)
        return None
