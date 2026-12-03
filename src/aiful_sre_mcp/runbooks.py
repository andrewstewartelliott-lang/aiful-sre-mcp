"""Runbooks: Markdown files exposed both as MCP resources and as tools.

Resources suit harnesses that let the user attach context; the tools let an agent find and
read a runbook on its own, which many harnesses only support through tools.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated

from fastmcp import FastMCP
from fastmcp.exceptions import ResourceError, ToolError
from pydantic import Field

from aiful_sre_mcp.config import Settings
from aiful_sre_mcp.tools import READ_ONLY_LOCAL

_SLUG = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_\-]{0,127}$")


class RunbookStore:
    def __init__(self, directory: Path):
        self.dir = directory.expanduser().resolve()

    def _all(self) -> list[Path]:
        return sorted(self.dir.glob("*.md")) if self.dir.is_dir() else []

    @staticmethod
    def _title(text: str, fallback: str) -> str:
        for line in text.splitlines():
            if line.startswith("# "):
                return line[2:].strip()
        return fallback

    def index(self) -> list[dict]:
        out = []
        for p in self._all():
            text = p.read_text(encoding="utf-8", errors="replace")
            out.append(
                {"name": p.stem, "title": self._title(text, p.stem), "uri": f"runbook://{p.stem}"}
            )
        return out

    def read(self, name: str) -> str:
        if not _SLUG.match(name):
            raise ToolError(f"invalid runbook name: {name!r}")
        p = self.dir / f"{name}.md"
        if not p.is_file():
            names = ", ".join(r["name"] for r in self.index()) or "none"
            raise ToolError(f"no runbook named {name!r}. Available: {names}")
        return p.read_text(encoding="utf-8", errors="replace")

    def search(self, query: str, limit: int) -> list[dict]:
        terms = [t.lower() for t in query.split() if t]
        hits = []
        for p in self._all():
            text = p.read_text(encoding="utf-8", errors="replace")
            low = text.lower()
            score = sum(low.count(t) for t in terms) + 5 * sum(t in p.stem.lower() for t in terms)
            if score:
                snippet = next(
                    (ln.strip() for ln in text.splitlines() if any(t in ln.lower() for t in terms)),
                    "",
                )
                hits.append(
                    {
                        "name": p.stem,
                        "title": self._title(text, p.stem),
                        "score": score,
                        "snippet": snippet[:240],
                    }
                )
        hits.sort(key=lambda h: h["score"], reverse=True)
        return hits[:limit]


def register(mcp: FastMCP, settings: Settings) -> None:
    store = RunbookStore(settings.runbook_dir)

    @mcp.resource("runbook://index", mime_type="application/json", tags={"runbooks"})
    def runbook_index() -> list[dict]:
        """Every runbook available on this server."""
        return store.index()

    @mcp.resource("runbook://{name}", mime_type="text/markdown", tags={"runbooks"})
    def runbook(name: str) -> str:
        """A runbook by name."""
        try:
            return store.read(name)
        except ToolError as exc:
            raise ResourceError(str(exc)) from exc

    @mcp.tool(tags={"runbooks"}, annotations=READ_ONLY_LOCAL)
    def search_runbooks(
        query: Annotated[str, Field(description="Keywords, e.g. 'disk full' or 'high latency'.")],
        limit: Annotated[int, Field(ge=1, le=20)] = 5,
    ) -> dict:
        """Find runbooks relevant to a symptom or alert. Read one with get_runbook."""
        return {"query": query, "results": store.search(query, limit), "all": store.index()}

    @mcp.tool(tags={"runbooks"}, annotations=READ_ONLY_LOCAL)
    def get_runbook(
        name: Annotated[str, Field(description="Runbook name from search_runbooks.")],
    ) -> str:
        """The full Markdown text of a runbook."""
        return store.read(name)
