"""Deployments, StatefulSets, DaemonSets, their pods, and autoscalers."""

from __future__ import annotations

from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from aiful_sre_mcp.kube import Kube
from aiful_sre_mcp.tools import READ_ONLY
from aiful_sre_mcp.tools._k8s import (
    age,
    fetch_events,
    iso,
    pod_owner,
    pod_summary,
    resources,
    selector_string,
)

Kind = Literal["deployment", "statefulset", "daemonset"]
Namespace = Annotated[str | None, Field(description="Namespace. Omit for all namespaces.")]


# --- shared with the logs tools -------------------------------------------------


def read_workload(kube: Kube, kind: Kind, name: str, namespace: str):
    fn = {
        "deployment": kube.apps.read_namespaced_deployment,
        "statefulset": kube.apps.read_namespaced_stateful_set,
        "daemonset": kube.apps.read_namespaced_daemon_set,
    }[kind]
    return kube.call(fn, name, namespace)


def workload_pods(kube: Kube, wl) -> list:
    selector = selector_string(wl.spec.selector)
    if not selector:
        raise ToolError("workload has an empty selector")
    return kube.call(
        kube.core.list_namespaced_pod, wl.metadata.namespace, label_selector=selector
    ).items


# --- summaries --------------------------------------------------------------------


def _images(template) -> list[str]:
    return [c.image for c in template.spec.containers]


def _bad_conditions(conds) -> list[dict]:
    """Problem conditions: Available=False, Progressing=False or ReplicaFailure=True."""
    out = []
    for c in conds or []:
        bad = (c.type == "ReplicaFailure" and c.status == "True") or (
            c.type in ("Available", "Progressing") and c.status == "False"
        )
        if bad:
            out.append({"type": c.type, "reason": c.reason, "message": (c.message or "")[:300]})
    return out


def workload_summary(kind: str, wl) -> dict[str, Any]:
    meta, spec, st = wl.metadata, wl.spec, wl.status
    if kind == "daemonset":
        desired = st.desired_number_scheduled or 0
        ready = st.number_ready or 0
        updated = st.updated_number_scheduled or 0
        available = st.number_available or 0
    else:
        desired = spec.replicas if spec.replicas is not None else 1
        ready = st.ready_replicas or 0
        updated = st.updated_replicas or 0
        available = st.available_replicas or 0
    problems = _bad_conditions(st.conditions)
    rolling = updated < desired or (kind == "deployment" and (st.replicas or 0) > desired)
    return {
        "kind": kind,
        "name": meta.name,
        "namespace": meta.namespace,
        "desired": desired,
        "ready": ready,
        "updated": updated,
        "available": available,
        "rollout_in_progress": rolling,
        "paused": bool(getattr(spec, "paused", False)),
        "healthy": ready >= desired and not problems,
        "problems": problems,
        "images": _images(spec.template),
        "age": age(meta.creation_timestamp),
    }


def _list_kind(kube: Kube, kind: Kind, namespace: str | None, label_selector: str | None):
    kw = {"label_selector": label_selector} if label_selector else {}
    apps = kube.apps
    fns = {
        "deployment": (apps.list_namespaced_deployment, apps.list_deployment_for_all_namespaces),
        "statefulset": (
            apps.list_namespaced_stateful_set,
            apps.list_stateful_set_for_all_namespaces,
        ),
        "daemonset": (apps.list_namespaced_daemon_set, apps.list_daemon_set_for_all_namespaces),
    }[kind]
    if namespace:
        return kube.call(fns[0], namespace, **kw).items
    return kube.call(fns[1], **kw).items


def _container_detail(spec, status) -> dict[str, Any]:
    d: dict[str, Any] = {
        "name": spec.name,
        "image": spec.image,
        **resources(spec),
        "liveness_probe": spec.liveness_probe is not None,
        "readiness_probe": spec.readiness_probe is not None,
    }
    if status:
        state = status.state
        if state and state.running:
            d["state"] = f"running since {iso(state.running.started_at)}"
        elif state and state.waiting:
            d["state"] = f"waiting: {state.waiting.reason}"
            d["state_message"] = (state.waiting.message or "")[:500] or None
        elif state and state.terminated:
            t = state.terminated
            d["state"] = f"terminated: {t.reason} (exit {t.exit_code})"
        d["ready"] = status.ready
        d["restart_count"] = status.restart_count
        last = status.last_state.terminated if status.last_state else None
        if last:
            d["last_termination"] = {
                "reason": last.reason,
                "exit_code": last.exit_code,
                "finished_at": iso(last.finished_at),
                "message": (last.message or "")[:300] or None,
            }
    return d


