# Pod in CrashLoopBackOff

**Alert examples:** `KubePodCrashLooping`, `KubePodNotReady`, `KubeContainerWaiting`.

## Confirm
1. `list_pods` with `only_unhealthy=true` (and the namespace): which pods, how many restarts, which reason.
2. `get_pod`: each container's state, `last_termination` reason and exit code, probes, limits.
3. `get_pod_logs`: while the container is down, the latest logs are the run that just crashed. If it has restarted and is running again, add `previous=true` to see the crashed run (the tool falls back to the latest logs and says so when the runtime has already discarded the old ones).

## Read the exit code
- **137 / OOMKilled**: hit the memory limit. Check `top_pods sort_by=memory_vs_limit` or `prometheus_workload_metrics` (`max_pod_memory_vs_limit_ratio`).
- **1 / Error**: application error at startup. Previous logs say why: missing config, bad credentials, dependency unreachable.
- **143**: SIGTERM; often a failing liveness probe. Look for `Unhealthy` events in `get_pod`.
- **CreateContainerConfigError**: a referenced ConfigMap or Secret key is missing (see the event message).
- **ImagePullBackOff**: wrong tag or registry auth; the event message has the registry's answer.

## Is it a bad rollout?
`get_workload`: if the newest revision appeared shortly before the crashes began and older pods are fine, the release is the cause.

## Mitigate (recommend; this server cannot act)
1. Bad rollout: `kubectl rollout undo deployment/<name> -n <ns>`.
2. OOMKilled: raise the memory limit temporarily; open a ticket for the leak.
3. Dependency down: fix the dependency; pods recover on their own.
