# Node NotReady

**Alert examples:** `KubeNodeNotReady`, `KubeNodeUnreachable`, `KubeletDown`.

## Confirm
1. `list_nodes` with `only_unhealthy=true`: which nodes, `ready_reason`, pressure conditions, cordoned.
2. `get_node`: condition messages (`Kubelet stopped posting node status` means the kubelet or the machine is gone), events, the pods on it.
3. `prometheus_node_metrics` for the node over a few hours: did CPU, memory or disk spike before it went NotReady? A sudden stop in data means the machine or node-exporter died.

## Common causes
- Kubelet or container runtime crashed or wedged.
- Memory exhaustion: kernel OOM killed the kubelet (memory_percent near 100% before the gap).
- Disk full on the root or image filesystem (see `node-pressure`).
- The cloud instance was terminated, rebooted, or lost networking (spot reclaim, maintenance).

## Impact
`list_pods` with `node=<name>`: after ~5 minutes pods are marked for eviction; check that their workloads have replicas elsewhere (`get_workload`). StatefulSet pods will not move until the node is confirmed gone.

## Mitigate (recommend; this server cannot act)
1. Cordon the node so nothing new lands there.
2. If the instance is gone or unrecoverable, drain and delete it; the autoscaler or node group replaces it.
3. If it is a kubelet problem, restart the kubelet on the host.
