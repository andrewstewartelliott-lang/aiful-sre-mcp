"""How the server reaches HTTP APIs running in the cluster (Prometheus, Loki, Grafana)."""

from __future__ import annotations

import json
from typing import Any, Protocol

import httpx
from fastmcp.exceptions import ToolError
from pydantic import SecretStr

from aiful_sre_mcp.config import ServiceRef, Settings
from aiful_sre_mcp.kube import Kube


class Backend(Protocol):
    description: str

    def get(self, path: str, params: dict[str, Any] | None = None) -> tuple[int, bytes]: ...


class DirectBackend:
    """Plain HTTP(S) to a URL: in-cluster DNS, an ingress, or a port-forward."""

    def __init__(
        self,
        base_url: str,
        headers: dict[str, str],
        verify: bool,
        timeout: float,
        description: str | None = None,
    ):
        self.base_url = base_url.rstrip("/") + "/"
        self.client = httpx.Client(
            base_url=self.base_url, headers=headers, verify=verify, timeout=timeout
        )
        self.description = description or base_url

    def get(self, path: str, params: dict[str, Any] | None = None) -> tuple[int, bytes]:
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        try:
            resp = self.client.get(path.lstrip("/"), params=clean)
        except httpx.HTTPError as exc:
            raise ToolError(f"cannot reach {self.description}: {exc}") from exc
        return resp.status_code, resp.content


class ServiceProxyBackend:
    """Through the Kubernetes API server's service proxy, with the server's kube credentials.

    Lets an SRE on a laptop query in-cluster Prometheus or Loki with only a kubeconfig.
    Authorization headers are consumed by the API server and not forwarded, so this suits
    backends without their own auth (the usual case for in-cluster Prometheus and Loki).
    """

    def __init__(self, kube: Kube, ref: ServiceRef, headers: dict[str, str], timeout: float):
        self.kube = kube
        self.ref = ref
        self.headers = headers
        self.timeout = timeout
        self.description = f"service {ref} via the Kubernetes API proxy"

    def get(self, path: str, params: dict[str, Any] | None = None) -> tuple[int, bytes]:
        return self.kube.proxy_get(
            self.ref.namespace, self.ref.service, path, params, self.headers, self.timeout
        )


def get_json(backend: Backend, path: str, params: dict[str, Any] | None = None) -> Any:
    status, body = backend.get(path, params)
    try:
        data = json.loads(body) if body else None
    except ValueError:
        data = None
    if status >= 400 or data is None:
        snippet = body[:400].decode(errors="replace") if body else ""
        detail = (data or {}).get("error") or (data or {}).get("message") or snippet
        raise ToolError(f"{backend.description} returned HTTP {status}: {detail}")
    return data


def _bearer(token: SecretStr | None) -> dict[str, str]:
    return {"Authorization": f"Bearer {token.get_secret_value()}"} if token else {}


def grafana_headers(settings: Settings) -> dict[str, str]:
    headers = {"Accept": "application/json", **_bearer(settings.grafana_token)}
    if settings.grafana_org_id:
        headers["X-Grafana-Org-Id"] = str(settings.grafana_org_id)
    return headers


def grafana_backend(settings: Settings) -> DirectBackend:
    return DirectBackend(
        settings.grafana_url or "",
        grafana_headers(settings),
        settings.grafana_verify_tls,
        settings.http_timeout_seconds,
        description=f"Grafana at {settings.grafana_url}",
    )


def _datasource_backend(settings: Settings, uid: str, what: str, extra: dict) -> DirectBackend:
    return DirectBackend(
        f"{settings.grafana_url.rstrip('/')}/api/datasources/proxy/uid/{uid}",
        {**grafana_headers(settings), **extra},
        settings.grafana_verify_tls,
        settings.http_timeout_seconds,
        description=f"{what} via Grafana datasource {uid}",
    )


def prometheus_backend(settings: Settings, kube: Kube) -> Backend:
    s = settings
    if s.prometheus_url:
        headers = {"Accept": "application/json", **_bearer(s.prometheus_token)}
        return DirectBackend(
            s.prometheus_url,
            headers,
            s.prometheus_verify_tls,
            s.http_timeout_seconds,
            description=f"Prometheus at {s.prometheus_url}",
        )
    if s.prometheus_service:
        return ServiceProxyBackend(
            kube, ServiceRef.parse(s.prometheus_service), {}, s.http_timeout_seconds
        )
    return _datasource_backend(s, s.prometheus_grafana_datasource_uid or "", "Prometheus", {})


def loki_backend(settings: Settings, kube: Kube) -> Backend:
    s = settings
    tenant = {"X-Scope-OrgID": s.loki_tenant} if s.loki_tenant else {}
    if s.loki_url:
        headers = {"Accept": "application/json", **tenant, **_bearer(s.loki_token)}
        return DirectBackend(
            s.loki_url,
            headers,
            s.loki_verify_tls,
            s.http_timeout_seconds,
            description=f"Loki at {s.loki_url}",
        )
    if s.loki_service:
        return ServiceProxyBackend(
            kube, ServiceRef.parse(s.loki_service), tenant, s.http_timeout_seconds
        )
    return _datasource_backend(s, s.loki_grafana_datasource_uid or "", "Loki", tenant)
