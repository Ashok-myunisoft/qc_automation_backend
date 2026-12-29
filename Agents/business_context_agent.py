import asyncio
import json
import logging
import os
import re
from pathlib import Path
from typing import Annotated

from agent_framework import Agent, tool
from agent_framework.openai import OpenAIChatCompletionClient
from dotenv import load_dotenv

from service import db_service
from service import report_filter_db_context
from service import token_usage

load_dotenv()

logger = logging.getLogger(__name__)



@tool
def list_tables(
    keyword: Annotated[str | None, "Optional substring to filter table names by, e.g. 'Instrument'. Omit to list broadly."] = None,
    limit: Annotated[int, "Max number of table names to return"] = 50,
) -> str:
    """Lists real table names in the test DB, optionally filtered by a substring keyword. Use this FIRST when you have a plausible keyword but no confirmed table name yet."""
    try:
        return json.dumps(db_service.list_tables(keyword, limit))
    except Exception as e:
        logger.warning("list_tables tool failed: %s", e)
        return json.dumps({"error": str(e)})


@tool
def search_tables_by_column(
    column_keyword: Annotated[str, "Substring to search for within COLUMN names, e.g. 'InstrumentCode'"],
    limit: Annotated[int, "Max number of table/column pairs to return"] = 50,
) -> str:
    """Searches COLUMN names (not table names) for a substring. Use this when the table name itself is opaque or legacy — a form field name tends to survive table renames better than the table name does."""
    try:
        return json.dumps(db_service.search_tables_by_column(column_keyword, limit))
    except Exception as e:
        logger.warning("search_tables_by_column tool failed: %s", e)
        return json.dumps({"error": str(e)})


@tool
def describe_table(
    table_name: Annotated[str, "A table name you have some confidence in, e.g. from list_tables or search_tables_by_column"],
) -> str:
    """Returns a table's columns and its foreign-key relationships in both directions (references / referenced_by), so you can confirm it's the right table and follow FK chains to related lookup data (e.g. a GL account column that references a GLAccounts table)."""
    try:
        return json.dumps(db_service.describe_table(table_name))
    except Exception as e:
        logger.warning("describe_table tool failed: %s", e)
        return json.dumps({"error": str(e)})


@tool
def get_sample_values(
    table_name: Annotated[str, "A table name already confirmed via describe_table"],
    column_name: Annotated[str, "A column name already confirmed via describe_table"],
    limit: Annotated[int, "Max number of distinct real values to return"] = 10,
) -> str:
    """Returns real, currently-valid distinct values for one column. Only call this AFTER describe_table has confirmed the table and column are the right ones."""
    try:
        return json.dumps(db_service.get_sample_values(table_name, column_name, limit), default=str)
    except Exception as e:
        logger.warning("get_sample_values tool failed: %s", e)
        return json.dumps({"error": str(e)})


@tool
def get_linked_values(
    table_name: Annotated[str, "The SCREEN's own table, which holds the foreign-key id column, e.g. 'MITEM'"],
    fk_column: Annotated[str, "The foreign-key id column on that table, from describe_table's 'references', e.g. 'CODECATEGORYID'"],
    display_column: Annotated[str, "Optional: the human-readable column on the REFERENCED table, e.g. 'CATEGORYNAME'. Leave it out and a name/code column is chosen for you - you do NOT need to know the referenced table's columns."] = "",
    limit: Annotated[int, "Max number of distinct real values to return"] = 10,
) -> str:
    """Follows a foreign key and returns the referenced table's DISPLAY values, restricted to the rows this column actually points at. Pass the SCREEN's own table and its foreign-key id column (from describe_table's 'references'); the referenced table is resolved for you. Use this instead of get_sample_values whenever the lookup table is shared by several entities (e.g. a generic code-definition table) or is targeted by more than one column of the screen table - sampling such a table directly returns values that belong to other screens or other levels."""
    try:
        return json.dumps(db_service.get_linked_values(table_name, fk_column, display_column, limit), default=str)
    except Exception as e:
        logger.warning("get_linked_values tool failed: %s", e)
        return json.dumps({"error": str(e)})


