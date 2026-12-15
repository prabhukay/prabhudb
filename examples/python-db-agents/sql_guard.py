"""Read-only SQL access for an AI agent, enforced in two layers.

1. `validate()` parses the model's SQL with sqlglot and rejects anything that is not
   a single SELECT over allowed tables. Its job is clear, early error messages.
2. `ReadOnlyDB` opens SQLite read-only and installs an authorizer, so the engine
   itself refuses writes, hidden columns and unlisted functions even if the parser
   is fooled. This layer is the actual security boundary.
"""
from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass

import sqlglot
from sqlglot import exp

ALLOWED_TABLES = {"instances", "backups", "incidents"}
HIDDEN_COLUMNS = {("instances", "owner_email")}          # read as NULL, never shown
ALLOWED_FUNCTIONS = {
    "count", "sum", "avg", "min", "max", "total", "round", "abs", "coalesce", "ifnull",
    "nullif", "lower", "upper", "length", "substr", "substring", "trim", "replace", "instr",
    "date", "time", "datetime", "julianday", "strftime", "group_concat", "printf", "iif",
}
MAX_ROWS = 200
TIMEOUT_S = 2.0

WRITE_NODES = (exp.Insert, exp.Update, exp.Delete, exp.Merge, exp.Drop, exp.Create,
               exp.Alter, exp.Command, exp.TruncateTable, exp.Pragma, exp.Attach, exp.Detach)


class Rejected(Exception):
    """The query was refused. The message is safe to show to the model."""


@dataclass
class Validated:
    sql: str                  # the capped query to execute
    cte_names: set[str]       # WITH-clause names, which the authorizer must also allow


def validate(sql: str) -> Validated:
    try:
        statements = [s for s in sqlglot.parse(sql, read="sqlite") if s is not None]
    except sqlglot.errors.ParseError as e:
        raise Rejected(f"SQL does not parse: {str(e).splitlines()[0]}") from None
    if len(statements) != 1:
        raise Rejected("exactly one statement is allowed")
    tree = statements[0]
    if not isinstance(tree, (exp.Select, exp.Union, exp.Intersect, exp.Except)):
        raise Rejected("only SELECT queries are allowed")
    if any(tree.find_all(*WRITE_NODES)):
        raise Rejected("writes, DDL and PRAGMA are not allowed")
    ctes = {c.alias_or_name.lower() for c in tree.find_all(exp.CTE)}
    used = {t.name.lower() for t in tree.find_all(exp.Table)} - ctes
    if not used <= ALLOWED_TABLES:
        raise Rejected(f"not allowed to read {sorted(used - ALLOWED_TABLES)}; "
                       f"allowed tables are {sorted(ALLOWED_TABLES)}")
    # Cap the result. The model's own LIMIT, if any, still applies inside.
    return Validated(f"SELECT * FROM ({tree.sql(dialect='sqlite')}) LIMIT {MAX_ROWS + 1}", ctes)


@dataclass
class QueryResult:
    columns: list[str]
    rows: list[list]
    truncated: bool
    elapsed_ms: int


class ReadOnlyDB:
    """A SQLite connection that the engine itself keeps read-only and narrow."""

    def __init__(self, path: str):
        self.conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
        self.conn.execute("PRAGMA query_only = ON")        # set before the authorizer
        self._cte_names: set[str] = set()
        self.conn.set_authorizer(self._authorize)

    def _authorize(self, action, arg1, arg2, db_name, trigger):
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ:
            table, column = (arg1 or "").lower(), (arg2 or "").lower()
            if (table, column) in HIDDEN_COLUMNS:
                return sqlite3.SQLITE_IGNORE               # the column reads as NULL
            if table in ALLOWED_TABLES or table in self._cte_names:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY
        if action == sqlite3.SQLITE_FUNCTION:
            ok = (arg2 or "").lower() in ALLOWED_FUNCTIONS
            return sqlite3.SQLITE_OK if ok else sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_DENY                         # writes, PRAGMA, ATTACH, ...

    def describe(self, table: str) -> list[dict]:
        """Column names and types for an allowed table (hidden columns left out)."""
        table = table.lower()
        if table not in ALLOWED_TABLES:
            raise Rejected(f"unknown table {table!r}; allowed tables are {sorted(ALLOWED_TABLES)}")
        self.conn.set_authorizer(None)                     # PRAGMA is ours, not the model's
        try:
            cols = self.conn.execute(f"PRAGMA table_info({table})").fetchall()
        finally:
            self.conn.set_authorizer(self._authorize)
        return [{"column": c[1], "type": c[2]} for c in cols if (table, c[1].lower()) not in HIDDEN_COLUMNS]

    def query(self, sql: str) -> QueryResult:
        checked = validate(sql)
        self._cte_names = checked.cte_names
        deadline = time.monotonic() + TIMEOUT_S
        # Called every N virtual-machine steps; a non-zero return aborts the statement.
        self.conn.set_progress_handler(lambda: int(time.monotonic() > deadline), 10_000)
        started = time.monotonic()
        try:
            cur = self.conn.execute(checked.sql)
            rows = cur.fetchmany(MAX_ROWS + 1)
        except sqlite3.OperationalError as e:
            if "interrupted" in str(e):
                raise Rejected(f"query ran longer than {TIMEOUT_S}s; narrow it down") from None
            raise Rejected(f"database error: {e}") from None
        except sqlite3.DatabaseError as e:                 # includes "not authorized"
            raise Rejected(f"database refused the query: {e}") from None
        finally:
            self.conn.set_progress_handler(None, 0)
            self._cte_names = set()
        return QueryResult(
            columns=[d[0] for d in cur.description],
            rows=[list(r) for r in rows[:MAX_ROWS]],
            truncated=len(rows) > MAX_ROWS,
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )
