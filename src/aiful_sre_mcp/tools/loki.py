"""Loki log queries (LogQL): logs that outlive pods, searched across the whole cluster."""

from __future__ import annotations

import re
import time
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from aiful_sre_mcp.backends import Backend, get_json
from aiful_sre_mcp.tools import READ_ONLY
from aiful_sre_mcp.tools._k8s import strip_ansi

_MAX_LINE_CHARS = 2000
_KEEP_LABELS = ("namespace", "pod", "container", "app", "job", "node_name", "level", "stream")


def _ns(minutes_ago: float) -> int:
    return int((time.time() - minutes_ago * 60) * 1e9)


def _ts(ns: str) -> str:
    return datetime.fromtimestamp(int(ns) / 1e9, UTC).isoformat()


def register(mcp: FastMCP, backend: Backend) -> None:
    def api(path: str, params: dict[str, Any]) -> Any:
        body = get_json(backend, path, params)
        if isinstance(body, dict) and body.get("status") not in (None, "success"):
            raise ToolError(f"Loki error: {body.get('error') or body}")
        return body.get("data") if isinstance(body, dict) and "data" in body else body

    @mcp.tool(tags={"loki", "logs"}, annotations=READ_ONLY)
    def loki_query(
        logql: Annotated[
            str,
            Field(
                description=(
                    'LogQL, e.g. {namespace="shop", app="checkout"} |= "error" or '
                    'sum by (pod) (count_over_time({namespace="shop"} |~ "(?i)timeout" [5m]))'
                )
            ),
        ],
        lookback_minutes: Annotated[int, Field(ge=1, le=60 * 24 * 30)] = 60,
        limit: Annotated[int, Field(ge=1, le=5000)] = 200,
        direction: Literal["backward", "forward"] = "backward",
    ) -> dict:
        """Search logs in Loki with LogQL. Log queries return lines (newest first by default);
        metric queries (count_over_time, rate, ...) return per-series summaries.

        Unlike get_pod_logs, this covers pods that no longer exist and many pods at once.
        """
        data = api(
            "loki/api/v1/query_range",
            {
                "query": logql,
                "start": _ns(lookback_minutes),
                "end": _ns(0),
                "limit": limit,
                "direction": direction,
            },
        )
        rtype = data.get("resultType")
        if rtype == "streams":
            lines = []
            for stream in data.get("result", []):
                labels = stream.get("stream", {})
                short = {k: labels[k] for k in _KEEP_LABELS if k in labels}
                for ts, line in stream.get("values", []):
                    line = strip_ansi(line).rstrip("\n")
                    clipped = (
                        line if len(line) <= _MAX_LINE_CHARS else line[:_MAX_LINE_CHARS] + " …"
                    )
                    lines.append({"ts": ts, "labels": short, "line": clipped})
            lines.sort(key=lambda x: x["ts"], reverse=direction == "backward")
            for entry in lines:
                entry["ts"] = _ts(entry["ts"])
            return {
                "result_type": "streams",
                "streams": len(data.get("result", [])),
                "returned": len(lines),
                "hit_limit": len(lines) >= limit,
                "lines": lines[:limit],
            }
        series = []
        for r in data.get("result", [])[:50]:
            vals = [float(v) for _, v in r.get("values", [])] or (
                [float(r["value"][1])] if "value" in r else []
            )
            series.append(
                {
                    "labels": r.get("metric", {}),
                    "points": len(vals),
                    "max": max(vals) if vals else None,
                    "sum": round(sum(vals), 3) if vals else None,
                    "last": vals[-1] if vals else None,
                }
            )
        return {"result_type": rtype, "series": series}

    @mcp.tool(tags={"loki", "logs"}, annotations=READ_ONLY)
    def loki_labels(
        label: Annotated[
            str | None, Field(description="A label name to list its values. Omit to list names.")
        ] = None,
        lookback_minutes: Annotated[int, Field(ge=1, le=60 * 24 * 30)] = 60,
    ) -> dict:
        """Label names in Loki, or the values of one label (e.g. which namespaces or apps have
        logs). Use this to build the stream selector for loki_query."""
        params = {"start": _ns(lookback_minutes), "end": _ns(0)}
        if label:
            if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", label):
                raise ToolError(f"invalid label name: {label!r}")
            values = api(f"loki/api/v1/label/{label}/values", params) or []
            return {"label": label, "values": values}
        return {"labels": api("loki/api/v1/labels", params) or []}
