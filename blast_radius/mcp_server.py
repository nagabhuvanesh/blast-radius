"""MCP server: lets an AI agent call the map step and the shadow-run as tools.

Run: python -m blast_radius.mcp_server        (stdio transport)
Tools:
  blast_radius(target, root)        before an edit: callers, routes, tests, DB access
  verify_change(migration_file, root) after an edit: JSON verdict with failing queries and routes
"""

import json

from mcp.server.fastmcp import FastMCP

from . import api, migrate

mcp = FastMCP("blast-radius")


@mcp.tool()
def blast_radius(target: str, root: str = ".", reset_baseline: bool = False,
                 schema: str = "", edges: str = "") -> str:
    """Before editing code: show callers, routes, tests and DB tables/columns for file.py:function.
    Saves the baseline that verify_change compares against, only if none exists yet.
    schema: path to the schema SQL to save with the baseline (default: <root>/schema.sql).
    Set reset_baseline only when deliberately starting a new before-state."""
    return api.map_text(root, target, reset_baseline=reset_baseline,
                        schema=schema or None, edges=edges or None)


@mcp.tool()
def verify_change(migration_file: str, root: str = ".") -> str:
    """After a migration edit: shadow-run affected queries on seeded SQLite. Returns JSON with
    verdict (Blocked, Warning or Passed), failing queries (file, line, error) and routes."""
    res = migrate.verify(root, migration_file)
    return json.dumps(res, indent=2, default=str)


if __name__ == "__main__":
    mcp.run()
