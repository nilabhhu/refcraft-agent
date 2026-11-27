"""Shared Gemini client resolution, retry/fallback, PII redaction, CSS tokens, and critique formatting."""

from __future__ import annotations

import concurrent.futures
import logging
import os
import random
import re
import time
from typing import Any
from urllib.parse import quote_plus

from google import genai
from google.genai import types

from refcraft.config import Settings, settings
from refcraft.schemas import CritiqueResult, DesignSpec

logger = logging.getLogger(__name__)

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

_GOOGLE_KEY_RE = re.compile(r"\bAI" + r"za[0-9A-Za-z_-]{20,}")
_TAVILY_KEY_RE = re.compile(r"\btv" + r"ly-[0-9A-Za-z_-]+")
_SK_KEY_RE = re.compile(r"\bsk" + r"-[0-9A-Za-z_-]{16,}")
_BEARER_RE = re.compile(r"\bBearer\s+(?!\[REDACTED)[A-Za-z0-9._~+/-]{8,}=*")
_LOCAL_HOME_PATH_RE = re.compile(r"(?i)(?:[a-z]:[\\/]+u" + r"sers|/u" + r"sers|/home)[\\/]+[^\\/\s\"']+")
_QUERY_SECRET_RE = re.compile(r"(?i)([?&](?:api_?key|access_?token|token|key)=)([^&\s\"']+)")
_RETRY_SECONDS_RE = re.compile(r"retry\s+(?:in|after)\s+(\d+(?:\.\d+)?)\s*s", re.IGNORECASE)
_RETRY_DELAY_FIELD_RE = re.compile(r"retryDelay[\"'\s:]+(\d+(?:\.\d+)?)\s*s", re.IGNORECASE)
_EXHAUSTED_DAILY_MODELS: set[str] = set()
GEMINI_TIMEOUT_SECONDS: float = 45.0
GEMINI_TIMEOUT_MS: int = 45000


def _read_setting(active_settings: Settings, key: str, default: str = "") -> str:
    val = getattr(active_settings, key, "")
    if isinstance(val, str) and val.strip():
        return val.strip()
    env_val = os.environ.get(key, "").strip()
    return env_val or default


def redact_sensitive_text(text: str) -> str:
    """Scrub accidental API keys, Bearer tokens, URL secret params, and local user paths."""
    if not text:
        return text
    cleaned = _GOOGLE_KEY_RE.sub("[REDACTED_GOOGLE_KEY]", text)
    cleaned = _TAVILY_KEY_RE.sub("[REDACTED_TAVILY_KEY]", cleaned)
    cleaned = _SK_KEY_RE.sub("[REDACTED_API_KEY]", cleaned)
    cleaned = _BEARER_RE.sub("Bearer [REDACTED_TOKEN]", cleaned)
    cleaned = _QUERY_SECRET_RE.sub(r"\1[REDACTED_SECRET]", cleaned)
    cleaned = _LOCAL_HOME_PATH_RE.sub("[REDACTED_USER_PATH]", cleaned)
    return cleaned


def _summarize_error_line(exc: Exception, max_len: int = 140) -> str:
    """Format an exception as a single concise redacted line safe for MCP stderr."""
    single_line = " ".join(redact_sensitive_text(str(exc)).split())
    if not single_line:
        return type(exc).__name__
    if len(single_line) <= max_len:
        return single_line
    return single_line[: max_len - 3].rstrip() + "..."


def _is_retryable_gemini_error(exc: Exception) -> bool:
    """Detect transient 429/quota, 503/unavailable, or timeout errors from google-genai."""
    if isinstance(exc, (TimeoutError, concurrent.futures.TimeoutError)):
        return True
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if code in (429, 503, 502, 504, 408):
        return True
    msg = str(exc).lower()
    return any(
        token in msg
        for token in (
            "429",
            "resource_exhausted",
            "rate limit",
            "quota",
            "503",
            "unavailable",
            "overloaded",
            "temporarily unavailable",
            "timed out",
            "timeout",
        )
    )


