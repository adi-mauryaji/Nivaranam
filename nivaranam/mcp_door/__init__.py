"""Phase 4's read-only MCP door.

**Named `mcp_door` and not `mcp` for a reason that bites.** Python puts the
working directory on the path, so a `python -c` or a script run from inside
`nivaranam/` would resolve `import mcp` to this package instead of the SDK,
and `server.py`'s own `from mcp.server...` would then import itself: the
error a reader gets is "circular import", which says nothing about the cause.
Tests and the CLI run from the repository root and would never have shown it.

May import `store`, `ports` and the `mcp` SDK. Not `pipeline` and not
`adapters`: this package answers questions about work that has already
happened, so it needs no stage to run and no adapter to construct. A tool
that built an adapter would be a second composition root, and `nivaranam
check` would stop being the single answer to what the system is configured
to do.
"""

from nivaranam.mcp_door.server import READ_ONLY_TOOLS, build_server

__all__ = ["READ_ONLY_TOOLS", "build_server"]
