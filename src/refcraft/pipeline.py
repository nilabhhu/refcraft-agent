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
from refcraft.cache import get_cache_dir, get_pinned_dir, load_cached_refs, load_pinned_refs, save_cached_refs, slugify
from refcraft.capture import capture_local_apk_screen, capture_references
from refcraft.config import PROJECT_ROOT, settings
from refcraft.critic import critique_output, render_artifact_to_pngs
from refcraft.quality_gate import run_deterministic_quality_gate
from refcraft.schemas import CritiqueResult, DesignSpec, ExtractedStyles, TargetFormat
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


async def run_build_pipeline(
    target_format: TargetFormat,
    niche: str,
    user_prompt: str,
    custom_urls: list[str] | None = None,
    max_rounds: int = 2,
    use_cache: bool = True,
    include_adb: bool = False,
    out_dir: Path | None = None,
    client: genai.Client | None = None,
) -> dict[str, Any]:
    """Run full Stage 1-5 pipeline with iterative visual self-critique and report generation."""
    if max_rounds < 1:
        raise ValueError(f"max_rounds must be >= 1, got {max_rounds}")
    if not user_prompt.strip():
        raise ValueError("user_prompt must be a non-empty string.")

    run_dir = out_dir if out_dir is not None else _default_run_dir(target_format, niche)
    run_dir.mkdir(parents=True, exist_ok=True)

    refs, spec = await inspect_niche_references(
        target_format=target_format,
        niche=niche,
        user_prompt=user_prompt,
        custom_urls=custom_urls,
        use_cache=use_cache,
        include_adb=include_adb,
        out_dir=run_dir,
        client=client,
    )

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

    report: dict[str, Any] = {
        "niche": niche,
        "target_format": target_format,
        "artifact_path": _format_output_path(last_good_artifact),
        "design_spec_path": _format_output_path(design_spec_path),
        "preview_pngs": [_format_output_path(p) for p in last_good_previews],
        "reference_urls": reference_urls,
        "rounds": rounds_report,
        "final_score": last_good_critique.score,
        "passed": last_good_critique.passed,
    }
    if refinement_warning:
        report["warning"] = refinement_warning

    (run_dir / "report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


__all__ = [
    "inspect_niche_references",
    "run_build_pipeline",
]
