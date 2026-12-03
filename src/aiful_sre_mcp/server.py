"""Builds the FastMCP server from settings."""

from __future__ import annotations

import hmac

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from aiful_sre_mcp import __version__, prompts, runbooks
from aiful_sre_mcp.backends import grafana_backend, loki_backend, prometheus_backend
from aiful_sre_mcp.config import Settings, get_settings
from aiful_sre_mcp.kube import Kube
from aiful_sre_mcp.tools import (
    READ_ONLY,
    cluster,
    grafana,
    logs,
    loki,
    metrics,
    prometheus,
    slo,
    workloads,
)

INSTRUCTIONS = """\
Read-only SRE tools for Kubernetes clusters and the Prometheus, Loki and Grafana running in them.

Start with cluster_overview (or server_info to see which integrations are enabled), then narrow:
- Cluster & nodes: cluster_overview, list_nodes, get_node, list_namespaces, list_events
- Workloads: list_workloads, get_workload, list_pods, get_pod, list_autoscalers
- Logs: get_pod_logs (a crash-looping container's latest logs show its last crash),
  get_workload_logs, loki_query
- Live usage: top_nodes, top_pods (metrics-server)
- Trends: prometheus_workload_metrics, prometheus_node_metrics, prometheus_query(_range)
- Alerts: prometheus_alerts, grafana_alerts; changes: grafana_annotations, rollout revisions
- Dashboards: grafana_search_dashboards, grafana_get_dashboard (reuse the team's queries)
- SLOs: calculate_error_budget, calculate_burn_rate; runbooks: search_runbooks, get_runbook

Gather evidence before concluding and cite tool output. Nothing here changes the cluster;
present rollbacks, scaling or cordoning as recommendations for a human.
"""


def _auth(settings: Settings):
    """Bearer-token auth for the HTTP transport. stdio needs none."""
    if settings.http_auth_jwks_uri:
        from fastmcp.server.auth.providers.jwt import JWTVerifier

        return JWTVerifier(
            jwks_uri=settings.http_auth_jwks_uri,
            issuer=settings.http_auth_issuer,
            audience=settings.http_auth_audience,
        )
    if settings.http_auth_token:
        from fastmcp.server.auth.providers.debug import DebugTokenVerifier

        secret = settings.http_auth_token.get_secret_value()
        return DebugTokenVerifier(
            validate=lambda token: hmac.compare_digest(token.encode(), secret.encode()),
            client_id="shared-token",
        )
    return None


def create_server(
    settings: Settings | None = None,
    kube: Kube | None = None,
    with_auth: bool = False,
) -> FastMCP:
    settings = settings or get_settings()
    kube = kube or Kube(settings)
    mcp = FastMCP(
        name="aiful-sre",
        instructions=INSTRUCTIONS,
        version=__version__,
        auth=_auth(settings) if with_auth else None,
    )

    cluster.register(mcp, kube)
    workloads.register(mcp, kube)
    logs.register(mcp, kube, settings)
    metrics.register(mcp, kube)
    slo.register(mcp)
    runbooks.register(mcp, settings)
    prompts.register(mcp, settings)

    if settings.prometheus_enabled:
        prometheus.register(mcp, prometheus_backend(settings, kube))
    if settings.loki_enabled:
        loki.register(mcp, loki_backend(settings, kube))
    if settings.grafana_enabled:
        grafana.register(mcp, grafana_backend(settings))

    def _describe(enabled: bool, *pairs: tuple[str, object]) -> dict:
        via = next((f"{k}: {v}" for k, v in pairs if v), None)
        return {"enabled": enabled, "via": via}

    @mcp.tool(tags={"meta"}, annotations=READ_ONLY)
    def server_info() -> dict:
        """Version, which cluster this server talks to, and which integrations are enabled."""
        k8s: dict = {}
        try:
            k8s["version"] = kube.call(kube.version.get_code).git_version
            k8s["connected"] = True
        except ToolError as exc:
            k8s["connected"] = False
            k8s["error"] = str(exc)
        k8s["credentials"] = kube.source
        s = settings
        return {
            "name": "aiful-sre",
            "version": __version__,
            "kubernetes": k8s,
            "prometheus": _describe(
                s.prometheus_enabled,
                ("url", s.prometheus_url),
                ("service proxy", s.prometheus_service),
                ("grafana datasource", s.prometheus_grafana_datasource_uid),
            ),
            "loki": _describe(
                s.loki_enabled,
                ("url", s.loki_url),
                ("service proxy", s.loki_service),
                ("grafana datasource", s.loki_grafana_datasource_uid),
            ),
            "grafana": _describe(s.grafana_enabled, ("url", s.grafana_url)),
            "runbook_dir": str(s.runbook_dir),
        }

    return mcp
