"""Typer + Rich command-line interface for RefCraft."""

from __future__ import annotations

import asyncio
from enum import Enum
from pathlib import Path
from typing import cast

import typer
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from refcraft.cache import (
    clear_pinned_refs,
    get_pinned_dir,
    load_pinned_refs,
    pin_image_reference,
    save_pinned_refs,
)
from refcraft.capture import capture_references
from refcraft.mcp_server import run_http, run_stdio
from refcraft.pipeline import inspect_niche_references, run_build_pipeline
from refcraft.schemas import TargetFormat

app = typer.Typer(
    name="refcraft",
    help="RefCraft: Reference-driven anti-slop AI agent",
    no_args_is_help=True,
)
console = Console()


class FormatChoice(str, Enum):
    """Supported RefCraft output formats."""

    web = "web"
    pdf = "pdf"
    ppt = "ppt"
    apk = "apk"


class TransportChoice(str, Enum):
    """Supported MCP server transports."""

    stdio = "stdio"
    streamable_http = "streamable-http"


def _parse_urls(urls: str | None) -> list[str] | None:
    """Split optional comma-separated URLs into a clean list or None."""
    if not urls or not urls.strip():
        return None
    parsed = [part.strip() for part in urls.split(",") if part.strip()]
    return parsed or None


@app.command("build")
def build_command(
    target_format: FormatChoice = typer.Option(
        ...,
        "--format",
        "-f",
        help="Target artifact format [web|pdf|ppt|apk].",
        case_sensitive=False,
    ),
    niche: str = typer.Option(..., "--niche", "-n", help="Niche or aesthetic domain to research."),
    prompt: str = typer.Option(..., "--prompt", "-p", help="Specific build brief or content prompt."),
    urls: str | None = typer.Option(
        None,
        "--urls",
        help="Optional comma-separated custom reference URLs or local PDF/PPTX paths.",
    ),
    max_rounds: int = typer.Option(
        2,
        "--max-rounds",
        min=1,
        max=5,
        help="Maximum build + visual critique refinement rounds.",
    ),
    no_cache: bool = typer.Option(
        False,
        "--no-cache",
        help="Bypass local reference cache and capture fresh references.",
    ),
    include_adb: bool = typer.Option(
        False,
        "--include-adb",
        help="Opt in to capturing an attached Android device screen via adb for apk format.",
    ),
) -> None:
    """Research niche references, synthesize a DesignSpec, build output, and self-critique."""
    fmt = cast(TargetFormat, target_format.value)
    custom_urls = _parse_urls(urls)

    try:
        report = asyncio.run(
            run_build_pipeline(
                target_format=fmt,
                niche=niche,
                user_prompt=prompt,
                custom_urls=custom_urls,
                max_rounds=max_rounds,
                use_cache=not no_cache,
                include_adb=include_adb,
            )
        )
    except Exception as exc:
        console.print(f"[bold red]RefCraft build failed:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc

    summary_table = Table(title="RefCraft Build Summary", show_header=True, header_style="bold")
    summary_table.add_column("Field", style="cyan", no_wrap=True)
    summary_table.add_column("Value")

    ref_urls = "\n".join(report.get("reference_urls", [])) or "None"
    summary_table.add_row("Format / Niche", f"{report['target_format']} | {report['niche']}")
    summary_table.add_row("Reference URLs", ref_urls)
    summary_table.add_row("Output Artifact", str(report["artifact_path"]))
    summary_table.add_row("DesignSpec JSON", str(report["design_spec_path"]))
    summary_table.add_row("Final Score", f"{report['final_score']}/10 (passed={report['passed']})")

    rounds_table = Table(title="Visual Self-Critique Rounds", show_header=True, header_style="bold")
    rounds_table.add_column("Round", justify="right")
    rounds_table.add_column("Score", justify="right")
    rounds_table.add_column("Passed")
    rounds_table.add_column("Slop Flags / Fixes")

    for rnd in report.get("rounds", []):
        slop = ", ".join(rnd.get("slop_detected", []))
        fixes = "; ".join(
            f"[{issue['severity']}] {issue['area']}: {issue['exact_fix']}"
            for issue in rnd.get("issues", [])
        )
        detail = " | ".join(part for part in (slop, fixes) if part) or "Clean"
        rounds_table.add_row(
            str(rnd["round"]),
            f"{rnd['score']}/10",
            "YES" if rnd["passed"] else "NO",
            detail,
        )

    console.print(summary_table)
    console.print(rounds_table)
    if report.get("warning"):
        console.print(f"[yellow]Warning:[/yellow] {report['warning']}")


@app.command("inspect-refs")
def inspect_refs_command(
    target_format: FormatChoice = typer.Option(
        ...,
        "--format",
        "-f",
        help="Target artifact format [web|pdf|ppt|apk].",
        case_sensitive=False,
    ),
    niche: str = typer.Option(..., "--niche", "-n", help="Niche or domain to inspect."),
    urls: str | None = typer.Option(
        None,
        "--urls",
        help="Optional comma-separated custom reference URLs or local PDF/PPTX paths.",
    ),
    no_cache: bool = typer.Option(
        False,
        "--no-cache",
        help="Bypass local reference cache and capture fresh references.",
    ),
    include_adb: bool = typer.Option(
        False,
        "--include-adb",
        help="Opt in to capturing an attached Android device screen via adb for apk format.",
    ),
) -> None:
    """Capture niche references and print extracted design tokens plus synthesized DesignSpec."""
    fmt = cast(TargetFormat, target_format.value)
    custom_urls = _parse_urls(urls)

    try:
        refs, spec = asyncio.run(
            inspect_niche_references(
                target_format=fmt,
                niche=niche,
                custom_urls=custom_urls,
                use_cache=not no_cache,
                include_adb=include_adb,
            )
        )
    except Exception as exc:
        console.print(f"[bold red]RefCraft inspect-refs failed:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc

    refs_table = Table(title="Extracted Reference Styles", show_header=True, header_style="bold")
    refs_table.add_column("URL")
    refs_table.add_column("Fonts")
    refs_table.add_column("Colors")
    refs_table.add_column("Layout")

    for ref in refs:
        refs_table.add_row(
            ref.url,
            ", ".join(ref.fonts[:4]) or "—",
            ", ".join(ref.colors_hex[:6]) or "—",
            ref.layout_summary[:100] or "—",
        )

    console.print(refs_table)
    console.print(Panel(spec.model_dump_json(indent=2), title="Synthesized DesignSpec", expand=False))


@app.command("serve-mcp")
def serve_mcp_command(
    transport: TransportChoice = typer.Option(
        TransportChoice.stdio,
        "--transport",
        help="MCP transport [stdio|streamable-http].",
        case_sensitive=False,
    ),
    host: str = typer.Option("127.0.0.1", "--host", help="Bind host for streamable-http transport."),
    port: int = typer.Option(8765, "--port", min=1, max=65535, help="Bind port for streamable-http transport."),
) -> None:
    """Launch the universal RefCraft MCP server for Antigravity, Claude, and ChatGPT."""
    if transport == TransportChoice.stdio:
        run_stdio()
    else:
        console.print(f"Starting RefCraft MCP Streamable HTTP server on http://{host}:{port}/mcp")
        run_http(host=host, port=port)


@app.command("ui")
def ui_command(
    host: str = typer.Option("127.0.0.1", "--host", help="Bind host for local dashboard UI."),
    port: int = typer.Option(8780, "--port", min=1, max=65535, help="Bind port for local dashboard UI."),
    no_open: bool = typer.Option(False, "--no-open", help="Do not automatically open the browser tab."),
) -> None:
    """Launch the local RefCraft Web UI workbench to browse outputs and trigger builds."""
    from refcraft.dashboard import run_dashboard

    console.print(f"Starting RefCraft Workbench UI on http://{host}:{port}/")
    try:
        run_dashboard(host=host, port=port, open_browser=not no_open)
    except ValueError as exc:
        console.print(f"[red]{exc}[/red]")
        raise typer.Exit(code=2) from exc


@app.command("pin-ref")
def pin_ref_command(
    target_format: FormatChoice = typer.Option(
        ...,
        "--format",
        "-f",
        help="Target artifact format [web|pdf|ppt|apk].",
        case_sensitive=False,
    ),
    niche: str = typer.Option(..., "--niche", "-n", help="Niche identifier to associate with this golden reference."),
    source: str | None = typer.Option(
        None,
        "--source",
        "-s",
        help="Local image (.png/.jpg/.webp), .pdf/.pptx path, or HTTP(S) URL to pin into the golden bank.",
    ),
    title: str = typer.Option("", "--title", help="Optional descriptive label for the pinned reference."),
    clear: bool = typer.Option(False, "--clear", help="Clear all pinned references for this format and niche."),
) -> None:
    """Save or clear bot-proof golden reference screenshots/documents for reliable reuse."""
    fmt = cast(TargetFormat, target_format.value)
    if clear:
        removed = clear_pinned_refs(fmt, niche)
        console.print(
            f"Cleared pinned references for ({fmt}, {niche!r})." if removed else "No pinned references found to clear."
        )
        return

    if not source or not source.strip():
        existing = load_pinned_refs(fmt, niche)
        console.print(f"Found {len(existing)} pinned reference(s) for ({fmt}, {niche!r}).")
        for idx, ref in enumerate(existing, start=1):
            console.print(f"  {idx}. {ref.title or ref.url} ({', '.join(ref.screenshot_paths)})")
        return

    raw = source.strip()
    lower = raw.lower()
    if lower.startswith(("http://", "https://")) or Path(raw).suffix.lower() in {".pdf", ".pptx"}:
        pinned_dir = get_pinned_dir(fmt, niche)
        captured = asyncio.run(capture_references([raw], fmt, pinned_dir))
        if not captured:
            console.print(f"[bold red]Could not capture reference:[/bold red] {raw}")
            raise typer.Exit(code=1)
        existing = load_pinned_refs(fmt, niche)
        seen = {r.url for r in existing}
        merged = [*existing, *(r for r in captured if r.url not in seen)]
        save_pinned_refs(fmt, niche, merged)
        console.print(f"Pinned {len(captured)} reference(s) for ({fmt}, {niche!r}).")
        return

    img_path = Path(raw)
    if img_path.suffix.lower() in {".png", ".jpg", ".jpeg", ".webp"}:
        entry = pin_image_reference(fmt, niche, img_path, title=title)
        console.print(f"Pinned image reference {entry.url} ({len(entry.colors_hex)} colors sampled).")
        return

    console.print(f"[bold red]Unsupported source format:[/bold red] {raw}")
    raise typer.Exit(code=2)


__all__ = ["app"]
