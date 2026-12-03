# Prometheus target down or metrics missing

**Alert examples:** `TargetDown`, `PrometheusTargetMissing`, dashboards showing "No data".

## Confirm
1. `prometheus_target_health`: which jobs and pods are down, with `last_error` (connection refused, timeout, 401, context deadline exceeded).
2. If the target is a pod: `get_pod` / `get_workload` for its health; a crashing exporter shows up there.
3. `prometheus_label_values label=job` to check the job still exists at all.

## Read last_error
- **connection refused**: the pod is up but nothing listens on the metrics port (wrong port, app not started).
- **context deadline exceeded**: the endpoint is too slow; often a huge `/metrics` page or an overloaded pod.
- **401 / 403**: scrape auth changed.
- **no such host / no route**: the pod or service is gone; a stale ServiceMonitor or the namespace was deleted.

## Is Prometheus itself healthy?
`get_workload_logs` on the Prometheus StatefulSet (for kube-prometheus-stack, `kind=statefulset`, name like `prometheus-<release>-prometheus` in `monitoring`) with `grep="err|fail|oom"`; `prometheus_workload_metrics` for its memory.
