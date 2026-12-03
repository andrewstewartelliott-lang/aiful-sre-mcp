# aiful-sre-mcp

A read-only [MCP](https://modelcontextprotocol.io) server that gives AI agents an SRE's view of a Kubernetes cluster:

- **Cluster, node and workload state**: readiness, pressure, rollouts, revisions, autoscalers, events
- **Logs**: container logs for a pod or across a Deployment's replicas, and Loki for logs that outlive pods
- **Metrics**: live usage from metrics-server, and trends from the Prometheus running in the cluster
- **Grafana**: dashboards and the queries behind them, Grafana alerts, deploy annotations

It is written in Python with [FastMCP](https://gofastmcp.com) and managed with [Poetry](https://python-poetry.org).

**Every tool is read-only.** Nothing in this server can change the cluster: no apply, delete, scale, exec, rollout or cordon. It never reads Secrets or ConfigMaps. Each tool carries the MCP `readOnlyHint` annotation, so harnesses that understand it can auto-approve calls. When the agent decides a rollback or cordon is needed, it recommends it for a human to run.

---

## Contents

- [What the agent gets](#what-the-agent-gets)
- [How it connects](#how-it-connects)
- [Install](#install)
- [Configure](#configure)
- [Run](#run)
- [Use it with an agent harness](#use-it-with-an-agent-harness)
  - [Claude Code](#claude-code)
  - [Claude Desktop](#claude-desktop)
  - [Cursor, VS Code, Windsurf, Gemini CLI](#cursor-vs-code-windsurf-gemini-cli)
  - [Claude Agent SDK (Python)](#claude-agent-sdk-python)
  - [Claude API with the MCP connector](#claude-api-with-the-mcp-connector)
  - [Any framework, through the FastMCP client](#any-framework-through-the-fastmcp-client)
- [Deploy it in the cluster](#deploy-it-in-the-cluster)
- [Example agent workflows](#example-agent-workflows)
- [Writing runbooks](#writing-runbooks)
- [Security model](#security-model)
- [Development](#development)
- [Managing versions with Poetry](#managing-versions-with-poetry)
- [Adding a tool](#adding-a-tool)
- [Troubleshooting](#troubleshooting)

---

## What the agent gets

### Kubernetes (always on)

| Tool | What it does |
|---|---|
| `cluster_overview` | One-call health check: version, node readiness and pressure, pods by phase, every unhealthy pod with its reason, top warning events of the last hour. **Start here.** |
| `list_nodes` | Nodes with readiness, Memory/Disk/PID pressure, cordoned, roles, taints, zone, instance type, allocatable CPU/memory. |
| `get_node` | One node in depth: all conditions, CPU/memory requested vs allocatable, its pods, its events. |
| `list_namespaces` | Namespaces, phase, age. |
| `list_events` | Warning events filtered by namespace, object, or reason (`FailedScheduling`, `BackOff`, `OOMKilling`, `Evicted`...). |
| `list_workloads` | Deployments, StatefulSets, DaemonSets: desired / ready / updated / available, rollout in progress, failing conditions, images. |
| `get_workload` | One workload in depth: container specs (images, requests/limits, probes), conditions, **rollout history by revision**, every pod's health, its HPA, and events for the workload, its ReplicaSets and pods. |
| `list_pods` | Pods with phase, ready containers, restarts, why they are unhealthy (`CrashLoopBackOff`, `ImagePullBackOff`, `OOMKilled`, `Evicted`, `Pending`...), node and owner. Unhealthy first. |
| `get_pod` | One pod in depth: each container's state, last termination (reason, exit code), resources, probes, conditions, events. |
| `list_autoscalers` | HPAs: min/max, current vs desired replicas, each metric vs target, whether pinned at max. |
| `get_pod_logs` | A container's logs with timestamps and regex `grep`. For a crash-looping container the latest logs are the last crash; `previous=true` reads the instance before (falling back, with a note, when the runtime has discarded it). |
| `get_workload_logs` | Logs from several replicas of a workload at once, unhealthy pods first: is the error on every pod or just one? |
| `top_nodes` | Live CPU/memory per node as cores, MiB and percent of allocatable (metrics-server). |
| `top_pods` | Live CPU/memory per pod vs requests and limits; `sort_by=memory_vs_limit` finds pods about to be OOMKilled. |

### Prometheus (when configured)

| Tool | What it does |
|---|---|
| `prometheus_workload_metrics` | **One call per workload**: CPU vs requests/limits, CPU throttling, memory working set vs limits (and the pod nearest its limit), restarts, OOM kills, ready pods, network I/O. Each metric comes with its PromQL. |
| `prometheus_node_metrics` | Per node or all nodes: CPU %, memory %, fullest filesystem %, load per core, network I/O. |
| `prometheus_query` / `prometheus_query_range` | Any PromQL. Range queries return min/max/avg/first/last per series (raw points on request) to keep the agent's context small. |
| `prometheus_alerts` | Firing / pending alerts with severity, namespace, summary and `runbook_url`. |
| `prometheus_target_health` | Scrape targets that are down, with the scrape error. |
| `prometheus_find_metrics` / `prometheus_label_values` | Discover metric names and label values. |

The metric packs use what a standard [kube-prometheus-stack](https://github.com/prometheus-community/helm-charts/tree/main/charts/kube-prometheus-stack) scrapes: cAdvisor (`container_*`), kube-state-metrics (`kube_*`) and node-exporter (`node_*`). A metric your setup does not have comes back as `"note": "no data"` rather than an error.

### Loki (when configured)

| Tool | What it does |
|---|---|
| `loki_query` | LogQL across the cluster, including pods that no longer exist. Log queries return lines; metric queries (`count_over_time`, `rate`) return per-series summaries. |
| `loki_labels` | Label names or values, to build stream selectors. |

### Grafana (when configured)

| Tool | What it does |
|---|---|
| `grafana_search_dashboards` | Find dashboards by title or tag. |
| `grafana_get_dashboard` | Every panel with the PromQL/LogQL behind it, plus the dashboard variables. The agent reuses the queries your team already trusts. |
| `grafana_list_datasources` | Datasources and their UIDs. |
| `grafana_alerts` | Active Grafana-managed alerts. |
| `grafana_annotations` | Deploy markers and incident notes in a time window: "what changed when this started?" |

### Always available

| Tool | What it does |
|---|---|
| `server_info` | Version, which cluster it is connected to, which integrations are enabled and how they are reached. |
| `calculate_error_budget`, `calculate_burn_rate`, `availability_to_downtime` | SLO math, including the multiwindow burn-rate alert policy from the Google SRE Workbook. |
| `search_runbooks`, `get_runbook` | Your Markdown runbooks (also exposed as resources `runbook://index` and `runbook://{name}`). |

### Prompts

| Prompt | Use it for |
|---|---|
| `incident_triage(symptom, namespace?, workload?)` | A structured first 15 minutes: blast radius, the workload, pods, resources, recent changes, runbook, urgency. |
| `workload_health_check(name, namespace, kind?)` | A health review of one workload with concrete fixes. |
| `node_investigation(node)` | A NotReady or struggling node. |
| `postmortem_draft(incident_summary)` | Turning notes into a blameless postmortem. |

In Claude Code, prompts appear as slash commands, e.g. `/mcp__sre__incident_triage`.

---

## How it connects

**Kubernetes.** The server uses the official Kubernetes Python client:

- **On an SRE's machine**: your kubeconfig (`~/.kube/config`, or `SRE_MCP_KUBECONFIG`), current context or `SRE_MCP_KUBE_CONTEXT`. Exec plugins (`aws eks get-token`, `gke-gcloud-auth-plugin`, `kubelogin`) work as they do for `kubectl`.
- **Inside the cluster**: the pod's ServiceAccount, detected automatically. See [Deploy it in the cluster](#deploy-it-in-the-cluster).

The agent acts with exactly the permissions of that identity, so RBAC is your real control.

**Prometheus and Loki** can each be reached in three ways. Set one:

| Setting | Use it when | Example |
|---|---|---|
| `*_URL` | The server runs in the cluster (service DNS), or the service is exposed via an ingress or `kubectl port-forward`. | `http://prometheus-operated.monitoring.svc:9090` |
| `*_SERVICE` | You run the server on your laptop and only have a kubeconfig. Requests go through the Kubernetes API server's service proxy using your kube credentials: **no port-forward needed**. | `monitoring/prometheus-operated:9090` |
| `*_GRAFANA_DATASOURCE_UID` | Only Grafana is exposed. Requests go through Grafana's datasource proxy with the Grafana token. | `prometheus` |

The service proxy needs `get` on `services/proxy` in that namespace for your identity. It does not forward your own `Authorization` header, so it suits Prometheus and Loki without their own auth (the usual in-cluster setup); for Loki multi-tenancy, `SRE_MCP_LOKI_TENANT` is sent as `X-Scope-OrgID` and does pass through.

**Grafana** is reached by URL with a service account token (the Viewer role is enough).

---

## Install

Requirements: Python 3.11+, [Poetry 2.x](https://python-poetry.org/docs/#installation) (`pipx install poetry` or `brew install poetry`), and access to a cluster.

```bash
git clone <this repo> aiful-sre-mcp
cd aiful-sre-mcp
poetry config virtualenvs.in-project true   # puts the venv at ./.venv (recommended)
poetry install
poetry run aiful-sre-mcp --version
```

Agent harnesses launch the server themselves and need an absolute path to it:

| Option | `command` | `args` |
|---|---|---|
| Venv binary (fastest start; recommended) | `/abs/path/to/aiful-sre-mcp/.venv/bin/aiful-sre-mcp` | `[]` |
| Through Poetry | `poetry` | `["--directory", "/abs/path/to/aiful-sre-mcp", "run", "aiful-sre-mcp"]` |

Without `virtualenvs.in-project`, find the venv with `poetry env info --path`.

## Configure

All settings are environment variables prefixed `SRE_MCP_`. Set them in the harness's MCP config (`env` block), your shell, or a `.env` file in the server's working directory. [.env.example](.env.example) lists them all.

| Variable | Default | Meaning |
|---|---|---|
| `SRE_MCP_KUBECONFIG` | `~/.kube/config` | kubeconfig path. |
| `SRE_MCP_KUBE_CONTEXT` | current context | **Pin this** so the agent can't silently follow a `kubectl config use-context`. |
| `SRE_MCP_KUBE_IN_CLUSTER` | auto | `true` / `false` to force or forbid ServiceAccount auth. |
| `SRE_MCP_KUBE_REQUEST_TIMEOUT_SECONDS` | `30` | Per Kubernetes API call. |
| `SRE_MCP_LOG_MAX_LINES` | `2000` | Cap on log lines per container per call. |
| `SRE_MCP_PROMETHEUS_URL` / `_SERVICE` / `_GRAFANA_DATASOURCE_UID` | unset | How to reach Prometheus (see above). Setting one enables the Prometheus tools. |
| `SRE_MCP_PROMETHEUS_TOKEN` | unset | Bearer token for a direct URL. |
| `SRE_MCP_PROMETHEUS_VERIFY_TLS` | `true` | |
| `SRE_MCP_LOKI_URL` / `_SERVICE` / `_GRAFANA_DATASOURCE_UID` | unset | How to reach Loki. Setting one enables the Loki tools. |
| `SRE_MCP_LOKI_TENANT` | unset | `X-Scope-OrgID` for multi-tenant Loki. |
| `SRE_MCP_LOKI_TOKEN`, `SRE_MCP_LOKI_VERIFY_TLS` | | |
| `SRE_MCP_GRAFANA_URL` | unset | Enables the Grafana tools. |
| `SRE_MCP_GRAFANA_TOKEN` | unset | Grafana service account token (Viewer). |
| `SRE_MCP_GRAFANA_ORG_ID`, `SRE_MCP_GRAFANA_VERIFY_TLS` | | |
| `SRE_MCP_HTTP_TIMEOUT_SECONDS` | `30` | Prometheus / Loki / Grafana calls. |
| `SRE_MCP_RUNBOOK_DIR` | bundled | Directory of `*.md` runbooks. |
| `SRE_MCP_HTTP_AUTH_TOKEN` | unset | Shared bearer token for `--transport http`. |
| `SRE_MCP_HTTP_AUTH_JWKS_URI`, `_ISSUER`, `_AUDIENCE` | unset | Validate OIDC JWTs for `--transport http` instead. |

Harnesses usually start servers with a minimal environment. If your kubeconfig uses an exec plugin (`aws`, `gcloud`, `kubelogin`), pass a `PATH` that contains it, and any variables it needs (`AWS_PROFILE`, ...), in the `env` block.

## Run

```bash
# stdio: what local agent harnesses use; the harness starts and stops the process.
poetry run aiful-sre-mcp

# Streamable HTTP for several clients. Refuses to start without auth configured.
SRE_MCP_HTTP_AUTH_TOKEN=$(openssl rand -hex 32) \
poetry run aiful-sre-mcp --transport http --host 0.0.0.0 --port 8000
# → endpoint http://<host>:8000/mcp, clients send "Authorization: Bearer <token>"
```

`--allow-unauthenticated` exists for when a proxy in front (an ingress with OIDC, a service mesh) already authenticates callers. Don't use it otherwise: anyone who can reach the port could read your cluster with the server's credentials.

### Try it interactively

```bash
npx @modelcontextprotocol/inspector poetry --directory "$PWD" run aiful-sre-mcp
```

Call `server_info` first: it shows which cluster you are connected to and what is enabled.

---

## Use it with an agent harness

Every harness needs the same three things: a **name** for the server (used as a tool prefix; `sre` below), the **command** that starts it, and an **env** block. Examples assume the venv binary at `/abs/path/to/aiful-sre-mcp/.venv/bin/aiful-sre-mcp`.

### Claude Code

Add it for yourself, pinned to one cluster, with Prometheus reached through the Kubernetes API (no port-forward):

```bash
claude mcp add sre --scope user \
  -e SRE_MCP_KUBE_CONTEXT=prod-eu-west-1 \
  -e SRE_MCP_PROMETHEUS_SERVICE=monitoring/prometheus-operated:9090 \
  -e SRE_MCP_LOKI_SERVICE=monitoring/loki-gateway:80 \
  -e SRE_MCP_GRAFANA_URL=https://grafana.example.com \
  -e SRE_MCP_GRAFANA_TOKEN="$GRAFANA_TOKEN" \
  -- /abs/path/to/aiful-sre-mcp/.venv/bin/aiful-sre-mcp
```

One server per cluster works well: add `sre-prod` and `sre-staging` with different `SRE_MCP_KUBE_CONTEXT` values and the agent can compare them.

To share it with the team, check a `.mcp.json` into the repo (`claude mcp add --scope project …` writes it):

```json
{
  "mcpServers": {
    "sre": {
      "command": "poetry",
      "args": ["--directory", "/abs/path/to/aiful-sre-mcp", "run", "aiful-sre-mcp"],
      "env": {
        "SRE_MCP_KUBE_CONTEXT": "${SRE_KUBE_CONTEXT}",
        "SRE_MCP_PROMETHEUS_SERVICE": "monitoring/prometheus-operated:9090",
        "SRE_MCP_GRAFANA_URL": "https://grafana.example.com",
        "SRE_MCP_GRAFANA_TOKEN": "${GRAFANA_TOKEN}"
      }
    }
  }
}
```

`${VAR}` expands from each user's environment, keeping tokens out of the repo.

Or point Claude Code at the shared in-cluster deployment:

```bash
claude mcp add sre --transport http https://sre-mcp.internal.example.com/mcp \
  --header "Authorization: Bearer $SRE_MCP_TOKEN"
```

Check with `/mcp`. Tools are named `mcp__sre__<tool>`. Since all of them are read-only, you can allow the whole server in `.claude/settings.json`:

```json
{ "permissions": { "allow": ["mcp__sre"] } }
```

Then ask: *"checkout in namespace shop is throwing 5xx since 14:10 UTC, triage it"*, or run `/mcp__sre__incident_triage "5xx on checkout" shop checkout`.

### Claude Desktop

Settings → Developer → Edit Config, then restart:

```json
{
  "mcpServers": {
    "sre": {
      "command": "/abs/path/to/aiful-sre-mcp/.venv/bin/aiful-sre-mcp",
      "env": {
        "SRE_MCP_KUBE_CONTEXT": "prod-eu-west-1",
        "SRE_MCP_PROMETHEUS_SERVICE": "monitoring/prometheus-operated:9090",
        "PATH": "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin"
      }
    }
  }
}
```

Desktop apps don't inherit your shell `PATH`; include the directory of any kubeconfig exec plugin (`aws`, `gke-gcloud-auth-plugin`, `kubelogin`).

### Cursor, VS Code, Windsurf, Gemini CLI

| Client | File | Shape |
|---|---|---|
| Cursor | `~/.cursor/mcp.json` or `<project>/.cursor/mcp.json` | `mcpServers`, as above |
| VS Code (agent mode) | `<project>/.vscode/mcp.json` | `servers`, each entry with `"type": "stdio"` (or `"http"` + `url`) |
| Windsurf | `~/.codeium/windsurf/mcp_config.json` | `mcpServers` |
| Gemini CLI | `~/.gemini/settings.json` | `mcpServers` |

```json
{
  "servers": {
    "sre": {
      "type": "stdio",
      "command": "/abs/path/to/aiful-sre-mcp/.venv/bin/aiful-sre-mcp",
      "env": { "SRE_MCP_KUBE_CONTEXT": "staging" }
    }
  }
}
```

`poetry run fastmcp install --help` can also write entries for several of these clients.

### Claude Agent SDK (Python)

An SRE agent of your own, for example one that triages alerts from a webhook:

```python
# pip install claude-agent-sdk
import asyncio
from claude_agent_sdk import ClaudeAgentOptions, query

options = ClaudeAgentOptions(
    system_prompt=(
        "You are an on-call SRE for our Kubernetes platform. Gather evidence with the sre "
        "tools before concluding, cite it, and present any change as a recommendation."
    ),
    mcp_servers={
        "sre": {
            "type": "stdio",
            "command": "/abs/path/to/aiful-sre-mcp/.venv/bin/aiful-sre-mcp",
            "env": {
                "SRE_MCP_KUBE_CONTEXT": "prod-eu-west-1",
                "SRE_MCP_PROMETHEUS_SERVICE": "monitoring/prometheus-operated:9090",
            },
        }
        # Or the in-cluster deployment:
        # "sre": {"type": "http", "url": "https://sre-mcp.internal.example.com/mcp",
        #         "headers": {"Authorization": "Bearer <token>"}},
    },
    allowed_tools=["mcp__sre"],  # every tool is read-only; allow the server and nothing else
    max_turns=40,
)


async def main() -> None:
    async for message in query(
        prompt="Alert KubePodCrashLooping firing for shop/checkout. Triage and report.",
        options=options,
    ):
        print(message)


asyncio.run(main())
```

### Claude API with the MCP connector

The Messages API can call a remote MCP server directly. Deploy the server [in the cluster](#deploy-it-in-the-cluster), expose it over HTTPS where the API can reach it (with auth), then:

```python
import anthropic

client = anthropic.Anthropic()
response = client.beta.messages.create(
    model="claude-opus-5-5",
    max_tokens=16000,
    mcp_servers=[
        {
            "type": "url",
            "url": "https://sre-mcp.example.com/mcp",
            "name": "sre",
            "authorization_token": "<SRE_MCP_HTTP_AUTH_TOKEN>",
        }
    ],
    tools=[{"type": "mcp_toolset", "mcp_server_name": "sre"}],
    messages=[
        {"role": "user", "content": "Which deployments in namespace shop are unhealthy, and why?"}
    ],
    betas=["mcp-client-2025-11-20"],
)
```

Exposing cluster read access to the internet is a real decision; prefer the stdio or in-cluster options unless you need this. Check the current [MCP connector docs](https://platform.claude.com/docs/en/agents-and-tools/mcp-connector) for field changes.

### Any framework, through the FastMCP client

For your own loop, LangGraph, the OpenAI Agents SDK, or a CI job:

```python
import asyncio
from fastmcp import Client


async def main() -> None:
    target = {
        "mcpServers": {
            "sre": {
                "command": "/abs/path/to/aiful-sre-mcp/.venv/bin/aiful-sre-mcp",
                "env": {"SRE_MCP_KUBE_CONTEXT": "staging"},
            }
        }
    }
    # Remote: Client("https://sre-mcp.internal.example.com/mcp", auth="<token>")

    async with Client(target) as client:
        for tool in await client.list_tools():
            print(tool.name)  # tool.inputSchema is JSON Schema for your LLM's tool API
        overview = await client.call_tool("cluster_overview", {})
        print(overview.data["pods"]["unhealthy"])


asyncio.run(main())
```

A hand-written harness: `list_tools()` once and convert each tool's `name`, `description` and `inputSchema` to your model provider's format; send the conversation plus tools; for each tool call run `call_tool(name, args)` and return `result.content` (text) or `result.structured_content` (JSON); repeat until the model answers without a tool call. Most frameworks ship an MCP adapter that does this (`langchain-mcp-adapters`, `MCPServerStdio` in the OpenAI Agents SDK).

---

## Deploy it in the cluster

Running the server in the cluster gives every SRE (and automated agents) one shared endpoint, with in-cluster DNS to Prometheus, Loki and Grafana and a ServiceAccount instead of personal credentials.

```bash
# 1. Build and push the image (uses poetry.lock for exact versions)
docker build -t ghcr.io/your-org/aiful-sre-mcp:0.2.0 .
docker push ghcr.io/your-org/aiful-sre-mcp:0.2.0

# 2. Namespace, ServiceAccount and read-only ClusterRole (no Secrets, no ConfigMaps)
kubectl apply -f deploy/kubernetes/rbac.yaml

# 3. Auth token for MCP clients, and the Grafana token
kubectl -n sre-mcp create secret generic aiful-sre-mcp \
  --from-literal=http-auth-token="$(openssl rand -hex 32)" \
  --from-literal=grafana-token="<grafana service account token>"

# 4. Edit the image and the Prometheus / Loki / Grafana URLs, then apply
kubectl apply -f deploy/kubernetes/deployment.yaml
```

[deploy/kubernetes/rbac.yaml](deploy/kubernetes/rbac.yaml) grants `get/list/watch` on pods, pod logs, nodes, namespaces, events, services, endpoints, Deployments, ReplicaSets, StatefulSets, DaemonSets, HPAs, and metrics-server data. Nothing else. [deploy/kubernetes/deployment.yaml](deploy/kubernetes/deployment.yaml) runs as non-root with a read-only root filesystem and all capabilities dropped.

Reach it with `kubectl -n sre-mcp port-forward svc/aiful-sre-mcp 8000`, or put it behind your internal ingress with TLS. The Service is `ClusterIP` on purpose.

---

## Example agent workflows

**"Is the cluster OK?"**
`cluster_overview` → `prometheus_alerts` → a short answer with any unhealthy pods, nodes and firing alerts.

**KubePodCrashLooping on shop/checkout**
`get_workload` (revision 14 rolled out 12 minutes ago; 2 of 4 pods crash-looping) → `get_pod` (OOMKilled, exit 137) → `get_pod_logs` → `prometheus_workload_metrics` (memory jumped from 300Mi to 510Mi of a 512Mi limit at the rollout) → recommendation: roll back to revision 13, then raise the limit or fix the leak.

**Node NotReady**
`list_nodes only_unhealthy=true` → `get_node` (Kubelet stopped posting status; DiskPressure an hour earlier) → `prometheus_node_metrics` (fullest disk 97% then data stops) → `list_pods node=<node>` (impacted workloads) → `get_runbook node-not-ready`.

**"Why is checkout slow?"**
`grafana_search_dashboards checkout` → `grafana_get_dashboard` (the team's p99 latency query) → `prometheus_query_range` with that query → `prometheus_workload_metrics` (CPU throttling 60%) → `list_autoscalers` (HPA pinned at max) → recommendation: raise max replicas or CPU limits.

**"Did the 14:00 deploy cause this?"**
`grafana_annotations tags=["deploy"]` + `get_workload` revisions → `loki_query` for errors before and after.

---

## Writing runbooks

Runbooks are Markdown files, one per symptom or alert, in `SRE_MCP_RUNBOOK_DIR`. The file name is the runbook's name; the first `# Heading` is its title. Bundled examples are in [src/aiful_sre_mcp/runbooks/](src/aiful_sre_mcp/runbooks/): `pod-crashloop`, `high-error-rate`, `node-not-ready`, `node-pressure`, `prometheus-target-down`.

Write them for the agent as much as for people:

- Put alert names near the top (`KubePodCrashLooping`): `search_runbooks` ranks by keyword hits.
- Name the tools to call (`get_pod_logs grep="error"`) so the agent knows exactly what to do.
- Order mitigations safest first and mark them as recommendations; say when to page a human.

Point the server at your team's runbook repo with `SRE_MCP_RUNBOOK_DIR=/path/to/runbooks`. Alerts with a `runbook_url` annotation show it in `prometheus_alerts` / `grafana_alerts` too.

---

## Security model

This server gives a language model eyes on your clusters. It is built so it can't also give it hands.

- **No writes, by construction.** The server only calls Kubernetes `get`/`list` endpoints (plus `GET` through the service proxy). There is no code path for create, update, patch, delete, exec, attach or port-forward.
- **RBAC is the real boundary.** The agent can see whatever the server's identity can see. Use the bundled read-only ClusterRole in-cluster; locally, pin `SRE_MCP_KUBE_CONTEXT` and prefer a read-only context over cluster-admin.
- **No Secrets, no ConfigMaps.** No tool reads them, and the bundled ClusterRole doesn't grant them.
- **Logs can contain sensitive data.** Container logs, Loki lines and error messages go into the model's context. Consider that when choosing which namespaces the identity can read.
- **Prompt injection.** Log lines, event messages and annotations are untrusted text. Because every tool is read-only, the worst an injected instruction can do through this server is make the agent read more. Keep it that way: don't put write-capable tools (a kubectl-apply MCP, a shell) in the same agent without human approval on those tools.
- **HTTP transport requires auth.** It refuses to start without `SRE_MCP_HTTP_AUTH_TOKEN` or an OIDC JWKS (unless you pass `--allow-unauthenticated` behind an authenticating proxy). Terminate TLS in front of it.
- **Service proxy scope.** `*_SERVICE` uses the API server's service proxy, which needs `services/proxy` permission. Grant it only in the monitoring namespace.

---

## Development

```bash
poetry install
poetry run pytest           # no cluster needed: real Kubernetes model objects behind mocked APIs
poetry run ruff check .
poetry run ruff format .
```

Layout:

```
src/aiful_sre_mcp/
├── __main__.py         # CLI: transport, host, port, auth guard
├── server.py           # create_server(): wires everything, HTTP auth, server_info
├── config.py           # Settings from SRE_MCP_* env vars
├── kube.py             # credentials (kubeconfig / in-cluster), API handles, error translation, service proxy
├── backends.py         # reaching Prometheus/Loki/Grafana: direct URL, kube service proxy, Grafana datasource proxy
├── prompts.py, runbooks.py, runbooks/
└── tools/
    ├── _k8s.py         # pod / node / event summaries shared by the tools
    ├── cluster.py      # cluster_overview, nodes, namespaces, events
    ├── workloads.py    # workloads, pods, autoscalers
    ├── logs.py         # pod and workload logs
    ├── metrics.py      # metrics-server
    ├── prometheus.py   # PromQL + workload/node metric packs
    ├── loki.py, grafana.py, slo.py
deploy/kubernetes/      # rbac.yaml, deployment.yaml
Dockerfile
tests/
```

### End-to-end test environment (kind)

[deploy/kind/](deploy/kind/) holds test-only Helm values for a complete stack: kube-prometheus-stack (Prometheus, Alertmanager, Grafana, kube-state-metrics, node-exporter), single-binary Loki, and Alloy shipping every pod's logs to Loki. It also holds a set of deliberately broken workloads (crash loop, OOMKill, CPU throttling, bad image, unschedulable).

```bash
kind create cluster --name sre-mcp-test --config <(printf 'kind: Cluster\napiVersion: kind.x-k8s.io/v1alpha4\nnodes: [{role: control-plane}, {role: worker}, {role: worker}]\n')
# kind switches kubectl to the new cluster's context (kind-sre-mcp-test)

helm upgrade --install kps kube-prometheus-stack --repo https://prometheus-community.github.io/helm-charts \
  -n monitoring --create-namespace -f deploy/kind/kube-prometheus-stack.yaml --wait
helm upgrade --install loki loki --repo https://grafana.github.io/helm-charts -n monitoring -f deploy/kind/loki.yaml --wait
helm upgrade --install alloy alloy --repo https://grafana.github.io/helm-charts -n monitoring -f deploy/kind/alloy.yaml --wait

kubectl create namespace sre-mcp-test
kubectl -n sre-mcp-test apply -f deploy/kind/broken-workloads.yaml

# Grafana Viewer token (admin password is in the values file)
kubectl -n monitoring port-forward svc/kps-grafana 3000:80 &
SA=$(curl -s -u admin:sre-mcp-test -H 'Content-Type: application/json' -X POST localhost:3000/api/serviceaccounts \
  -d '{"name":"sre-mcp","role":"Viewer"}' | jq .id)
export SRE_MCP_GRAFANA_TOKEN=$(curl -s -u admin:sre-mcp-test -H 'Content-Type: application/json' \
  -X POST localhost:3000/api/serviceaccounts/$SA/tokens -d '{"name":"dev"}' | jq -r .key)

SRE_MCP_KUBE_CONTEXT=kind-sre-mcp-test \
SRE_MCP_PROMETHEUS_SERVICE=monitoring/kps-prometheus:9090 \
SRE_MCP_LOKI_SERVICE=monitoring/loki-gateway:80 \
SRE_MCP_GRAFANA_URL=http://127.0.0.1:3000 \
npx @modelcontextprotocol/inspector poetry --directory "$PWD" run aiful-sre-mcp
```

Expect `TargetDown` for kube-proxy, etcd, scheduler and controller-manager: kind binds those to localhost, so Prometheus can't scrape them. It's a handy real example for `prometheus_target_health`. `top_nodes` / `top_pods` need metrics-server, which kind doesn't include.

To test the in-cluster deployment too: `docker build -t aiful-sre-mcp:dev .`, `kind load docker-image aiful-sre-mcp:dev --name sre-mcp-test`, then apply [deploy/kubernetes/](deploy/kubernetes/) with the image and `SRE_MCP_GRAFANA_URL=http://kps-grafana.monitoring.svc` changed.

## Managing versions with Poetry

Poetry is the single source of truth for the package version and its dependencies. `__version__`, `--version` and `server_info` read the version from the installed package metadata.

```bash
poetry version                 # aiful-sre-mcp 0.2.0
poetry version patch           # bug fixes
poetry version minor           # new tools, backwards compatible
poetry version major           # removed or renamed tools / arguments
poetry install                 # re-install so the new version is reported

poetry show --outdated         # what can be upgraded
poetry update kubernetes       # upgrade within the constraint in pyproject.toml
poetry add "fastmcp@^5.0"      # move to a new major; run the tests
poetry lock                    # after editing pyproject.toml by hand

poetry build                   # dist/*.whl and dist/*.tar.gz
```

Treat tool and argument names as public API: agents, prompts and team docs depend on them. Renaming or removing one is a major version bump. Tag container images with the Poetry version. Commit `poetry.lock`; the Dockerfile installs from it.

The `kubernetes` client's major version tracks Kubernetes minor releases (37.x ↔ 1.37). It is compatible with clusters a few versions either side, so bump it as your clusters upgrade.

## Adding a tool

1. Pick (or create) a module in `src/aiful_sre_mcp/tools/`.
2. Write a typed function. The docstring is the description the model reads; `Annotated[..., Field(description=...)]` documents each argument. Raise `ToolError` for errors the agent can act on.
3. Call Kubernetes through `kube.call(...)`, which applies the timeout and turns API errors (403, 404, unreachable) into clear messages.
4. Register it read-only inside the module's `register(...)`:

```python
from typing import Annotated

from fastmcp import FastMCP
from pydantic import Field

from aiful_sre_mcp.kube import Kube
from aiful_sre_mcp.tools import READ_ONLY


def register(mcp: FastMCP, kube: Kube) -> None:
    @mcp.tool(tags={"kubernetes"}, annotations=READ_ONLY)
    def list_pvcs(namespace: Annotated[str, Field(description="Namespace")]) -> list[dict]:
        """PersistentVolumeClaims with phase, capacity and storage class."""
        pvcs = kube.call(kube.core.list_namespaced_persistent_volume_claim, namespace).items
        return [
            {
                "name": p.metadata.name,
                "phase": p.status.phase,
                "capacity": (p.status.capacity or {}).get("storage"),
                "storage_class": p.spec.storage_class_name,
            }
            for p in pvcs
        ]
```

5. Add the resource to the ClusterRole in `deploy/kubernetes/rbac.yaml` (read verbs only).
6. Wire a new module into `create_server()` in `server.py`, mention it in `INSTRUCTIONS`, add a test using `FakeKube` from `tests/conftest.py`, and run `poetry run pytest`.

Agent-friendly tools return compact summaries rather than raw objects, cap output, put the unhealthy things first, and stay read-only.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `could not load Kubernetes credentials` | No kubeconfig where expected. Set `SRE_MCP_KUBECONFIG`, or check `kubectl config get-contexts`. |
| `cannot reach the Kubernetes API server` | Cluster down, VPN off, or the wrong context. `server_info` shows which context is in use. For kind, the API port changes when Docker restarts: run `kind export kubeconfig --name <cluster>` to refresh it. |
| `forbidden by Kubernetes RBAC` | The identity lacks read access to that resource. Locally: your kube role. In-cluster: extend the ClusterRole. |
| Auth fails only inside the harness | The exec plugin (`aws`, `gke-gcloud-auth-plugin`, `kubelogin`) isn't on the harness's `PATH`. Add `PATH` (and `AWS_PROFILE`, ...) to `env`. |
| Prometheus / Loki / Grafana tools missing | The env vars must be in the harness's `env` block, not only your shell. `server_info` shows what is enabled. |
| Service proxy returns 403 / 503 | 403: grant `get` on `services/proxy` in that namespace. 503: wrong service name or port; check `kubectl -n monitoring get svc`. |
| `metrics-server is not installed` | `top_nodes` / `top_pods` need metrics-server. Use `prometheus_*_metrics` instead. |
| Metric pack says `no data` | That exporter isn't scraped (kube-state-metrics, node-exporter or cAdvisor), or the labels differ. Use `prometheus_find_metrics` and `prometheus_query`. |
| `prometheus_node_metrics` has no data but node-exporter runs | The pack joins on `node_uname_info{nodename=...}`; nodename must equal the Kubernetes node name. |
| HTTP server exits at start | It refuses to run without `SRE_MCP_HTTP_AUTH_TOKEN` or `SRE_MCP_HTTP_AUTH_JWKS_URI`. |
| Garbled output in stdio mode | Something wrote to stdout. Only the MCP protocol may use stdout. |
