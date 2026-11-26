"""Shared Gemini client resolution, DesignSpec CSS token generation, and critique formatting."""

from __future__ import annotations

import os
import re
from urllib.parse import quote_plus

from google import genai

from refcraft.config import Settings, settings
from refcraft.schemas import CritiqueResult, DesignSpec

_SYSTEM_FONT_NAMES = frozenset(
    {
        "-apple-system",
        "arial",
        "arial black",
        "blinkmacsystemfont",
        "calibri",
        "cambria",
        "comic sans ms",
        "consolas",
        "courier",
        "courier new",
        "cursive",
        "dejavu sans",
        "dejavu serif",
        "emoji",
        "fantasy",
        "georgia",
        "helvetica",
        "helvetica neue",
        "impact",
        "inherit",
        "liberation mono",
        "liberation sans",
        "liberation serif",
        "lucida console",
        "lucida grande",
        "lucida sans unicode",
        "math",
        "menlo",
        "monaco",
        "monospace",
        "palatino",
        "san francisco",
        "sans-serif",
        "segoe ui",
        "serif",
        "sf mono",
        "sf pro",
        "sf pro display",
        "sf pro text",
        "system-ui",
        "tahoma",
        "times",
        "times new roman",
        "trebuchet ms",
        "ui-monospace",
        "ui-rounded",
        "ui-sans-serif",
        "ui-serif",
        "verdana",
    }
)

_CODE_FENCE_BLOCK_RE = re.compile(
    r"^\s*```[a-zA-Z0-9_+-]*\s*\r?\n(.*?)\r?\n```\s*$",
    re.DOTALL,
)
_CODE_FENCE_INLINE_RE = re.compile(r"```[a-zA-Z0-9_+-]*\s*\r?\n(.*?)\r?\n```", re.DOTALL)
_DP_UNIT_RE = re.compile(r"(\d+(?:\.\d+)?)dp\b", re.IGNORECASE)
_SP_UNIT_RE = re.compile(r"(\d+(?:\.\d+)?)sp\b", re.IGNORECASE)
_CSS_SHADOW_VALUE_RE = re.compile(
    r"^(?:none|inherit|initial|unset|(?:inset\s+)?-?\d+(?:\.\d+)?(?:px|rem|em)?\s+-?\d+(?:\.\d+)?(?:px|rem|em)?\b.*)$",
    re.IGNORECASE,
)


def _read_setting(active_settings: Settings, key: str, default: str = "") -> str:
    val = getattr(active_settings, key, "")
    if isinstance(val, str) and val.strip():
        return val.strip()
    env_val = os.environ.get(key, "").strip()
    return env_val or default


def get_genai_client(client: genai.Client | None = None) -> genai.Client:
    """Return the provided genai.Client or initialize one from GEMINI_API_KEY."""
    if client is not None:
        return client

    api_key = _read_setting(settings, "GEMINI_API_KEY", "")
    if not api_key:
        raise ValueError(
            "GEMINI_API_KEY is missing. Add GEMINI_API_KEY=<your-key> to .env "
            "or set the GEMINI_API_KEY environment variable."
        )
    return genai.Client(api_key=api_key)


def resolve_gemini_model(model: str | None = None) -> str:
    """Resolve the active Gemini generation model from override, Settings, or env."""
    if model and model.strip():
        return model.strip()
    return _read_setting(settings, "GEMINI_MODEL", "gemini-2.5-flash")


def primary_font_name(font_family: str) -> str:
    """Extract the primary clean font family name from a font declaration or stack."""
    first = font_family.split(",")[0].strip().strip("'\"")
    return first or font_family.strip()


def _format_css_font_stack(font_family: str, fallback: str) -> str:
    """Quote custom font names cleanly while preserving multi-font stacks."""
    parts = [part.strip().strip("'\"") for part in font_family.split(",") if part.strip()]
    if not parts:
        return fallback
    formatted: list[str] = []
    for part in parts:
        lower = part.lower()
        if lower in {"sans-serif", "serif", "monospace", "cursive", "fantasy", "system-ui", "ui-sans-serif", "ui-serif", "ui-monospace"}:
            formatted.append(part)
        elif " " in part or not part.isascii():
            formatted.append(f"'{part}'")
        else:
            formatted.append(f"'{part}'")
    if parts[-1].lower() not in {"sans-serif", "serif", "monospace", "system-ui"}:
        formatted.append(fallback)
    return ", ".join(formatted)


def _to_css_unit(value: str) -> str:
    """Normalize Android dp/sp tokens to CSS px when rendering HTML previews."""
    converted = _DP_UNIT_RE.sub(r"\1px", value.strip())
    return _SP_UNIT_RE.sub(r"\1px", converted)


def _to_css_shadow(shadow_style: str) -> str:
    """Convert descriptive shadow_style prose into a valid CSS box-shadow value."""
    cleaned = shadow_style.strip()
    if _CSS_SHADOW_VALUE_RE.fullmatch(cleaned):
        return cleaned
    lower = cleaned.lower()
    if any(token in lower for token in ("none", "zero", "flat", "no shadow", "hairline")):
        return "none"
    if any(token in lower for token in ("deep", "strong", "dramatic")):
        return "0 14px 32px rgba(15, 23, 42, 0.14)"
    return "0 2px 8px rgba(15, 23, 42, 0.06)"


