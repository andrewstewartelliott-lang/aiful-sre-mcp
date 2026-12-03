"""Prometheus, Loki and Grafana tools, the ways of reaching them, and the other tools."""

from __future__ import annotations

from unittest.mock import MagicMock

import httpx
import pytest
import respx
from fastmcp import Client
from fastmcp.exceptions import ToolError

from aiful_sre_mcp.config import ServiceRef, Settings
from aiful_sre_mcp.server import create_server
from aiful_sre_mcp.tools.prometheus import node_queries, workload_queries

PROM = "http://prometheus.monitoring.svc:9090"
LOKI = "http://loki.monitoring.svc:3100"
GRAFANA = "http://grafana.monitoring.svc"
ERROR_RATE = 'sum(rate(http_requests_total{code=~"5.."}[5m]))'


def vector(*pairs):
    return {
        "status": "success",
        "data": {
            "resultType": "vector",
            "result": [{"metric": m, "value": [1, v]} for m, v in pairs],
        },
    }


def matrix(values):
    return {
        "status": "success",
        "data": {
            "resultType": "matrix",
            "result": [{"metric": {}, "values": [[i, str(v)] for i, v in enumerate(values)]}],
        },
    }


@pytest.fixture
async def obs_client(kube):
    s = Settings(
        _env_file=None,
        prometheus_url=PROM,
        loki_url=LOKI,
        loki_tenant="team-a",
        grafana_url=GRAFANA,
        grafana_token="glsa_x",
    )
    async with Client(create_server(s, kube)) as c:
        yield c


async def call(client, name, args=None):
    return (await client.call_tool(name, args or {})).data


# --- Prometheus ----------------------------------------------------------------


@respx.mock
async def test_prometheus_query(obs_client):
    respx.get(f"{PROM}/api/v1/query").mock(
        return_value=httpx.Response(200, json=vector(({"job": "api"}, "0.0123")))
    )
    r = await call(obs_client, "prometheus_query", {"promql": "up"})
    assert r["series"][0] == {"labels": {"job": "api"}, "value": 0.0123}


@respx.mock
async def test_prometheus_error_is_surfaced(obs_client):
    respx.get(f"{PROM}/api/v1/query").mock(
        return_value=httpx.Response(
            400, json={"status": "error", "errorType": "bad_data", "error": "parse error"}
        )
    )
    with pytest.raises(ToolError, match="parse error"):
        await call(obs_client, "prometheus_query", {"promql": "up{"})


@respx.mock
async def test_workload_metrics_pack(obs_client):
    route = respx.get(f"{PROM}/api/v1/query_range").mock(
        return_value=httpx.Response(200, json=matrix([0.2, 0.4, 0.9]))
    )
    r = await call(
        obs_client, "prometheus_workload_metrics", {"name": "checkout", "namespace": "shop"}
    )
    m = r["metrics"]
    assert m["cpu_cores"]["series"][0]["max"] == 0.9
    assert "unavailable_replicas" in m
    assert route.call_count == len(m)
    assert 'pod=~"checkout-[a-z0-9]+-[a-z0-9]{5}"' in m["cpu_cores"]["query"]


async def test_workload_metrics_rejects_injection(obs_client):
    with pytest.raises(ToolError, match="invalid name"):
        await call(
            obs_client, "prometheus_workload_metrics", {"name": 'x"}) or up{', "namespace": "shop"}
        )


def test_promql_shapes():
    q = workload_queries("shop", "statefulset", "redis")
    assert 'pod=~"redis-[0-9]+"' in q["memory_working_set_mib"]
    assert "unavailable_replicas" not in q
    n = node_queries("node-a")
    assert 'node_uname_info{nodename="node-a"}' in n["cpu_percent"]
    assert 'kube_pod_info{node="node-a"}' in n["pods"]
    assert "pods" not in node_queries(None)


# --- Loki ----------------------------------------------------------------------


@respx.mock
async def test_loki_query_streams(obs_client):
    route = respx.get(f"{LOKI}/loki/api/v1/query_range").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "resultType": "streams",
                    "result": [
                        {
                            "stream": {"namespace": "shop", "pod": "checkout-1", "filename": "/x"},
                            "values": [
                                ["1764669600000000000", "ERROR timeout"],
                                ["1764669601000000000", "ERROR again"],
                            ],
                        },
                    ],
                },
            },
        )
    )
    r = await call(obs_client, "loki_query", {"logql": '{namespace="shop"} |= "ERROR"'})
    assert r["returned"] == 2
    assert r["lines"][0]["line"] == "ERROR again"  # newest first
    assert r["lines"][0]["labels"] == {"namespace": "shop", "pod": "checkout-1"}
    assert route.calls[0].request.headers["X-Scope-OrgID"] == "team-a"


# --- Grafana -------------------------------------------------------------------


@respx.mock
async def test_grafana_dashboard_queries(obs_client):
    route = respx.get(f"{GRAFANA}/api/dashboards/uid/abc").mock(
        return_value=httpx.Response(
            200,
            json={
                "meta": {"folderTitle": "Shop"},
                "dashboard": {
                    "title": "Checkout",
                    "templating": {
                        "list": [
                            {"name": "ns", "type": "query", "query": "label_values(namespace)"}
                        ]
                    },
                    "panels": [
                        {
                            "type": "row",
                            "title": "Golden signals",
                            "panels": [
                                {
                                    "id": 2,
                                    "title": "Error rate",
                                    "type": "timeseries",
                                    "datasource": {"uid": "prom"},
                                    "targets": [
                                        {
                                            "refId": "A",
                                            "expr": ERROR_RATE,
                                        }
                                    ],
                                },
                            ],
                        },
                    ],
                },
            },
        )
    )
    r = await call(obs_client, "grafana_get_dashboard", {"uid": "abc"})
    assert r["panels"][0]["row"] == "Golden signals"
    assert r["panels"][0]["queries"][0]["query"].startswith("sum(rate(http_requests_total")
    assert r["variables"][0]["query"] == "label_values(namespace)"
    assert route.calls[0].request.headers["Authorization"] == "Bearer glsa_x"