def register(mcp: FastMCP, kube: Kube) -> None:
    @mcp.tool(tags={"kubernetes", "workloads"}, annotations=READ_ONLY)
    def list_workloads(
        namespace: Namespace = None,
        kind: Literal["deployment", "statefulset", "daemonset", "all"] = "all",
        label_selector: str | None = None,
        only_unhealthy: bool = False,
    ) -> dict:
        """Deployments, StatefulSets and DaemonSets with desired / ready / updated replicas,
        rollout state, failing conditions and images."""
        kinds: list[Kind] = ["deployment", "statefulset", "daemonset"] if kind == "all" else [kind]
        rows = [
            workload_summary(k, wl)
            for k in kinds
            for wl in _list_kind(kube, k, namespace, label_selector)
        ]
        if only_unhealthy:
            rows = [r for r in rows if not r["healthy"] or r["rollout_in_progress"]]
        return {
            "count": len(rows),
            "unhealthy": sum(1 for r in rows if not r["healthy"]),
            "workloads": rows,
        }

    @mcp.tool(tags={"kubernetes", "workloads"}, annotations=READ_ONLY)
    def get_workload(
        name: str,
        namespace: str,
        kind: Kind = "deployment",
        event_minutes: Annotated[int, Field(ge=1, le=1440)] = 120,
    ) -> dict:
        """Everything about one Deployment, StatefulSet or DaemonSet in one call.

        Status and conditions, container specs (images, requests/limits, probes), rollout
        history (ReplicaSets by revision, for Deployments), every pod with its health, the
        HorizontalPodAutoscaler targeting it, and recent events for the workload and its pods.
        """
        wl = read_workload(kube, kind, name, namespace)
        out = workload_summary(kind, wl)
        out["strategy"] = (
            wl.spec.strategy.type
            if kind == "deployment" and wl.spec.strategy
            else wl.spec.update_strategy.type
            if wl.spec.update_strategy
            else None
        )
        out["selector"] = selector_string(wl.spec.selector)
        out["containers"] = [_container_detail(c, None) for c in wl.spec.template.spec.containers]
        out["conditions"] = [
            {
                "type": c.type,
                "status": c.status,
                "reason": c.reason,
                "message": (c.message or "")[:300],
                "updated": age(c.last_update_time),
            }
            for c in (wl.status.conditions or [])
        ]

        related = {name}
        if kind == "deployment":
            rs_items = kube.call(
                kube.apps.list_namespaced_replica_set, namespace, label_selector=out["selector"]
            ).items
            owned = [
                rs
                for rs in rs_items
                if any(
                    o.kind == "Deployment" and o.name == name
                    for o in rs.metadata.owner_references or []
                )
            ]

            def revision(rs) -> int:
                return int(
                    (rs.metadata.annotations or {}).get("deployment.kubernetes.io/revision", 0)
                )

            owned.sort(key=revision, reverse=True)
            out["revisions"] = [
                {
                    "revision": revision(rs),
                    "replicaset": rs.metadata.name,
                    "replicas": rs.status.replicas or 0,
                    "ready": rs.status.ready_replicas or 0,
                    "images": _images(rs.spec.template),
                    "created": iso(rs.metadata.creation_timestamp),
                    "age": age(rs.metadata.creation_timestamp),
                }
                for rs in owned[:6]
            ]
            related |= {rs.metadata.name for rs in owned}

        pods = workload_pods(kube, wl)
        out["pods"] = [pod_summary(p) for p in pods]
        related |= {p.metadata.name for p in pods}

        hpas = kube.call(
            kube.autoscaling.list_namespaced_horizontal_pod_autoscaler, namespace
        ).items
        target_kind = {"deployment": "Deployment", "statefulset": "StatefulSet"}.get(kind)
        out["autoscaler"] = next(
            (
                _hpa_summary(h)
                for h in hpas
                if h.spec.scale_target_ref.kind == target_kind
                and h.spec.scale_target_ref.name == name
            ),
            None,
        )
        out["events"] = fetch_events(
            kube, namespace, since_minutes=event_minutes, names=related, limit=60
        )
        return out

    @mcp.tool(tags={"kubernetes", "pods"}, annotations=READ_ONLY)
    def list_pods(
        namespace: Namespace = None,
        label_selector: Annotated[str | None, Field(description="e.g. app=checkout")] = None,
        node: Annotated[str | None, Field(description="Only pods scheduled on this node.")] = None,
        only_unhealthy: bool = False,
        limit: Annotated[int, Field(ge=1, le=1000)] = 200,
    ) -> dict:
        """Pods with phase, ready containers, restarts, the reason they are unhealthy
        (CrashLoopBackOff, ImagePullBackOff, OOMKilled, Evicted, Pending...), node and owner."""
        kw: dict[str, Any] = {}
        if label_selector:
            kw["label_selector"] = label_selector
        if node:
            kw["field_selector"] = f"spec.nodeName={node}"
        items = (
            kube.call(kube.core.list_namespaced_pod, namespace, **kw).items
            if namespace
            else kube.call(kube.core.list_pod_for_all_namespaces, **kw).items
        )
        rows = []
        for p in items:
            row = pod_summary(p)
            row["owner"] = pod_owner(p)
            rows.append(row)
        if only_unhealthy:
            rows = [r for r in rows if r["problem"]]
        rows.sort(key=lambda r: (not r["problem"], -r["restarts"]))
        return {"count": len(rows), "truncated": len(rows) > limit, "pods": rows[:limit]}

    @mcp.tool(tags={"kubernetes", "pods"}, annotations=READ_ONLY)
    def get_pod(
        name: str,
        namespace: str,
        event_minutes: Annotated[int, Field(ge=1, le=1440)] = 120,
    ) -> dict:
        """One pod in depth: each container's state, last termination (reason, exit code),
        restarts, resources and probes; pod conditions; scheduling; and the pod's events.

        Exit code 137 with OOMKilled means the memory limit was hit; use get_pod_logs with
        get_pod_logs to read what the crashed container printed.
        """
        pod = kube.call(kube.core.read_namespaced_pod, name, namespace)
        statuses = {cs.name: cs for cs in (pod.status.container_statuses or [])}
        init_statuses = {cs.name: cs for cs in (pod.status.init_container_statuses or [])}
        return {
            **pod_summary(pod),
            "owner": pod_owner(pod),
            "pod_ip": pod.status.pod_ip,
            "qos_class": pod.status.qos_class,
            "service_account": pod.spec.service_account_name,
            "started": iso(pod.status.start_time),
            "conditions": [
                {
                    "type": c.type,
                    "status": c.status,
                    "reason": c.reason,
                    "message": (c.message or "")[:300] or None,
                }
                for c in (pod.status.conditions or [])
            ],
            "init_containers": [
                _container_detail(c, init_statuses.get(c.name))
                for c in (pod.spec.init_containers or [])
            ],
            "containers": [_container_detail(c, statuses.get(c.name)) for c in pod.spec.containers],
            "events": fetch_events(
                kube,
                namespace,
                field_selector=f"involvedObject.name={name}",
                since_minutes=event_minutes,
                limit=50,
            ),
        }

    @mcp.tool(tags={"kubernetes", "workloads"}, annotations=READ_ONLY)
    def list_autoscalers(namespace: Namespace = None) -> list[dict]:
        """HorizontalPodAutoscalers: target, min/max, current vs desired replicas, each metric's
        current value against its target, and conditions such as ScalingLimited."""
        api = kube.autoscaling
        items = (
            kube.call(api.list_namespaced_horizontal_pod_autoscaler, namespace).items
            if namespace
            else kube.call(api.list_horizontal_pod_autoscaler_for_all_namespaces).items
        )
        return [_hpa_summary(h) for h in items]


