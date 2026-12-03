"""Cluster-wide and node-level views."""

from __future__ import annotations

from collections import Counter
from typing import Annotated, Any

from fastmcp import FastMCP
from pydantic import Field

from aiful_sre_mcp.kube import Kube
from aiful_sre_mcp.tools import READ_ONLY
from aiful_sre_mcp.tools._k8s import (
    age,
    count_reasons,
    cpu_cores,
    fetch_events,
    mem_mib,
    node_summary,
    pod_summary,
)

Namespace = Annotated[str | None, Field(description="Namespace. Omit for all namespaces.")]


def register(mcp: FastMCP, kube: Kube) -> None:
    @mcp.tool(tags={"kubernetes", "cluster"}, annotations=READ_ONLY)
    def cluster_overview(
        unhealthy_pod_limit: Annotated[int, Field(ge=0, le=200)] = 25,
    ) -> dict:
        """One-call health summary of the whole cluster. Start here.

        Kubernetes version, node readiness and pressure, pods by phase, the unhealthy pods
        (CrashLoopBackOff, Pending, OOMKilled, ...), and the commonest warning events of the
        last hour.
        """
        version = kube.call(kube.version.get_code)
        nodes = [node_summary(n) for n in kube.call(kube.core.list_node).items]
        pods = [pod_summary(p) for p in kube.call(kube.core.list_pod_for_all_namespaces).items]
        namespaces = kube.call(kube.core.list_namespace).items
        warnings = fetch_events(kube, field_selector="type=Warning", since_minutes=60, limit=1000)

        unhealthy = [p for p in pods if p["problem"]]
        unhealthy.sort(key=lambda p: (p["reason"] is None, -p["restarts"]))
        not_ready = [n for n in nodes if not n["ready"]]
        return {
            "kubernetes_version": version.git_version,
            "connection": kube.source,
            "nodes": {
                "total": len(nodes),
                "ready": len(nodes) - len(not_ready),
                "not_ready": [{"name": n["name"], "reason": n["ready_reason"]} for n in not_ready],
                "under_pressure": [
                    {"name": n["name"], "pressure": n["pressure"]} for n in nodes if n["pressure"]
                ],
                "cordoned": [n["name"] for n in nodes if n["unschedulable"]],
            },
            "namespaces": len(namespaces),
            "pods": {
                "total": len(pods),
                "by_phase": dict(Counter(p["phase"] for p in pods)),
                "unhealthy_count": len(unhealthy),
                "starting": sum(1 for p in pods if p["starting"]),
                "unhealthy_by_reason": dict(Counter(p["reason"] or p["phase"] for p in unhealthy)),
                "unhealthy": unhealthy[:unhealthy_pod_limit],
            },
            "warning_events_last_hour": {
                "count": len(warnings),
                "top_reasons": count_reasons(warnings),
            },
        }

    @mcp.tool(tags={"kubernetes", "cluster"}, annotations=READ_ONLY)
    def list_namespaces() -> list[dict]:
        """Namespaces with their phase and age."""
        return [
            {
                "name": ns.metadata.name,
                "phase": ns.status.phase if ns.status else None,
                "age": age(ns.metadata.creation_timestamp),
            }
            for ns in kube.call(kube.core.list_namespace).items
        ]

    @mcp.tool(tags={"kubernetes", "nodes"}, annotations=READ_ONLY)
    def list_nodes(
        label_selector: Annotated[
            str | None, Field(description="e.g. node.kubernetes.io/instance-type=m5.xlarge")
        ] = None,
        only_unhealthy: bool = False,
    ) -> list[dict]:
        """Nodes with readiness, pressure conditions, roles, taints, capacity and version."""
        kw = {"label_selector": label_selector} if label_selector else {}
        nodes = [node_summary(n) for n in kube.call(kube.core.list_node, **kw).items]
        if only_unhealthy:
            nodes = [n for n in nodes if not n["ready"] or n["pressure"] or n["unschedulable"]]
        return nodes

    @mcp.tool(tags={"kubernetes", "nodes"}, annotations=READ_ONLY)
    def get_node(
        name: str,
        event_minutes: Annotated[int, Field(ge=1, le=1440)] = 120,
    ) -> dict:
        """Deep view of one node: every condition, how much of it is requested, its pods and events.

        Requests and limits are summed over the node's running pods, which is what the scheduler
        sees. For live CPU and memory use, call top_nodes or prometheus_node_metrics.
        """
        node = kube.call(kube.core.read_node, name)
        summary = node_summary(node)
        conditions = [
            {
                "type": c.type,
                "status": c.status,
                "reason": c.reason,
                "message": (c.message or "")[:300],
                "since": age(c.last_transition_time),
            }
            for c in (node.status.conditions or [])
        ]
        pods = kube.call(
            kube.core.list_pod_for_all_namespaces,
            field_selector=f"spec.nodeName={name},status.phase!=Succeeded,status.phase!=Failed",
        ).items

        req_cpu = lim_cpu = req_mem = lim_mem = 0.0
        pod_rows: list[dict[str, Any]] = []
        for p in pods:
            p_req_cpu = p_req_mem = 0.0
            for c in p.spec.containers:
                r = c.resources
                req, lim = (r.requests or {}) if r else {}, (r.limits or {}) if r else {}
                p_req_cpu += cpu_cores(req.get("cpu")) or 0
                p_req_mem += mem_mib(req.get("memory")) or 0
                lim_cpu += cpu_cores(lim.get("cpu")) or 0
                lim_mem += mem_mib(lim.get("memory")) or 0
            req_cpu += p_req_cpu
            req_mem += p_req_mem
            row = pod_summary(p)
            row.update(
                cpu_request_cores=round(p_req_cpu, 3), memory_request_mib=round(p_req_mem, 1)
            )
            pod_rows.append(row)
        pod_rows.sort(key=lambda r: r["memory_request_mib"], reverse=True)

        alloc_cpu = summary["cpu_allocatable_cores"] or 0
        alloc_mem = summary["memory_allocatable_mib"] or 0

        def pct(a: float, b: float) -> float | None:
            return round(100 * a / b, 1) if b else None

        return {
            **summary,
            "conditions": conditions,
            "allocated": {
                "cpu_requests_cores": round(req_cpu, 3),
                "cpu_requests_percent": pct(req_cpu, alloc_cpu),
                "cpu_limits_percent": pct(lim_cpu, alloc_cpu),
                "memory_requests_mib": round(req_mem, 1),
                "memory_requests_percent": pct(req_mem, alloc_mem),
                "memory_limits_percent": pct(lim_mem, alloc_mem),
                "pods": len(pods),
            },
            "pods": pod_rows,
            "events": fetch_events(
                kube,
                field_selector=f"involvedObject.kind=Node,involvedObject.name={name}",
                since_minutes=event_minutes,
                limit=50,
            ),
        }

    @mcp.tool(tags={"kubernetes", "events"}, annotations=READ_ONLY)
    def list_events(
        namespace: Namespace = None,
        warnings_only: bool = True,
        object_kind: Annotated[str | None, Field(description="e.g. Pod, Deployment, Node")] = None,
        object_name: str | None = None,
        reason: Annotated[
            str | None, Field(description="e.g. BackOff, FailedScheduling, OOMKilling")
        ] = None,
        since_minutes: Annotated[int, Field(ge=1, le=1440)] = 60,
        limit: Annotated[int, Field(ge=1, le=500)] = 100,
    ) -> dict:
        """Recent Kubernetes events, newest first: scheduling failures, probe failures, OOM kills,
        image pull errors, evictions, scaling decisions.

        Events are kept by the API server for about an hour by default.
        """
        selectors = []
        if warnings_only:
            selectors.append("type=Warning")
        if object_kind:
            selectors.append(f"involvedObject.kind={object_kind}")
        if object_name:
            selectors.append(f"involvedObject.name={object_name}")
        if reason:
            selectors.append(f"reason={reason}")
        events = fetch_events(
            kube, namespace, ",".join(selectors) or None, since_minutes, limit=limit
        )
        return {"count": len(events), "top_reasons": count_reasons(events), "events": events}
