import os
import logging
from contextlib import contextmanager
from urllib.parse import unquote, urlparse

import pymssql
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

_MAX_SAMPLE_LIMIT = 50  # hard ceiling regardless of what a caller asks for


class DbServiceError(Exception):
    pass


def _config() -> dict:
    db_url = os.getenv("DATABASE_URL")
    if not db_url:
        raise DbServiceError(
            "missing env var: DATABASE_URL — set a single MSSQL URL in .env"
        )

    parsed = urlparse(db_url)
    host = parsed.hostname
    database = parsed.path.lstrip("/") or None
    user = parsed.username
    password = parsed.password
    port = parsed.port or 1433

    missing = [name for name, val in [
        ("DATABASE_URL.host", host),
        ("DATABASE_URL.path", database),
        ("DATABASE_URL.username", user),
        ("DATABASE_URL.password", password),
    ] if not val]
    if missing:
        raise DbServiceError(
            "invalid DATABASE_URL — missing "
            f"{', '.join(missing)}"
        )

    return {
        "host": host,
        "database": database,
        "user": unquote(user),
        "password": unquote(password),
        "port": port,
    }


@contextmanager
def _connection():
    cfg = _config()
    conn = pymssql.connect(
        server=cfg["host"], database=cfg["database"], port=cfg["port"],
        user=cfg["user"], password=cfg["password"],
        as_dict=True, login_timeout=10, timeout=30,
    )
    try:
        yield conn
    finally:
        conn.close()


def _query(sql: str, params: tuple = ()) -> list[dict]:
    with _connection() as conn:
        cur = conn.cursor()
        cur.execute(sql, params)
        rows = list(cur.fetchall())
        logger.info("db_service query executed: %s | rows_returned=%d", sql, len(rows))
        return rows


def _table_exists(table_name: str) -> bool:
    rows = _query(
        "SELECT 1 AS found FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_NAME = %s",  # mmfix: unnamed column broke as_dict=True
        (table_name,),
    )
    return len(rows) > 0


def _column_exists(table_name: str, column_name: str) -> bool:
    rows = _query(
        "SELECT 1 AS found FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME = %s AND COLUMN_NAME = %s",
        (table_name, column_name),
    )
    return len(rows) > 0


def list_tables(keyword: str | None = None, limit: int = 50) -> list[str]:
    """Lists real table names, optionally filtered by a substring keyword
    (case-insensitive). Use this FIRST when you don't have a confident table
    name yet — e.g. searching "instrument" for the InstrumentMaster screen.

    BUGFIX: the row-limit is now inlined via an f-string, not Python's %
    operator. The old code applied `% limit` (one value) to a string that
    also contained a literal `%s` meant for pymssql's OWN separate
    parameter-substitution mechanism — Python's % counts every placeholder
    in the string and demanded two values, raising "not enough arguments
    for format string" before any query ever reached the database. This
    is safe: `limit` is always our own clamped int, never externally
    supplied text, so there's no injection concern in inlining it directly."""
    limit = min(int(limit), 200)
    if keyword:
        rows = _query(
            f"SELECT TOP ({limit}) TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_TYPE = 'BASE TABLE' AND TABLE_NAME LIKE %s ORDER BY TABLE_NAME",
            (f"%{keyword}%",),
        )
    else:
        rows = _query(
            f"SELECT TOP ({limit}) TABLE_NAME FROM INFORMATION_SCHEMA.TABLES "
            "WHERE TABLE_TYPE = 'BASE TABLE' ORDER BY TABLE_NAME"
        )
    return [r["TABLE_NAME"] for r in rows]


def search_tables_by_column(column_keyword: str, limit: int = 50) -> list[dict]:
    """Searches COLUMN names (not table names) for a substring — this is the
    stronger signal when the table name itself is opaque/legacy, since a
    screen's form field names (e.g. "InstrumentCode") tend to survive table
    renames better than the table name does. Returns [{table, column}, ...].

    Same %-operator bugfix as list_tables above — see that docstring."""
    limit = min(int(limit), 200)
    rows = _query(
        f"SELECT TOP ({limit}) TABLE_NAME, COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
        "WHERE COLUMN_NAME LIKE %s ORDER BY TABLE_NAME, COLUMN_NAME",
        (f"%{column_keyword}%",),
    )
    return [{"table": r["TABLE_NAME"], "column": r["COLUMN_NAME"]} for r in rows]


