"""Kubernetes API access: credentials, typed API handles and error translation.

Credentials load lazily on the first call, so the MCP server starts even when the cluster is
unreachable, and the agent gets a clear error instead of a dead server.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from typing import Any, TypeVar

import urllib3
from fastmcp.exceptions import ToolError
from kubernetes import client, config
from kubernetes.client.exceptions import ApiException
from kubernetes.config.config_exception import ConfigException

from aiful_sre_mcp.config import Settings

T = TypeVar("T")


class Kube:
    def __init__(self, settings: Settings):
        self.settings = settings
        self.timeout = settings.kube_request_timeout_seconds
        self._api_client: client.ApiClient | None = None
        self._lock = threading.Lock()
        self.source: str | None = None

    # --- connection -----------------------------------------------------------

    def _use_in_cluster(self) -> bool:
        s = self.settings
        if s.kube_in_cluster is not None:
            return s.kube_in_cluster
        return bool(os.environ.get("KUBERNETES_SERVICE_HOST")) and not (
            s.kubeconfig or s.kube_context
        )

    @property
    def api_client(self) -> client.ApiClient:
        with self._lock:
            if self._api_client is None:
                cfg = client.Configuration()
                try:
                    if self._use_in_cluster():
                        config.load_incluster_config(client_configuration=cfg)
                        self.source = "in-cluster service account"
                    else:
                        config.load_kube_config(
                            config_file=self.settings.kubeconfig,
                            context=self.settings.kube_context,
                            client_configuration=cfg,
                            persist_config=False,
                        )
                        self.source = (
                            f"kubeconfig context {self.settings.kube_context or '(current)'}"
                        )
                except (ConfigException, OSError) as exc:
                    raise ToolError(
                        f"could not load Kubernetes credentials: {exc}. Set SRE_MCP_KUBECONFIG / "
                        "SRE_MCP_KUBE_CONTEXT, or run the server in-cluster with a ServiceAccount."
                    ) from exc
                self._api_client = client.ApiClient(cfg)
            return self._api_client

    @property
    def core(self) -> client.CoreV1Api:
        return client.CoreV1Api(self.api_client)

    @property
    def apps(self) -> client.AppsV1Api:
        return client.AppsV1Api(self.api_client)

    @property
    def autoscaling(self) -> client.AutoscalingV2Api:
        return client.AutoscalingV2Api(self.api_client)

    @property
    def custom(self) -> client.CustomObjectsApi:
        return client.CustomObjectsApi(self.api_client)

    @property
    def version(self) -> client.VersionApi:
        return client.VersionApi(self.api_client)

    # --- calls ----------------------------------------------------------------

    def call(self, fn: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Call a Kubernetes API method, turning failures into errors the agent can act on."""
        kwargs.setdefault("_request_timeout", self.timeout)
        try:
            return fn(*args, **kwargs)
        except ApiException as exc:
            raise ToolError(explain_api_error(exc)) from exc
        except urllib3.exceptions.HTTPError as exc:
            raise ToolError(f"cannot reach the Kubernetes API server: {exc}") from exc

    def proxy_get(
        self,
        namespace: str,
        service: str,
        path: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> tuple[int, bytes]:
        """GET via the API server service proxy: /api/v1/namespaces/{ns}/services/{svc}/proxy/."""
        api = self.api_client
        resource_path = (
            f"/api/v1/namespaces/{namespace}/services/{service}/proxy/{path.lstrip('/')}"
        )
        query = [(k, v) for k, v in (params or {}).items() if v is not None]
        try:
            req = api.param_serialize(
                method="GET",
                resource_path=resource_path,
                query_params=query,
                header_params={"Accept": "application/json", **(headers or {})},
                auth_settings=["BearerToken"],
            )
            resp = api.call_api(*req, _request_timeout=timeout or self.timeout)
            resp.read()
            return resp.status, resp.data
        except ApiException as exc:
            raise ToolError(explain_api_error(exc)) from exc
        except urllib3.exceptions.HTTPError as exc:
            raise ToolError(f"cannot reach the Kubernetes API server: {exc}") from exc


def explain_api_error(exc: ApiException) -> str:
    message = exc.reason or "error"
    try:
        body = json.loads(exc.body or "")
        message = body.get("message") or message
    except (ValueError, TypeError, AttributeError):
        pass
    if exc.status == 403:
        return (
            f"forbidden by Kubernetes RBAC: {message}. The identity this server uses needs "
            "read access to that resource."
        )
    if exc.status == 401:
        return (
            f"Kubernetes rejected the credentials (401): {message}. Refresh your kubeconfig login."
        )
    if exc.status == 404:
        return f"not found: {message}"
    return f"Kubernetes API error {exc.status}: {message}"
