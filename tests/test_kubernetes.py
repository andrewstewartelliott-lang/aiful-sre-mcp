from __future__ import annotations

import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from kubernetes.client.exceptions import ApiException

from aiful_sre_mcp.config import Settings
from aiful_sre_mcp.kube import Kube
from aiful_sre_mcp.server import create_server


async def call(client, name, args=None):
    return (await client.call_tool(name, args or {})).data


async def test_only_kubernetes_core_tools_without_integrations(client):
    names = {t.name for t in await client.list_tools()}
    assert {"cluster_overview", "get_workload", "get_pod_logs", "top_pods", "server_info"} <= names
    assert not any(n.startswith(("prometheus_", "loki_", "grafana_")) for n in names)
    # Nothing that inspects the machine the server runs on.
    assert not names & {"system_health", "top_processes", "tail_log", "check_tcp_port"}
    for tool in await client.list_tools():
        assert tool.annotations and tool.annotations.read_only_hint, tool.name


async def test_cluster_overview(client):
    r = await call(client, "cluster_overview")
    assert r["kubernetes_version"] == "v1.35.1"
    assert r["nodes"]["total"] == 2 and r["nodes"]["ready"] == 1
    assert r["nodes"]["not_ready"] == [{"name": "node-b", "reason": "NodeStatusUnknown"}]
    assert r["nodes"]["under_pressure"] == [{"name": "node-b", "pressure": ["DiskPressure"]}]
    assert r["pods"]["unhealthy_count"] == 1
    bad = r["pods"]["unhealthy"][0]
    assert bad["reason"] == "CrashLoopBackOff"
    assert bad["last_termination"] == "app: OOMKilled (exit 137)"
    # The 10-hour-old event is outside the one-hour window.
    assert r["warning_events_last_hour"]["count"] == 2


async def test_get_node_allocation_and_events(client):
    r = await call(client, "get_node", {"name": "node-a"})
    # Two pods x 250m CPU / 256Mi requested, on 4 cores / 16Gi allocatable.
    assert r["allocated"]["cpu_requests_cores"] == 0.5
    assert r["allocated"]["cpu_requests_percent"] == 12.5
    assert r["allocated"]["memory_requests_percent"] == 3.1
    assert r["zone"] == "eu-west-1a"


async def test_list_workloads_flags_unhealthy(client):
    r = await call(client, "list_workloads", {"only_unhealthy": True})
    assert r["count"] == 1
    d = r["workloads"][0]
    assert (d["name"], d["desired"], d["ready"], d["healthy"]) == ("checkout", 2, 1, False)
    assert d["problems"][0]["reason"] == "MinimumReplicasUnavailable"


async def test_get_workload_revisions_pods_events(client, kube):
    r = await call(client, "get_workload", {"name": "checkout", "namespace": "shop"})
    assert [x["revision"] for x in r["revisions"]] == [3, 2]
    assert r["revisions"][0]["images"] == ["shop/checkout:1.4.2"]
    assert r["selector"] == "app=checkout"
    assert {p["name"] for p in r["pods"]} == {
        "checkout-7d9f8b6c5d-abcde",
        "checkout-7d9f8b6c5d-fghij",
    }
    # Only events about this workload's pods / replicasets, not the node event.
    assert [e["reason"] for e in r["events"]] == ["BackOff"]
    kube.core_api.list_namespaced_pod.assert_called_with(
        "shop", label_selector="app=checkout", _request_timeout=30.0
    )


async def test_list_pods_unhealthy_first(client):
    r = await call(client, "list_pods", {"namespace": "shop"})
    assert r["pods"][0]["reason"] == "CrashLoopBackOff"
    assert r["pods"][0]["owner"] == "ReplicaSet/checkout-7d9f8b6c5d"


async def test_get_pod_detail(client):
    r = await call(client, "get_pod", {"name": "checkout-7d9f8b6c5d-fghij", "namespace": "shop"})
    c = r["containers"][0]
    assert c["state"] == "waiting: CrashLoopBackOff"
    assert c["last_termination"]["exit_code"] == 137
    assert c["memory_limit"] == "512Mi"


async def test_pod_logs_grep_and_previous(client, kube):
    r = await call(
        client,
        "get_pod_logs",
        {
            "pod": "checkout-7d9f8b6c5d-fghij",
            "namespace": "shop",
            "previous": True,
            "grep": "error|fatal",
        },
    )
    assert r["container"] == "app"
    assert r["lines_read"] == 3 and len(r["lines"]) == 2
    kw = kube.core_api.read_namespaced_pod_log.call_args.kwargs
    assert kw["previous"] is True and kw["timestamps"] is True


async def test_workload_logs_unhealthy_pod_first(client):
    r = await call(
        client, "get_workload_logs", {"name": "checkout", "namespace": "shop", "max_pods": 1}
    )
    assert r["pods_total"] == 2
    assert r["pods"][0]["pod"] == "checkout-7d9f8b6c5d-fghij"


async def test_top_pods_memory_vs_limit(client):
    r = await call(client, "top_pods", {"namespace": "shop", "sort_by": "memory_vs_limit"})
    assert r[0]["pod"] == "checkout-7d9f8b6c5d-fghij"
    assert r[0]["memory_vs_limit_percent"] == pytest.approx(97.7)