def describe_table(table_name: str) -> dict:
    """Given a table name you already have some confidence in (from
    list_tables/search_tables_by_column, or a source-code hint), returns its
    columns and foreign-key relationships (both directions) so an agent can
    understand the schema and follow FK chains without ever needing it
    explained up front. Raises DbServiceError if the table doesn't exist —
    that's a deliberate signal to fall back to search_tables_by_column
    instead of guessing further."""
    if not _table_exists(table_name):
        raise DbServiceError(f"no such table: {table_name!r} — try search_tables_by_column or list_tables instead")

    columns = _query(
        "SELECT COLUMN_NAME, DATA_TYPE, IS_NULLABLE "
        "FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_NAME = %s ORDER BY ORDINAL_POSITION",
        (table_name,),
    )

    # FKs where this table is the child (references another table)
    outgoing = _query(
        """
        SELECT
            fk.name AS constraint_name,
            c1.name AS column_name,
            OBJECT_NAME(fk.referenced_object_id) AS referenced_table,
            c2.name AS referenced_column
        FROM sys.foreign_keys fk
        JOIN sys.foreign_key_columns fkc ON fkc.constraint_object_id = fk.object_id
        JOIN sys.columns c1 ON c1.object_id = fkc.parent_object_id AND c1.column_id = fkc.parent_column_id
        JOIN sys.columns c2 ON c2.object_id = fkc.referenced_object_id AND c2.column_id = fkc.referenced_column_id
        WHERE OBJECT_NAME(fk.parent_object_id) = %s
        """,
        (table_name,),
    )

    # FKs where this table is the parent (other tables reference it)
    incoming = _query(
        """
        SELECT
            fk.name AS constraint_name,
            OBJECT_NAME(fk.parent_object_id) AS referencing_table,
            c1.name AS referencing_column,
            c2.name AS column_name
        FROM sys.foreign_keys fk
        JOIN sys.foreign_key_columns fkc ON fkc.constraint_object_id = fk.object_id
        JOIN sys.columns c1 ON c1.object_id = fkc.parent_object_id AND c1.column_id = fkc.parent_column_id
        JOIN sys.columns c2 ON c2.object_id = fkc.referenced_object_id AND c2.column_id = fkc.referenced_column_id
        WHERE OBJECT_NAME(fk.referenced_object_id) = %s
        """,
        (table_name,),
    )

    return {
        "table": table_name,
        "columns": [
            {"name": c["COLUMN_NAME"], "type": c["DATA_TYPE"], "nullable": c["IS_NULLABLE"] == "YES"}
            for c in columns
        ],
        "references": [  # this table -> other tables (follow these for parent/lookup data)
            {"column": r["column_name"], "references_table": r["referenced_table"], "references_column": r["referenced_column"]}
            for r in outgoing
        ],
        "referenced_by": [  # other tables -> this table (this table is shared/lookup data for these)
            {"table": r["referencing_table"], "column": r["referencing_column"], "via_column": r["column_name"]}
            for r in incoming
        ],
    }


def get_sample_values(table_name: str, column_name: str, limit: int = 10) -> list:
    """Returns real, currently-valid distinct values for a specific column —
    e.g. actual GL account codes that exist right now, not invented ones.
    Only ever called AFTER describe_table has confirmed the table/column are
    real (both are re-validated here too, defensively, before any query
    runs)."""
    limit = min(limit, _MAX_SAMPLE_LIMIT)

    if not _table_exists(table_name):
        raise DbServiceError(f"no such table: {table_name!r}")
    if not _column_exists(table_name, column_name):
        raise DbServiceError(f"no such column: {column_name!r} on table {table_name!r}")

    # table_name/column_name are validated above (real identifiers, no
    # arbitrary text can reach this point) — safe to reference directly in
    # the identifier position, which SQL doesn't allow parameterizing anyway.
    sql = (
        f"SELECT DISTINCT TOP ({limit}) [{column_name}] AS value"
        f" FROM [{table_name}] WHERE [{column_name}] IS NOT NULL"
    )
    rows = _query(sql)
    return [r["value"] for r in rows]


