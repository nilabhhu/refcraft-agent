"""Shared end-to-end RefCraft pipeline orchestrator used by both CLI and MCP server."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from google import genai
from PIL import Image

from playwright.async_api import TimeoutError as PlaywrightTimeoutError, async_playwright

from refcraft.builders import build_apk, build_pdf, build_ppt, build_web
from refcraft.builders.base import _is_model_daily_exhausted, redact_sensitive_text, resolve_gemini_model
from refcraft.cache import (
    get_cache_dir,
    get_pinned_dir,
    load_cached_design_spec,
    load_cached_refs,
    load_pinned_refs,
    save_cached_design_spec,
    save_cached_refs,
    slugify,
)
from refcraft.capture import capture_local_apk_screen, capture_references
from refcraft.config import PROJECT_ROOT, settings
from refcraft.critic import critique_output, render_artifact_to_pngs
from refcraft.quality_gate import (
    _DOM_BOX_SLOP_JS,
    _WEB_TYPOGRAPHY_JS,
    _box_slop_issues_from_metrics,
    audit_html_slop,
    audit_palette_contrast,
    audit_web_typography_metrics,
    run_deterministic_quality_gate,
)
from refcraft.schemas import CritiqueIssue, CritiqueResult, DesignSpec, ExtractedStyles, TargetFormat
from refcraft.scroll_frames import (
    MotionBandPlan,
    MotionPlan,
    extract_scroll_band,
    parse_scroll_video_spec,
    plan_motion_bands,
)
from refcraft.search import find_niche_references
from refcraft.synthesizer import synthesize_design_spec

logger = logging.getLogger(__name__)


def _format_output_path(path: Path) -> str:
    """Prefer a repo-relative POSIX path when inside PROJECT_ROOT; otherwise return POSIX string."""
    resolved = path.resolve()
    root = PROJECT_ROOT.resolve()
    try:
        return resolved.relative_to(root).as_posix()
    except ValueError:
        return resolved.as_posix()


def _render_sources_markdown(
    *,
    niche: str,
    target_format: TargetFormat,
    reference_urls: list[str],
    spec: DesignSpec,
    critique: CritiqueResult,
) -> str:
    """Build a human-readable SOURCES.md transparency and originality audit report."""
    lines = [
        f"# RefCraft Sources & Originality Report",
        "",
        f"- **Target Format:** `{target_format}`",
        f"- **Niche:** {redact_sensitive_text(niche)}",
        f"- **Final Quality Score:** {critique.score}/10 (passed={critique.passed})",
        f"- **Clone Risk Score:** {critique.clone_risk_score}/10",
    ]
    if critique.clone_flags:
        lines.append(
            "- **Clone Flags:** " + "; ".join(redact_sensitive_text(flag) for flag in critique.clone_flags)
        )
    else:
        lines.append("- **Clone Flags:** None detected")

    lines.extend(["", "## Reference Trait Decomposition", ""])

    noted_urls: set[str] = set()
    for idx, note in enumerate(spec.source_notes, start=1):
        clean_url = redact_sensitive_text(note.url)
        noted_urls.add(note.url)
        lines.extend(
            [
                f"### {idx}. {clean_url}",
                f"- **Dimension Borrowed:** `{note.dimension_borrowed}`",
                f"- **What Was Abstracted:** {redact_sensitive_text(note.what_was_abstracted)}",
                f"- **What Was Deliberately Changed:** {redact_sensitive_text(note.what_was_deliberately_changed)}",
                "",
            ]
        )

    remaining_urls = [url for url in reference_urls if url not in noted_urls]
    if remaining_urls:
        start_idx = len(spec.source_notes) + 1
        for offset, url in enumerate(remaining_urls):
            clean_url = redact_sensitive_text(url)
            lines.extend(
                [
                    f"### {start_idx + offset}. {clean_url}",
                    "- **Dimension Borrowed:** `layout_rhythm` (summary-level inspection)",
                    "- **What Was Abstracted:** High-level structural pacing and density balance.",
                    "- **What Was Deliberately Changed:** Typography pairing, hue-shifted accent palette, hero geometry, and copy.",
                    "",
                ]
            )
    elif not spec.source_notes:
        lines.append("_No external reference URLs were used; design tokens were synthesized from first principles._")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


# Scroll the whole page in steps so lazy images and scroll-triggered (whileInView /
# IntersectionObserver) sections render before the full-page capture, then return to top.
_AUTO_SCROLL_JS = """async () => {
    const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
    const step = Math.max(200, Math.floor(window.innerHeight * 0.8));
    for (let i = 0; i < 60; i++) {
        const before = window.scrollY;
        window.scrollBy(0, step);
        await sleep(140);
        const atBottom = window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 2;
        if (atBottom || window.scrollY === before) break;
    }
    await sleep(400);
    window.scrollTo(0, 0);
    await sleep(300);
    return { pageHeight: document.documentElement.scrollHeight };
}"""

# Per-viewport slicing of the full-page capture for the critic: (base slice height, max slices).
_AUDIT_SLICE_PLAN: dict[str, tuple[int, int]] = {"desktop": (1800, 8), "mobile": (1688, 10)}


def _slice_fullpage_png(full_png: Path, out_dir: Path, label: str) -> list[Path]:
    """Cut a full-page screenshot into top-to-bottom slices; grow slice height rather than drop content."""
    base_height, max_slices = _AUDIT_SLICE_PLAN[label]
    slices: list[Path] = []
    with Image.open(full_png) as img:
        width, height = img.size
        slice_height = max(base_height, -(-height // max_slices))
        top = 0
        idx = 1
        while top < height and idx <= max_slices:
            bottom = min(height, top + slice_height)
            slice_path = out_dir / f"{label}_section_{idx:02d}.png"
            img.crop((0, top, width, bottom)).save(slice_path)
            slices.append(slice_path)
            top = bottom
            idx += 1
    return slices


def _default_run_dir(target_format: TargetFormat, niche: str) -> Path:
    """Create a deterministic timestamped run directory under OUTPUT_DIR."""
    base_out = settings.resolve_dir(settings.OUTPUT_DIR)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    niche_slug = slugify(niche, max_length=32, context=target_format)
    run_dir = base_out / f"{stamp}_{target_format}_{niche_slug}"
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir


async def inspect_niche_references(
    target_format: TargetFormat,
    niche: str,
    user_prompt: str = "",
    custom_urls: list[str] | None = None,
    use_cache: bool = True,
    force_rebuild: bool = False,
    include_adb: bool = False,
    include_pinterest: bool = True,
    out_dir: Path | None = None,
    client: genai.Client | None = None,
) -> tuple[list[ExtractedStyles], DesignSpec]:
    """Run Stage 1-3 (Search, Capture/Cache, DesignSpec Synthesis) and return refs + spec."""
    pinned_refs: list[ExtractedStyles] = [] if custom_urls else load_pinned_refs(target_format, niche)
    refs: list[ExtractedStyles] | None = None
    if len(pinned_refs) >= 3:
        refs = pinned_refs[:3]
    elif use_cache and not custom_urls:
        cached = load_cached_refs(target_format, niche)
        if cached:
            seen_urls = {r.url for r in pinned_refs}
            refs = [*pinned_refs, *(r for r in cached if r.url not in seen_urls)][:3]

    if refs is None:
        needed = 3 if custom_urls else max(1, 3 - len(pinned_refs))
        search_hits = await asyncio.to_thread(
            find_niche_references,
            niche=niche,
            target_format=target_format,
            count=needed,
            custom_urls=custom_urls,
            include_pinterest=include_pinterest,
        )
        urls = [hit["url"] for hit in search_hits]
        capture_dir = (
            (out_dir / "references")
            if (custom_urls and out_dir is not None)
            else get_cache_dir(target_format, niche)
        )
        captured = await capture_references(urls, target_format, capture_dir)

        if target_format == "apk" and include_adb and not custom_urls:
            local_apk = await asyncio.to_thread(capture_local_apk_screen, capture_dir / "local_apk")
            if local_apk is not None:
                captured.append(local_apk)

        if captured and not custom_urls:
            save_cached_refs(target_format, niche, captured)

        if pinned_refs:
            seen_urls = {r.url for r in pinned_refs}
            refs = [*pinned_refs, *(r for r in captured if r.url not in seen_urls)][:3]
        else:
            refs = captured

    active_model = resolve_gemini_model()
    ref_urls = [ref.url for ref in refs]
    brief = user_prompt.strip() or f"Design a reference-grounded {target_format} experience for {niche}."

    if use_cache and not custom_urls and not force_rebuild and refs:
        cached_spec = load_cached_design_spec(
            target_format,
            niche,
            ref_urls,
            active_model,
            user_prompt=brief,
        )
        if cached_spec is not None and (
            not cached_spec.is_fallback or _is_model_daily_exhausted(active_model)
        ):
            if out_dir is not None:
                out_dir.mkdir(parents=True, exist_ok=True)
                (out_dir / "design_spec.json").write_text(cached_spec.model_dump_json(indent=2), encoding="utf-8")
            return refs, cached_spec

    spec = await asyncio.to_thread(
        synthesize_design_spec,
        niche=niche,
        target_format=target_format,
        user_prompt=brief,
        refs=refs,
        out_dir=out_dir,
        model=active_model,
        client=client,
    )
    if not custom_urls and refs:
        actual_model = (spec.synthesized_by_model or active_model).strip()
        primary_spec = spec.model_copy(update={"is_fallback": False}) if spec.is_fallback else spec
        save_cached_design_spec(
            target_format,
            niche,
            ref_urls,
            actual_model,
            primary_spec,
            user_prompt=brief,
        )
        if spec.is_fallback and actual_model != active_model:
            save_cached_design_spec(
                target_format,
                niche,
                ref_urls,
                active_model,
                spec,
                user_prompt=brief,
            )
    return refs, spec


async def run_motion_plan_pipeline(
    niche: str,
    user_prompt: str,
    band_count: int = 3,
    custom_urls: list[str] | None = None,
    use_cache: bool = True,
    include_pinterest: bool = True,
    out_dir: Path | None = None,
    client: genai.Client | None = None,
) -> dict[str, Any]:
    """Autonomously discover references, synthesize DesignSpec, and plan Google Flow + kinetic bands."""
    if not user_prompt.strip():
        raise ValueError("user_prompt must be a non-empty string.")
    if not 1 <= band_count <= 4:
        raise ValueError(f"band_count must be between 1 and 4, got {band_count}")

    run_dir = out_dir if out_dir is not None else _default_run_dir("web", niche)
    run_dir.mkdir(parents=True, exist_ok=True)

    refs, spec = await inspect_niche_references(
        target_format="web",
        niche=niche,
        user_prompt=user_prompt,
        custom_urls=custom_urls,
        use_cache=use_cache,
        include_adb=False,
        include_pinterest=include_pinterest,
        out_dir=run_dir,
        client=client,
    )

    motion_plan = await asyncio.to_thread(
        plan_motion_bands,
        user_prompt,
        spec,
        run_dir,
        band_count=band_count,
        client=client,
    )

    return {
        "niche": niche,
        "target_format": "web",
        "out_dir": _format_output_path(run_dir),
        "design_spec_path": _format_output_path(run_dir / "design_spec.json"),
        "motion_plan_path": _format_output_path(run_dir / "motion_plan.json"),
        "flow_prompts_path": _format_output_path(run_dir / "flow_prompts.md"),
        "reference_urls": [ref.url for ref in refs] or list(spec.reference_urls),
        "motion_plan": motion_plan.model_dump(),
    }


def _critique_rank(critique: CritiqueResult) -> tuple[int, int, int, int]:
    """Compare critique rounds preferring passed -> higher score -> fewer high issues -> lower clone risk."""
    high_count = sum(1 for issue in critique.issues if issue.severity == "high")
    return (
        1 if critique.passed else 0,
        critique.score,
        -high_count,
        -critique.clone_risk_score,
    )


def _snapshot_artifact_files(artifact_path: Path, target_format: TargetFormat) -> dict[Path, bytes]:
    """Capture artifact byte snapshots so a later lower-scoring round never overwrites the best round."""
    files: list[Path] = []
    if target_format == "web":
        files.append(artifact_path)
    elif target_format == "pdf":
        files.extend([artifact_path, artifact_path.parent / "document.html"])
    elif target_format == "ppt":
        files.extend([artifact_path, artifact_path.parent / "slides_preview.html"])
    elif target_format == "apk":
        apk_dir = artifact_path.parent
        if apk_dir.is_dir():
            files.extend(p for p in apk_dir.iterdir() if p.is_file())
        else:
            files.append(artifact_path)
    return {p: p.read_bytes() for p in files if p.is_file()}


def _restore_artifact_files(snapshots: dict[Path, bytes]) -> None:
    """Restore the best-scoring round's artifact bytes back onto disk."""
    for file_path, payload in snapshots.items():
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_bytes(payload)


