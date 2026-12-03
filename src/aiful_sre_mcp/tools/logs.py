"""Container logs from the Kubernetes API, for one pod or across a workload's pods."""

from __future__ import annotations

import re
from concurrent.futures import ThreadPoolExecutor
from typing import Annotated, Any

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import Field

from aiful_sre_mcp.config import Settings
from aiful_sre_mcp.kube import Kube
from aiful_sre_mcp.tools import READ_ONLY
from aiful_sre_mcp.tools._k8s import pod_summary, strip_ansi
from aiful_sre_mcp.tools.workloads import Kind, read_workload, workload_pods

_MAX_LINE_CHARS = 2000
_DEFAULT_CONTAINER = "kubectl.kubernetes.io/default-container"

Grep = Annotated[
    str | None,
    Field(description="Keep only lines matching this regex (case-insensitive), e.g. error|timeout"),
]
SinceMinutes = Annotated[int | None, Field(ge=1, le=10080, description="Only newer lines.")]
Previous = Annotated[
    bool,
    Field(
        description=(
            "Read the instance before the latest one. Rarely needed: while a container is "
            "crash-looping, the default (latest) logs already show the last crash. Use it when a "
            "container has restarted and is running again, to see why the old one died."
        )
    ),
]


def _clip(line: str) -> str:
    line = strip_ansi(line)
    return line if len(line) <= _MAX_LINE_CHARS else line[:_MAX_LINE_CHARS] + " …[truncated]"


def _compile(grep: str | None) -> re.Pattern | None:
    if not grep:
        return None
    try:
        return re.compile(grep, re.IGNORECASE)
    except re.error as exc:
        raise ToolError(f"invalid grep regex: {exc}") from exc


def _pick_container(pod, container: str | None) -> tuple[str, list[str]]:
    names = [c.name for c in pod.spec.containers]
    if container:
        init = [c.name for c in pod.spec.init_containers or []]
        if container not in names + init:
            raise ToolError(f"pod has no container {container!r}; containers: {', '.join(names)}")
        return container, names
    default = (pod.metadata.annotations or {}).get(_DEFAULT_CONTAINER)
    return (default if default in names else names[0]), names


_LOGS_GONE = "unable to retrieve container logs"


def _container_state(pod, container: str) -> str | None:
    statuses = [*(pod.status.container_statuses or []), *(pod.status.init_container_statuses or [])]
    cs = next((c for c in statuses if c.name == container), None)
    if not cs or not cs.state:
        return None
    if cs.state.running:
        return "running"
    if cs.state.terminated:
        return f"terminated: {cs.state.terminated.reason}"
    if cs.state.waiting:
        return f"waiting: {cs.state.waiting.reason}"
    return None


def register(mcp: FastMCP, kube: Kube, settings: Settings) -> None:
    max_lines = settings.log_max_lines

    def fetch(
        pod, container: str, tail: int, previous: bool, since: int | None, rx: re.Pattern | None
    ) -> dict[str, Any]:
        kw: dict[str, Any] = {
            "container": container,
            "tail_lines": min(tail, max_lines),
            "timestamps": True,
        }
        if previous:
            kw["previous"] = True
        if since:
            kw["since_seconds"] = since * 60

        def read(**extra) -> str | None:
            try:
                text = kube.call(
                    kube.core.read_namespaced_pod_log,
                    pod.metadata.name,
                    pod.metadata.namespace,
                    **{**kw, **extra},
                )
            except ToolError as exc:
                # 400: no previous instance, or the container hasn't started yet.
                if "400" in str(exc) or "previous terminated container" in str(exc):
                    return None
                raise
            # The kubelet answers 200 with this text when the runtime has discarded the logs.
            if text and text.startswith(_LOGS_GONE):
                return None
            return text or ""

        state = _container_state(pod, container)
        note = None
        text = read()
        if text is None and previous:
            kw.pop("previous", None)
            text = read()
            note = (
                "The previous instance's logs are no longer available, so these are the latest "
                "instance's logs. "
                + (
                    "The container is not running, so this is the run that just failed."
                    if state != "running"
                    else "The container is running again; this is the new instance."
                )
            )
        if text is None:
            return {
                "lines_read": 0,
                "lines": [],
                "container_state": state,
                "note": "no logs available yet (the container may not have started)",
            }
        lines = text.splitlines()
        total = len(lines)
        if rx:
            lines = [ln for ln in lines if rx.search(ln)]
        out: dict[str, Any] = {
            "lines_read": total,
            "lines": [_clip(ln) for ln in lines],
            "container_state": state,
        }
        if note:
            out["note"] = note
        return out

    @mcp.tool(tags={"kubernetes", "logs"}, annotations=READ_ONLY)
    def get_pod_logs(
        pod: str,
        namespace: str,
        container: Annotated[
            str | None, Field(description="Default: the pod's default container, else the first.")
        ] = None,
        tail_lines: Annotated[int, Field(ge=1, le=20_000)] = 300,
        previous: Previous = False,
        since_minutes: SinceMinutes = None,
        grep: Grep = None,
    ) -> dict:
        """Logs of one container in a pod, newest last, with timestamps.

        grep filters the fetched tail, so widen tail_lines when searching for something rare.
        """
        rx = _compile(grep)
        p = kube.call(kube.core.read_namespaced_pod, pod, namespace)
        chosen, names = _pick_container(p, container)
        result = fetch(p, chosen, tail_lines, previous, since_minutes, rx)
        return {
            "pod": pod,
            "namespace": namespace,
            "container": chosen,
            "other_containers": [n for n in names if n != chosen],
            "previous": previous,
            **result,
        }

    @mcp.tool(tags={"kubernetes", "logs"}, annotations=READ_ONLY)
    def get_workload_logs(
        name: str,
        namespace: str,
        kind: Kind = "deployment",
        container: str | None = None,
        tail_lines_per_pod: Annotated[int, Field(ge=1, le=5000)] = 100,
        max_pods: Annotated[int, Field(ge=1, le=20)] = 5,
        previous: Previous = False,
        since_minutes: SinceMinutes = None,
        grep: Grep = None,
    ) -> dict:
        """Logs from the pods of a Deployment, StatefulSet or DaemonSet, unhealthy pods first.

        Useful to see whether an error is on every replica or only some. For history beyond a
        pod's lifetime, or a search across many pods, use loki_query if Loki is configured.
        """
        rx = _compile(grep)
        wl = read_workload(kube, kind, name, namespace)
        pods = workload_pods(kube, wl)
        if not pods:
            return {"workload": f"{kind}/{name}", "pods": [], "note": "no pods match the selector"}
        ranked = sorted(pods, key=lambda p: (not pod_summary(p)["problem"], p.metadata.name))
        chosen = ranked[:max_pods]

        def one(p) -> dict[str, Any]:
            summary = pod_summary(p)
            entry: dict[str, Any] = {
                "pod": p.metadata.name,
                "healthy": summary["healthy"],
                "reason": summary["reason"],
                "restarts": summary["restarts"],
            }
            try:
                c, _ = _pick_container(p, container)
                entry["container"] = c
                entry.update(fetch(p, c, tail_lines_per_pod, previous, since_minutes, rx))
            except ToolError as exc:
                entry["error"] = str(exc)
            return entry

        with ThreadPoolExecutor(max_workers=min(5, len(chosen))) as pool:
            results = list(pool.map(one, chosen))
        return {
            "workload": f"{kind}/{name}",
            "namespace": namespace,
            "pods_total": len(pods),
            "pods_shown": len(results),
            "pods": results,
        }