def build_css_tokens(spec: DesignSpec) -> str:
    """Build Google Fonts links and `:root` CSS variables locked to a DesignSpec."""
    google_fonts: list[str] = []
    seen_fonts: set[str] = set()
    for raw_font in (
        spec.typography.display_font,
        spec.typography.body_font,
        spec.typography.mono_font,
    ):
        family = primary_font_name(raw_font)
        key = family.lower()
        if family and key not in _SYSTEM_FONT_NAMES and key not in seen_fonts:
            seen_fonts.add(key)
            google_fonts.append(family)

    link_lines: list[str] = []
    if google_fonts:
        link_lines.extend(
            [
                '<link rel="preconnect" href="https://fonts.googleapis.com">',
                '<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>',
            ]
        )
        for family in google_fonts:
            encoded = quote_plus(family)
            link_lines.append(
                f'<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family={encoded}&display=swap">'
            )

    font_display_css = _format_css_font_stack(spec.typography.display_font, "sans-serif")
    font_body_css = _format_css_font_stack(spec.typography.body_font, "sans-serif")
    font_mono_css = _format_css_font_stack(spec.typography.mono_font, "monospace")
    radius_css = _to_css_unit(spec.border_radius_card)
    shadow_css = _to_css_shadow(spec.shadow_style)
    h1_css = _to_css_unit(spec.typography.h1_size)
    h2_css = _to_css_unit(spec.typography.h2_size)
    body_css = _to_css_unit(spec.typography.body_size)

    p = spec.palette
    style_block = f"""<style id="refcraft-design-tokens">
:root {{
  --bg: {p.bg};
  --surface: {p.surface};
  --surface-alt: {p.surface_alt};
  --ink: {p.ink};
  --muted: {p.muted};
  --accent: {p.accent};
  --accent-ink: {p.accent_ink};
  --border: {p.border};
  --font-display: {font_display_css};
  --font-body: {font_body_css};
  --font-mono: {font_mono_css};
  --radius-card: {radius_css};
  --shadow-card: {shadow_css};
  --h1-size: {h1_css};
  --h2-size: {h2_css};
  --body-size: {body_css};
  --line-height: {spec.typography.line_height};
  --letter-spacing-display: {spec.typography.letter_spacing_display};
  --grid-columns: {spec.grid_columns};
}}
html, body {{
  background-color: var(--bg);
  color: var(--ink);
  font-family: var(--font-body);
  font-size: var(--body-size);
  line-height: var(--line-height);
  -webkit-font-smoothing: antialiased;
}}
@media (prefers-reduced-motion: reduce) {{
  *, *::before, *::after {{
    animation-duration: 0.01ms !important;
    animation-iteration-count: 1 !important;
    transition-duration: 0.01ms !important;
    scroll-behavior: auto !important;
  }}
}}
</style>"""

    return "\n".join([*link_lines, style_block])


def format_critique_patch(critique: CritiqueResult | None) -> str:
    """Format prior VLM critique findings into a strict refinement patch block."""
    if critique is None:
        return ""

    lines = [
        "PRIOR VISUAL CRITIQUE FEEDBACK (MUST FIX EVERY ITEM IN THIS PASS):",
        f"- Score: {critique.score}/10 (passed={critique.passed})",
        f"- Summary: {critique.summary}",
    ]
    if critique.slop_detected:
        lines.append("- Slop patterns flagged: " + "; ".join(critique.slop_detected))

    for idx, issue in enumerate(critique.issues, start=1):
        lines.append(
            f"  {idx}. [{issue.severity.upper()}] {issue.area}: {issue.problem} "
            f"-> EXACT FIX: {issue.exact_fix}"
        )

    return "\n".join(lines)


def strip_code_fences(text: str) -> str:
    """Remove leading/trailing markdown triple-backtick fences from model output."""
    cleaned = text.strip()
    if not cleaned:
        return ""

    full_match = _CODE_FENCE_BLOCK_RE.fullmatch(cleaned)
    if full_match:
        return full_match.group(1).strip()

    if "```" in cleaned:
        blocks = _CODE_FENCE_INLINE_RE.findall(cleaned)
        if blocks:
            largest = max(blocks, key=len)
            return largest.strip()

    cleaned = re.sub(r"^```[a-zA-Z0-9_+-]*\s*\r?\n?", "", cleaned)
    cleaned = re.sub(r"\r?\n?```\s*$", "", cleaned)
    return cleaned.strip()


def ensure_tokens_in_html(html: str, tokens_block: str) -> str:
    """Guarantee that the DesignSpec CSS token block is present inside the HTML head."""
    if 'id="refcraft-design-tokens"' in html:
        return html

    if "</head>" in html.lower():
        return re.sub(r"</head>", lambda _: f"{tokens_block}\n</head>", html, count=1, flags=re.IGNORECASE)

    if "<body" in html.lower():
        return re.sub(
            r"<body",
            lambda _: f"<head>\n<meta charset=\"utf-8\">\n{tokens_block}\n</head>\n<body",
            html,
            count=1,
            flags=re.IGNORECASE,
        )

    return f"<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n{tokens_block}\n</head>\n<body>\n{html}\n</body>\n</html>"


__all__ = [
    "get_genai_client",
    "resolve_gemini_model",
    "primary_font_name",
    "build_css_tokens",
    "format_critique_patch",
    "strip_code_fences",
    "ensure_tokens_in_html",
]
