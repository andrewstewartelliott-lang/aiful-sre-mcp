"""Reusable prompts that steer an agent through common Kubernetes SRE workflows."""

from __future__ import annotations

from typing import Annotated

from fastmcp import FastMCP
from pydantic import Field

from aiful_sre_mcp.config import Settings


def register(mcp: FastMCP, settings: Settings) -> None:
    sources = ["Kubernetes API (events, pods, workloads, nodes, pod logs, metrics-server)"]
    if settings.prometheus_enabled:
        sources.append("Prometheus (alerts, workload and node metric packs, PromQL)")
    if settings.loki_enabled:
        sources.append("Loki (LogQL across all pods, including deleted ones)")
    if settings.grafana_enabled:
        sources.append("Grafana (dashboards and their queries, Grafana alerts, deploy annotations)")
    available = "\n".join(f"- {s}" for s in sources)

    @mcp.prompt(tags={"incident"})
    def incident_triage(
        symptom: Annotated[str, Field(description="What is wrong, e.g. '5xx spike on checkout'.")],
        namespace: Annotated[str | None, Field(description="Affected namespace, if known.")] = None,
        workload: Annotated[str | None, Field(description="Affected deployment, if known.")] = None,
    ) -> str:
        """Structured first 15 minutes of an incident in a Kubernetes cluster."""
        scope = ""
        if namespace:
            scope += f"\nNamespace: {namespace}"
        if workload:
            scope += f"\nWorkload: {workload}"
        return f"""You are the on-call SRE triaging an incident in a Kubernetes cluster.
Symptom: {symptom}{scope}

Data sources available:
{available}

All tools are read-only. Gather evidence before concluding; never present a guess as a finding.
If you recommend a change (rollback, scale, cordon), say what it is and its risk; do not run it.

1. Blast radius: cluster_overview, then firing alerts (prometheus_alerts / grafana_alerts).
   One workload, one namespace, one node, or everything?
2. The workload: get_workload (pods, rollout revisions, HPA, events). A new revision near the
   start time is the prime suspect.
3. Pods: for unhealthy pods, get_pod, then get_pod_logs (for a crash loop the latest logs
   are the last crash; previous=true only for a container that is running again).
   Compare a healthy and an unhealthy replica with get_workload_logs.
4. Resources: prometheus_workload_metrics (CPU throttling, memory vs limit, restarts, OOM)
   or top_pods. Nodes: list_nodes(only_unhealthy=true), get_node, prometheus_node_metrics.
5. Changes: rollout revisions, grafana_annotations for deploy markers, list_events.
6. Runbook: search_runbooks for the symptom or alert name and follow any match.
7. Urgency: calculate_burn_rate with the observed error rate if there is an SLO.

Finish with:
- **Status**: one line for the incident channel
- **Severity** and why
- **Most likely cause**, with the evidence (cite tool output)
- **Recommended mitigation**, safest first
- **Open questions** / what to check next
"""

    @mcp.prompt(tags={"kubernetes"})
    def workload_health_check(
        name: str,
        namespace: str,
        kind: Annotated[
            str, Field(description="deployment, statefulset or daemonset")
        ] = "deployment",
    ) -> str:
        """Check one workload end to end and report anything wrong or at risk."""
        return f"""Assess the health of {kind} {namespace}/{name}.

1. get_workload: replicas, rollout state, conditions, pods, HPA, events.
2. If Prometheus is available, prometheus_workload_metrics over 24h (lookback_minutes=1440):
   look for CPU throttling > 25%, memory working set > 80% of limit, restarts, OOM kills.
   Otherwise use top_pods with the workload's label selector.
3. get_workload_logs with grep="error|exception|fatal|panic" to sample errors across replicas.
4. Check the HPA: is it pinned at max replicas?

Report: healthy / at risk / broken, the evidence, and concrete fixes (e.g. "raise memory limit
from 512Mi to 768Mi: p95 working set is 480Mi").
"""

    @mcp.prompt(tags={"kubernetes"})
    def node_investigation(node: str) -> str:
        """Investigate a NotReady or struggling node."""
        return f"""Investigate node {node}.

1. get_node: conditions (Ready, MemoryPressure, DiskPressure, PIDPressure), allocated
   requests, pods, events.
2. prometheus_node_metrics for the node over 6h (lookback_minutes=360), or top_nodes.
3. list_pods with node={node} and only_unhealthy=true: evictions, pending, crash loops.
4. list_events with object_kind=Node and object_name={node}.

Report what is wrong, since when, which workloads are affected, and whether to cordon and
drain (say so as a recommendation; do not do it).
"""

    @mcp.prompt(tags={"incident"})
    def postmortem_draft(
        incident_summary: Annotated[str, Field(description="Notes, timeline or chat log.")],
    ) -> str:
        """Turn incident notes into a blameless postmortem draft."""
        return f"""Write a blameless postmortem from these notes. Describe systems and decisions,
never blame individuals. Mark anything the notes do not establish as [TBD].

Notes:
{incident_summary}

Sections:
1. Summary (3 sentences: what happened, impact, resolution)
2. Impact (users affected, duration, SLO and error budget consumed; use calculate_error_budget)
3. Timeline (UTC, detection → mitigation → resolution)
4. Root cause and contributing factors
5. Detection: how we found out, and how we could have found out sooner
6. What went well / what went poorly / where we got lucky
7. Action items (table: action, type prevent|detect|mitigate, owner [TBD], priority)
"""
