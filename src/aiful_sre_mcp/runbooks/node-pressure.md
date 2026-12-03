# Node under memory, disk or PID pressure

**Alert examples:** `KubeNodePressure`, `NodeFilesystemAlmostOutOfSpace`, `NodeMemoryHighUtilization`, pods `Evicted`.

## Confirm
1. `cluster_overview`: `under_pressure` lists nodes and which pressure.
2. `get_node`: condition messages, allocated requests vs allocatable, the biggest pods.
3. `prometheus_node_metrics`: `memory_percent`, `fullest_disk_percent` trend: sudden or slow growth?
4. `list_events` with `reason=Evicted` or `object_kind=Node`: what the kubelet has evicted.

## Memory pressure
- `top_pods` on the node's namespaces sorted by memory; pods without memory limits are the usual culprits.
- Requests far below real use lets the scheduler overpack the node: compare `get_node` allocated memory with `memory_percent`.

## Disk pressure
- Usually container images, container logs, or `emptyDir` volumes.
- The kubelet garbage-collects images at its thresholds; persistent pressure means something writes faster than that.

## Mitigate (recommend; this server cannot act)
1. Set memory requests/limits on the offending workloads.
2. Cordon the node to stop new scheduling while you clean up.
3. Expand the node's disk or move to a larger instance type.
