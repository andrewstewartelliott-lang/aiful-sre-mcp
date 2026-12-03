"""Runtime configuration, read from SRE_MCP_* environment variables or a .env file."""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BUNDLED_RUNBOOK_DIR = Path(__file__).parent / "runbooks"

# namespace/service:port, optionally with a scheme: monitoring/https:prometheus:9090
_SERVICE_REF = re.compile(
    r"^(?P<namespace>[a-z0-9]([-a-z0-9]*[a-z0-9])?)/"
    r"(?P<service>(https?:)?[a-z0-9]([-a-z0-9]*[a-z0-9])?(:[a-z0-9-]+)?)$"
)


@dataclass(frozen=True)
class ServiceRef:
    """A Kubernetes Service reached through the API server's service proxy."""

    namespace: str
    service: str  # "name:port", optionally prefixed "https:"

    @classmethod
    def parse(cls, value: str) -> ServiceRef:
        m = _SERVICE_REF.match(value.strip())
        if not m:
            raise ValueError(
                f"invalid service reference {value!r}; expected namespace/service:port, "
                "e.g. monitoring/prometheus-operated:9090"
            )
        return cls(m["namespace"], m["service"])

    def __str__(self) -> str:
        return f"{self.namespace}/{self.service}"


class Settings(BaseSettings):
    """Kubernetes is always on. Prometheus, Loki and Grafana switch on when configured.

    Prometheus and Loki can each be reached one of three ways (first one set wins):
      *_URL                      a direct URL (in-cluster DNS when the server runs in the cluster)
      *_SERVICE                  namespace/service:port through the Kubernetes API service proxy,
                                 using your kubeconfig credentials: no port-forward needed
      *_GRAFANA_DATASOURCE_UID   through Grafana's datasource proxy (needs SRE_MCP_GRAFANA_URL)
    """

    model_config = SettingsConfigDict(
        env_prefix="SRE_MCP_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # --- Kubernetes ----------------------------------------------------------
    kubeconfig: str | None = Field(
        None, description="Path to a kubeconfig. Default: ~/.kube/config"
    )
    kube_context: str | None = Field(None, description="kubeconfig context to use.")
    kube_in_cluster: bool | None = Field(
        None, description="Force (true) or forbid (false) in-cluster auth. Default: auto-detect."
    )
    kube_request_timeout_seconds: float = Field(30.0, gt=0, le=300)
    log_max_lines: int = Field(2000, ge=1, le=20_000)

    # --- Shared HTTP settings -----------------------------------------------
    http_timeout_seconds: float = Field(30.0, gt=0, le=300)

    # --- Prometheus ----------------------------------------------------------
    prometheus_url: str | None = None
    prometheus_service: str | None = None
    prometheus_grafana_datasource_uid: str | None = None
    prometheus_token: SecretStr | None = None
    prometheus_verify_tls: bool = True

    # --- Loki ----------------------------------------------------------------
    loki_url: str | None = None
    loki_service: str | None = None
    loki_grafana_datasource_uid: str | None = None
    loki_token: SecretStr | None = None
    loki_tenant: str | None = Field(
        None, description="Sent as X-Scope-OrgID for multi-tenant Loki."
    )
    loki_verify_tls: bool = True

    # --- Grafana -------------------------------------------------------------
    grafana_url: str | None = None
    grafana_token: SecretStr | None = Field(None, description="Grafana service account token.")
    grafana_org_id: int | None = None
    grafana_verify_tls: bool = True

    # --- Runbooks ------------------------------------------------------------
    runbook_dir: Path = Field(BUNDLED_RUNBOOK_DIR, description="Directory of *.md runbooks.")

    # --- Auth for the HTTP transport ----------------------------------------
    http_auth_token: SecretStr | None = Field(
        None, description="Shared bearer token clients must send when using --transport http."
    )
    http_auth_jwks_uri: str | None = Field(
        None, description="Validate OIDC JWTs against this JWKS."
    )
    http_auth_issuer: str | None = None
    http_auth_audience: str | None = None

    @field_validator("prometheus_service", "loki_service")
    @classmethod
    def _check_service(cls, v: str | None) -> str | None:
        if v:
            ServiceRef.parse(v)
        return v or None

    @property
    def prometheus_enabled(self) -> bool:
        return bool(
            self.prometheus_url
            or self.prometheus_service
            or (self.prometheus_grafana_datasource_uid and self.grafana_url)
        )

    @property
    def loki_enabled(self) -> bool:
        return bool(
            self.loki_url
            or self.loki_service
            or (self.loki_grafana_datasource_uid and self.grafana_url)
        )

    @property
    def grafana_enabled(self) -> bool:
        return bool(self.grafana_url)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
