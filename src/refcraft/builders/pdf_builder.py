"""Stage 4 PDF builder generating print-calibrated HTML rendered via Playwright Chromium."""

from __future__ import annotations

import logging
import re
from pathlib import Path

from google import genai
from google.genai import types
from playwright.async_api import TimeoutError as PlaywrightTimeoutError, async_playwright

from refcraft.builders.base import (
    build_css_tokens,
    ensure_tokens_in_html,
    format_critique_patch,
    generate_content_with_retry,
    get_genai_client,
    redact_sensitive_text,
    resolve_gemini_model,
    strip_code_fences,
)
from refcraft.schemas import CritiqueResult, DesignSpec

logger = logging.getLogger(__name__)

_PAGE_RULE_CSS = """<style id="refcraft-pdf-page">
@page {
  size: A4;
  margin: 18mm 16mm;
}
@media print {
  body {
    background: var(--bg);
    color: var(--ink);
  }
  section, main, table {
    break-inside: auto;
    page-break-inside: auto;
  }
  h1, h2, h3 {
    break-after: avoid;
    page-break-after: avoid;
  }
  figure, tr, blockquote, .callout {
    break-inside: avoid;
    page-break-inside: avoid;
  }
  thead {
    display: table-header-group;
  }
}
</style>"""


def _ensure_page_css(html: str) -> str:
    """Ensure the A4 @page rule and break-inside safety are embedded in the HTML head."""
    if "@page" in html:
        return html
    if "</head>" in html.lower():
        return re.sub(r"</head>", lambda _: f"{_PAGE_RULE_CSS}\n</head>", html, count=1, flags=re.IGNORECASE)
    return f"{_PAGE_RULE_CSS}\n{html}"


def _build_pdf_prompt(
    user_prompt: str,
    spec: DesignSpec,
    tokens_block: str,
    critique_feedback: CritiqueResult | None,
) -> str:
    """Build the editorial print HTML generation prompt locked to DesignSpec tokens."""
    cadence_lines = "\n".join(f"  {i}. {sec}" for i, sec in enumerate(spec.section_cadence, start=1))
    if not cadence_lines:
        cadence_lines = "  1. cover-header\n  2. executive-summary\n  3. comparative-table\n  4. detailed-analysis\n  5. colophon-footer"

    anti_slop_lines = "\n".join(f"  - {rule}" for rule in spec.anti_slop_rules)
    if not anti_slop_lines:
        anti_slop_lines = "  - Avoid web navigation bars, neon gradients, and unaligned text walls."

    critique_patch = format_critique_patch(critique_feedback)
    critique_section = f"\n\n{critique_patch}" if critique_patch else ""

    safe_prompt = redact_sensitive_text(user_prompt.strip())

    return (
        "You are an editorial publication designer producing a print-ready HTML document (`document.html`) "
        "that will be printed to A4 PDF via headless Chromium.\n"
        "You MUST strictly obey the DesignSpec CSS tokens and editorial print discipline below.\n\n"
        f"NICHE: {spec.niche}\n"
        f"USER BRIEF: {safe_prompt}\n\n"
        "REQUIRED HEAD TOKEN BLOCK (include verbatim inside <head>):\n"
        f"{tokens_block}\n"
        f"{_PAGE_RULE_CSS}\n\n"
        "PRINT DESIGN SPECIFICATION:\n"
        "- Page geometry: `@page { size: A4; margin: 18mm 16mm; }` with generous editorial whitespace.\n"
        f"- Grid columns: {spec.grid_columns} (use clean multi-column print grids where appropriate).\n"
        f"- Typography: display={spec.typography.display_font} ({spec.typography.h1_size}, tracking {spec.typography.letter_spacing_display}), "
        f"h2={spec.typography.h2_size}, body={spec.typography.body_font} ({spec.typography.body_size}, line-height {spec.typography.line_height}), "
        f"mono={spec.typography.mono_font} with tabular-nums for figures.\n"
        f"- Palette: bg={spec.palette.bg}, surface={spec.palette.surface}, surface_alt={spec.palette.surface_alt}, "
        f"ink={spec.palette.ink}, muted={spec.palette.muted}, accent={spec.palette.accent}, accent_ink={spec.palette.accent_ink}, border={spec.palette.border}\n"
        f"- Card radius: {spec.border_radius_card}; separation: {spec.shadow_style}.\n"
        "- Section cadence:\n"
        f"{cadence_lines}\n"
        "- Anti-Slop Rules:\n"
        f"{anti_slop_lines}\n\n"
        "EDITORIAL PRINT RULES:\n"
        "1. Apply `break-inside: avoid` ONLY to small atomic blocks (`tr`, `.callout`, `<figure>`), NEVER on full "
        "`<section>`, `<main>`, `<table>`, or tall containers (which force empty gap pages).\n"
        "2. Do NOT render web navbars, hamburger menus, cookie banners, or fake external image URLs.\n"
        "3. Use crisp inline SVG diagrams or structured tables with repeating `<thead>` headers and authentic domain copy.\n"
        "4. Output ONLY complete valid HTML starting with `<!DOCTYPE html>` and no markdown fences."
        f"{critique_section}"
    )


async def build_pdf(
    user_prompt: str,
    spec: DesignSpec,
    out_dir: Path,
    critique_feedback: CritiqueResult | None = None,
    model: str | None = None,
    client: genai.Client | None = None,
) -> Path:
    """Generate editorial HTML and render it to A4 PDF via Playwright Chromium."""
    active_client = get_genai_client(client)
    active_model = resolve_gemini_model(model)
    tokens_block = build_css_tokens(spec)
    prompt = _build_pdf_prompt(user_prompt, spec, tokens_block, critique_feedback)

    response = generate_content_with_retry(
        active_client,
        model=active_model,
        contents=prompt,
        config=types.GenerateContentConfig(temperature=0.3),
    )

    raw_html = getattr(response, "text", None)
    if not raw_html or not str(raw_html).strip():
        raise ValueError("Gemini returned empty HTML during PDF generation.")

    html = strip_code_fences(str(raw_html))
    html = ensure_tokens_in_html(html, tokens_block)
    html = _ensure_page_css(html)

    out_dir.mkdir(parents=True, exist_ok=True)
    html_path = out_dir / "document.html"
    pdf_path = out_dir / "document.pdf"
    html_path.write_text(html, encoding="utf-8")

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            file_uri = html_path.resolve().as_uri()
            try:
                await page.goto(file_uri, wait_until="networkidle", timeout=10000)
            except PlaywrightTimeoutError:
                logger.warning("PDF HTML networkidle timed out; continuing with domcontentloaded")
                if page.url == "about:blank":
                    await page.goto(file_uri, wait_until="domcontentloaded", timeout=10000)
                else:
                    await page.wait_for_load_state("domcontentloaded", timeout=5000)

            await page.evaluate(
                "() => Promise.race([document.fonts ? document.fonts.ready : Promise.resolve(), "
                "new Promise(r => setTimeout(r, 1500))])"
            )
            await page.pdf(
                path=str(pdf_path),
                format="A4",
                print_background=True,
                prefer_css_page_size=True,
            )
        finally:
            await browser.close()

    return pdf_path


__all__ = ["build_pdf"]
