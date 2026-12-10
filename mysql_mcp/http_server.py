"""Remote MySQL MCP server using Streamable HTTP."""

from __future__ import annotations

import hmac
import os
import sys
from typing import Any

import uvicorn
from mcp.server.transport_security import TransportSecuritySettings

from .config import get_settings
from .logging_setup import configure_logging, get_logger
from .server import build_server


class BearerAuthMiddleware:
    """Protect MCP endpoints with a Bearer token."""

    def __init__(self, app: Any, token: str):
        self.app = app
        self.token = token

    async def __call__(self, scope: dict, receive: Any, send: Any):
        if scope["type"] == "lifespan":
            await self.app(scope, receive, send)
            return

        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")

        # Public health-check endpoint
        if path == "/health":
            await send({
                "type": "http.response.start",
                "status": 200,
                "headers": [(b"content-type", b"application/json")],
            })
            await send({
                "type": "http.response.body",
                "body": b'{"status":"ok"}',
            })
            return

        # Bearer token authentication
        headers = dict(scope.get("headers", []))
        auth_header = headers.get(b"authorization", b"").decode("utf-8")

        expected = f"Bearer {self.token}"

        if not hmac.compare_digest(auth_header, expected):
            await send({
                "type": "http.response.start",
                "status": 401,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"www-authenticate", b"Bearer"),
                ],
            })
            await send({
                "type": "http.response.body",
                "body": b'{"error":"Unauthorized"}',
            })
            return

        await self.app(scope, receive, send)


def main() -> None:
    settings = get_settings()

    # Read token from Pydantic Settings (.env)
    token = settings.mcp_auth_token.get_secret_value().strip()

    if len(token) < 32:
        print(
            "Configuration error: MCP_AUTH_TOKEN must contain at least 32 characters.",
            file=sys.stderr,
        )
        raise SystemExit(2)

    host = "0.0.0.0"
    port = int(os.environ.get("PORT", "8000"))

    configure_logging(
        settings.mcp_log_level,
        settings.mcp_log_file or None,
    )

    logger = get_logger()

    server, services = build_server(settings)

    external_hostname = os.environ.get("RENDER_EXTERNAL_HOSTNAME", "")

    allowed_hosts = [
        "localhost:*",
        "127.0.0.1:*",
    ]

    if external_hostname:
        allowed_hosts.append(f"{external_hostname}:*")

    security = TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=allowed_hosts,
    )

    mcp_app = server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
        transport_security=security,
        host=host,
    )

    app = BearerAuthMiddleware(mcp_app, token)

    logger.info(
        "Starting remote MySQL MCP server",
        extra={
            "operation": "startup",
            "status": "starting",
            "database": settings.db_name,
        },
    )

    logger.info(
        "Enabled tools: %s",
        ", ".join(sorted(services.permissions.enabled_tools)),
    )

    try:
        uvicorn.run(
            app,
            host=host,
            port=port,
            log_level=settings.mcp_log_level.lower(),
        )
    finally:
        services.db.close()


if __name__ == "__main__":
    main()