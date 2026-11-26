"""Stage 4 Web builder generating token-locked self-contained HTML/Tailwind pages."""

from __future__ import annotations

from pathlib import Path

from google import genai
from google.genai import types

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


def _build_web_prompt(
    user_prompt: str,
    spec: DesignSpec,
    tokens_block: str,
    critique_feedback: CritiqueResult | None,
) -> str:
    """Construct the constrained web generation prompt anchored to DesignSpec tokens."""
    cadence_lines = "\n".join(f"  {i}. {sec}" for i, sec in enumerate(spec.section_cadence, start=1))
    if not cadence_lines:
        cadence_lines = "  1. asymmetric-hero\n  2. structured-proof\n  3. editorial-showcase\n  4. compact-footer"

    anti_slop_lines = "\n".join(f"  - {rule}" for rule in spec.anti_slop_rules)
    if not anti_slop_lines:
        anti_slop_lines = "  - Avoid generic purple/cyan gradients, identical 3-card emoji grids, and filler slogans."

    critique_patch = format_critique_patch(critique_feedback)
    critique_section = f"\n\n{critique_patch}" if critique_patch else ""

    safe_prompt = redact_sensitive_text(user_prompt.strip())

    return (
        "You are an expert design engineer building a self-contained single-file `index.html` web artifact.\n"
        "Apply disciplined editorial layout pacing, optical typography, crisp hairline borders, and tactile "
        "restraint. You MUST obey the DesignSpec tokens below verbatim — zero drift.\n\n"
        f"NICHE: {spec.niche}\n"
        f"USER BRIEF: {safe_prompt}\n\n"
        "REQUIRED HEAD TOKEN BLOCK (include verbatim inside <head> alongside Tailwind CDN):\n"
        '<script src="https://cdn.tailwindcss.com"></script>\n'
        f"{tokens_block}\n\n"
        "DESIGN SPECIFICATION CONSTRAINTS:\n"
        f"- Primary grid columns: {spec.grid_columns}\n"
        f"- Display font: {spec.typography.display_font} (h1={spec.typography.h1_size}, tracking={spec.typography.letter_spacing_display})\n"
        f"- Section H2 size: {spec.typography.h2_size}\n"
        f"- Body font: {spec.typography.body_font} (size={spec.typography.body_size}, line-height={spec.typography.line_height})\n"
        f"- Mono font: {spec.typography.mono_font} (for tabular numbers, badges, metadata, metrics)\n"
        f"- Surface palette: bg={spec.palette.bg}, surface={spec.palette.surface}, surface_alt={spec.palette.surface_alt}, "
        f"ink={spec.palette.ink}, muted={spec.palette.muted}, accent={spec.palette.accent}, accent_ink={spec.palette.accent_ink}, border={spec.palette.border}\n"
        f"- Card radius: {spec.border_radius_card}; elevation style: {spec.shadow_style}\n"
        "- Required section cadence (render in exact order):\n"
        f"{cadence_lines}\n"
        "- Mandatory Anti-Slop Rules:\n"
        f"{anti_slop_lines}\n\n"
        "CRAFT & COPY RULES:\n"
        "1. Use CSS variables (`var(--bg)`, `var(--surface)`, `var(--surface-alt)`, `var(--ink)`, `var(--muted)`, "
        "`var(--accent)`, `var(--accent-ink)`, `var(--border)`, `var(--font-display)`, `var(--font-body)`, "
        "`var(--font-mono)`, `var(--radius-card)`, `var(--shadow-card)`) across layout surfaces and typography.\n"
        "2. Write crisp, domain-authentic copy tailored to the user brief. NEVER use Lorem Ipsum, placeholder names, "
        "or cliché slogans ('Unlock the future of...', 'Supercharge your workflow', 'Next-gen AI...').\n"
        "3. Never reference external unverified image URLs that could 404; use clean inline SVGs, structured data tables, "
        "editorial diagrams, or crisp CSS geometric compositions instead.\n"
        "4. Ensure WCAG AA contrast (>= 4.5:1) on all body text, buttons, and subtle muted captions, plus responsive "
        "layout at both 1440px desktop and 390px mobile viewports.\n"
        "5. Output ONLY complete, valid HTML starting with `<!DOCTYPE html>` and no markdown fences."
        f"{critique_section}"
    )


def build_web(
    user_prompt: str,
    spec: DesignSpec,
    out_dir: Path,
    critique_feedback: CritiqueResult | None = None,
    model: str | None = None,
    client: genai.Client | None = None,
) -> Path:
    """Generate a token-locked self-contained index.html in out_dir and return its Path."""
    active_client = get_genai_client(client)
    active_model = resolve_gemini_model(model)
    tokens_block = build_css_tokens(spec)
    prompt = _build_web_prompt(user_prompt, spec, tokens_block, critique_feedback)

    response = generate_content_with_retry(
        active_client,
        model=active_model,
        contents=prompt,
        config=types.GenerateContentConfig(temperature=0.35),
    )

    raw_html = getattr(response, "text", None)
    if not raw_html or not str(raw_html).strip():
        raise ValueError("Gemini returned empty HTML during Web generation.")

    html = strip_code_fences(str(raw_html))
    html = ensure_tokens_in_html(html, tokens_block)

    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "index.html"
    out_path.write_text(html, encoding="utf-8")
    return out_path


__all__ = ["build_web"]
