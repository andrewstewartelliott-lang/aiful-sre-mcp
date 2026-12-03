"""Turns Kubernetes API objects into compact summaries an agent can reason over."""

from __future__ import annotations

import re
from collections import Counter
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from kubernetes.utils import parse_quantity

from aiful_sre_mcp.kube import Kube

MiB = Decimal(1024**2)

# Terminal colour / cursor escape sequences: noise that costs tokens in log lines.
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def strip_ansi(text: str) -> str:
    return _ANSI.sub("", text)


# Waiting / terminated reasons that mean a container is broken, not just starting.
BAD_REASONS = {
    "CrashLoopBackOff",
    "ImagePullBackOff",
    "ErrImagePull",
    "InvalidImageName",
    "CreateContainerConfigError",
    "CreateContainerError",
    "RunContainerError",
    "OOMKilled",
    "Error",
    "ContainerStatusUnknown",
}


def age(ts: datetime | None) -> str | None:
    if ts is None:
        return None
    secs = int((datetime.now(UTC) - ts).total_seconds())
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if secs >= size:
            return f"{secs // size}{unit}"
    return f"{max(secs, 0)}s"


def iso(ts: datetime | None) -> str | None:
    return ts.isoformat() if ts else None


def cpu_cores(q: str | None) -> float | None:
    return round(float(parse_quantity(q)), 3) if q else None


def mem_mib(q: str | None) -> float | None:
    return round(float(parse_quantity(q) / MiB), 1) if q else None


def resources(spec) -> dict[str, Any]:
    r = spec.resources
    req = (r.requests or {}) if r else {}
    lim = (r.limits or {}) if r else {}
    return {
        "cpu_request": req.get("cpu"),
        "cpu_limit": lim.get("cpu"),
        "memory_request": req.get("memory"),
        "memory_limit": lim.get("memory"),
    }


# --- pods ---------------------------------------------------------------------


# Waiting reasons that are a normal part of a container starting.
STARTING_REASONS = {"ContainerCreating", "PodInitializing"}

# A pod not ready this long after creation, with no clearer reason, is reported as stuck.
STARTUP_GRACE_SECONDS = 300


def _container_problem(cs) -> str | None:
    st = cs.state
    if st and st.waiting and st.waiting.reason and st.waiting.reason not in STARTING_REASONS:
        return st.waiting.reason
    if st and st.terminated and st.terminated.reason in BAD_REASONS:
        return st.terminated.reason
    return None


def _condition(status, type_: str):
    return next((c for c in (status.conditions or []) if c.type == type_), None) if status else None


def pod_summary(pod) -> dict[str, Any]:
    """Compact pod state. `problem` is true only for pods that need attention: not for
    completed pods, nor pods still inside their first few minutes of normal startup."""
    meta, spec, status = pod.metadata, pod.spec, pod.status
    statuses = (status.container_statuses or []) if status else []
    init_statuses = (status.init_container_statuses or []) if status else []
    total = len(spec.containers) if spec and spec.containers else len(statuses)
    ready = sum(1 for cs in statuses if cs.ready)
    restarts = sum(cs.restart_count or 0 for cs in statuses)
    phase = status.phase if status else None

    reason = None
    for prefix, group in (("Init:", init_statuses), ("", statuses)):
        for cs in group:
            if problem := _container_problem(cs):
                reason = prefix + problem
                break
        if reason:
            break
    if not reason and status and status.reason:
        reason = status.reason  # Evicted, NodeLost, UnexpectedAdmissionError, ...
    if not reason and phase == "Pending":
        scheduled = _condition(status, "PodScheduled")
        if scheduled and scheduled.status == "False":
            reason = scheduled.reason or "Unschedulable"
    if meta.deletion_timestamp:
        reason = "Terminating"

    last_term, last_at = None, None
    for cs in statuses:
        t = cs.last_state.terminated if cs.last_state else None
        if t and (last_term is None or (t.finished_at and last_at and t.finished_at > last_at)):
            last_term, last_at = f"{cs.name}: {t.reason} (exit {t.exit_code})", t.finished_at

    healthy = phase == "Succeeded" or (phase == "Running" and ready == total and not reason)
    created = meta.creation_timestamp
    young = created is not None and (
        (datetime.now(UTC) - created).total_seconds() < STARTUP_GRACE_SECONDS
    )
    starting = not healthy and not reason and phase in ("Pending", "Running") and young
    if not healthy and not reason and not starting and phase in ("Pending", "Running"):
        reason = "NotReady" if phase == "Running" else "StuckPending"
    return {
        "name": meta.name,
        "namespace": meta.namespace,
        "phase": phase,
        "ready": f"{ready}/{total}",
        "restarts": restarts,
        "reason": reason,
        "last_termination": last_term,
        "node": spec.node_name if spec else None,
        "age": age(created),
        "healthy": healthy,
        "starting": starting,
        "problem": not healthy and not starting and phase != "Succeeded",
    }