@respx.mock
async def test_grafana_alerts(obs_client):
    respx.get(f"{GRAFANA}/api/alertmanager/grafana/api/v2/alerts").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "labels": {"alertname": "HighLatency", "severity": "page"},
                    "annotations": {"summary": "p99 > 1s"},
                    "status": {"state": "active"},
                    "startsAt": "t",
                },
                {
                    "labels": {"alertname": "Quiet"},
                    "annotations": {},
                    "status": {"state": "suppressed"},
                },
            ],
        )
    )
    r = await call(obs_client, "grafana_alerts")
    assert r["count"] == 1 and r["alerts"][0]["name"] == "HighLatency"


# --- Ways of reaching Prometheus / Loki ------------------------------------------


async def test_prometheus_via_kubernetes_service_proxy(kube):
    s = Settings(_env_file=None, prometheus_service="monitoring/prometheus-operated:9090")
    kube.proxy_get = MagicMock(return_value=(200, b'{"status":"success","data":{"alerts":[]}}'))
    async with Client(create_server(s, kube)) as c:
        r = await call(c, "prometheus_alerts")
    assert r == {"count": 0, "by_alertname": {}, "alerts": []}
    args = kube.proxy_get.call_args.args
    assert args[:3] == ("monitoring", "prometheus-operated:9090", "api/v1/alerts")


@respx.mock
async def test_loki_via_grafana_datasource_proxy(kube):
    s = Settings(
        _env_file=None, grafana_url=GRAFANA, grafana_token="t", loki_grafana_datasource_uid="loki1"
    )
    route = respx.get(f"{GRAFANA}/api/datasources/proxy/uid/loki1/loki/api/v1/labels").mock(
        return_value=httpx.Response(200, json={"status": "success", "data": ["namespace", "pod"]})
    )
    async with Client(create_server(s, kube)) as c:
        r = await call(c, "loki_labels")
    assert r == {"labels": ["namespace", "pod"]}
    assert route.called


def test_service_ref_parsing():
    assert ServiceRef.parse("monitoring/prometheus-operated:9090") == ServiceRef(
        "monitoring", "prometheus-operated:9090"
    )
    assert ServiceRef.parse("monitoring/https:grafana:3000").service == "https:grafana:3000"
    with pytest.raises(ValueError):
        ServiceRef.parse("monitoring/../../secrets")
    with pytest.raises(ValueError):
        Settings(_env_file=None, prometheus_service="not a service")


def test_real_service_proxy_request_shape(settings):
    """The proxy URL the Kubernetes client actually builds, with query params encoded."""
    from kubernetes import client

    from aiful_sre_mcp.kube import Kube

    cfg = client.Configuration()
    cfg.host = "https://k8s.example:6443"
    kube = Kube(settings)
    kube._api_client = client.ApiClient(cfg)
    captured = {}

    def fake_call_api(method, url, headers, body, post, _request_timeout=None):
        captured.update(method=method, url=url)
        resp = MagicMock(status=200, data=b"{}")
        return resp

    kube._api_client.call_api = fake_call_api
    kube.proxy_get(
        "monitoring", "prometheus-operated:9090", "api/v1/query", {"query": 'up{job="a"}'}
    )
    assert captured["url"] == (
        "https://k8s.example:6443/api/v1/namespaces/monitoring/services/"
        "prometheus-operated:9090/proxy/api/v1/query?query=up%7Bjob%3D%22a%22%7D"
    )


# --- SLO, runbooks, prompts ---------------------------------------------------------


async def test_burn_rate(client):
    r = await call(
        client, "calculate_burn_rate", {"slo_target_percent": 99.9, "error_rate_percent": 1.5}
    )
    assert r["burn_rate"] == pytest.approx(15.0)
    assert r["severity"] == "page_fast"


async def test_error_budget(client):
    r = await call(
        client,
        "calculate_error_budget",
        {"slo_target_percent": 99.9, "total_events": 1_000_000, "bad_events": 800},
    )
    assert r["budget_consumed_percent"] == 80 and r["status"] == "at_risk"


async def test_runbooks(client):
    r = await call(client, "search_runbooks", {"query": "CrashLoopBackOff"})
    assert r["results"][0]["name"] == "pod-crashloop"
    text = await call(client, "get_runbook", {"name": "node-not-ready"})
    assert text.startswith("# Node NotReady")
    res = await client.read_resource("runbook://index")
    assert "node-not-ready" in res[0].text


async def test_prompts(client):
    p = await client.get_prompt("incident_triage", {"symptom": "5xx spike", "namespace": "shop"})
    assert "cluster_overview" in p.messages[0].content.text
    assert "Namespace: shop" in p.messages[0].content.text
    names = {p.name for p in await client.list_prompts()}
    assert {"workload_health_check", "node_investigation", "postmortem_draft"} <= names