def _pick_display_column(ref_table: str, hint: str = "") -> str:
    """The human-readable column of a lookup table, chosen the way the screens
    do: a "...NAME" column normally, a "...CODE" column when the field's
    display hint asks for a code. Keeps the caller from having to know a
    referenced table's column names before it can read a value from it."""
    rows = _query(
        "SELECT COLUMN_NAME AS name, DATA_TYPE AS type FROM INFORMATION_SCHEMA.COLUMNS"
        " WHERE TABLE_NAME = %s ORDER BY ORDINAL_POSITION", (ref_table,))
    text = [r["name"] for r in rows
            if str(r["type"]).lower() in ("varchar", "nvarchar", "char", "nchar", "text", "ntext")]
    if not text:
        return ""
    wants_code = "code" in (hint or "").lower()
    for suffix in (("CODE", "NAME") if wants_code else ("NAME", "CODE")):
        for name in text:
            if name.upper().endswith(suffix):
                return name
    return text[0]


def get_linked_values(table_name: str, fk_column: str, display_column: str = "",
                      limit: int = 10) -> list:
    """Real display values for a foreign-key column, restricted to the rows the
    FK actually points at.

    ``table_name.fk_column`` stores a surrogate id; the human-readable value
    lives on the referenced table.  The referenced table/column are read from
    the real FK metadata (never guessed), so one call answers "which values can
    this field actually hold".

    This matters for lookup tables shared by many entities or targeted by
    several columns: sampling such a table directly returns values belonging to
    other screens/levels.  Restricting to referenced rows filters to this
    field's own values without needing to know the table's discriminator
    column.

    Falls back to sampling the referenced table when no row references the
    column yet (a lookup whose rows are all selectable, but unused so far),
    so a field never ends up with no value just because the screen has no
    saved records."""
    limit = min(limit, _MAX_SAMPLE_LIMIT)

    if not _table_exists(table_name):
        raise DbServiceError(f"no such table: {table_name!r}")
    if not _column_exists(table_name, fk_column):
        raise DbServiceError(f"no such column: {fk_column!r} on table {table_name!r}")

    target = _query(
        """SELECT TOP 1 OBJECT_NAME(fk.referenced_object_id) AS ref_table,
                  c2.name AS ref_column
             FROM sys.foreign_keys fk
             JOIN sys.foreign_key_columns fkc ON fkc.constraint_object_id = fk.object_id
             JOIN sys.columns c1 ON c1.object_id = fkc.parent_object_id
                                AND c1.column_id = fkc.parent_column_id
             JOIN sys.columns c2 ON c2.object_id = fkc.referenced_object_id
                                AND c2.column_id = fkc.referenced_column_id
            WHERE OBJECT_NAME(fk.parent_object_id) = %s AND c1.name = %s""",
        (table_name, fk_column),
    )
    if not target:
        raise DbServiceError(
            f"no foreign key on {table_name!r}.{fk_column!r} - use get_sample_values "
            f"on the lookup table instead")

    ref_table, ref_column = target[0]["ref_table"], target[0]["ref_column"]
    if not display_column:
        display_column = _pick_display_column(ref_table)
        if not display_column:
            raise DbServiceError(f"referenced table {ref_table!r} has no text column to display")
    elif not _column_exists(ref_table, display_column):
        # Name the referenced table and its real columns so the caller can fix
        # the call instead of guessing a second time.
        available = _query(
            "SELECT COLUMN_NAME AS name FROM INFORMATION_SCHEMA.COLUMNS"
            " WHERE TABLE_NAME = %s ORDER BY ORDINAL_POSITION", (ref_table,))
        raise DbServiceError(
            f"no such column: {display_column!r} on referenced table {ref_table!r}; "
            f"its columns are: {', '.join(r['name'] for r in available)}")

    # Every identifier below came from FK metadata or was validated above, so
    # no arbitrary text reaches the identifier position (which SQL cannot
    # parameterize anyway).
    rows = _query(
        f"SELECT DISTINCT TOP ({limit}) t.[{display_column}] AS value"
        f"  FROM [{table_name}] s JOIN [{ref_table}] t"
        f"    ON s.[{fk_column}] = t.[{ref_column}]"
        f" WHERE t.[{display_column}] IS NOT NULL"
    )
    if not rows:
        logger.info("get_linked_values: nothing references %s.%s yet — sampling %s.%s",
                    table_name, fk_column, ref_table, display_column)
        return get_sample_values(ref_table, display_column, limit)
    return [r["value"] for r in rows]


def value_exists(table_name: str, column_name: str, value: str) -> bool:
    """Check one displayed value without exporting a whole lookup column."""
    if not _table_exists(table_name) or not _column_exists(table_name, column_name):
        return False
    rows = _query(
        f"SELECT TOP (1) 1 AS found FROM [{table_name}] WHERE [{column_name}] = %s",
        (value,),
    )
    return bool(rows)
