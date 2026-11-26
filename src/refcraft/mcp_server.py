"""Universal MCP server exposing RefCraft tools over stdio and Streamable HTTP."""

from __future__ import annotations

import os
import secrets
from pathlib import Path
from typing import Any, cast

try:
    from mcp.server.fastmcp import FastMCP  # type: ignore[import-not-found]
except ImportError:
    from mcp.server.mcpserver import MCPServer as FastMCP

from refcraft.config import PROJECT_ROOT, settings
from refcraft.pipeline import inspect_niche_references, run_build_pipeline
from refcraft.schemas import TargetFormat
from refcraft.search import is_public_http_url

_VALID_FORMATS = ("web", "pdf", "ppt", "apk")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

mcp = FastMCP("refcraft")


def _validate_format(target_format: str) -> TargetFormat:
    normalized = target_format.strip().lower()
    if normalized not in _VALID_FORMATS:
        raise ValueError(
            f"Unsupported target_format {target_format!r}; expected one of {', '.join(_VALID_FORMATS)}."
        )
    return cast(TargetFormat, normalized)


def _allow_external_local_refs() -> bool:
    if bool(getattr(settings, "REFCRAFT_ALLOW_LOCAL_REFS", False)):
        return True
    return os.environ.get("REFCRAFT_ALLOW_LOCAL_REFS", "").strip().lower() in {"1", "true", "yes", "on"}


def _validate_mcp_urls(urls: list[str] | None) -> list[str] | None:
    """Block internal SSRF URLs and out-of-repo local files in MCP mode unless enabled."""
    if not urls:
        return urls
    allow_external = _allow_external_local_refs()
    root_resolved = PROJECT_ROOT.resolve()

    for raw in urls:
        item = raw.strip()
        if not item:
            continue
        lower = item.lower()
        if lower.startswith(("http://", "https://")):
            if not allow_external and not is_public_http_url(item):
                raise ValueError(
                    f"Non-public/loopback HTTP URL is blocked in MCP mode: {raw!r}. "
                    "Set REFCRAFT_ALLOW_LOCAL_REFS=1 to allow local targets."
                )
            continue
        if allow_external:
            continue
        candidate = Path(item).resolve()
        if not candidate.is_relative_to(root_resolved):
            raise ValueError(
                f"Local reference path outside project root is blocked in MCP mode: {raw!r}. "
                "Set REFCRAFT_ALLOW_LOCAL_REFS=1 to allow external local files."
            )
    return urls


@mcp.tool()
async def refcraft_inspect_refs(
    target_format: str,
    niche: str,
    urls: list[str] | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Search, capture, and synthesize a reference-grounded DesignSpec for a target format and niche.

    Args:
        target_format: Output format ('web', 'pdf', 'ppt', or 'apk').
        niche: Domain or aesthetic niche to research (e.g. 'fintech analytics').
        urls: Optional list of custom reference URLs or in-repo PDF/PPTX paths.
        use_cache: Reuse cached captured references when available.
    """
    fmt = _validate_format(target_format)
    safe_urls = _validate_mcp_urls(urls)
    refs, spec = await inspect_niche_references(
        target_format=fmt,
        niche=niche,
        custom_urls=safe_urls,
        use_cache=use_cache,
        include_adb=False,
    )
    return {
        "target_format": fmt,
        "niche": niche,
        "reference_urls": [ref.url for ref in refs],
        "references": [ref.model_dump() for ref in refs],
        "design_spec": spec.model_dump(),
    }


@mcp.tool()
async def refcraft_build(
    target_format: str,
    niche: str,
    prompt: str,
    urls: list[str] | None = None,
    max_rounds: int = 2,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Run the full RefCraft reference-to-critique build pipeline for Web, PDF, PPTX, or APK UI.

    Args:
        target_format: Output format ('web', 'pdf', 'ppt', or 'apk').
        niche: Domain or aesthetic niche for reference research.
        prompt: Specific product/content brief for generation.
        urls: Optional custom reference URLs or in-repo PDF/PPTX files.
        max_rounds: Maximum build + visual self-critique refinement rounds (default 2).
        use_cache: Reuse cached niche references when available.
    """
    fmt = _validate_format(target_format)
    safe_urls = _validate_mcp_urls(urls)
    return await run_build_pipeline(
        target_format=fmt,
        niche=niche,
        user_prompt=prompt,
        custom_urls=safe_urls,
        max_rounds=max_rounds,
        use_cache=use_cache,
        include_adb=False,
    )


def run_stdio() -> None:
    """Launch the RefCraft MCP server over stdio (entry point for refcraft-mcp)."""
    mcp.run(transport="stdio")


def _wrap_bearer_auth(asgi_app: Any, expected_token: str) -> Any:
    """Protect an ASGI HTTP MCP endpoint with Bearer token authentication."""
    expected_bytes = f"Bearer {expected_token}".encode("utf-8")

    async def auth_middleware(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") == "http":
            headers = {k.lower(): v for k, v in scope.get("headers", [])}
            auth_header = headers.get(b"authorization", b"")
            if not secrets.compare_digest(auth_header, expected_bytes):
                await send(
                    {
                        "type": "http.response.start",
                        "status": 401,
                        "headers": [
                            (b"content-type", b"application/json"),
                            (b"www-authenticate", b"Bearer"),
                        ],
                    }
                )
                await send({"type": "http.response.body", "body": b'{"error":"Unauthorized"}'})
                return
        await asgi_app(scope, receive, send)

    return auth_middleware


def run_http(host: str = "127.0.0.1", port: int = 8765) -> None:
    """Launch the RefCraft MCP server over Streamable HTTP (/mcp)."""
    http_token = (settings.REFCRAFT_HTTP_TOKEN or os.environ.get("REFCRAFT_HTTP_TOKEN", "")).strip()
    is_loopback = host.strip().lower() in _LOOPBACK_HOSTS
    if not is_loopback and not http_token:
        raise ValueError(
            f"REFCRAFT_HTTP_TOKEN must be set before binding Streamable HTTP MCP to non-loopback host {host!r}."
        )

    if http_token and hasattr(mcp, "streamable_http_app"):
        import uvicorn

        app = mcp.streamable_http_app(streamable_http_path="/mcp", host=host)
        uvicorn.run(_wrap_bearer_auth(app, http_token), host=host, port=port, log_level="info")
        return

    if hasattr(mcp.settings, "host"):
        setattr(mcp.settings, "host", host)
        setattr(mcp.settings, "port", port)
        mcp.run(transport="streamable-http")
    else:
        mcp.run(transport="streamable-http", host=host, port=port)


__all__ = [
    "mcp",
    "refcraft_inspect_refs",
    "refcraft_build",
    "run_stdio",
    "run_http",
]
