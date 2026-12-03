"""Live CPU and memory from metrics-server (what `kubectl top` shows)."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from aiful_sre_mcp.kube import Kube
from aiful_sre_mcp.tools import READ_ONLY
from aiful_sre_mcp.tools._k8s import cpu_cores, mem_mib, node_summary

GROUP, VERSION = "metrics.k8s.io", "v1beta1"


def _pct(a: float | None, b: float | None) -> float | None:
    return round(100 * a / b, 1) if a is not None and b else None


def register(mcp: FastMCP, kube: Kube) -> None:
    def metrics(fn, *args, **kwargs) -> list[dict]:
        try:
            return kube.call(fn, GROUP, VERSION, *args, **kwargs).get("items", [])
        except ToolError as exc:
            if "not found" in str(exc).lower():
                raise ToolError(
                    "metrics-server is not installed or not serving metrics.k8s.io; "
                    "use the prometheus_* tools for resource usage instead"
                ) from exc
            raise

    @mcp.tool(tags={"kubernetes", "metrics"}, annotations=READ_ONLY)
    def top_nodes() -> list[dict]:
        """Current CPU and memory use of every node, as cores / MiB and percent of allocatable,
        busiest first."""
        usage = {
            m["metadata"]["name"]: m["usage"]
            for m in metrics(kube.custom.list_cluster_custom_object, "nodes")
        }
        rows = []
        for n in kube.call(kube.core.list_node).items:
            s = node_summary(n)
            u = usage.get(s["name"], {})
            cpu, mem = cpu_cores(u.get("cpu")), mem_mib(u.get("memory"))
            rows.append(
                {
                    "name": s["name"],
                    "ready": s["ready"],
                    "cpu_cores": cpu,
                    "cpu_percent": _pct(cpu, s["cpu_allocatable_cores"]),
                    "memory_mib": mem,
                    "memory_percent": _pct(mem, s["memory_allocatable_mib"]),
                }
            )
        rows.sort(key=lambda r: r["cpu_percent"] or 0, reverse=True)
        return rows

    @mcp.tool(tags={"kubernetes", "metrics"}, annotations=READ_ONLY)
    def top_pods(
        namespace: Annotated[str | None, Field(description="Omit for all namespaces.")] = None,
        label_selector: str | None = None,
        sort_by: Literal["cpu", "memory", "memory_vs_limit"] = "cpu",
        limit: Annotated[int, Field(ge=1, le=500)] = 25,
    ) -> list[dict]:
        """Current CPU and memory per pod, with usage against requests and limits.

        sort_by=memory_vs_limit surfaces pods about to be OOMKilled.
        """
        kw = {"label_selector": label_selector} if label_selector else {}
        if namespace:
            items = metrics(kube.custom.list_namespaced_custom_object, namespace, "pods", **kw)
            pods = kube.call(kube.core.list_namespaced_pod, namespace, **kw).items
        else:
            items = metrics(kube.custom.list_cluster_custom_object, "pods", **kw)
            pods = kube.call(kube.core.list_pod_for_all_namespaces, **kw).items

        spec: dict[tuple[str, str], dict[str, float]] = {}
        for p in pods:
            tot = {"cpu_req": 0.0, "cpu_lim": 0.0, "mem_req": 0.0, "mem_lim": 0.0}
            for c in p.spec.containers:
                r = c.resources
                req, lim = (r.requests or {}) if r else {}, (r.limits or {}) if r else {}
                tot["cpu_req"] += cpu_cores(req.get("cpu")) or 0
                tot["cpu_lim"] += cpu_cores(lim.get("cpu")) or 0
                tot["mem_req"] += mem_mib(req.get("memory")) or 0
                tot["mem_lim"] += mem_mib(lim.get("memory")) or 0
            spec[(p.metadata.namespace, p.metadata.name)] = tot

        rows: list[dict[str, Any]] = []
        for m in items:
            ns, name = m["metadata"]["namespace"], m["metadata"]["name"]
            cpu = sum(cpu_cores(c["usage"].get("cpu")) or 0 for c in m.get("containers", []))
            mem = sum(mem_mib(c["usage"].get("memory")) or 0 for c in m.get("containers", []))
            s = spec.get((ns, name), {})
            rows.append(
                {
                    "namespace": ns,
                    "pod": name,
                    "cpu_cores": round(cpu, 3),
                    "cpu_vs_request_percent": _pct(cpu, s.get("cpu_req")),
                    "cpu_vs_limit_percent": _pct(cpu, s.get("cpu_lim")),
                    "memory_mib": round(mem, 1),
                    "memory_vs_request_percent": _pct(mem, s.get("mem_req")),
                    "memory_vs_limit_percent": _pct(mem, s.get("mem_lim")),
                }
            )
        key = {
            "cpu": "cpu_cores",
            "memory": "memory_mib",
            "memory_vs_limit": "memory_vs_limit_percent",
        }[sort_by]
        rows.sort(key=lambda r: r[key] or 0, reverse=True)
        return rows[:limit]
