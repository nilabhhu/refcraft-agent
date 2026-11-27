"""Universal MCP server exposing RefCraft tools over stdio and Streamable HTTP."""

from __future__ import annotations

import asyncio
import logging
import os
import secrets
import sys
from pathlib import Path
from typing import Any, cast

try:
    from mcp.server.mcpserver import MCPServer as FastMCP  # type: ignore[import-not-found]
    from mcp.server.mcpserver.exceptions import ToolError  # type: ignore[import-not-found]
except ImportError:
    from mcp.server.fastmcp import FastMCP  # type: ignore[import-not-found]
    from mcp.server.fastmcp.exceptions import ToolError  # type: ignore[import-not-found]

from refcraft.builders.base import _summarize_error_line
from refcraft.cache import slugify
from refcraft.config import PROJECT_ROOT, settings
from refcraft.pipeline import (
    _format_output_path,
    audit_live_site,
    inspect_niche_references,
    run_build_pipeline,
    run_motion_plan_pipeline,
)
from refcraft.schemas import TargetFormat
from refcraft.scroll_frames import MotionBandPlan, MotionPlan, extract_scroll_band, parse_scroll_video_spec
from refcraft.search import is_public_http_url

_VALID_FORMATS = ("web", "pdf", "ppt", "apk")
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})

mcp = FastMCP("refcraft")


class RefCraftToolError(ToolError, ValueError):
    """MCP ToolError preserving ValueError compatibility while suppressing server tracebacks."""


def _format_mcp_error(exc: Exception) -> str:
    """Produce a concise, redacted single-line MCP failure reason."""
    summary = _summarize_error_line(exc, max_len=280)
    if isinstance(exc, ValueError):
        return summary
    return f"{type(exc).__name__}: {summary}"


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


def _resolve_and_check_mcp_path(raw_path: str) -> Path:
    """Resolve a local path and block escapes outside PROJECT_ROOT unless explicitly enabled."""
    cleaned = raw_path.strip()
    if not cleaned:
        raise ValueError("Path argument cannot be empty.")
    raw = Path(cleaned)
    candidate = (raw if raw.is_absolute() else PROJECT_ROOT / raw).resolve()
    if not _allow_external_local_refs() and not candidate.is_relative_to(PROJECT_ROOT.resolve()):
        raise ValueError(
            f"Local path outside project root is blocked in MCP mode: {raw_path!r}. "
            "Set REFCRAFT_ALLOW_LOCAL_REFS=1 to allow external local files."
        )
    return candidate


def _validate_mcp_scroll_videos(scroll_videos: list[str] | None) -> list[str] | None:
    """Validate optional scroll-video specs and enforce PROJECT_ROOT confinement."""
    if not scroll_videos:
        return scroll_videos
    if len(scroll_videos) > 4:
        raise ValueError(f"At most 4 scroll bands are supported per page, got {len(scroll_videos)}.")
    normalized: list[str] = []
    for idx, item in enumerate(scroll_videos, start=1):
        _, label, title, caption, media_path = parse_scroll_video_spec(item, idx)
        resolved_media = _resolve_and_check_mcp_path(str(media_path))
        normalized.append(f"{label}|{title}|{caption}|{resolved_media}")
    return normalized


@mcp.tool()
async def refcraft_inspect_refs(
    target_format: str,
    niche: str,
    urls: list[str] | None = None,
    use_cache: bool = True,
    force_rebuild: bool = False,
    include_pinterest: bool = True,
) -> dict[str, Any]:
    """Search, capture, and synthesize a reference-grounded DesignSpec for a target format and niche.

    Args:
        target_format: Output format ('web', 'pdf', 'ppt', or 'apk').
        niche: Domain or aesthetic niche to research (e.g. 'fintech analytics').
        urls: Optional list of custom reference URLs or in-repo PDF/PPTX paths.
        use_cache: Reuse cached captured references and cached DesignSpec when available.
        force_rebuild: Bypass cached DesignSpec JSON and re-synthesize via Gemini.
        include_pinterest: Allow Pinterest visual pin search/capture alongside editorial references.
    """
    try:
        fmt = _validate_format(target_format)
        safe_urls = _validate_mcp_urls(urls)
        refs, spec = await inspect_niche_references(
            target_format=fmt,
            niche=niche,
            custom_urls=safe_urls,
            use_cache=use_cache,
            force_rebuild=force_rebuild,
            include_adb=False,
            include_pinterest=include_pinterest,
        )
        return {
            "target_format": fmt,
            "niche": niche,
            "reference_urls": [ref.url for ref in refs],
            "references": [ref.model_dump() for ref in refs],
            "design_spec": spec.model_dump(),
        }
    except ToolError:
        raise
    except Exception as exc:
        raise RefCraftToolError(_format_mcp_error(exc)) from None


