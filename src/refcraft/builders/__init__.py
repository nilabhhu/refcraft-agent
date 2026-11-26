"""Builders for constrained format outputs (web, pdf, ppt, apk)."""

from __future__ import annotations

from refcraft.builders.apk_builder import ApkUiBundle, build_apk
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
from refcraft.builders.pdf_builder import build_pdf
from refcraft.builders.ppt_builder import DeckPlan, SlideItem, build_ppt
from refcraft.builders.web_builder import build_web

__all__ = [
    "ApkUiBundle",
    "DeckPlan",
    "SlideItem",
    "build_apk",
    "build_css_tokens",
    "build_pdf",
    "build_ppt",
    "build_web",
    "ensure_tokens_in_html",
    "format_critique_patch",
    "generate_content_with_retry",
    "get_genai_client",
    "redact_sensitive_text",
    "resolve_gemini_model",
    "strip_code_fences",
]
