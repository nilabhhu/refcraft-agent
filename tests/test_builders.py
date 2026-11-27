"""Unit and rendering tests for Stage 4 constrained format builders."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from pptx import Presentation

from refcraft.builders import base as base_mod
from refcraft.builders.apk_builder import ApkUiBundle, build_apk
from refcraft.builders.base import (
    build_css_tokens,
    format_critique_patch,
    get_genai_client,
    strip_code_fences,
)
from refcraft.builders.pdf_builder import build_pdf
from refcraft.builders.ppt_builder import DeckPlan, SlideItem, build_ppt
from refcraft.builders.web_builder import build_web
from refcraft.schemas import (
    ColorPalette,
    CritiqueIssue,
    CritiqueResult,
    DesignSpec,
    TargetFormat,
    TypographySpec,
)


def _sample_spec(target_format: TargetFormat = "web") -> DesignSpec:
    return DesignSpec(
        niche="Precision climate grid telemetry",
        target_format=target_format,
        reference_urls=["https://godly.website/website/linear"],
        palette=ColorPalette(
            bg="#F6F5F1",
            surface="#FFFFFF",
            surface_alt="#ECEAE3",
            ink="#141413",
            muted="#63625C",
            accent="#C8461E",
            accent_ink="#FFFFFF",
            border="#DBD8CE",
        ),
        typography=TypographySpec(
            display_font="Instrument Serif",
            body_font="Plus Jakarta Sans",
            mono_font="JetBrains Mono",
            h1_size="clamp(2.5rem, 5vw, 4rem)" if target_format == "web" else "28pt",
            h2_size="2rem" if target_format == "web" else "18pt",
            body_size="1rem" if target_format == "web" else "11pt",
            line_height="1.5",
            letter_spacing_display="-0.03em",
        ),
        grid_columns=4 if target_format == "apk" else 12,
        border_radius_card="12dp" if target_format == "apk" else "6px",
        shadow_style="1px solid hairline border, flat tonal elevation",
        section_cadence=["hero", "metrics", "analysis", "footer"],
        anti_slop_rules=[
            "No purple-to-cyan gradients",
            "No symmetrical 3-column emoji icon grids",
        ],
        synthesis_notes="Warm chalk canvas with vermilion signal accent.",
    )


class _FakeModels:
    def __init__(self, response_text: str) -> None:
        self._response_text = response_text
        self.calls: list[dict[str, Any]] = []

    def generate_content(self, *, model: str, contents: Any, config: Any) -> SimpleNamespace:
        self.calls.append({"model": model, "contents": contents, "config": config})
        return SimpleNamespace(text=self._response_text)


class _FakeClient:
    def __init__(self, response_text: str) -> None:
        self.models = _FakeModels(response_text)


def test_base_helpers_tokens_fences_and_critique(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _sample_spec("web")
    tokens = build_css_tokens(spec)

    assert "fonts.googleapis.com/css2?family=Instrument+Serif:wght@400;500;600;700&display=swap" in tokens
    assert "fonts.googleapis.com/css2?family=Plus+Jakarta+Sans:wght@400;500;600;700&display=swap" in tokens
    assert "fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;500;600;700&display=swap" in tokens
    assert "h1 {" in tokens
    assert "font-size: var(--h1-size);" in tokens
    assert "h2 {" in tokens
    assert "font-size: var(--h2-size);" in tokens
    for var in (
        "--bg: #F6F5F1;",
        "--surface: #FFFFFF;",
        "--surface-alt: #ECEAE3;",
        "--ink: #141413;",
        "--muted: #63625C;",
        "--accent: #C8461E;",
        "--accent-ink: #FFFFFF;",
        "--border: #DBD8CE;",
        "--font-display:",
        "--font-body:",
        "--font-mono:",
        "--radius-card: 6px;",
        "--shadow-card: none;",
        "prefers-reduced-motion",
    ):
        assert var in tokens

    sys_spec = spec.model_copy(
        update={
            "typography": spec.typography.model_copy(
                update={
                    "display_font": "Georgia",
                    "body_font": "Segoe UI",
                    "mono_font": "Consolas",
                }
            )
        }
    )
    sys_tokens = build_css_tokens(sys_spec)
    assert "fonts.googleapis.com" not in sys_tokens

    assert strip_code_fences("```html\n<h1>Hi</h1>\n```") == "<h1>Hi</h1>"
    assert strip_code_fences("```kotlin\npackage demo\n```") == "package demo"

    critique = CritiqueResult(
        score=6,
        passed=False,
        slop_detected=["heavy shadow"],
        issues=[
            CritiqueIssue(
                severity="high",
                area="Hero CTA",
                problem="Insufficient contrast on muted label",
                exact_fix="Use var(--ink) on primary surface",
            )
        ],
        summary="Tighten vertical spacing and contrast.",
    )
    patch = format_critique_patch(critique)
    assert "6/10" in patch
    assert "[HIGH] Hero CTA" in patch
    assert "Use var(--ink)" in patch
    assert format_critique_patch(None) == ""

    monkeypatch.setenv("GEMINI_API_KEY", "")
    monkeypatch.setattr(base_mod.settings, "GEMINI_API_KEY", "")
    with pytest.raises(ValueError, match="GEMINI_API_KEY"):
        get_genai_client(None)


def test_build_web_writes_token_locked_index_html(tmp_path: Path) -> None:
    spec = _sample_spec("web")
    fenced_html = (
        "```html\n"
        "<!DOCTYPE html>\n"
        "<html lang=\"en\">\n"
        "<head><meta charset=\"utf-8\"><title>Grid Telemetry</title></head>\n"
        "<body style=\"background: var(--bg); color: var(--ink);\">\n"
        "  <main><section><h1>Regional Grid Dispatch</h1></section></main>\n"
        "</body>\n"
        "</html>\n"
        "```"
    )
    client = _FakeClient(fenced_html)

    out_path = build_web(
        "Build a climate grid telemetry landing page",
        spec,
        tmp_path,
        client=client,  # type: ignore[arg-type]
    )

    assert out_path == tmp_path / "index.html"
    assert out_path.is_file()
    content = out_path.read_text(encoding="utf-8")
    assert "```" not in content
    assert "--bg: #F6F5F1;" in content
    assert "--accent: #C8461E;" in content
    assert "Regional Grid Dispatch" in content


def test_build_pdf_renders_real_pdf_via_playwright(tmp_path: Path) -> None:
    spec = _sample_spec("pdf")
    editorial_html = (
        "<!DOCTYPE html>\n"
        "<html lang=\"en\">\n"
        "<head><meta charset=\"utf-8\"><title>Grid Briefing</title></head>\n"
        "<body>\n"
        "  <header class=\"avoid-break\"><h1>European Grid Balancing Brief</h1></header>\n"
        "  <section class=\"avoid-break\"><p>Reserve inertia held at 99.4% availability.</p></section>\n"
        "  <table class=\"avoid-break\"><thead><tr><th>Region</th><th>Capacity</th></tr></thead>"
        "  <tbody><tr><td>Nordic</td><td>14.2 GW</td></tr></tbody></table>\n"
        "</body>\n"
        "</html>"
    )
    client = _FakeClient(editorial_html)

    pdf_path = asyncio.run(
        build_pdf(
            "Produce an executive grid balancing briefing PDF",
            spec,
            tmp_path,
            client=client,  # type: ignore[arg-type]
        )
    )

    assert pdf_path == tmp_path / "document.pdf"
    assert (tmp_path / "document.html").is_file()
    assert pdf_path.is_file()
    raw_bytes = pdf_path.read_bytes()
    assert raw_bytes.startswith(b"%PDF-")
    assert len(raw_bytes) > 1000

    html_content = (tmp_path / "document.html").read_text(encoding="utf-8")
    assert "@page" in html_content
    assert "--bg: #F6F5F1;" in html_content


def test_build_ppt_creates_valid_widescreen_deck(tmp_path: Path) -> None:
    spec = _sample_spec("ppt")
    deck_plan = DeckPlan(
        deck_title="Grid Telemetry Q4 Review",
        slides=[
            SlideItem(
                layout="cover",
                title="Grid Inertia Stabilized Across Four Interconnects",
                subtitle="Sub-second frequency telemetry lowered reserve balancing cost by 18%.",
                metrics=[{"label": "Availability", "value": "99.94%"}, {"label": "Savings", "value": "$4.2M"}],
            ),
            SlideItem(
                layout="split_metrics",
                title="Automated Dispatch Replaced Manual Reserve Calls",
                subtitle="Live telemetry across 42 substations",
                bullets=[
                    "Sub-200ms oscillation detection across HVDC links",
                    "Automated battery dispatch cut spinning reserve draw",
                ],
                metrics=[
                    {"label": "Latency P99", "value": "140ms"},
                    {"label": "Peak Shaved", "value": "310 MW"},
                    {"label": "False Alarms", "value": "0.2%"},
                ],
            ),
            SlideItem(
                layout="two_column",
                title="Regional Rollout Separates Telemetry From Control",
                bullets=[
                    "Edge PMU collectors buffer 72h locally",
                    "Zero-trust mTLS gateways enforce read isolation",
                    "Operators kept manual override authority",
                    "Quarterly audit logs exported automatically",
                ],
            ),
            SlideItem(
                layout="table",
                title="Substation Deployment Benchmarks Beat Target SLA",
                table_rows=[
                    ["Region", "Nodes", "Latency", "Uptime"],
                    ["Nordic", "18", "112ms", "99.98%"],
                    ["Central", "14", "138ms", "99.95%"],
                    ["Iberia", "10", "144ms", "99.91%"],
                ],
            ),
            SlideItem(
                layout="closing",
                title="Approve Phase 2 Expansion to Coastal Wind Hubs",
                subtitle="Target deployment window: Q1–Q2 across 24 additional substations.",
                bullets=[
                    "Sign hardware procurement order",
                    "Finalize regional operator training",
                    "Schedule Q1 telemetry dry run",
                ],
            ),
        ],
    )
    client = _FakeClient(deck_plan.model_dump_json())

    pptx_path = build_ppt(
        "Create an executive Q4 grid telemetry deck",
        spec,
        tmp_path,
        client=client,  # type: ignore[arg-type]
    )

    assert pptx_path == tmp_path / "deck.pptx"
    assert pptx_path.is_file()

    prs = Presentation(str(pptx_path))
    assert len(prs.slides) >= 3
    assert len(prs.slides) == 5
    assert round(prs.slide_width.inches, 2) == 13.33
    assert round(prs.slide_height.inches, 2) == 7.5
    assert any(shape.has_table for shape in prs.slides[3].shapes)


def test_build_apk_writes_compose_files_and_preview_html(tmp_path: Path) -> None:
    spec = _sample_spec("apk")
    bundle = ApkUiBundle(
        theme_kt="```kotlin\npackage com.refcraft.ui.theme\n\nval BgColor = Color(0xFFF6F5F1)\n```",
        main_screen_kt="```kotlin\npackage com.refcraft.ui\n\n@Composable fun MainScreen() {}\n```",
        preview_html=(
            "```html\n"
            "<!DOCTYPE html><html><head><title>APK Preview</title></head>"
            "<body style='max-width:390px;min-height:844px;background:var(--bg);color:var(--ink)'>"
            "<main><h1>Grid Monitor</h1></main></body></html>\n"
            "```"
        ),
    )
    client = _FakeClient(bundle.model_dump_json())

    preview_path = build_apk(
        "Create an Android substation field monitor app",
        spec,
        tmp_path,
        client=client,  # type: ignore[arg-type]
    )

    apk_dir = tmp_path / "apk_ui"
    assert preview_path == apk_dir / "preview.html"
    assert (apk_dir / "Theme.kt").is_file()
    assert (apk_dir / "MainScreen.kt").is_file()
    assert preview_path.is_file()

    theme_text = (apk_dir / "Theme.kt").read_text(encoding="utf-8")
    screen_text = (apk_dir / "MainScreen.kt").read_text(encoding="utf-8")
    preview_text = preview_path.read_text(encoding="utf-8")

    assert "```" not in theme_text
    assert "Color(0xFFF6F5F1)" in theme_text
    assert "MainScreen" in screen_text
    assert "```" not in preview_text
    assert "--bg: #F6F5F1;" in preview_text
    assert "--accent: #C8461E;" in preview_text
    assert "--radius-card: 12px;" in preview_text


def test_structured_output_schemas_forbid_additional_properties() -> None:
    from refcraft.schemas import CritiqueResult, DesignSpec

    for model_cls in (DeckPlan, ApkUiBundle, DesignSpec, CritiqueResult):
        assert "additionalProperties" not in json.dumps(model_cls.model_json_schema())