@mcp.tool()
async def refcraft_plan_motion_bands(
    niche: str,
    prompt: str,
    band_count: int = 3,
    out_dir: str = "",
    urls: list[str] | None = None,
    use_cache: bool = True,
    include_pinterest: bool = True,
) -> dict[str, Any]:
    """Autonomously discover niche references, synthesize DesignSpec, and plan Google Flow + kinetic text bands.

    Args:
        niche: Domain or aesthetic niche (e.g. 'architectural acoustic studio').
        prompt: Product/narrative brief guiding the motion bands and kinetic typography.
        band_count: Number of scroll-scrubbed bands to plan (1-4, default 3).
        out_dir: Optional relative/in-repo folder to save design_spec.json, motion_plan.json, and flow_prompts.md.
        urls: Optional override reference URLs or Pinterest pins (leave empty for autonomous discovery).
        use_cache: Reuse cached captured references when available.
        include_pinterest: Include autonomous Pinterest visual moodboard pin discovery.
    """
    try:
        safe_urls = _validate_mcp_urls(urls)
        resolved_out = _resolve_and_check_mcp_path(out_dir) if out_dir.strip() else None
        return await run_motion_plan_pipeline(
            niche=niche,
            user_prompt=prompt,
            band_count=band_count,
            custom_urls=safe_urls,
            use_cache=use_cache,
            include_pinterest=include_pinterest,
            out_dir=resolved_out,
        )
    except ToolError:
        raise
    except Exception as exc:
        raise RefCraftToolError(_format_mcp_error(exc)) from None


@mcp.tool()
async def refcraft_build(
    target_format: str,
    niche: str,
    prompt: str,
    urls: list[str] | None = None,
    max_rounds: int = 2,
    use_cache: bool = True,
    force_rebuild: bool = False,
    include_pinterest: bool = True,
    scroll_videos: list[str] | None = None,
    plan_motion: bool = False,
    generate_flow_prompts: bool = False,
) -> dict[str, Any]:
    """Run the full RefCraft reference-to-critique build pipeline for Web, PDF, PPTX, or APK UI.

    Args:
        target_format: Output format ('web', 'pdf', 'ppt', or 'apk').
        niche: Domain or aesthetic niche for reference research.
        prompt: Specific product/content brief for generation.
        urls: Optional custom reference URLs or in-repo PDF/PPTX files.
        max_rounds: Maximum build + visual self-critique refinement rounds (default 2).
        use_cache: Reuse cached niche references and cached DesignSpec when available.
        force_rebuild: Bypass cached DesignSpec JSON and re-synthesize via Gemini.
        include_pinterest: Allow Pinterest visual pin search/capture alongside editorial references.
        scroll_videos: Optional list (1-4) of video clips (`clip.mp4`, `Label|Title|clip.mp4`, or `manifest.json`) for web scroll bands.
        plan_motion: Plan Google Flow video prompts + kinetic typography beats alongside the build.
        generate_flow_prompts: Deprecated alias for plan_motion.
    """
    try:
        fmt = _validate_format(target_format)
        safe_urls = _validate_mcp_urls(urls)
        safe_videos = _validate_mcp_scroll_videos(scroll_videos)
        return await run_build_pipeline(
            target_format=fmt,
            niche=niche,
            user_prompt=prompt,
            custom_urls=safe_urls,
            max_rounds=max_rounds,
            use_cache=use_cache,
            force_rebuild=force_rebuild,
            include_adb=False,
            include_pinterest=include_pinterest,
            scroll_videos=safe_videos,
            plan_motion=plan_motion or generate_flow_prompts,
        )
    except ToolError:
        raise
    except Exception as exc:
        raise RefCraftToolError(_format_mcp_error(exc)) from None


