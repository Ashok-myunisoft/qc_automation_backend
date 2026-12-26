"""Local, read-only DB candidates for rendered report pickers.

The live modal remains the authority for controls and selectors. A DB sample
is only test input; the generated step must still find that exact UI option.
"""

from __future__ import annotations

import logging
import re

from service import db_service


logger = logging.getLogger(__name__)


def _norm(value: object) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(value or "").upper())


def _bases(row: dict) -> list[str]:
    hints = [row.get("attribute_name"), row.get("name")]
    uri = str(row.get("picklist_uri") or "")
    hints.extend(re.findall(r"GetSelectList([A-Za-z0-9]+)", uri, re.I))
    result = []
    for hint in hints:
        base = re.sub(r"(?:ID|CODE|NAME)$", "", _norm(hint))
        if len(base) >= 4 and base not in result:
            result.append(base)
    return result


def _table_for(base: str) -> str:
    tables = db_service.list_tables(base, 100)
    exact = [table for table in tables if _norm(table) in {base, "M" + base, "TBL" + base}]
    if len(exact) == 1:
        return exact[0]
    suffix = [table for table in tables if _norm(table).endswith(base)]
    if len(suffix) == 1:
        return suffix[0]
    return ""


def _display_columns(row: dict, base: str, columns: list[dict]) -> list[str]:
    names = {str(item.get("name") or "") for item in columns}
    by_key = {_norm(name): name for name in names}
    explicit = str(row.get("picklist_display_field") or "")
    if explicit and _norm(explicit) != "NONE":
        keys = []
        for part in explicit.split(","):
            key = _norm(part)
            if key in {"CODE", "NAME"}:
                key = base + key
            if key and key not in keys:
                keys.append(key)
        matched = [by_key[key] for key in keys if key in by_key]
        if not matched:
            return []
        return sorted(matched, key=lambda name: (not _norm(name).endswith("NAME"), name))
    preferred = [name for name in names if _norm(name) == base + "NAME"]
    codes = [name for name in names if _norm(name) == base + "CODE"]
    return sorted(preferred) + sorted(codes)


def _sample_value(item: object) -> str:
    value = str(item or "").strip()
    if (not value or not value[0].isalnum() or len(value) > 160
            or value.upper() in {"0", "NONE", "N/A", "NULL"}
            or any(char in value for char in '"|<>\r\n')):
        return ""
    return value


def find_candidates(criteria: list[dict]) -> list[dict]:
    """Return only values from an unambiguous source field and DB column."""
    found = []
    for index, row in enumerate(criteria):
        if not isinstance(row, dict) or not row.get("rendered") or not row.get("data_cy"):
            continue
        if str(row.get("type") or "").upper() != "PICKLIST":
            continue
        if not row.get("option_available"):
            continue
        try:
            for base in _bases(row):
                table = _table_for(base)
                if not table:
                    continue
                description = db_service.describe_table(table)
                columns = _display_columns(row, base, description.get("columns") or [])
                if not columns:
                    continue
                live = str(row.get("selected_option_text") or "").strip()
                for column in columns:
                    if live and db_service.value_exists(table, column, live):
                        value = live
                    elif live:
                        continue
                    else:
                        samples = db_service.get_sample_values(table, column, 20)
                        value = next((sample for item in samples
                                      if (sample := _sample_value(item))), "")
                    if value:
                        found.append({"index": index, "name": str(row.get("name") or ""),
                                      "table": table, "column": column, "value": value})
                        break
                if found and found[-1]["index"] == index:
                    break
        except Exception as exc:
            logger.warning("Report filter DB lookup unavailable for criterion %s: %s", index, exc)
    return found
