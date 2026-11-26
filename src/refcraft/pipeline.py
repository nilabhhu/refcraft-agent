"""Shared end-to-end RefCraft pipeline orchestrator used by both CLI and MCP server."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from google import genai

from refcraft.builders import build_apk, build_pdf, build_ppt, build_web
from refcraft.builders.base import redact_sensitive_text
from refcraft.cache import get_cache_dir, get_pinned_dir, load_cached_refs, load_pinned_refs, save_cached_refs, slugify
from refcraft.capture import capture_local_apk_screen, capture_references
from refcraft.config import PROJECT_ROOT, settings
from refcraft.critic import critique_output, render_artifact_to_pngs
from refcraft.quality_gate import run_deterministic_quality_gate
from refcraft.schemas import CritiqueResult, DesignSpec, ExtractedStyles, TargetFormat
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

    brief = user_prompt.strip() or f"Design a reference-grounded {target_format} experience for {niche}."
    spec = await asyncio.to_thread(
        synthesize_design_spec,
        niche=niche,
        target_format=target_format,
        user_prompt=brief,
        refs=refs,
        out_dir=out_dir,
        client=client,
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


async def run_build_pipeline(
    target_format: TargetFormat,
    niche: str,
    user_prompt: str,
    custom_urls: list[str] | None = None,
    max_rounds: int = 2,
    use_cache: bool = True,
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
    last_good_artifact: Path | None = None
    last_good_previews: list[Path] = []
    last_good_critique: CritiqueResult | None = None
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
            if round_idx > 1 and last_good_artifact is not None and last_good_critique is not None:
                refinement_warning = f"Refinement round {round_idx} halted ({exc}); preserved round {round_idx - 1} output."
                logger.warning(refinement_warning)
                break
            raise

        last_good_artifact = candidate_artifact
        last_good_previews = preview_pngs
        last_good_critique = critique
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

    assert last_good_artifact is not None
    assert last_good_critique is not None

    design_spec_path = run_dir / "design_spec.json"
    reference_urls = [ref.url for ref in refs] or list(spec.reference_urls)
    sources_path = run_dir / "SOURCES.md"
    sources_path.write_text(
        _render_sources_markdown(
            niche=niche,
            target_format=target_format,
            reference_urls=reference_urls,
            spec=spec,
            critique=last_good_critique,
        ),
        encoding="utf-8",
    )

    report: dict[str, Any] = {
        "niche": niche,
        "target_format": target_format,
        "artifact_path": _format_output_path(last_good_artifact),
        "design_spec_path": _format_output_path(design_spec_path),
        "sources_path": _format_output_path(sources_path),
        "preview_pngs": [_format_output_path(p) for p in last_good_previews],
        "reference_urls": reference_urls,
        "source_notes": [note.model_dump() for note in spec.source_notes],
        "rounds": rounds_report,
        "final_score": last_good_critique.score,
        "clone_risk_score": last_good_critique.clone_risk_score,
        "clone_flags": list(last_good_critique.clone_flags),
        "passed": last_good_critique.passed,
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


__all__ = [
    "inspect_niche_references",
    "run_build_pipeline",
    "run_motion_plan_pipeline",
]