@mcp.tool()
async def refcraft_prepare_scroll_frames(
    video_path: str,
    band_id: str = "band-01",
    label: str = "01 / SIGNATURE CRAFT",
    title: str = "",
    caption: str = "Scroll through the sequence or toggle Auto Loop for continuous motion.",
    out_dir: str = "outputs/scroll_pack",
    motion_plan_path: str | None = None,
    fps: int = 16,
    max_frames: int = 96,
    max_width: int = 1280,
) -> dict[str, Any]:
    """Slice a local MP4/WebM clip into WebP scroll frames and manifest.json for RefCraft web bands.

    Args:
        video_path: Path to source video clip (.mp4/.mov/.webm) inside project root.
        band_id: Slug identifier for frames/<band_id>/.
        label: Eyebrow pill label displayed above the scroll stage.
        title: Headline for the bottom-left progress card.
        caption: Short caption inside the bottom-left progress card.
        out_dir: Output root directory inside project root (default outputs/scroll_pack).
        motion_plan_path: Optional in-repo path to motion_plan.json to attach planned kinetic_beats for band_id.
        fps: Frame extraction rate (default 16).
        max_frames: Maximum WebP frames per band (default 96).
        max_width: Maximum frame pixel width (default 1280).
    """
    try:
        resolved_video = _resolve_and_check_mcp_path(video_path)
        resolved_out = _resolve_and_check_mcp_path(out_dir)
        resolved_title = title.strip() or resolved_video.stem.replace("_", " ").replace("-", " ").strip().title()

        band_plan = MotionBandPlan(
            band_id=band_id,
            label=label,
            title=resolved_title,
            caption=caption,
            flow_mode="cinematic_broll",
            flow_prompt=resolved_title,
            kinetic_beats=[],
        )
        if motion_plan_path and motion_plan_path.strip():
            resolved_plan = _resolve_and_check_mcp_path(motion_plan_path)
            if resolved_plan.is_file():
                loaded_plan = MotionPlan.model_validate_json(resolved_plan.read_text(encoding="utf-8"))
                target_slug = slugify(band_id, max_length=32, context="band")
                matched = next(
                    (
                        b
                        for b in loaded_plan.bands
                        if b.band_id == band_id or slugify(b.band_id, max_length=32, context="band") == target_slug
                    ),
                    None,
                )
                if matched is not None:
                    band_plan = matched

        manifest = await asyncio.to_thread(
            extract_scroll_band,
            resolved_video,
            band_plan,
            resolved_out,
            fps=fps,
            max_frames=max_frames,
            max_width=max_width,
        )
        manifest_path = resolved_out / "frames" / manifest["band_id"] / "manifest.json"
        return {
            **manifest,
            "manifest_path": _format_output_path(manifest_path),
        }
    except ToolError:
        raise
    except Exception as exc:
        raise RefCraftToolError(_format_mcp_error(exc)) from None


@mcp.tool()
async def refcraft_audit_site(
    url: str,
    spec_path: str,
    out_dir: str,
    ref_dir: str | None = None,
) -> dict[str, Any]:
    """Audit a running React/Vite/Next.js dev server or live URL against DesignSpec and return audit_report.json.

    Args:
        url: Live or local dev server URL (e.g. 'http://localhost:5173').
        spec_path: Path to design_spec.json produced by refcraft_inspect_refs.
        out_dir: Output directory where desktop.png, mobile.png, and audit_report.json will be saved.
        ref_dir: Optional directory containing reference PNG screenshots for clone-risk comparison.
    """
    try:
        resolved_spec = _resolve_and_check_mcp_path(spec_path)
        resolved_out = _resolve_and_check_mcp_path(out_dir)
        resolved_refs = _resolve_and_check_mcp_path(ref_dir) if (ref_dir and ref_dir.strip()) else None
        return await audit_live_site(
            url=url,
            spec_path=resolved_spec,
            out_dir=resolved_out,
            ref_dir=resolved_refs,
        )
    except ToolError:
        raise
    except Exception as exc:
        raise RefCraftToolError(_format_mcp_error(exc)) from None


def _configure_stdio_streams() -> None:
    """Force UTF-8 on stdio streams and ensure all Python logging goes to stderr, never stdout."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    root_logger = logging.getLogger()
    for handler in list(root_logger.handlers):
        if isinstance(handler, logging.StreamHandler) and getattr(handler, "stream", None) is sys.stdout:
            handler.setStream(sys.stderr)
    if not root_logger.handlers:
        stderr_handler = logging.StreamHandler(sys.stderr)
        stderr_handler.setFormatter(logging.Formatter("%(levelname)s %(name)s: %(message)s"))
        root_logger.addHandler(stderr_handler)
        root_logger.setLevel(logging.WARNING)


def run_stdio() -> None:
    """Launch the RefCraft MCP server over stdio (entry point for refcraft-mcp)."""
    _configure_stdio_streams()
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
    "refcraft_audit_site",
    "refcraft_inspect_refs",
    "refcraft_plan_motion_bands",
    "refcraft_build",
    "refcraft_prepare_scroll_frames",
    "run_stdio",
    "run_http",
]


if __name__ == "__main__":
    run_stdio()
