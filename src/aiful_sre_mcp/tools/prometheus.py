"""Prometheus HTTP API (read-only), plus curated Kubernetes metric packs.

The packs use the metrics a standard kube-prometheus-stack scrapes: cAdvisor
(container_*), kube-state-metrics (kube_*) and node-exporter (node_*).
"""

from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from aiful_sre_mcp.backends import Backend, get_json
from aiful_sre_mcp.tools import READ_ONLY

_MAX_SERIES = 50
_NAME = re.compile(r"^[a-z0-9]([-a-z0-9.]*[a-z0-9])?$")

Lookback = Annotated[int, Field(ge=5, le=60 * 24 * 31, description="Minutes to look back.")]


def _num(v: Any) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f else f  # drop NaN


def _summarize(values: list[list]) -> dict:
    nums = [n for _, v in values if (n := _num(v)) is not None]
    if not nums:
        return {"points": 0}
    return {
        "points": len(nums),
        "min": round(min(nums), 4),
        "max": round(max(nums), 4),
        "avg": round(sum(nums) / len(nums), 4),
        "first": round(nums[0], 4),
        "last": round(nums[-1], 4),
    }


def _check_name(value: str, what: str) -> str:
    if not _NAME.match(value):
        raise ToolError(f"invalid {what}: {value!r}")
    return value


