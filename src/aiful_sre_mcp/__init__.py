"""aiful-sre-mcp: an MCP server of site reliability engineering tools for AI agents."""

from importlib.metadata import PackageNotFoundError, version

try:
    # `poetry version <bump>` in pyproject.toml is the single source of truth.
    __version__ = version("aiful-sre-mcp")
except PackageNotFoundError:  # running from a source tree that is not installed
    __version__ = "0.0.0+unknown"

__all__ = ["__version__"]
