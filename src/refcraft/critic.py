"""Stage 5 visual preview rendering and multimodal anti-slop critique loop."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pymupdf
import pypdfium2
from google import genai
from google.genai import types
from PIL import Image, ImageDraw, ImageFont
from playwright.async_api import TimeoutError as PlaywrightTimeoutError, async_playwright
from pptx import Presentation

from refcraft.builders.base import (
    GEMINI_TIMEOUT_SECONDS,
    generate_content_with_retry,
    get_genai_client,
    is_hospitality_niche,
    redact_sensitive_text,
    resolve_gemini_model,
    strip_code_fences,
)
from refcraft.cache import get_cache_dir, get_pinned_dir
from refcraft.config import settings
from refcraft.schemas import CritiqueIssue, CritiqueResult, DesignSpec, ExtractedStyles, TargetFormat
from refcraft.synthesizer import _prepare_image_part, _resolve_screenshot_path

logger = logging.getLogger(__name__)

_MAX_PREVIEW_HEIGHT = 4500
_MAX_REF_IMAGES = 6


def _resolve_critic_model(model: str | None = None) -> str:
    """Resolve the active Gemini critic model from override, Settings, or env."""
    if model and model.strip():
        return model.strip()
    val = getattr(settings, "GEMINI_CRITIC_MODEL", "")
    if isinstance(val, str) and val.strip():
        return val.strip()
    env_val = os.environ.get("GEMINI_CRITIC_MODEL", "").strip()
    return env_val or "gemini-4-hydrogen"


def _render_ppt_wireframes(pptx_path: Path, preview_dir: Path) -> list[Path]:
    """Render clean 1280x720 Pillow wireframe previews of slides 1-4 when LibreOffice is absent."""
    prs = Presentation(str(pptx_path))
    slide_w = float(prs.slide_width or 1)
    slide_h = float(prs.slide_height or 1)
    canvas_w, canvas_h = 1280, 720
    scale_x = canvas_w / slide_w
    scale_y = canvas_h / slide_h

    font_title = ImageFont.load_default(size=16)
    font_body = ImageFont.load_default(size=13)
    rendered: list[Path] = []

    for idx, slide in enumerate(list(prs.slides), start=1):
        bg_hex = "#FFFFFF"
        try:
            if slide.background and slide.background.fill and slide.background.fill.fore_color:
                rgb = slide.background.fill.fore_color.rgb
                if rgb is not None:
                    bg_hex = f"#{str(rgb)}"
        except Exception:
            pass

        img = Image.new("RGB", (canvas_w, canvas_h), bg_hex)
        draw = ImageDraw.Draw(img)

        for shape in slide.shapes:
            x1 = max(0, int((shape.left or 0) * scale_x))
            y1 = max(0, int((shape.top or 0) * scale_y))
            x2 = min(canvas_w - 1, max(x1 + 2, int(((shape.left or 0) + (shape.width or 0)) * scale_x)))
            y2 = min(canvas_h - 1, max(y1 + 2, int(((shape.top or 0) + (shape.height or 0)) * scale_y)))

            fill_color: str | None = None
            outline_color = "#94A3B8"
            try:
                if shape.fill and shape.fill.type is not None and shape.fill.fore_color and shape.fill.fore_color.rgb:
                    fill_color = f"#{str(shape.fill.fore_color.rgb)}"
            except Exception:
                pass
            try:
                if shape.line and shape.line.color and shape.line.color.rgb:
                    outline_color = f"#{str(shape.line.color.rgb)}"
            except Exception:
                pass

            if fill_color:
                draw.rectangle([x1, y1, x2, y2], fill=fill_color, outline=outline_color, width=1)
            elif not shape.has_text_frame:
                draw.rectangle([x1, y1, x2, y2], outline=outline_color, width=1)

            text_lines: list[str] = []
            text_color = "#111111"
            if shape.has_text_frame:
                for para in shape.text_frame.paragraphs:
                    txt = para.text.strip()
                    if txt:
                        text_lines.append(txt)
                    for run in para.runs:
                        try:
                            if run.font.color and run.font.color.rgb:
                                text_color = f"#{str(run.font.color.rgb)}"
                                break
                        except Exception:
                            pass
            elif shape.has_table:
                for row in list(shape.table.rows)[:4]:
                    row_txt = " | ".join(cell.text.strip()[:20] for cell in row.cells)
                    if row_txt.strip(" |"):
                        text_lines.append(row_txt)

            if text_lines:
                snippet = "\n".join(line[:64] for line in text_lines[:4])
                font_to_use = font_title if (y2 - y1) > 70 and len(text_lines) == 1 else font_body
                draw.multiline_text((x1 + 8, y1 + 6), snippet, fill=text_color, font=font_to_use, spacing=4)

        out_png = preview_dir / f"output_slide_{idx}.png"
        img.save(out_png)
        rendered.append(out_png)

    return rendered


async def _render_slides_html_previews(slides_html: Path, preview_dir: Path) -> list[Path]:
    """Render 1280x720 .slide-stage elements from companion slides_preview.html via Playwright."""
    rendered: list[Path] = []
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            context = await browser.new_context(viewport={"width": 1360, "height": 840}, device_scale_factor=1)
            try:
                page = await context.new_page()
                uri = slides_html.resolve().as_uri()
                try:
                    await page.goto(uri, wait_until="networkidle", timeout=10000)
                except PlaywrightTimeoutError:
                    await page.goto(uri, wait_until="domcontentloaded", timeout=10000)
                await page.evaluate(
                    "() => Promise.race([document.fonts ? document.fonts.ready : Promise.resolve(), "
                    "new Promise(r => setTimeout(r, 1500))])"
                )
                await page.wait_for_timeout(150)
                locators = page.locator(".slide-stage")
                count = await locators.count()
                for idx in range(count):
                    out_png = preview_dir / f"output_slide_{idx + 1}.png"
                    await locators.nth(idx).screenshot(path=str(out_png), animations="disabled")
                    rendered.append(out_png)
            finally:
                await context.close()
        finally:
            await browser.close()
    return rendered


async def render_artifact_to_pngs(
    artifact_path: Path,
    target_format: TargetFormat,
    preview_dir: Path,
) -> list[Path]:
    """Render a built Web, APK preview, PDF, or PPTX artifact into inspectable PNGs."""
    if not artifact_path.is_file():
        raise FileNotFoundError(f"Generated artifact not found: {artifact_path}")

    preview_dir.mkdir(parents=True, exist_ok=True)

    if target_format in ("web", "apk"):
        viewport = {"width": 390, "height": 844} if target_format == "apk" else {"width": 1440, "height": 900}
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            try:
                context = await browser.new_context(viewport=viewport, device_scale_factor=1)
                try:
                    page = await context.new_page()
                    uri = artifact_path.resolve().as_uri()
                    try:
                        await page.goto(uri, wait_until="networkidle", timeout=12000)
                    except PlaywrightTimeoutError:
                        logger.warning("Preview networkidle timed out for %s; using domcontentloaded", artifact_path)
                        if page.url == "about:blank":
                            await page.goto(uri, wait_until="domcontentloaded", timeout=10000)
                        else:
                            await page.wait_for_load_state("domcontentloaded", timeout=5000)

                    await page.evaluate(
                        "() => Promise.race([document.fonts ? document.fonts.ready : Promise.resolve(), "
                        "new Promise(r => setTimeout(r, 1500))])"
                    )
                    await page.wait_for_timeout(200)

                    if target_format == "apk":
                        mobile_png = preview_dir / "output_mobile.png"
                        await page.screenshot(path=str(mobile_png), full_page=False, animations="disabled")
                        return [mobile_png]

                    viewport_png = preview_dir / "output_viewport.png"
                    fullpage_png = preview_dir / "output_fullpage.png"
                    await page.screenshot(path=str(viewport_png), full_page=False, animations="disabled")
                    await page.screenshot(path=str(fullpage_png), full_page=True, animations="disabled")
                    with Image.open(fullpage_png) as img:
                        if img.height > _MAX_PREVIEW_HEIGHT:
                            img.crop((0, 0, img.width, _MAX_PREVIEW_HEIGHT)).save(fullpage_png)

                    mobile_png = preview_dir / "output_mobile.png"
                    mobile_ctx = await browser.new_context(viewport={"width": 390, "height": 844}, device_scale_factor=1)
                    try:
                        mobile_page = await mobile_ctx.new_page()
                        try:
                            await mobile_page.goto(uri, wait_until="networkidle", timeout=10000)
                        except PlaywrightTimeoutError:
                            if mobile_page.url == "about:blank":
                                await mobile_page.goto(uri, wait_until="domcontentloaded", timeout=8000)
                            else:
                                await mobile_page.wait_for_load_state("domcontentloaded", timeout=5000)
                        await mobile_page.evaluate(
                            "() => Promise.race([document.fonts ? document.fonts.ready : Promise.resolve(), "
                            "new Promise(r => setTimeout(r, 1500))])"
                        )
                        await mobile_page.wait_for_timeout(150)
                        await mobile_page.screenshot(path=str(mobile_png), full_page=False, animations="disabled")
                    finally:
                        await mobile_ctx.close()
                    return [viewport_png, fullpage_png, mobile_png]
                finally:
                    await context.close()
            finally:
                await browser.close()

    if target_format == "pdf":
        rendered: list[Path] = []
        with pymupdf.open(str(artifact_path)) as doc:
            for idx in range(len(doc)):
                pix = doc[idx].get_pixmap(dpi=150)
                page_png = preview_dir / f"output_page_{idx + 1}.png"
                pix.save(str(page_png))
                rendered.append(page_png)
        return rendered

    if target_format == "ppt":
        soffice_bin = shutil.which("soffice") or shutil.which("soffice.exe")
        if soffice_bin:
            try:
                with tempfile.TemporaryDirectory() as tmp_dir:
                    subprocess.run(
                        [
                            soffice_bin,
                            "--headless",
                            "--convert-to",
                            "pdf",
                            "--outdir",
                            tmp_dir,
                            str(artifact_path),
                        ],
                        check=True,
                        capture_output=True,
                        timeout=60,
                    )
                    pdf_file = Path(tmp_dir) / f"{artifact_path.stem}.pdf"
                    if pdf_file.is_file():
                        rendered_slides: list[Path] = []
                        pdf_doc = pypdfium2.PdfDocument(str(pdf_file))
                        try:
                            for idx in range(len(pdf_doc)):
                                bitmap = pdf_doc[idx].render(scale=150 / 72.0)
                                pil_img = bitmap.to_pil()
                                out_png = preview_dir / f"output_slide_{idx + 1}.png"
                                pil_img.save(str(out_png))
                                rendered_slides.append(out_png)
                        finally:
                            pdf_doc.close()
                        if rendered_slides:
                            return rendered_slides
            except Exception as exc:
                logger.warning("LibreOffice PPTX preview conversion failed (%s); trying HTML slide mirror", exc)

        slides_html = artifact_path.parent / "slides_preview.html"
        if slides_html.is_file():
            try:
                html_slides = await _render_slides_html_previews(slides_html, preview_dir)
                if html_slides:
                    return html_slides
            except Exception as exc:
                logger.warning("HTML slide mirror preview failed (%s); falling back to Pillow renderer", exc)
        else:
            logger.info(
                "LibreOffice (soffice) not found and slides_preview.html absent; generating Pillow slide previews."
            )
        return _render_ppt_wireframes(artifact_path, preview_dir)

    raise ValueError(f"Unsupported target_format for preview rendering: {target_format!r}")


def _build_critique_prompt(
    spec: DesignSpec,
    user_prompt: str,
    output_count: int,
    ref_count: int,
    preview_context: str = "",
) -> str:
    """Build the impeccable-grade multimodal visual critique prompt."""
    anti_slop = "\n".join(f"  - {r}" for r in spec.anti_slop_rules)
    safe_prompt = redact_sensitive_text(user_prompt.strip())
    is_hospitality = is_hospitality_niche(spec.niche, safe_prompt)
    crud_examples = (
        "a generic Tailwind/shadcn admin table, a stacked row of bordered filter-pill buttons, a delivery card "
        "template wrapping every dish/item in identical white bordered rectangles, or robotic 3-noun AI cliché copy "
        "('Artisan ...', '& Ember', 'Menu Table 07')"
        if is_hospitality
        else "a generic Tailwind/shadcn admin table, a stacked row of bordered filter-pill buttons, a CRUD catalog "
        "template wrapping every entry in identical white bordered rectangles, or robotic 3-noun AI cliché copy "
        "('Next-gen ...', 'Seamless ...', 'Section Table 07')"
    )
    context_block = f"IMAGE LAYOUT: {preview_context.strip()}\n\n" if preview_context.strip() else ""
    return (
        "You are an exacting Design Critic performing an impartial, impeccable-grade visual audit.\n"
        f"You are given {output_count} rendered preview image(s) of the generated `{spec.target_format}` artifact "
        f"followed by {ref_count} reference screenshot(s) from the target niche.\n\n"
        f"{context_block}"
        f"NICHE: {spec.niche}\n"
        f"USER BRIEF: {safe_prompt}\n"
        f"EXPECTED PALETTE: bg={spec.palette.bg}, surface={spec.palette.surface}, ink={spec.palette.ink}, "
        f"muted={spec.palette.muted}, accent={spec.palette.accent}, border={spec.palette.border}\n"
        f"EXPECTED TYPOGRAPHY: display={spec.typography.display_font}, body={spec.typography.body_font}, "
        f"mono={spec.typography.mono_font}\n"
        f"EXPECTED CADENCE: {', '.join(spec.section_cadence)}\n"
        f"ANTI-SLOP RULES:\n{anti_slop or '  - Zero generic AI slop.'}\n\n"
        "EVALUATION RUBRIC (audit ruthlessly):\n"
        "1. Reference craft fidelity: does the artifact honor the DesignSpec typography hierarchy, spacing rhythm, "
        "surface tonal discipline, and 60/30/10 color restraint without drifting to default styling?\n"
        "2. AI slop detection: flag any generic purple/indigo-to-cyan gradients, identical 3-column emoji icon cards, "
        "neon glow blobs, low text contrast (<4.5:1), cramped padding, or cliché marketing copy ('Unlock the future of...').\n"
        "3. Anti-CRUD / Editorial Authenticity Check: scrutinize the layout carefully — if the page looks like "
        f"{crud_examples}, add `'boxy_crud_cards'`, `'boxy_filter_bar'`, or "
        "`'robotic_ai_copy'` to `slop_detected`, cap `score <= 6`, and set `passed = false` so the next round redesigns "
        "with borderless editorial tabs and open hairline-divided typography rows.\n"
        "4. Layout defects: check for clipped or overlapping text, horizontal overflow, broken alignment, empty dead space, "
        "unbalanced columns, or unreadable small labels.\n"
        "5. Reverse-Recognizability / Clone-Risk Audit: compare the rendered output PNGs side-by-side against each "
        "reference screenshot. Score `clone_risk_score` from 0 (completely original inspired-by design) to 10 "
        "(obvious recognizable clone) and list any derivative similarities in `clone_flags` — specifically flag "
        "copied hero geometry, matching navigation bar structure, near-identical brand colors, copied font pairings, "
        "or parallel section/copy patterns.\n\n"
        "SCORING CALIBRATION:\n"
        "- 9-10: Publication-grade craft, authentic brand-native composition, zero slop, zero layout defects, clone_risk_score <= 2.\n"
        "- 8: Strong craft with at most minor polish suggestions (no high-severity defects, zero boxy CRUD/filter slop, clone_risk_score <= 4).\n"
        "- 1-7: Visible slop tells (including 'boxy_crud_cards', 'boxy_filter_bar', 'robotic_ai_copy'), contrast failures, "
        "layout crowding/overlap, weak hierarchy, or clone risk >= 5 — provide concrete `exact_fix` instructions.\n"
        "Return ONLY valid JSON matching the CritiqueResult schema (including `clone_risk_score` and `clone_flags`)."
    )


_EDITORIAL_SLOP_MARKERS = frozenset({"boxy_crud_cards", "boxy_filter_bar", "robotic_ai_copy"})


def critique_output(
    output_pngs: list[Path],
    refs: list[ExtractedStyles],
    spec: DesignSpec,
    user_prompt: str,
    model: str | None = None,
    client: genai.Client | None = None,
    deterministic_issues: list[Any] | None = None,
    max_output_images: int | None = None,
    preview_context: str = "",
) -> CritiqueResult:
    """Critique all rendered output previews against references and DesignSpec using Gemini.

    By default passes every preview image (desktop + mobile or all slides/pages) so weak views are never skipped;
    ``preview_context`` tells the critic what each output image shows (e.g. top-to-bottom page slices).
    """
    if not output_pngs:
        raise ValueError("output_pngs must contain at least one rendered preview PNG.")

    active_client = get_genai_client(client)
    active_model = _resolve_critic_model(model)

    selected_outputs = output_pngs[: max(1, max_output_images)] if max_output_images is not None else output_pngs
    output_parts: list[types.Part] = []
    for png_path in selected_outputs:
        if png_path.is_file():
            output_parts.append(_prepare_image_part(png_path))
    if not output_parts:
        raise FileNotFoundError("None of the provided output_pngs exist on disk.")

    cache_entry_dir = get_cache_dir(spec.target_format, spec.niche)
    pinned_entry_dir = get_pinned_dir(spec.target_format, spec.niche)
    ref_parts: list[types.Part] = []
    for ref in refs:
        if len(ref_parts) >= _MAX_REF_IMAGES:
            break
        for raw_shot in ref.screenshot_paths:
            if len(ref_parts) >= _MAX_REF_IMAGES:
                break
            resolved = _resolve_screenshot_path(raw_shot, None, cache_entry_dir) or _resolve_screenshot_path(
                raw_shot, None, pinned_entry_dir
            )
            if resolved is not None:
                try:
                    ref_parts.append(_prepare_image_part(resolved))
                except Exception as exc:
                    logger.warning("Skipping unreadable reference PNG %s: %s", resolved, exc)

    prompt = _build_critique_prompt(
        spec, user_prompt, len(output_parts), len(ref_parts), preview_context=preview_context
    )
    contents: list[Any] = [prompt, *output_parts, *ref_parts]

    fallback = resolve_gemini_model()
    response = generate_content_with_retry(
        active_client,
        model=active_model,
        contents=contents,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=CritiqueResult,
            temperature=0.2,
        ),
        fallback_model=fallback if fallback != active_model else None,
        timeout_seconds=GEMINI_TIMEOUT_SECONDS,
    )

    raw_json = getattr(response, "text", None)
    if not raw_json or not str(raw_json).strip():
        raise ValueError("Gemini critic returned an empty response.")

    result = CritiqueResult.model_validate_json(strip_code_fences(str(raw_json)))
    merged_issues = list(result.issues)
    seen_keys = {(it.area.lower(), it.problem.lower()) for it in merged_issues}

    if deterministic_issues:
        for det in deterministic_issues:
            key = (det.area.lower(), det.problem.lower())
            if key not in seen_keys:
                seen_keys.add(key)
                merged_issues.append(det)

    has_clone_risk = result.clone_risk_score >= 5 or len(result.clone_flags) > 0
    if has_clone_risk:
        flag_detail = "; ".join(result.clone_flags) if result.clone_flags else "derivative layout or palette similarity"
        clone_issue = CritiqueIssue(
            severity="high",
            area="originality",
            problem=(
                f"Output shows elevated clone risk (clone_risk_score={result.clone_risk_score}/10): {flag_detail}."
            ),
            exact_fix=(
                "Rework the hero geometry, card styling, surface proportions, and typography pairing so the artifact "
                "is visibly distinct from every reference screenshot."
            ),
        )
        clone_key = (clone_issue.area.lower(), clone_issue.problem.lower())
        if clone_key not in seen_keys:
            seen_keys.add(clone_key)
            merged_issues.append(clone_issue)

    normalized_slop = {item.strip().lower() for item in result.slop_detected}
    detected_editorial_slop = sorted(_EDITORIAL_SLOP_MARKERS.intersection(normalized_slop))
    if detected_editorial_slop:
        slop_issue = CritiqueIssue(
            severity="high",
            area="layout_authenticity",
            problem=f"Generic CRUD/template slop flagged: {', '.join(detected_editorial_slop)}.",
            exact_fix=(
                "Eliminate bordered filter button rows and boxed item cards; redesign with borderless editorial tab "
                "navigation, open hairline-divided 2-column rows, understated inline controls, and natural human copy."
            ),
        )
        slop_key = (slop_issue.area.lower(), slop_issue.problem.lower())
        if slop_key not in seen_keys:
            seen_keys.add(slop_key)
            merged_issues.append(slop_issue)

    has_det_high = any(getattr(it, "severity", "") == "high" for it in (deterministic_issues or ()))
    effective_score = (
        min(result.score, 6)
        if (has_det_high or has_clone_risk or bool(detected_editorial_slop))
        else result.score
    )
    deterministic_passed = (
        (effective_score >= 8)
        and not has_clone_risk
        and not detected_editorial_slop
        and not any(issue.severity == "high" for issue in merged_issues)
    )
    return result.model_copy(
        update={
            "score": effective_score,
            "issues": merged_issues,
            "passed": deterministic_passed,
        }
    )


__all__ = [
    "render_artifact_to_pngs",
    "critique_output",
]