def _metric_value(v) -> str | None:
    if v is None:
        return None
    if v.average_utilization is not None:
        return f"{v.average_utilization}%"
    return v.average_value or v.value


def _hpa_summary(h) -> dict[str, Any]:
    targets = {}
    for m in h.spec.metrics or []:
        src = m.resource or m.container_resource or m.pods or m.object or m.external
        if src is None:
            continue
        key = getattr(src, "name", None) or getattr(getattr(src, "metric", None), "name", m.type)
        targets[key] = _metric_value(src.target)
    current = {}
    for m in h.status.current_metrics or []:
        src = m.resource or m.container_resource or m.pods or m.object or m.external
        if src is None:
            continue
        key = getattr(src, "name", None) or getattr(getattr(src, "metric", None), "name", m.type)
        current[key] = _metric_value(src.current)
    return {
        "name": h.metadata.name,
        "namespace": h.metadata.namespace,
        "target": f"{h.spec.scale_target_ref.kind}/{h.spec.scale_target_ref.name}",
        "min_replicas": h.spec.min_replicas,
        "max_replicas": h.spec.max_replicas,
        "current_replicas": h.status.current_replicas,
        "desired_replicas": h.status.desired_replicas,
        "at_max": (h.status.current_replicas or 0) >= h.spec.max_replicas,
        "metrics": [
            {"metric": k, "current": current.get(k), "target": t} for k, t in targets.items()
        ],
        "conditions": [
            {
                "type": c.type,
                "status": c.status,
                "reason": c.reason,
                "message": (c.message or "")[:200],
            }
            for c in (h.status.conditions or [])
        ],
        "last_scale": iso(h.status.last_scale_time),
    }