def _extract_retry_delay(exc: Exception, attempt: int, base_delay: float) -> float:
    """Compute bounded exponential backoff with jitter or honor Retry-After hints."""
    response = getattr(exc, "response", None)
    headers = getattr(response, "headers", None)
    if isinstance(headers, dict):
        retry_after = headers.get("Retry-After") or headers.get("retry-after")
        if retry_after is not None:
            try:
                return min(60.0, max(0.0, float(retry_after)))
            except (TypeError, ValueError):
                pass

    match = _RETRY_SECONDS_RE.search(str(exc))
    if match:
        try:
            return min(60.0, max(0.0, float(match.group(1))))
        except ValueError:
            pass

    jitter = random.uniform(0.0, max(0.0, base_delay * 0.5))
    return min(60.0, base_delay * (2**attempt) + jitter)


def _is_non_retryable_quota(exc: Exception) -> bool:
    """Detect zero-quota or daily-exhausted limits where sleeping/retrying the same model fails."""
    msg = str(exc).lower()
    if any(
        token in msg
        for token in (
            "limit: 0",
            "limit:0",
            "generaterequestsperday",
            "per day limit exceeded",
        )
    ):
        return True
    match = _RETRY_DELAY_FIELD_RE.search(str(exc))
    if match:
        try:
            if float(match.group(1)) > 120.0:
                return True
        except ValueError:
            pass
    return False


def _is_daily_exhaustion(exc: Exception) -> bool:
    """Detect per-day model exhaustion so subsequent calls skip directly to fallback models."""
    msg = str(exc).lower()
    return "generaterequestsperday" in msg or "per day limit exceeded" in msg


def _invoke_generate_with_timeout(
    client: genai.Client,
    *,
    model: str,
    contents: Any,
    config: types.GenerateContentConfig,
    timeout_seconds: float | None,
) -> Any:
    """Invoke client.models.generate_content with an explicit wall-clock timeout."""
    if timeout_seconds is None or timeout_seconds <= 0:
        return client.models.generate_content(model=model, contents=contents, config=config)

    executor = concurrent.futures.ThreadPoolExecutor(max_workers=1)
    future = executor.submit(client.models.generate_content, model=model, contents=contents, config=config)
    try:
        return future.result(timeout=timeout_seconds)
    except concurrent.futures.TimeoutError as exc:
        future.cancel()
        raise TimeoutError(f"Gemini request on {model} timed out after {timeout_seconds:.1f}s.") from exc
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def _call_model_with_retries(
    client: genai.Client,
    *,
    model: str,
    contents: Any,
    config: types.GenerateContentConfig,
    max_retries: int,
    base_delay: float,
    timeout_seconds: float | None = GEMINI_TIMEOUT_SECONDS,
) -> Any:
    """Invoke client.models.generate_content with bounded retries for transient 429/503/timeout errors."""
    last_exc: Exception | None = None
    for attempt in range(max_retries + 1):
        try:
            return _invoke_generate_with_timeout(
                client,
                model=model,
                contents=contents,
                config=config,
                timeout_seconds=timeout_seconds,
            )
        except Exception as exc:
            last_exc = exc
            if _is_daily_exhaustion(exc):
                _EXHAUSTED_DAILY_MODELS.add(model.strip())
                raise
            if _is_non_retryable_quota(exc):
                raise
            if not _is_retryable_gemini_error(exc) or attempt >= max_retries:
                raise
            delay = _extract_retry_delay(exc, attempt, base_delay)
            logger.warning(
                "Gemini %s retry %d/%d in %.1fs: %s",
                model,
                attempt + 1,
                max_retries,
                delay,
                _summarize_error_line(exc),
            )
            if delay > 0:
                time.sleep(delay)
    assert last_exc is not None
    raise last_exc


def resolve_fallback_models(
    explicit_fallback: str | list[str] | tuple[str, ...] | None = None,
) -> list[str]:
    """Resolve ordered Gemini fallback models from explicit arg, GEMINI_FALLBACK_MODEL env/settings, and defaults."""
    candidates: list[str] = []
    if isinstance(explicit_fallback, str):
        candidates.extend(part.strip() for part in explicit_fallback.split(",") if part.strip())
    elif explicit_fallback is not None:
        candidates.extend(str(item).strip() for item in explicit_fallback if str(item).strip())

    env_fallback = _read_setting(settings, "GEMINI_FALLBACK_MODEL", "")
    if env_fallback:
        candidates.extend(part.strip() for part in env_fallback.split(",") if part.strip())

    candidates.extend(["gemini-4-hydrogen", "gemini-3.5-flash-lite"])
    deduped: list[str] = []
    for cand in candidates:
        if cand and cand not in deduped:
            deduped.append(cand)
    return deduped