class Prometheus:
    def __init__(self, backend: Backend):
        self.backend = backend

    def api(self, path: str, params: dict | None = None) -> Any:
        body = get_json(self.backend, path, params)
        if isinstance(body, dict) and body.get("status") == "error":
            raise ToolError(f"Prometheus error ({body.get('errorType')}): {body.get('error')}")
        return body.get("data") if isinstance(body, dict) else body

    def range(
        self, promql: str, lookback_minutes: int, step: int | None = None
    ) -> tuple[dict, int]:
        end = time.time()
        start = end - lookback_minutes * 60
        step = step or max(15, (lookback_minutes * 60) // 120)
        data = self.api(
            "api/v1/query_range", {"query": promql, "start": start, "end": end, "step": step}
        )
        return data, step

    def pack(self, queries: dict[str, str], lookback_minutes: int) -> dict[str, Any]:
        def run(item: tuple[str, str]) -> tuple[str, dict]:
            name, q = item
            try:
                data, _ = self.range(q, lookback_minutes)
            except ToolError as exc:
                return name, {"query": q, "error": str(exc)}
            series = [
                {"labels": r.get("metric", {}), **_summarize(r["values"])}
                for r in data["result"][:_MAX_SERIES]
            ]
            entry: dict[str, Any] = {"query": q, "series": series}
            if not series:
                entry["note"] = "no data"
            return name, entry

        with ThreadPoolExecutor(max_workers=8) as pool:
            return dict(pool.map(run, queries.items()))


def _pod_regex(kind: str, name: str) -> str:
    n = name.replace(".", "\\\\.")
    return {
        "deployment": f"{n}-[a-z0-9]+-[a-z0-9]{{5}}",
        "statefulset": f"{n}-[0-9]+",
        "daemonset": f"{n}-[a-z0-9]{{5}}",
    }[kind]


def workload_queries(namespace: str, kind: str, name: str) -> dict[str, str]:
    sel = f'namespace="{namespace}",pod=~"{_pod_regex(kind, name)}"'
    c = f'{sel},container!="",container!="POD"'
    mib = "/ 1048576"
    q = {
        "cpu_cores": f"sum(rate(container_cpu_usage_seconds_total{{{c}}}[5m]))",
        "cpu_request_cores": f'sum(kube_pod_container_resource_requests{{{sel},resource="cpu"}})',
        "cpu_limit_cores": f'sum(kube_pod_container_resource_limits{{{sel},resource="cpu"}})',
        "cpu_throttled_ratio": (
            f"sum(rate(container_cpu_cfs_throttled_periods_total{{{c}}}[5m])) / "
            f"sum(rate(container_cpu_cfs_periods_total{{{c}}}[5m]))"
        ),
        "memory_working_set_mib": f"sum(container_memory_working_set_bytes{{{c}}}) {mib}",
        "memory_limit_mib": (
            f'sum(kube_pod_container_resource_limits{{{sel},resource="memory"}}) {mib}'
        ),
        "max_pod_memory_vs_limit_ratio": (
            f"max(sum by (pod) (container_memory_working_set_bytes{{{c}}}) / "
            f'sum by (pod) (kube_pod_container_resource_limits{{{sel},resource="memory"}}))'
        ),
        "restarts_per_5m": f"sum(increase(kube_pod_container_status_restarts_total{{{sel}}}[5m]))",
        "oomkilled_containers": (
            # No series means "never OOM-killed": report 0 while the pods exist in
            # kube-state-metrics, and still "no data" if kube-state-metrics is missing.
            f'sum(kube_pod_container_status_last_terminated_reason{{{sel},reason="OOMKilled"}})'
            f" or (0 * sum(kube_pod_info{{{sel}}}))"
        ),
        "ready_pods": f'sum(kube_pod_status_ready{{{sel},condition="true"}})',
        "network_rx_mib_per_s": (
            f"sum(rate(container_network_receive_bytes_total{{{sel}}}[5m])) {mib}"
        ),
        "network_tx_mib_per_s": (
            f"sum(rate(container_network_transmit_bytes_total{{{sel}}}[5m])) {mib}"
        ),
    }
    if kind == "deployment":
        q["unavailable_replicas"] = (
            "sum(kube_deployment_status_replicas_unavailable"
            f'{{namespace="{namespace}",deployment="{name}"}})'
        )
    return q


def node_queries(node: str | None) -> dict[str, str]:
    f = f'{{nodename="{node}"}}' if node else ""
    join = f"* on(instance) group_left(nodename) node_uname_info{f}"
    fs = 'fstype!~"tmpfs|overlay|squashfs|ramfs|nsfs",mountpoint!~"/run.*|/var/lib/kubelet/.*"'
    net = 'device!~"lo|veth.*|cali.*|flannel.*|cni.*|docker.*|lxc.*|cilium.*|vxlan.*|tunl.*"'
    idle = 'node_cpu_seconds_total{mode="idle"}'
    q = {
        "cpu_percent": f"100 * (1 - avg by (nodename) (rate({idle}[5m]) {join}))",
        "memory_percent": (
            f"100 * (1 - sum by (nodename) (node_memory_MemAvailable_bytes {join}) / "
            f"sum by (nodename) (node_memory_MemTotal_bytes {join}))"
        ),
        "fullest_disk_percent": (
            f"100 * max by (nodename) ((1 - node_filesystem_avail_bytes{{{fs}}} / "
            f"node_filesystem_size_bytes{{{fs}}}) {join})"
        ),
        "load1_per_core": (
            f"sum by (nodename) (node_load1 {join}) / count by (nodename) ({idle} {join})"
        ),
        "network_rx_mib_per_s": (
            f"sum by (nodename) (rate(node_network_receive_bytes_total{{{net}}}[5m]) {join})"
            " / 1048576"
        ),
        "network_tx_mib_per_s": (
            f"sum by (nodename) (rate(node_network_transmit_bytes_total{{{net}}}[5m]) {join})"
            " / 1048576"
        ),
    }
    if node:
        q["pods"] = f'count(kube_pod_info{{node="{node}"}})'
    return q


def register(mcp: FastMCP, backend: Backend) -> None:
    prom = Prometheus(backend)

    @mcp.tool(tags={"prometheus"}, annotations=READ_ONLY)
    def prometheus_query(
        promql: Annotated[str, Field(description="PromQL instant query.")],
        time_rfc3339: Annotated[
            str | None, Field(description="Evaluate at this time (RFC 3339). Default: now.")
        ] = None,
    ) -> dict:
        """Run a PromQL instant query and return each series' labels and value."""
        data = prom.api("api/v1/query", {"query": promql, "time": time_rfc3339})
        rtype, result = data["resultType"], data["result"]
        if rtype in ("scalar", "string"):
            return {"result_type": rtype, "value": result[1]}
        series = [
            {"labels": r.get("metric", {}), "value": _num(r["value"][1]) if "value" in r else None}
            for r in result
        ]
        return {
            "result_type": rtype,
            "series_count": len(series),
            "series": series[:_MAX_SERIES],
            "truncated": len(series) > _MAX_SERIES,
        }

    @mcp.tool(tags={"prometheus"}, annotations=READ_ONLY)
    def prometheus_query_range(
        promql: Annotated[str, Field(description="PromQL range query.")],
        lookback_minutes: Lookback = 60,
        step_seconds: Annotated[int | None, Field(ge=1)] = None,
        include_points: Annotated[
            bool, Field(description="Return raw [timestamp, value] points, not only summaries.")
        ] = False,
    ) -> dict:
        """Run a PromQL range query over the last N minutes.

        Returns min / max / avg / first / last per series, which is usually enough to judge a
        trend. Set include_points for the raw samples (about 120 per series by default).
        """
        data, step = prom.range(promql, lookback_minutes, step_seconds)
        series = []
        for r in data["result"][:_MAX_SERIES]:
            entry: dict[str, Any] = {
                "labels": r.get("metric", {}),
                "summary": _summarize(r["values"]),
            }
            if include_points:
                entry["points"] = [[ts, _num(v)] for ts, v in r["values"]]
            series.append(entry)
        end = time.time()
        return {
            "start": datetime.fromtimestamp(end - lookback_minutes * 60, UTC).isoformat(),
            "end": datetime.fromtimestamp(end, UTC).isoformat(),
            "step_seconds": step,
            "series_count": len(data["result"]),
            "series": series,
            "truncated": len(data["result"]) > _MAX_SERIES,
        }

    @mcp.tool(tags={"prometheus", "kubernetes"}, annotations=READ_ONLY)
    def prometheus_workload_metrics(
        name: str,
        namespace: str,
        kind: Literal["deployment", "statefulset", "daemonset"] = "deployment",
        lookback_minutes: Lookback = 60,
    ) -> dict:
        """Resource and health trends for a Deployment, StatefulSet or DaemonSet in one call.

        CPU use vs requests/limits, CPU throttling, memory working set vs limits (and the pod
        closest to its memory limit), restarts, OOM kills, ready pods, network I/O. Each metric
        returns min/max/avg/first/last over the window and the PromQL used, so you can drill in
        with prometheus_query_range.
        """
        _check_name(name, "name")
        _check_name(namespace, "namespace")
        return {
            "workload": f"{kind}/{name}",
            "namespace": namespace,
            "lookback_minutes": lookback_minutes,
            "metrics": prom.pack(workload_queries(namespace, kind, name), lookback_minutes),
        }

    @mcp.tool(tags={"prometheus", "kubernetes"}, annotations=READ_ONLY)
    def prometheus_node_metrics(
        node: Annotated[str | None, Field(description="Node name. Omit for every node.")] = None,
        lookback_minutes: Lookback = 60,
    ) -> dict:
        """Node trends from node-exporter: CPU %, memory %, fullest filesystem %, load per core,
        network I/O (and pod count for a single node). Each metric includes its PromQL."""
        if node:
            _check_name(node, "node")
        return {
            "node": node or "all",
            "lookback_minutes": lookback_minutes,
            "metrics": prom.pack(node_queries(node), lookback_minutes),
        }

    @mcp.tool(tags={"prometheus"}, annotations=READ_ONLY)
    def prometheus_alerts(state: Literal["firing", "pending", "all"] = "firing") -> dict:
        """Alerts Prometheus is currently evaluating as firing or pending."""
        data = prom.api("api/v1/alerts")
        alerts = []
        for a in data.get("alerts", []):
            if state != "all" and a["state"] != state:
                continue
            ann = a.get("annotations", {})
            alerts.append(
                {
                    "name": a["labels"].get("alertname"),
                    "state": a["state"],
                    "severity": a["labels"].get("severity"),
                    "namespace": a["labels"].get("namespace"),
                    "active_since": a.get("activeAt"),
                    "labels": a["labels"],
                    "summary": ann.get("summary") or ann.get("description"),
                    "runbook_url": ann.get("runbook_url"),
                    "value": a.get("value"),
                }
            )
        by_name: dict[str, dict[str, Any]] = {}
        for a in alerts:
            s = by_name.setdefault(
                a["name"], {"state": a["state"], "severity": a["severity"], "count": 0}
            )
            s["count"] += 1
            if a["state"] == "firing":
                s["state"] = "firing"
        return {"count": len(alerts), "by_alertname": by_name, "alerts": alerts}

    @mcp.tool(tags={"prometheus"}, annotations=READ_ONLY)
    def prometheus_target_health(only_unhealthy: bool = True) -> dict:
        """Scrape targets and their health: exporters or pods Prometheus can't reach."""
        data = prom.api("api/v1/targets", {"state": "active"})
        targets = []
        for t in data.get("activeTargets", []):
            labels = t.get("labels", {})
            targets.append(
                {
                    "job": labels.get("job") or t.get("scrapePool"),
                    "instance": labels.get("instance"),
                    "namespace": labels.get("namespace"),
                    "pod": labels.get("pod"),
                    "health": t.get("health"),
                    "last_error": t.get("lastError") or None,
                    "last_scrape": t.get("lastScrape"),
                }
            )
        unhealthy = [t for t in targets if t["health"] != "up"]
        return {
            "total": len(targets),
            "unhealthy": len(unhealthy),
            "targets": unhealthy if only_unhealthy else targets,
        }

    @mcp.tool(tags={"prometheus"}, annotations=READ_ONLY)
    def prometheus_find_metrics(
        search: Annotated[str, Field(description="Substring of a metric name, e.g. http_request")],
        limit: Annotated[int, Field(ge=1, le=500)] = 100,
    ) -> dict:
        """Find metric names containing a substring, to discover what a service exports."""
        names = prom.api("api/v1/label/__name__/values") or []
        hits = [n for n in names if search.lower() in n.lower()]
        return {"count": len(hits), "metrics": hits[:limit], "truncated": len(hits) > limit}

    @mcp.tool(tags={"prometheus"}, annotations=READ_ONLY)
    def prometheus_label_values(
        label: Annotated[str, Field(description="Label name, e.g. namespace, job, service")],
        match: Annotated[
            str | None, Field(description='Series selector to scope it, e.g. up{namespace="shop"}')
        ] = None,
        limit: Annotated[int, Field(ge=1, le=1000)] = 200,
    ) -> dict:
        """Values a label takes, optionally only on series matching a selector."""
        if not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]*$", label):
            raise ToolError(f"invalid label name: {label!r}")
        values = prom.api(f"api/v1/label/{label}/values", {"match[]": match}) or []
        return {"label": label, "count": len(values), "values": values[:limit]}
