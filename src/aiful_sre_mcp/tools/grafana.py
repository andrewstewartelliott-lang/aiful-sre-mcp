"""Grafana: dashboards (and the queries behind them), datasources, alerts and annotations."""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from pydantic import Field

from aiful_sre_mcp.backends import Backend, get_json
from aiful_sre_mcp.tools import READ_ONLY


def _iso_ms(ms: int | None) -> str | None:
    return datetime.fromtimestamp(ms / 1000, UTC).isoformat() if ms else None


def _targets(panel: dict) -> list[dict]:
    out = []
    for t in panel.get("targets") or []:
        query = t.get("expr") or t.get("query") or t.get("rawSql") or t.get("expression")
        if query:
            out.append(
                {
                    "ref": t.get("refId"),
                    "query": query,
                    "legend": t.get("legendFormat"),
                    "datasource": (t.get("datasource") or {}).get("uid")
                    if isinstance(t.get("datasource"), dict)
                    else t.get("datasource"),
                }
            )
    return out


def _flatten_panels(panels: list[dict], row: str | None = None) -> list[dict]:
    out = []
    for p in panels or []:
        if p.get("type") == "row":
            out += _flatten_panels(p.get("panels") or [], p.get("title"))
            continue
        ds = p.get("datasource")
        out.append(
            {
                "id": p.get("id"),
                "title": p.get("title"),
                "type": p.get("type"),
                "row": row,
                "datasource": ds.get("uid") if isinstance(ds, dict) else ds,
                "unit": ((p.get("fieldConfig") or {}).get("defaults") or {}).get("unit"),
                "queries": _targets(p),
            }
        )
    return out


def register(mcp: FastMCP, backend: Backend) -> None:
    def api(path: str, params: dict[str, Any] | None = None) -> Any:
        return get_json(backend, path, params)

    @mcp.tool(tags={"grafana"}, annotations=READ_ONLY)
    def grafana_search_dashboards(
        query: Annotated[str | None, Field(description="Words in the dashboard title.")] = None,
        tag: str | None = None,
        limit: Annotated[int, Field(ge=1, le=500)] = 50,
    ) -> list[dict]:
        """Find Grafana dashboards by title or tag. Read one with grafana_get_dashboard."""
        hits = api("api/search", {"type": "dash-db", "query": query, "tag": tag, "limit": limit})
        return [
            {
                "uid": h.get("uid"),
                "title": h.get("title"),
                "folder": h.get("folderTitle"),
                "tags": h.get("tags"),
                "url": h.get("url"),
            }
            for h in hits
        ]

    @mcp.tool(tags={"grafana"}, annotations=READ_ONLY)
    def grafana_get_dashboard(uid: str) -> dict:
        """A dashboard's panels with the PromQL / LogQL behind each one, plus its variables.

        This is how the team itself watches a service: reuse these queries with
        prometheus_query_range or loki_query, substituting the $variables.
        """
        body = api(f"api/dashboards/uid/{uid}")
        dash, meta = body.get("dashboard", {}), body.get("meta", {})
        variables = [
            {
                "name": v.get("name"),
                "type": v.get("type"),
                "query": v.get("query")
                if isinstance(v.get("query"), str)
                else (v.get("query") or {}).get("query"),
                "current": (v.get("current") or {}).get("value"),
            }
            for v in (dash.get("templating") or {}).get("list", [])
        ]
        return {
            "uid": uid,
            "title": dash.get("title"),
            "folder": meta.get("folderTitle"),
            "tags": dash.get("tags"),
            "variables": variables,
            "panels": _flatten_panels(dash.get("panels") or []),
        }

    @mcp.tool(tags={"grafana"}, annotations=READ_ONLY)
    def grafana_list_datasources() -> list[dict]:
        """Grafana datasources: name, uid, type (prometheus, loki, ...) and URL."""
        return [
            {
                "name": d.get("name"),
                "uid": d.get("uid"),
                "type": d.get("type"),
                "url": d.get("url"),
                "default": d.get("isDefault"),
            }
            for d in api("api/datasources")
        ]

    @mcp.tool(tags={"grafana", "alerts"}, annotations=READ_ONLY)
    def grafana_alerts(
        state: Literal["active", "suppressed", "all"] = "active",
    ) -> dict:
        """Alerts from Grafana Alerting (Grafana-managed rules), with labels and summaries."""
        alerts = api("api/alertmanager/grafana/api/v2/alerts")
        rows = []
        for a in alerts:
            st = (a.get("status") or {}).get("state")
            if state != "all" and st != state:
                continue
            labels, ann = a.get("labels") or {}, a.get("annotations") or {}
            rows.append(
                {
                    "name": labels.get("alertname"),
                    "state": st,
                    "severity": labels.get("severity"),
                    "namespace": labels.get("namespace"),
                    "starts_at": a.get("startsAt"),
                    "summary": ann.get("summary") or ann.get("description"),
                    "runbook_url": ann.get("runbook_url"),
                    "labels": labels,
                }
            )
        return {"count": len(rows), "alerts": rows}

    @mcp.tool(tags={"grafana"}, annotations=READ_ONLY)
    def grafana_annotations(
        lookback_minutes: Annotated[int, Field(ge=1, le=60 * 24 * 30)] = 360,
        tags: Annotated[
            list[str] | None, Field(description="e.g. ['deploy'] to see deploy markers.")
        ] = None,
        dashboard_uid: str | None = None,
        limit: Annotated[int, Field(ge=1, le=500)] = 100,
    ) -> list[dict]:
        """Annotations in a time window: deploy markers, incidents, manual notes. Good for
        "what changed around the time this started?"."""
        now_ms = int(time.time() * 1000)
        params: dict[str, Any] = {
            "from": now_ms - lookback_minutes * 60_000,
            "to": now_ms,
            "limit": limit,
            "dashboardUID": dashboard_uid,
        }
        if tags:
            params["tags"] = tags
        rows = api("api/annotations", params)
        return [
            {
                "time": _iso_ms(r.get("time")),
                "end": _iso_ms(r.get("timeEnd")),
                "text": r.get("text"),
                "tags": r.get("tags"),
                "dashboard_uid": r.get("dashboardUID"),
                "alert": r.get("alertName") or None,
            }
            for r in rows
        ]