def generate_content_with_retry(
    client: genai.Client,
    *,
    model: str,
    contents: Any,
    config: types.GenerateContentConfig,
    fallback_model: str | list[str] | tuple[str, ...] | None = None,
    max_retries: int = 3,
    base_delay: float = 2.0,
    timeout_seconds: float | None = GEMINI_TIMEOUT_SECONDS,
) -> Any:
    """Call Gemini generate_content with exponential backoff, explicit timeout, and fallback models."""
    primary_clean = model.strip()
    skip_primary = primary_clean in _EXHAUSTED_DAILY_MODELS
    try:
        if skip_primary:
            raise RuntimeError(f"429 RESOURCE_EXHAUSTED: {primary_clean} already exhausted daily quota.")
        return _call_model_with_retries(
            client,
            model=model,
            contents=contents,
            config=config,
            max_retries=max_retries,
            base_delay=base_delay,
            timeout_seconds=timeout_seconds,
        )
    except Exception as exc:
        msg = str(exc).lower()
        is_missing = "not found" in msg or "404" in msg or "no longer available" in msg
        can_fallback = _is_retryable_gemini_error(exc) or is_missing or "permission" in msg
        if not can_fallback:
            raise

        deduped = [cand for cand in resolve_fallback_models(fallback_model) if cand != primary_clean]
        if not deduped:
            raise

        last_exc: Exception = exc
        for fb in deduped:
            logger.warning(
                "Gemini %s failed (%s); falling back to %s",
                model,
                _summarize_error_line(last_exc),
                fb,
            )
            try:
                return _call_model_with_retries(
                    client,
                    model=fb,
                    contents=contents,
                    config=config,
                    max_retries=max_retries,
                    base_delay=base_delay,
                    timeout_seconds=timeout_seconds,
                )
            except Exception as fb_exc:
                last_exc = fb_exc
                fb_msg = str(fb_exc).lower()
                fb_missing = "not found" in fb_msg or "404" in fb_msg or "no longer available" in fb_msg
                if not (_is_retryable_gemini_error(fb_exc) or fb_missing or "permission" in fb_msg):
                    raise
        raise last_exc


def get_genai_client(client: genai.Client | None = None) -> genai.Client:
    """Return the provided genai.Client or initialize one from GEMINI_API_KEY with explicit timeout."""
    if client is not None:
        return client

    api_key = _read_setting(settings, "GEMINI_API_KEY", "")
    if not api_key:
        raise ValueError(
            "GEMINI_API_KEY is missing. Add GEMINI_API_KEY=<your-key> to .env "
            "or set the GEMINI_API_KEY environment variable."
        )
    return genai.Client(api_key=api_key, http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS))


def resolve_gemini_model(model: str | None = None) -> str:
    """Resolve the active Gemini generation model from override, Settings, or env."""
    if model and model.strip():
        return model.strip()
    return _read_setting(settings, "GEMINI_MODEL", "gemini-4-hydrogen")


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
        if lower in {
            "sans-serif",
            "serif",
            "monospace",
            "cursive",
            "fantasy",
            "system-ui",
            "ui-sans-serif",
            "ui-serif",
            "ui-monospace",
        }:
            formatted.append(part)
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
        f"- Score: {critique.score}/10 (passed={critique.passed}, clone_risk={critique.clone_risk_score}/10)",
        f"- Summary: {critique.summary}",
    ]
    if critique.slop_detected:
        lines.append("- Slop patterns flagged: " + "; ".join(critique.slop_detected))
    if critique.clone_flags:
        lines.append("- Clone-risk similarities flagged: " + "; ".join(critique.clone_flags))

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
    "redact_sensitive_text",
    "generate_content_with_retry",
    "get_genai_client",
    "resolve_fallback_models",
    "resolve_gemini_model",
    "primary_font_name",
    "build_css_tokens",
    "format_critique_patch",
    "strip_code_fences",
    "ensure_tokens_in_html",
]
