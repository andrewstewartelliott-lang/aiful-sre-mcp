"""Command-line entry point: `aiful-sre-mcp` or `python -m aiful_sre_mcp`."""

from __future__ import annotations

import argparse
import sys

from aiful_sre_mcp import __version__
from aiful_sre_mcp.config import get_settings
from aiful_sre_mcp.server import create_server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="aiful-sre-mcp",
        description="Read-only Kubernetes, Prometheus, Loki and Grafana tools for AI agents.",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help="stdio for a local agent harness (default); http to serve many clients.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind address for http.")
    parser.add_argument("--port", type=int, default=8000, help="Port for http.")
    parser.add_argument("--path", default="/mcp", help="URL path for http.")
    parser.add_argument(
        "--allow-unauthenticated",
        action="store_true",
        help="Serve http without SRE_MCP_HTTP_AUTH_TOKEN or SRE_MCP_HTTP_AUTH_JWKS_URI.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)

    if args.transport == "stdio":
        # stdout carries the protocol; the banner would corrupt it.
        create_server().run(transport="stdio", show_banner=False)
        return

    settings = get_settings()
    has_auth = bool(settings.http_auth_token or settings.http_auth_jwks_uri)
    if not has_auth and not args.allow_unauthenticated:
        sys.exit(
            "Refusing to serve http without auth: anyone who can reach the port could read your "
            "cluster with this server's credentials. Set SRE_MCP_HTTP_AUTH_TOKEN (or "
            "SRE_MCP_HTTP_AUTH_JWKS_URI), or pass --allow-unauthenticated if a proxy in front "
            "already authenticates callers."
        )
    create_server(settings, with_auth=has_auth).run(
        transport="http", host=args.host, port=args.port, path=args.path
    )


if __name__ == "__main__":
    main()