def pod_owner(pod) -> str | None:
    refs = pod.metadata.owner_references or []
    return f"{refs[0].kind}/{refs[0].name}" if refs else None


# --- nodes ---------------------------------------------------------------------


def node_summary(node) -> dict[str, Any]:
    meta, spec, status = node.metadata, node.spec, node.status
    labels = meta.labels or {}
    conds = {c.type: c for c in (status.conditions or [])}
    ready_cond = conds.get("Ready")
    pressures = [
        t
        for t in ("MemoryPressure", "DiskPressure", "PIDPressure", "NetworkUnavailable")
        if t in conds and conds[t].status == "True"
    ]
    roles = sorted(
        k.split("/", 1)[1] for k in labels if k.startswith("node-role.kubernetes.io/")
    ) or ["worker"]
    alloc = status.allocatable or {}
    cap = status.capacity or {}
    return {
        "name": meta.name,
        "ready": bool(ready_cond and ready_cond.status == "True"),
        "ready_reason": None
        if not ready_cond or ready_cond.status == "True"
        else ready_cond.reason,
        "pressure": pressures,
        "unschedulable": bool(spec and spec.unschedulable),
        "roles": roles,
        "taints": [f"{t.key}={t.value or ''}:{t.effect}" for t in (spec.taints or [])]
        if spec
        else [],
        "kubelet_version": status.node_info.kubelet_version if status.node_info else None,
        "instance_type": labels.get("node.kubernetes.io/instance-type"),
        "zone": labels.get("topology.kubernetes.io/zone"),
        "cpu_allocatable_cores": cpu_cores(alloc.get("cpu")),
        "cpu_capacity_cores": cpu_cores(cap.get("cpu")),
        "memory_allocatable_mib": mem_mib(alloc.get("memory")),
        "pods_allocatable": alloc.get("pods"),
        "age": age(meta.creation_timestamp),
    }


# --- events --------------------------------------------------------------------


def event_time(ev) -> datetime | None:
    return (
        ev.last_timestamp
        or ev.event_time
        or (ev.series.last_observed_time if getattr(ev, "series", None) else None)
        or ev.first_timestamp
        or ev.metadata.creation_timestamp
    )


def event_summary(ev) -> dict[str, Any]:
    obj = ev.involved_object
    return {
        "time": iso(event_time(ev)),
        "age": age(event_time(ev)),
        "type": ev.type,
        "reason": ev.reason,
        "object": f"{obj.kind}/{obj.name}" if obj else None,
        "namespace": ev.metadata.namespace,
        "count": ev.count,
        "message": (ev.message or "").strip()[:500],
    }


def fetch_events(
    kube: Kube,
    namespace: str | None = None,
    field_selector: str | None = None,
    since_minutes: int | None = None,
    names: set[str] | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    """Events newest first, optionally limited to a time window and set of object names."""
    kw = {"field_selector": field_selector} if field_selector else {}
    if namespace:
        items = kube.call(kube.core.list_namespaced_event, namespace, **kw).items
    else:
        items = kube.call(kube.core.list_event_for_all_namespaces, **kw).items
    epoch = datetime.min.replace(tzinfo=UTC)
    now = datetime.now(UTC)
    out = []
    for ev in sorted(items, key=lambda e: event_time(e) or epoch, reverse=True):
        t = event_time(ev)
        if since_minutes and t and (now - t).total_seconds() > since_minutes * 60:
            continue
        if names is not None and (not ev.involved_object or ev.involved_object.name not in names):
            continue
        out.append(event_summary(ev))
        if len(out) >= limit:
            break
    return out


def count_reasons(events: list[dict[str, Any]], top: int = 10) -> list[dict[str, Any]]:
    c = Counter(e["reason"] for e in events)
    return [{"reason": r, "events": n} for r, n in c.most_common(top)]


def selector_string(selector) -> str:
    """A V1LabelSelector as the string form the list APIs accept."""
    if selector is None:
        return ""
    parts = [f"{k}={v}" for k, v in (selector.match_labels or {}).items()]
    for expr in selector.match_expressions or []:
        op = expr.operator
        if op == "In":
            parts.append(f"{expr.key} in ({','.join(expr.values or [])})")
        elif op == "NotIn":
            parts.append(f"{expr.key} notin ({','.join(expr.values or [])})")
        elif op == "Exists":
            parts.append(expr.key)
        elif op == "DoesNotExist":
            parts.append(f"!{expr.key}")
    return ",".join(parts)