async def run_build_pipeline(
    target_format: TargetFormat,
    niche: str,
    user_prompt: str,
    custom_urls: list[str] | None = None,
    max_rounds: int = 2,
    use_cache: bool = True,
    force_rebuild: bool = False,
    include_adb: bool = False,
    include_pinterest: bool = True,
    scroll_videos: list[str] | None = None,
    plan_motion: bool = False,
    generate_flow_prompts_enabled: bool = False,
    out_dir: Path | None = None,
    client: genai.Client | None = None,
) -> dict[str, Any]:
    """Run full Stage 1-5 pipeline with iterative visual self-critique and report generation."""
    if max_rounds < 1:
        raise ValueError(f"max_rounds must be >= 1, got {max_rounds}")
    if not user_prompt.strip():
        raise ValueError("user_prompt must be a non-empty string.")
    if scroll_videos and len(scroll_videos) > 4:
        raise ValueError(f"At most 4 scroll bands are supported per page, got {len(scroll_videos)}")
    if scroll_videos and target_format != "web":
        raise ValueError("--scroll-video is only supported when target_format is 'web'")

    run_dir = out_dir if out_dir is not None else _default_run_dir(target_format, niche)
    run_dir.mkdir(parents=True, exist_ok=True)

    refs, spec = await inspect_niche_references(
        target_format=target_format,
        niche=niche,
        user_prompt=user_prompt,
        custom_urls=custom_urls,
        use_cache=use_cache,
        force_rebuild=force_rebuild,
        include_adb=include_adb,
        include_pinterest=include_pinterest,
        out_dir=run_dir,
        client=client,
    )

    motion_plan: MotionPlan | None = None
    motion_plan_path: Path | None = None
    flow_prompts_path: Path | None = None
    if plan_motion or generate_flow_prompts_enabled:
        planned_count = min(4, max(1, len(scroll_videos))) if scroll_videos else 3
        motion_plan = await asyncio.to_thread(
            plan_motion_bands,
            user_prompt,
            spec,
            run_dir,
            band_count=planned_count,
            client=client,
        )
        motion_plan_path = run_dir / "motion_plan.json"
        flow_prompts_path = run_dir / "flow_prompts.md"

    scroll_bands: list[dict[str, Any]] = []
    if target_format == "web" and scroll_videos:
        for idx, raw_spec in enumerate(scroll_videos, start=1):
            band_id, label, title, caption, media_path = parse_scroll_video_spec(raw_spec, idx)
            if media_path.suffix.lower() == ".json":
                manifest_data = json.loads(media_path.read_text(encoding="utf-8"))
                manifest_data.setdefault("band_id", band_id)
                manifest_data.setdefault("label", label)
                manifest_data.setdefault("title", title)
                manifest_data.setdefault("caption", caption)
                if media_path.parent.parent.name == "frames":
                    manifest_data["base_dir"] = str(media_path.parent.parent.parent)
                scroll_bands.append(manifest_data)
            else:
                if motion_plan is not None and idx - 1 < len(motion_plan.bands):
                    band_obj = motion_plan.bands[idx - 1]
                else:
                    band_obj = MotionBandPlan(
                        band_id=band_id,
                        label=label,
                        title=title,
                        caption=caption,
                        flow_mode="cinematic_broll",
                        flow_prompt=f"{spec.niche} scroll storytelling sequence",
                        kinetic_beats=[],
                    )
                manifest = await asyncio.to_thread(
                    extract_scroll_band,
                    media_path,
                    band_obj,
                    run_dir,
                )
                scroll_bands.append(manifest)

    critique_feedback: CritiqueResult | None = None
    rounds_report: list[dict[str, Any]] = []
    best_round_idx = 0
    best_artifact: Path | None = None
    best_previews: list[Path] = []
    best_critique: CritiqueResult | None = None
    best_blobs: dict[Path, bytes] = {}
    last_written_round = 0
    refinement_warning: str | None = None

    for round_idx in range(1, max_rounds + 1):
        try:
            if target_format == "web":
                candidate_artifact = await asyncio.to_thread(
                    build_web,
                    user_prompt,
                    spec,
                    run_dir,
                    critique_feedback=critique_feedback,
                    client=client,
                    scroll_bands=scroll_bands or None,
                )
            elif target_format == "pdf":
                candidate_artifact = await build_pdf(
                    user_prompt,
                    spec,
                    run_dir,
                    critique_feedback=critique_feedback,
                    client=client,
                )
            elif target_format == "ppt":
                candidate_artifact = await asyncio.to_thread(
                    build_ppt,
                    user_prompt,
                    spec,
                    run_dir,
                    critique_feedback=critique_feedback,
                    client=client,
                )
            elif target_format == "apk":
                candidate_artifact = await asyncio.to_thread(
                    build_apk,
                    user_prompt,
                    spec,
                    run_dir,
                    critique_feedback=critique_feedback,
                    client=client,
                )
            else:
                raise ValueError(f"Unsupported target_format: {target_format!r}")

            last_written_round = round_idx
            preview_dir = run_dir / f"round_{round_idx}_previews"
            preview_pngs = await render_artifact_to_pngs(candidate_artifact, target_format, preview_dir)
            det_issues = await run_deterministic_quality_gate(candidate_artifact, target_format, spec)
            critique = await asyncio.to_thread(
                critique_output,
                preview_pngs,
                refs,
                spec,
                user_prompt,
                client=client,
                deterministic_issues=det_issues,
            )
        except Exception as exc:
            if round_idx > 1 and best_artifact is not None and best_critique is not None:
                refinement_warning = f"Refinement round {round_idx} halted ({exc}); preserved round {best_round_idx} output."
                logger.warning(refinement_warning)
                break
            raise

        if best_critique is None or _critique_rank(critique) > _critique_rank(best_critique):
            best_round_idx = round_idx
            best_artifact = candidate_artifact
            best_previews = preview_pngs
            best_critique = critique
            best_blobs = _snapshot_artifact_files(candidate_artifact, target_format)

        rounds_report.append(
            {
                "round": round_idx,
                "score": critique.score,
                "passed": critique.passed,
                "clone_risk_score": critique.clone_risk_score,
                "clone_flags": list(critique.clone_flags),
                "slop_detected": list(critique.slop_detected),
                "issues": [issue.model_dump() for issue in critique.issues],
                "summary": critique.summary,
                "preview_pngs": [_format_output_path(p) for p in preview_pngs],
            }
        )
        critique_feedback = critique
        if critique.passed:
            break

    assert best_artifact is not None
    assert best_critique is not None
    if best_blobs and last_written_round != best_round_idx:
        _restore_artifact_files(best_blobs)
    elif best_blobs and best_round_idx < len(rounds_report):
        _restore_artifact_files(best_blobs)

    design_spec_path = run_dir / "design_spec.json"
    reference_urls = [ref.url for ref in refs] or list(spec.reference_urls)
    sources_path = run_dir / "SOURCES.md"
    sources_path.write_text(
        _render_sources_markdown(
            niche=niche,
            target_format=target_format,
            reference_urls=reference_urls,
            spec=spec,
            critique=best_critique,
        ),
        encoding="utf-8",
    )

    report: dict[str, Any] = {
        "niche": niche,
        "target_format": target_format,
        "artifact_path": _format_output_path(best_artifact),
        "design_spec_path": _format_output_path(design_spec_path),
        "sources_path": _format_output_path(sources_path),
        "preview_pngs": [_format_output_path(p) for p in best_previews],
        "reference_urls": reference_urls,
        "source_notes": [note.model_dump() for note in spec.source_notes],
        "selected_round": best_round_idx,
        "rounds": rounds_report,
        "final_score": best_critique.score,
        "clone_risk_score": best_critique.clone_risk_score,
        "clone_flags": list(best_critique.clone_flags),
        "passed": best_critique.passed,
    }
    if motion_plan_path is not None:
        report["motion_plan_path"] = _format_output_path(motion_plan_path)
    if flow_prompts_path is not None:
        report["flow_prompts_path"] = _format_output_path(flow_prompts_path)
    if scroll_bands:
        report["scroll_bands"] = [
            {
                "band_id": band["band_id"],
                "label": band["label"],
                "title": band["title"],
                "caption": band.get("caption", ""),
                "frame_count": len(band.get("frames", [])),
            }
            for band in scroll_bands
        ]
    if refinement_warning:
        report["warning"] = refinement_warning

    (run_dir / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


async def audit_live_site(
    url: str,
    spec_path: Path,
    out_dir: Path,
    ref_dir: Path | None = None,
    *,
    client: genai.Client | None = None,
) -> dict[str, Any]:
    """Audit a running live/local web app (e.g. React/Vite/Next dev server) against DesignSpec."""
    clean_url = url.strip()
    if not clean_url.lower().startswith(("http://", "https://")):
        raise ValueError(f"url must start with http:// or https://, got {url!r}")

    resolved_spec = Path(spec_path)
    if not resolved_spec.is_file():
        raise FileNotFoundError(f"DesignSpec JSON not found: {resolved_spec}")
    spec = DesignSpec.model_validate_json(resolved_spec.read_text(encoding="utf-8"))

    resolved_out = Path(out_dir)
    resolved_out.mkdir(parents=True, exist_ok=True)
    desktop_png = resolved_out / "desktop.png"
    mobile_png = resolved_out / "mobile.png"

    det_issues: list[CritiqueIssue] = audit_palette_contrast(spec.palette)
    rendered_html = ""
    telemetry: dict[str, Any] = {}
    section_slices: dict[str, list[Path]] = {"desktop": [], "mobile": []}

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            for label, vp, shot_path in (
                ("desktop", {"width": 1440, "height": 900}, desktop_png),
                ("mobile", {"width": 390, "height": 844}, mobile_png),
            ):
                context = await browser.new_context(viewport=vp, device_scale_factor=1)
                try:
                    page = await context.new_page()
                    try:
                        await page.goto(clean_url, wait_until="networkidle", timeout=15000)
                    except PlaywrightTimeoutError:
                        logger.warning("networkidle timed out auditing %s (%s); using domcontentloaded", clean_url, label)
                        if page.url == "about:blank":
                            await page.goto(clean_url, wait_until="domcontentloaded", timeout=10000)
                        else:
                            await page.wait_for_load_state("domcontentloaded", timeout=5000)

                    await page.evaluate(
                        "() => Promise.race([document.fonts ? document.fonts.ready : Promise.resolve(), "
                        "new Promise(r => setTimeout(r, 2000))])"
                    )
                    await page.wait_for_timeout(250)
                    await page.screenshot(path=str(shot_path), full_page=False, animations="disabled")

                    metrics = await page.evaluate(
                        """() => {
                            const doc = document.documentElement;
                            const bodyText = (document.body?.innerText || "").trim();
                            const brokenImgs = Array.from(document.querySelectorAll("img"))
                                .filter((img) => img.complete && img.naturalWidth === 0).length;
                            return {
                                scrollWidth: doc.scrollWidth,
                                clientWidth: doc.clientWidth,
                                textLen: bodyText.length,
                                brokenImgs,
                            };
                        }"""
                    )
                    vp_telemetry: dict[str, Any] = dict(metrics)

                    if metrics["scrollWidth"] > metrics["clientWidth"] + 4:
                        det_issues.append(
                            CritiqueIssue(
                                severity="high",
                                area=f"Viewport {vp['width']}px layout",
                                problem=(
                                    f"Horizontal overflow at {vp['width']}px viewport "
                                    f"(scrollWidth={metrics['scrollWidth']} > clientWidth={metrics['clientWidth']})."
                                ),
                                exact_fix=(
                                    f"Ensure all grids, code blocks, and tables wrap or fit within "
                                    f"{vp['width']}px without exceeding 100% width."
                                ),
                            )
                        )
                    if metrics["brokenImgs"] > 0:
                        det_issues.append(
                            CritiqueIssue(
                                severity="high",
                                area="Broken media",
                                problem=f"{metrics['brokenImgs']} broken <img> element(s) failed to load.",
                                exact_fix="Fix broken image URLs or replace with verified local assets / inline SVGs.",
                            )
                        )
                    if metrics["textLen"] < 10:
                        det_issues.append(
                            CritiqueIssue(
                                severity="high",
                                area="Empty render",
                                problem=f"Rendered page text is unexpectedly empty ({metrics['textLen']} chars).",
                                exact_fix="Verify the dev server rendered app content cleanly.",
                            )
                        )

                    if label == "desktop":
                        rendered_html = await page.content()
                        typo_metrics = await page.evaluate(_WEB_TYPOGRAPHY_JS)
                        if isinstance(typo_metrics, dict):
                            vp_telemetry.update(typo_metrics)
                            det_issues.extend(audit_web_typography_metrics(typo_metrics))
                        box_metrics = await page.evaluate(_DOM_BOX_SLOP_JS)
                        vp_telemetry.update(box_metrics)
                        det_issues.extend(_box_slop_issues_from_metrics(box_metrics))

                    # Full-page pass: scroll everything into view, capture top-to-bottom, slice for the critic.
                    full_png = resolved_out / f"{label}_full.png"
                    try:
                        scroll_info = await page.evaluate(_AUTO_SCROLL_JS)
                        if isinstance(scroll_info, dict) and "pageHeight" in scroll_info:
                            vp_telemetry["pageHeight"] = scroll_info["pageHeight"]
                        await page.screenshot(path=str(full_png), full_page=True, animations="disabled")
                        section_slices[label] = await asyncio.to_thread(
                            _slice_fullpage_png, full_png, resolved_out, label
                        )
                    except Exception as exc:
                        logger.warning("Full-page capture failed for %s (%s): %s", clean_url, label, exc)
                        section_slices[label] = [shot_path]
                    vp_telemetry["sectionSlices"] = len(section_slices[label])

                    telemetry[label] = vp_telemetry
                finally:
                    await context.close()
        finally:
            await browser.close()

    if rendered_html:
        det_issues.extend(audit_html_slop(rendered_html, spec, require_tokens_block=False))

    refs: list[ExtractedStyles] = []
    if ref_dir is not None and Path(ref_dir).is_dir():
        ref_pngs = sorted(p for p in Path(ref_dir).rglob("*.png") if p.is_file())[:3]
        for idx, png in enumerate(ref_pngs):
            ref_url = spec.reference_urls[idx] if idx < len(spec.reference_urls) else f"ref://{png.name}"
            refs.append(ExtractedStyles(url=ref_url, title=png.stem, screenshot_paths=[png.resolve().as_posix()]))

    desktop_slices = section_slices["desktop"] or [desktop_png]
    mobile_slices = section_slices["mobile"] or [mobile_png]
    critic_images = [*desktop_slices, *mobile_slices]
    preview_context = (
        f"The {len(critic_images)} output images cover the ENTIRE page, not just the first screen: images "
        f"1-{len(desktop_slices)} are consecutive top-to-bottom slices of the 1440px desktop page, and images "
        f"{len(desktop_slices) + 1}-{len(critic_images)} are consecutive top-to-bottom slices of the 390px mobile page. "
        "Review every section you can see (navigation, hero, menu/catalog, about/story, hours/location, "
        "reservations/CTA, footer, and anything else). Name the specific section in each issue's `area`, report "
        "concrete defects per section (typography size/weight, spacing, alignment, contrast, empty space, copy "
        "quality, mobile stacking), and base `score` on the whole page rather than the hero alone."
    )
    critique = await asyncio.to_thread(
        critique_output,
        critic_images,
        refs,
        spec,
        f"Live site audit for {clean_url} ({spec.niche})",
        client=client,
        deterministic_issues=det_issues,
        max_output_images=len(critic_images),
        preview_context=preview_context,
    )

    audit_report_path = resolved_out / "audit_report.json"
    payload: dict[str, Any] = {
        "url": clean_url,
        "spec_path": _format_output_path(resolved_spec),
        "audit_report_path": _format_output_path(audit_report_path),
        "final_score": critique.score,
        "clone_risk_score": critique.clone_risk_score,
        "clone_flags": list(critique.clone_flags),
        "passed": critique.passed,
        "slop_detected": list(critique.slop_detected),
        "issues": [issue.model_dump() for issue in critique.issues],
        "summary": critique.summary,
        "screenshot_paths": [_format_output_path(desktop_png), _format_output_path(mobile_png)],
        "critic_image_paths": [_format_output_path(p) for p in critic_images],
        "telemetry": telemetry,
    }
    audit_report_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


__all__ = [
    "audit_live_site",
    "inspect_niche_references",
    "run_build_pipeline",
    "run_motion_plan_pipeline",
]
