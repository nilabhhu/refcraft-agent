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
from refcraft.pipeline import (
    _default_run_dir,
    audit_live_site,
    inspect_niche_references,
    run_build_pipeline,
    run_motion_plan_pipeline,
)
from refcraft.schemas import TargetFormat
from refcraft.scroll_frames import MotionBandPlan, MotionPlan, extract_scroll_band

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
    force_rebuild: bool = typer.Option(
        False,
        "--force-rebuild",
        help="Bypass cached DesignSpec JSON and re-synthesize via Gemini even when refs are cached.",
    ),
    include_adb: bool = typer.Option(
        False,
        "--include-adb",
        help="Opt in to capturing an attached Android device screen via adb for apk format.",
    ),
    include_pinterest: bool = typer.Option(
        True,
        "--include-pinterest/--no-pinterest",
        help="Allow Pinterest visual pin search and capture alongside editorial references.",
    ),
    scroll_video: list[str] | None = typer.Option(
        None,
        "--scroll-video",
        help="Repeatable video clip (`clip.mp4` or `Label|Title|clip.mp4`, up to 4) for scroll-scrubbed canvas bands (web).",
    ),
    plan_motion: bool = typer.Option(
        False,
        "--plan-motion",
        "--generate-flow-prompts",
        help="Plan Google Flow video prompts and 60fps kinetic moving-text beats (writes motion_plan.json & flow_prompts.md).",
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
                force_rebuild=force_rebuild,
                include_adb=include_adb,
                include_pinterest=include_pinterest,
                scroll_videos=scroll_video,
                plan_motion=plan_motion,
            )
        )
    except Exception as exc:
        console.print(f"[bold red]RefCraft build failed:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc

    summary_table = Table(title="RefCraft Build Summary", show_header=True, header_style="bold")
    summary_table.add_column("Field", style="cyan", no_wrap=True)
    summary_table.add_column("Value")

    ref_urls = "\n".join(report.get("reference_urls", [])) or "None"
    clone_risk = report.get("clone_risk_score", 0)
    clone_flags = report.get("clone_flags") or []
    originality_text = f"{clone_risk}/10" + (f" ({', '.join(clone_flags)})" if clone_flags else " (original)")

    summary_table.add_row("Format / Niche", f"{report['target_format']} | {report['niche']}")
    summary_table.add_row("Reference URLs", ref_urls)
    summary_table.add_row("Output Artifact", str(report["artifact_path"]))
    summary_table.add_row("DesignSpec JSON", str(report["design_spec_path"]))
    if report.get("sources_path"):
        summary_table.add_row("Sources Log", str(report["sources_path"]))
    if report.get("motion_plan_path"):
        summary_table.add_row("Motion Plan", str(report["motion_plan_path"]))
    if report.get("flow_prompts_path"):
        summary_table.add_row("Flow Prompts", str(report["flow_prompts_path"]))
    if report.get("scroll_bands"):
        summary_table.add_row("Scroll Bands", f"{len(report['scroll_bands'])} band(s)")
    summary_table.add_row("Originality (Clone Risk)", originality_text)
    summary_table.add_row("Final Score", f"{report['final_score']}/10 (passed={report['passed']})")

    rounds_table = Table(title="Visual Self-Critique Rounds", show_header=True, header_style="bold")
    rounds_table.add_column("Round", justify="right")
    rounds_table.add_column("Score", justify="right")
    rounds_table.add_column("Clone Risk", justify="right")
    rounds_table.add_column("Passed")
    rounds_table.add_column("Slop Flags / Fixes")

    for rnd in report.get("rounds", []):
        slop = ", ".join(rnd.get("slop_detected", []))
        c_flags = ", ".join(f"clone:{f}" for f in (rnd.get("clone_flags") or []))
        fixes = "; ".join(
            f"[{issue['severity']}] {issue['area']}: {issue['exact_fix']}"
            for issue in rnd.get("issues", [])
        )
        detail = " | ".join(part for part in (slop, c_flags, fixes) if part) or "Clean"
        rounds_table.add_row(
            str(rnd["round"]),
            f"{rnd['score']}/10",
            f"{rnd.get('clone_risk_score', 0)}/10",
            "YES" if rnd["passed"] else "NO",
            detail,
        )

    console.print(summary_table)
    source_notes = report.get("source_notes") or []
    if source_notes:
        sources_table = Table(title="Reference Sources & Trait Decomposition", show_header=True, header_style="bold")
        sources_table.add_column("URL")
        sources_table.add_column("Dimension")
        sources_table.add_column("Abstracted")
        sources_table.add_column("Deliberately Changed")
        for note in source_notes:
            sources_table.add_row(
                str(note.get("url", "")),
                str(note.get("dimension_borrowed", "")),
                str(note.get("what_was_abstracted", "")),
                str(note.get("what_was_deliberately_changed", "")),
            )
        console.print(sources_table)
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
    force_rebuild: bool = typer.Option(
        False,
        "--force-rebuild",
        help="Bypass cached DesignSpec JSON and re-synthesize via Gemini even when refs are cached.",
    ),
    include_adb: bool = typer.Option(
        False,
        "--include-adb",
        help="Opt in to capturing an attached Android device screen via adb for apk format.",
    ),
    include_pinterest: bool = typer.Option(
        True,
        "--include-pinterest/--no-pinterest",
        help="Allow Pinterest visual pin search and capture alongside editorial references.",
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
                force_rebuild=force_rebuild,
                include_adb=include_adb,
                include_pinterest=include_pinterest,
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
    if spec.source_notes:
        notes_table = Table(title="Reference Trait Decomposition", show_header=True, header_style="bold")
        notes_table.add_column("URL")
        notes_table.add_column("Dimension")
        notes_table.add_column("Abstracted")
        notes_table.add_column("Deliberately Changed")
        for note in spec.source_notes:
            notes_table.add_row(
                note.url,
                note.dimension_borrowed,
                note.what_was_abstracted,
                note.what_was_deliberately_changed,
            )
        console.print(notes_table)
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


@app.command("plan-motion")
def plan_motion_command(
    niche: str = typer.Option(..., "--niche", "-n", help="Niche or aesthetic domain to research."),
    prompt: str = typer.Option(..., "--prompt", "-p", help="Project brief guiding the story bands and motion."),
    bands: int = typer.Option(3, "--bands", min=1, max=4, help="Number of Google Flow scroll bands (1-4)."),
    out: Path | None = typer.Option(None, "--out", "-o", help="Optional output folder for motion_plan.json."),
    urls: str | None = typer.Option(None, "--urls", help="Optional comma-separated custom reference URLs."),
    no_cache: bool = typer.Option(False, "--no-cache", help="Bypass local reference cache."),
    include_pinterest: bool = typer.Option(
        True,
        "--include-pinterest/--no-pinterest",
        help="Allow autonomous Pinterest visual pin search/capture alongside web references.",
    ),
) -> None:
    """Autonomously plan Google Flow prompts and scroll-synced kinetic moving typography."""
    custom_urls = _parse_urls(urls)
    try:
        result = asyncio.run(
            run_motion_plan_pipeline(
                niche=niche,
                user_prompt=prompt,
                band_count=bands,
                custom_urls=custom_urls,
                use_cache=not no_cache,
                include_pinterest=include_pinterest,
                out_dir=out,
            )
        )
    except Exception as exc:
        console.print(f"[bold red]RefCraft plan-motion failed:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc

    motion_plan = result["motion_plan"]
    table = Table(title="Planned Google Flow & Kinetic Typography Bands", show_header=True, header_style="bold")
    table.add_column("Band ID")
    table.add_column("Mode")
    table.add_column("Label")
    table.add_column("Title")
    table.add_column("Beats")
    table.add_column("Google Flow Prompt")

    for band in motion_plan.get("bands", []):
        table.add_row(
            str(band.get("band_id", "")),
            str(band.get("flow_mode", "")),
            str(band.get("label", "")),
            str(band.get("title", "")),
            str(len(band.get("kinetic_beats", []))),
            str(band.get("flow_prompt", ""))[:120],
        )

    console.print(table)
    console.print(f"Motion Plan: {result['motion_plan_path']}")
    console.print(f"Flow Prompts: {result['flow_prompts_path']}")
    console.print(f"DesignSpec: {result['design_spec_path']}")


@app.command("slice-video")
def slice_video_command(
    video: Path = typer.Option(..., "--video", "-v", help="Source video clip (.mp4/.mov/.webm) to slice."),
    out: Path = typer.Option(
        Path("outputs/scroll_pack"),
        "--out",
        "-o",
        help="Destination folder where frames/<band_id>/ and manifest.json will be written.",
    ),
    band_id: str = typer.Option("band-01", "--band-id", help="Slug identifier under frames/ for this band."),
    label: str = typer.Option("01 / SIGNATURE CRAFT", "--label", help="Eyebrow pill label for the stage header."),
    title: str = typer.Option("", "--title", help="Headline for the bottom-left progress card (defaults to filename)."),
    caption: str = typer.Option(
        "Scroll through the sequence or toggle Auto Loop for continuous motion.",
        "--caption",
        help="Short caption displayed inside the progress card.",
    ),
    plan_json: Path | None = typer.Option(
        None,
        "--plan-json",
        help="Optional motion_plan.json path to inherit matching band metadata and kinetic_beats.",
    ),
    fps: int = typer.Option(16, "--fps", min=1, max=60, help="Frame rate sampled via FFmpeg."),
    max_frames: int = typer.Option(96, "--max-frames", min=1, max=300, help="Maximum WebP frames per band."),
    max_width: int = typer.Option(1280, "--max-width", min=128, max=3840, help="Maximum WebP frame width in pixels."),
) -> None:
    """Slice a Google Flow or MP4 clip into progressive WebP scroll frames and manifest.json."""
    resolved_title = title.strip() or video.stem.replace("_", " ").replace("-", " ").strip().title() or "Sequence 01"
    band_plan = MotionBandPlan(
        band_id=band_id,
        label=label,
        title=resolved_title,
        caption=caption,
        flow_mode="cinematic_broll",
        flow_prompt=resolved_title,
        kinetic_beats=[],
    )
    if plan_json is not None and plan_json.is_file():
        loaded_plan = MotionPlan.model_validate_json(plan_json.read_text(encoding="utf-8"))
        matched = next((b for b in loaded_plan.bands if b.band_id == band_id), None)
        if matched is not None:
            band_plan = matched

    try:
        manifest = extract_scroll_band(
            video_path=video,
            band=band_plan,
            out_dir=out,
            fps=fps,
            max_frames=max_frames,
            max_width=max_width,
        )
    except Exception as exc:
        console.print(f"[bold red]RefCraft slice-video failed:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc

    manifest_path = out / "frames" / manifest["band_id"] / "manifest.json"
    console.print(
        f"Sliced [bold]{manifest['frame_count']}[/bold] WebP frame(s) ({manifest['width']}x{manifest['height']}) "
        f"into {manifest_path}."
    )


@app.command("audit-url")
def audit_url_command(
    url: str = typer.Option(..., "--url", help="Live or local dev server URL (e.g. http://localhost:5173)."),
    spec: Path = typer.Option(..., "--spec", help="Path to synthesized design_spec.json."),
    refs: Path | None = typer.Option(None, "--refs", help="Optional reference screenshots directory."),
    out: Path | None = typer.Option(None, "--out", help="Output directory for desktop.png, mobile.png, and audit_report.json."),
) -> None:
    """Audit a live/local web app (React/Vite/Next.js) against DesignSpec and RefCraft quality gates."""
    target_out = out if out is not None else _default_run_dir("web", "live-audit")
    try:
        report = asyncio.run(audit_live_site(url=url, spec_path=spec, out_dir=target_out, ref_dir=refs))
    except Exception as exc:
        console.print(f"[bold red]RefCraft audit-url failed:[/bold red] {exc}")
        raise typer.Exit(code=1) from exc

    summary = Table(title="RefCraft Live Site Audit", show_header=True, header_style="bold")
    summary.add_column("Field", style="cyan", no_wrap=True)
    summary.add_column("Value")
    summary.add_row("URL", str(report["url"]))
    summary.add_row("Final Score", f"{report['final_score']}/10 (passed={report['passed']})")
    summary.add_row("Clone Risk", f"{report['clone_risk_score']}/10")
    summary.add_row("Slop Detected", ", ".join(report.get("slop_detected") or []) or "None")
    summary.add_row("Screenshots", ", ".join(report.get("screenshot_paths") or []))
    summary.add_row("Audit Report", str(report["audit_report_path"]))
    console.print(summary)

    issues = report.get("issues") or []
    if issues:
        issues_table = Table(title="Reported Audit Issues", show_header=True, header_style="bold")
        issues_table.add_column("Severity")
        issues_table.add_column("Area")
        issues_table.add_column("Problem")
        issues_table.add_column("Exact Fix")
        for issue in issues:
            issues_table.add_row(
                str(issue.get("severity", "")),
                str(issue.get("area", "")),
                str(issue.get("problem", "")),
                str(issue.get("exact_fix", "")),
            )
        console.print(issues_table)


__all__ = ["app"]