async def test_top_nodes(client):
    r = await call(client, "top_nodes")
    assert r[0] == {
        "name": "node-a",
        "ready": True,
        "cpu_cores": 2.0,
        "cpu_percent": 50.0,
        "memory_mib": 8192.0,
        "memory_percent": 50.0,
    }


async def test_events_filter(client, kube):
    await call(
        client, "list_events", {"namespace": "shop", "object_kind": "Pod", "reason": "BackOff"}
    )
    kube.core_api.list_namespaced_event.assert_called_with(
        "shop",
        field_selector="type=Warning,involvedObject.kind=Pod,reason=BackOff",
        _request_timeout=30.0,
    )


async def test_rbac_error_is_explained(client, kube):
    kube.core_api.list_node.side_effect = ApiException(status=403, reason="Forbidden")
    with pytest.raises(ToolError, match="RBAC"):
        await call(client, "list_nodes")


async def test_unreachable_cluster_gives_clean_error(tmp_path):
    cfg = tmp_path / "kubeconfig"
    cfg.write_text(
        "apiVersion: v1\nkind: Config\ncurrent-context: dead\n"
        "clusters: [{name: dead, cluster: {server: 'https://127.0.0.1:1'}}]\n"
        "users: [{name: u, user: {token: t}}]\n"
        "contexts: [{name: dead, context: {cluster: dead, user: u}}]\n"
    )
    s = Settings(_env_file=None, kubeconfig=str(cfg), kube_request_timeout_seconds=2)
    async with Client(create_server(s, Kube(s))) as c:
        with pytest.raises(ToolError, match="cannot reach the Kubernetes API"):
            await c.call_tool("list_nodes", {})
        info = (await c.call_tool("server_info", {})).data
        assert info["kubernetes"]["connected"] is False


async def test_missing_kubeconfig_gives_clean_error(tmp_path):
    s = Settings(_env_file=None, kubeconfig=str(tmp_path / "nope"), kube_in_cluster=False)
    async with Client(create_server(s, Kube(s))) as c:
        with pytest.raises(ToolError, match="could not load Kubernetes credentials"):
            await c.call_tool("list_nodes", {})


# --- pod classification ---------------------------------------------------------


def _pending_pod(minutes_ago, waiting=None, scheduled=True):
    from kubernetes import client as k

    from tests.conftest import container, meta

    statuses = None
    if waiting:
        statuses = [
            k.V1ContainerStatus(
                name="app",
                ready=False,
                restart_count=0,
                image="i",
                image_id="",
                state=k.V1ContainerState(waiting=k.V1ContainerStateWaiting(reason=waiting)),
            )
        ]
    cond = k.V1PodCondition(
        type="PodScheduled",
        status="True" if scheduled else "False",
        reason=None if scheduled else "Unschedulable",
    )
    return k.V1Pod(
        metadata=meta("p", minutes_ago=minutes_ago),
        spec=k.V1PodSpec(containers=[container()]),
        status=k.V1PodStatus(phase="Pending", container_statuses=statuses, conditions=[cond]),
    )


def test_young_initializing_pod_is_starting_not_a_problem():
    from aiful_sre_mcp.tools._k8s import pod_summary

    s = pod_summary(_pending_pod(1, waiting="PodInitializing"))
    assert (s["starting"], s["problem"], s["reason"]) == (True, False, None)


def test_old_pending_pod_is_stuck():
    from aiful_sre_mcp.tools._k8s import pod_summary

    s = pod_summary(_pending_pod(30, waiting="PodInitializing"))
    assert (s["starting"], s["problem"], s["reason"]) == (False, True, "StuckPending")


def test_unschedulable_pod_reported_immediately():
    from aiful_sre_mcp.tools._k8s import pod_summary

    s = pod_summary(_pending_pod(1, scheduled=False))
    assert (s["problem"], s["reason"]) == (True, "Unschedulable")


def test_image_pull_failure_is_a_problem_even_when_young():
    from aiful_sre_mcp.tools._k8s import pod_summary

    s = pod_summary(_pending_pod(1, waiting="ImagePullBackOff"))
    assert (s["problem"], s["reason"]) == (True, "ImagePullBackOff")


def test_strip_ansi():
    from aiful_sre_mcp.tools._k8s import strip_ansi

    raw = "\x1b[90m2026-12-03T05:13:43Z\x1b[0m \x1b[34mTRC\x1b[0m \x1b[1mflag.go:339\x1b[0m"
    assert strip_ansi(raw) == "2026-12-03T05:13:43Z TRC flag.go:339"


async def test_previous_logs_gone_falls_back_to_latest(client, kube):
    """Real kubelet behaviour: 200 with a message body when the runtime discarded the logs."""

    def logs(name, ns, previous=False, **_):
        if previous:
            return "unable to retrieve container logs for containerd://36c8adeb"
        return "2026-12-03T05:17:47Z ERROR: cannot connect to db at db:5432\n"

    kube.core_api.read_namespaced_pod_log.side_effect = logs
    r = await call(
        client,
        "get_pod_logs",
        {
            "pod": "checkout-7d9f8b6c5d-fghij",
            "namespace": "shop",
            "previous": True,
            "grep": "error",
        },
    )
    assert r["lines"] == ["2026-12-03T05:17:47Z ERROR: cannot connect to db at db:5432"]
    assert "no longer available" in r["note"] and "just failed" in r["note"]
    assert r["container_state"] == "waiting: CrashLoopBackOff"
