"""Parse simple DML SQL string literals into tables and columns.

Regex based. Handles SELECT, INSERT, UPDATE, DELETE, REPLACE with plain identifiers.
Anything else returns None and is counted as unparsed. Expressions inside a SELECT
list (e.g. COUNT(x)) are skipped for column purposes; the table is still recorded.
"""

import ast
import re

SQL_METHODS = {"execute", "executemany"}

KEYWORDS = {
    "SELECT", "FROM", "WHERE", "AND", "OR", "NOT", "NULL", "IS", "IN", "LIKE", "SET",
    "AS", "ON", "JOIN", "LEFT", "RIGHT", "INNER", "OUTER", "CROSS", "GROUP", "ORDER",
    "BY", "LIMIT", "HAVING", "VALUES", "INTO", "UPDATE", "DELETE", "INSERT", "REPLACE",
    "OR", "DISTINCT", "UNION", "USING", "NATURAL",
}
# Words that can follow a table name and must not be read as its alias.
ALIAS_STOP = {
    "WHERE", "JOIN", "LEFT", "RIGHT", "INNER", "OUTER", "CROSS", "ON", "GROUP", "ORDER",
    "LIMIT", "HAVING", "UNION", "SET", "VALUES", "USING", "NATURAL",
}


def sql_call_kind(call):
    """'literal' if call is execute/executemany with a str literal, 'dynamic' if it is
    execute-like with a non-literal first arg, None if it is not a SQL call."""
    f = call.func
    if not (isinstance(f, ast.Attribute) and f.attr in SQL_METHODS):
        return None
    if call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
        return "literal"
    if call.args and isinstance(call.args[0], ast.JoinedStr):
        return "literal"
    return "dynamic"


def sql_literal(call):
    """SQL text of a literal or f-string first argument. Each f-string hole becomes '?'."""
    arg = call.args[0]
    if isinstance(arg, ast.Constant):
        return arg.value
    return "".join(p.value if isinstance(p, ast.Constant) else "?" for p in arg.values)


def _from_tables(s, aliases):
    tables = set()
    stop = "|".join(sorted(ALIAS_STOP))
    pattern = rf"\b(?:FROM|JOIN)\s+(\w+)(?:\s+(?:AS\s+)?(?!(?:{stop})\b)(\w+))?"
    for m in re.finditer(pattern, s, re.I):
        table, alias = m.group(1), m.group(2)
        tables.add(table)
        aliases[table] = table
        if alias:
            aliases[alias] = table
    return tables


def _select_item_col(item):
    item = re.sub(r"\s+AS\s+\w+\s*$", "", item.strip(), flags=re.I)
    if not item or "(" in item or item == "*":
        return []
    m = re.match(r"^(?:(\w+)\.)?(\w+)$", item)
    return [(m.group(1), m.group(2))] if m else []


def _where_cols(s):
    m = re.search(r"\bWHERE\s+(.*?)(?:\s+(?:GROUP|ORDER|LIMIT|HAVING)\b|$)", s, re.I)
    if not m:
        return []
    out = []
    for q, c in re.findall(
            r"(?:(\w+)\.)?(\w+)\s*(?:=|<>|!=|<=|>=|<|>|\bLIKE\b|\bIN\b|\bIS\b)", m.group(1), re.I):
        if c.upper() not in KEYWORDS:
            out.append((q or None, c))
    return out


def _idents(expr):
    expr = re.sub(r"'[^']*'", "", expr)
    return [i for i in re.findall(r"\b([A-Za-z_]\w*)\b", expr) if i.upper() not in KEYWORDS]


def parse(sql):
    """Return dict with op, tables_read, tables_write, cols_read, cols_write, aliases.
    cols_* are (qualifier_or_None, column). None if the SQL is not supported DML."""
    s = " ".join(sql.split())
    m = re.match(r"(SELECT|INSERT|UPDATE|DELETE|REPLACE)\b", s, re.I)
    if not m:
        return None
    op = m.group(1).upper()
    aliases = {}
    tables_read, tables_write = set(), set()
    cols_read, cols_write = [], []

    if op == "SELECT":
        if not re.search(r"\bFROM\b", s, re.I):
            return None
        tables_read |= _from_tables(s, aliases)
        sel = re.search(r"\bSELECT\s+(.*?)\s+FROM\b", s, re.I)
        if sel:
            for item in sel.group(1).split(","):
                cols_read += _select_item_col(item)
        cols_read += _where_cols(s)

    elif op == "UPDATE":
        um = re.match(r"UPDATE\s+(\w+)", s, re.I)
        if not um:
            return None
        table = um.group(1)
        aliases[table] = table
        tables_write.add(table)
        setm = re.search(r"\bSET\s+(.*?)(?:\s+WHERE\b|$)", s, re.I)
        if setm:
            for item in setm.group(1).split(","):
                lhs, _, rhs = item.partition("=")
                cm = re.match(r"\s*(\w+)\s*$", lhs)
                if cm:
                    cols_write.append((None, cm.group(1)))
                cols_read += [(None, i) for i in _idents(rhs)]
        cols_read += _where_cols(s)

    elif op in ("INSERT", "REPLACE"):
        im = re.match(r"(?:INSERT|REPLACE)(?:\s+OR\s+\w+)?\s+INTO\s+(\w+)\s*(?:\(([^)]*)\))?",
                      s, re.I)
        if not im:
            return None
        table = im.group(1)
        aliases[table] = table
        tables_write.add(table)
        if im.group(2):
            cols_write += [(None, c.strip()) for c in im.group(2).split(",") if c.strip()]

    elif op == "DELETE":
        dm = re.match(r"DELETE\s+FROM\s+(\w+)", s, re.I)
        if not dm:
            return None
        table = dm.group(1)
        aliases[table] = table
        tables_write.add(table)
        cols_read += _where_cols(s)

    return {
        "op": op,
        "aliases": aliases,
        "tables_read": tables_read,
        "tables_write": tables_write,
        "cols_read": cols_read,
        "cols_write": cols_write,
    }


def resolve_col(parsed, qualifier, col):
    """Return 'table.col' or None if the owning table is not determinable."""
    tables = set(parsed["tables_read"]) | set(parsed["tables_write"])
    if qualifier:
        table = parsed["aliases"].get(qualifier)
    elif len(tables) == 1:
        table = next(iter(tables))
    else:
        table = None
    return f"{table}.{col}" if table else None
