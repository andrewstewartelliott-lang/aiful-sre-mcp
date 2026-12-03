# High HTTP error rate (5xx)

**Alert examples:** `HighErrorRate`, `SLOBurnRateFast`, `5xxRatioHigh`, `KubeDeploymentReplicasMismatch`.

## Confirm and size it
1. `prometheus_alerts` / `grafana_alerts`: what is firing and since when.
2. `grafana_search_dashboards` for the service, then `grafana_get_dashboard` to reuse the team's error-rate query with `prometheus_query_range`.
3. `calculate_burn_rate` with the error rate: is it page-worthy?

## Narrow it down
- **Recent change?** `get_workload`: newest revision and when it rolled out. `grafana_annotations` with `tags=["deploy"]`.
- **Some replicas or all?** Break the error query down `by (pod)`. `get_workload_logs` with `grep="error|exception|5\d\d"`: are errors on every pod?
- **Resource starvation?** `prometheus_workload_metrics`: CPU throttling above ~25%, memory near limit, restarts.
- **Not enough replicas?** `list_autoscalers`: an HPA pinned at `max_replicas`.
- **A bad node?** If failing pods share a node, `get_node` and `prometheus_node_metrics`.
- **Downstream?** `loki_query` across namespaces for `timeout|connection refused` to find the dependency.

## Mitigate (recommend; this server cannot act)
1. Deploy started it: roll back.
2. Starved: raise limits or scale out.
3. One node bad: cordon and drain it.
4. Dependency down: fail over or enable degraded mode.
