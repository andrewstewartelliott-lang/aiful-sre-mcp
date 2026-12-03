"""Tool groups. Each module exposes `register(mcp, ...)`."""

# Every tool in this server only reads. These hints let harnesses auto-approve them.
READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True}
READ_ONLY_LOCAL = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