_TOOLS = [list_tables, search_tables_by_column, describe_table, get_sample_values, get_linked_values]


class BusinessContextAgent:
    """Explores the real test DB schema (never guesses table/column names
    outright) to find real, currently-valid test data for one screen, using
    source-code-derived hints as a starting point. Returns a flat
    field-name -> [real values] dict, or {"error": ...} if it genuinely
    couldn't find a confident match — callers should treat that as an
    accepted, honest outcome and fall back to placeholder values (per
    test_case_prompt.txt's own existing fallback rule), NOT as a fatal error
    for the whole generate pipeline."""

    def __init__(self):
        self.client = OpenAIChatCompletionClient(model=os.getenv("OPENAI_MODEL"))
        self.instructions = Path(
            "prompts/business_context_prompt.txt").read_text(encoding="utf-8")

        self.agent = Agent(
            name="BusinessContextAgent",
            client=self.client,
            instructions=self.instructions,
        )


    async def _run(self, user_message: str, screen: str) -> dict:
        try:
            response = await token_usage.run(self.agent, user_message, agent_name="BusinessContextAgent", screen=screen, tools=_TOOLS)
        except Exception as e:
            logger.warning("BusinessContextAgent call failed: %s", e)
            return {"error": f"agent call failed: {e}"}
        try:
            return json.loads(response.text)
        except json.JSONDecodeError:
            logger.warning("BusinessContextAgent returned invalid JSON: %s", response.text)
            return {"error": "agent returned invalid JSON"}

    @staticmethod
    def _norm(text: str) -> str:
        return re.sub(r"[^a-z0-9]", "", str(text or "").lower())

    @staticmethod
    def _clean(result: dict) -> dict:
        """Drop placeholder/junk values the model keeps returning despite the
        prompt ("NONE", "N/A", "0", blanks). A field left with no real value is
        removed entirely, so the caller falls back to a visible placeholder
        instead of filling the tests with a value no one can select."""
        junk = {"", "0", "none", "n/a", "na", "null", "-", "--", "nil"}
        out: dict = {}
        for key, value in (result or {}).items():
            if isinstance(value, (list, tuple)):
                kept = [v for v in value if str(v).strip().lower() not in junk]
                if kept:
                    out[key] = kept
            elif str(value).strip().lower() not in junk:
                out[key] = value
        return out

    def _result_key(self, result: dict, field: dict) -> str:
        """The result key carrying this field's value, matched the same way the
        downstream value_gen matches it, so what resolves here is what is used
        there."""
        wanted = {self._norm(field.get("name")), self._norm(field.get("label"))}
        wanted.discard("")
        for key, value in (result or {}).items():
            nk = self._norm(key)
            if nk and any(nk == w or nk in w or w in nk for w in wanted) and value not in (None, "", [], {}):
                return key
        return ""

    def _resolved(self, result: dict, field: dict) -> bool:
        return bool(self._result_key(result, field))

    def _identical_groups(self, result: dict, fields: list[dict]) -> list[list[tuple]]:
        """Groups of DIFFERENT picklist fields that came back with the very same
        values. Different fields sharing one lookup table (levels of a value set,
        a purchase and a stock unit) each allow their own subset, so one list
        repeated across them means the whole shared table was sampled instead of
        the rows each field actually points at - every value then looks real and
        most are wrong for that field."""
        groups: dict[tuple, list[tuple]] = {}
        for f in fields:
            key = self._result_key(result, f)
            if not key:
                continue
            value = result[key]
            signature = tuple(sorted(str(v).strip().lower()
                                     for v in (value if isinstance(value, (list, tuple)) else [value])))
            if signature:
                groups.setdefault(signature, []).append((f, key))
        return [g for g in groups.values() if len(g) > 1]

    def _verify(self, result: dict, fields: list[dict], field_columns: dict) -> dict:
        """Keep only values that really exist in the column the field reads.

        The writer sometimes returns one field's values under another field's
        name, which no instruction has reliably prevented. Where the screen's
        own query says which column a field reads, each value can simply be
        looked up there: what is not in that column is not a value a user could
        pick, so it goes. A field left empty falls back to a placeholder."""
        if not field_columns:
            return result
        # Fields reading ONE column are levels/slots of a shared table: being in
        # that column says nothing about belonging to a given field, so those are
        # checked against the rows their own joining column points at instead.
        shared: dict[tuple, int] = {}
        for field in fields:
            where = field_columns.get(field.get("name")) or []
            if len(where) >= 2:
                shared[(where[0], where[1])] = shared.get((where[0], where[1]), 0) + 1
        for field in fields:
            key = self._result_key(result, field)
            if not key:
                continue
            where = field_columns.get(field.get("name")) or field_columns.get(key)
            if not where or len(where) < 2:
                continue
            table, column = where[0], where[1]
            via_table, via_fk = (where[2], where[3]) if len(where) >= 4 else ("", "")
            allowed = None
            if shared.get((table, column), 0) > 1 and via_table and via_fk:
                try:
                    allowed = {str(v) for v in db_service.get_linked_values(
                        via_table, via_fk, column, 50)}
                except Exception as e:
                    logger.warning("linked check failed for %s.%s: %s", via_table, via_fk, e)
            value = result[key]
            values = list(value) if isinstance(value, (list, tuple)) else [value]
            kept = []
            for v in values:
                try:
                    ok = (str(v) in allowed) if allowed is not None else \
                        db_service.value_exists(table, column, str(v))
                    if ok:
                        kept.append(v)
                except Exception as e:
                    logger.warning("value check failed for %s.%s: %s", table, column, e)
                    kept.append(v)
            if len(kept) != len(values):
                logger.info("BusinessContextAgent dropped %d value(s) not in %s.%s for %r",
                            len(values) - len(kept), table, column, key)
            if kept:
                result[key] = kept
            else:
                result.pop(key, None)
        return result

    @staticmethod
    def _table_map_block(table_map: str) -> str:
        """The screen's own backend query, read as 'where each field lives'."""
        if not table_map:
            return ""
        return (
            "\nbackend query map for THIS screen (read from its own query-builder SQL -\n"
            "AUTHORITATIVE: it names the real table, column and join for each field,\n"
            "so prefer it over any guess, and use it for fields whose name matches no table):\n"
            f"{table_map}\n")

    @staticmethod
    def _lookup_lines(fields: list[dict]) -> str:
        return "\n".join(
            f"- {lf.get('name')} (label: {lf.get('label')}; "
            f"lookup entity hint: {lf.get('picklist_entity') or 'unknown'}; "
            f"display column hint: {lf.get('picklist_title') or 'unknown'}; "
            f"picklist json: {lf.get('picklist_json') or 'none'}; "
            f"picklist url: {lf.get('picklist_url') or 'none'})"
            for lf in fields) if fields else "(none)"

    async def find_context(self, module: str, screen: str, source_hints: list[str],
                           component: str = "", lookup_fields: list[dict] | None = None,
                           table_map: str = "", field_columns: dict | None = None) -> dict:
        """source_hints: strings pulled from the screen's real source/step
        defs — API route fragments, form field names, data-cy attributes.
        component: the screen's Angular component/folder name, a strong hint to
        the screen's own table. lookup_fields: the formjson picklist fields that
        each NEED a real value, with the lookup entity named in their URL.
        table_map: where each field reads from, taken from the screen's own
        backend query - authoritative when present, and the only reliable
        source for a field whose name matches nothing in the database.
        Best-effort signal, not a guarantee (see prompts/business_context_prompt.txt)."""
        lookup_fields = lookup_fields or []
        user_message = f"""
module: {module}
screen: {screen}
component: {component or "(unknown)"}
{self._table_map_block(table_map)}
picklist lookup fields to resolve (find a real display value for EACH of these;
the lookup entity / picklist url names where the value comes from):
{self._lookup_lines(lookup_fields)}

source_hints:
{chr(10).join(f"- {h}" for h in source_hints) if source_hints else "(none available)"}
"""
        result = await self._run(user_message, screen)
        if isinstance(result, dict) and "error" in result and lookup_fields:
            # The agent reports failure for the whole screen when it cannot
            # resolve EVERY field, throwing away the ones it could resolve.
            # Ask once more for them one by one: partial real data beats none.
            logger.info("BusinessContextAgent: %r for %r - retrying field by field",
                        result.get("error"), screen)
            salvaged = self._clean(await self._run(f"""
module: {module}
screen: {screen}
component: {component or "(unknown)"}
{self._table_map_block(table_map)}
A previous attempt gave up on this screen because it could not resolve every
field. Do NOT do that: resolve the fields you CAN confirm with tools and simply
leave out the ones you cannot. Returning some real values is the goal; an error
is only for the case where you resolved nothing at all.
{self._lookup_lines(lookup_fields)}

source_hints:
{chr(10).join(f"- {h}" for h in source_hints) if source_hints else "(none available)"}
""", screen) or {})
            if isinstance(salvaged, dict) and "error" not in salvaged and salvaged:
                logger.info("BusinessContextAgent salvaged %d field(s) for %r", len(salvaged), screen)
                result = salvaged
        if not isinstance(result, dict) or "error" in result:
            logger.info("BusinessContextAgent.find_context module=%r screen=%r -> %r", module, screen, result)
            return result
        result = self._clean(result)

        # Completeness re-ask: give the agent one focused second pass for the
        # picklist fields it did not resolve, so a budget/ordering miss on the
        # first pass does not silently leave a field as a placeholder.
        unresolved = [lf for lf in lookup_fields if not self._resolved(result, lf)]
        if unresolved:
            retry_message = f"""
module: {module}
screen: {screen}
component: {component or "(unknown)"}
{self._table_map_block(table_map)}
You already returned values for some fields. These picklist lookup fields are
STILL UNRESOLVED — resolve a real display value for each by finding its lookup
table (use the entity / url below, the screen table's foreign keys, or the
field name) and sampling its display column. Return ONLY these fields as JSON.
{self._lookup_lines(unresolved)}
"""
            more = await self._run(retry_message, screen)
            if isinstance(more, dict) and "error" not in more:
                more = self._clean(more)
                for key, value in more.items():
                    result.setdefault(key, value)
                logger.info("BusinessContextAgent re-ask resolved %d more field(s) for %r",
                            len(more), screen)

        # Shared-table guard. Reaching the right table is not enough: the whole
        # table can be sampled instead of the rows one field points at, which
        # gives several fields the same list and most of them wrong values.
        # Ask again naming the tool that restricts by field, then drop whatever
        # is still identical - a placeholder beats a value that cannot be picked.
        for group in self._identical_groups(result, lookup_fields):
            fields = [f for f, _ in group]
            retry = f"""
module: {module}
screen: {screen}
component: {component or "(unknown)"}
{self._table_map_block(table_map)}
These picklist fields came back with THE SAME values, so the shared lookup table
was sampled as a whole. They are different fields (different levels/slots) and
each one allows only the rows ITS OWN column points at.
Resolve each separately with get_linked_values(table_name=<the screen's table>,
fk_column=<the column for THAT field>) - on the screen's table, or on the set
table its foreign key leads to. Return ONLY these fields as JSON, with
different values per field.
{self._lookup_lines(fields)}
"""
            fixed = self._clean(await self._run(retry, screen) or {})
            if isinstance(fixed, dict) and "error" not in fixed:
                for key, value in fixed.items():
                    result[key] = value
            still = {k for g in self._identical_groups(result, fields) for _, k in g}
            for key in still:
                result.pop(key, None)
            if still:
                logger.info("BusinessContextAgent dropped %d field(s) for %r still sharing one value list: %s",
                            len(still), screen, sorted(still))

        result = self._verify(result, lookup_fields, field_columns or {})

        logger.info("BusinessContextAgent.find_context module=%r screen=%r -> %r", module, screen, result)
        return result

    async def find_filter_context(self, module: str, screen: str, criteria: list[dict]) -> list[dict]:
        """Use local DB schema and values for dashboard pickers; no model call."""
        return await asyncio.to_thread(report_filter_db_context.find_candidates, criteria)
