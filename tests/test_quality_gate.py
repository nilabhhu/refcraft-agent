"""Tests for zero-token quality gate, PPTX HTML mirror, pinned references, and SSRF guards."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PIL import Image
from pptx import Presentation
from pptx.util import Inches
import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from refcraft.builders import base as base_mod
from refcraft.builders.ppt_builder import DeckPlan, MetricItem, SlideItem, build_ppt
from refcraft.cache import clear_pinned_refs, load_pinned_refs, pin_image_reference
from refcraft.cli import app
from refcraft.critic import critique_output, render_artifact_to_pngs
from refcraft.dashboard import create_dashboard_app
from refcraft import mcp_server
from refcraft.quality_gate import (
    audit_html_dom,
    audit_html_slop,
    audit_palette_contrast,
    audit_pptx_geometry,
    auto_fix_palette_contrast,
    contrast_ratio,
    enforce_palette_originality,
)
from refcraft.schemas import ColorPalette, CritiqueResult, DesignSpec, ExtractedStyles, TypographySpec
from refcraft.search import is_public_http_url


def _spec(target_format: str = "web", accent_ink: str = "#FFFFFF", ink: str = "#141413") -> DesignSpec:
    return DesignSpec(
        niche="Precision grid telemetry",
        target_format=target_format,  # type: ignore[arg-type]
        reference_urls=["https://example.com"],
        palette=ColorPalette(
            bg="#F6F5F1",
            surface="#FFFFFF",
            surface_alt="#ECEAE3",
            ink=ink,
            muted="#575654",
            accent="#FACC15" if accent_ink == "#FFFFFF" else "#0B5D4E",
            accent_ink=accent_ink,
            border="#DBD8CE",
        ),
        typography=TypographySpec(
            display_font="Space Grotesk",
            body_font="Inter",
            mono_font="JetBrains Mono",
            h1_size="3rem",
            h2_size="2rem",
            body_size="1rem",
            line_height="1.5",
            letter_spacing_display="-0.03em",
        ),
        grid_columns=12,
        border_radius_card="6px",
        shadow_style="1px solid hairline border, flat elevation",
        section_cadence=["hero", "metrics", "footer"],
        anti_slop_rules=["No purple gradients"],
        synthesis_notes="Stone ground.",
    )


def test_wcag_contrast_math_and_auto_fix() -> None:
    assert contrast_ratio("#141413", "#F6F5F1") > 15.0
    broken = _spec("web", accent_ink="#FFFFFF")  # #FFFFFF on yellow #FACC15 fails WCAG AA
    assert audit_palette_contrast(broken.palette)
    fixed = auto_fix_palette_contrast(broken)
    assert fixed.palette.accent_ink == "#111111"
    assert contrast_ratio(fixed.palette.accent_ink, fixed.palette.accent) >= 4.5
    assert not any("high" == i.severity for i in audit_palette_contrast(fixed.palette))


def test_html_slop_and_dom_overflow_audit(tmp_path: Path) -> None:
    bad_html = (
        "<!DOCTYPE html><html><body style='margin:0;'>"
        "<div style='width:2000px;'>Unlock the future of next-gen workflows today.</div>"
        "</body></html>"
    )
    slop_issues = audit_html_slop(bad_html, _spec("web", accent_ink="#111111"))
    assert any(i.area == "Design tokens" and i.severity == "high" for i in slop_issues)
    assert any(i.area == "Copy craft" for i in slop_issues)

    page_path = tmp_path / "overflow.html"
    page_path.write_text(bad_html, encoding="utf-8")
    dom_issues = asyncio.run(audit_html_dom(page_path, "web"))
    assert any("Horizontal overflow" in i.problem and i.severity == "high" for i in dom_issues)


def test_pptx_geometry_audit_and_html_mirror_preview(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec("ppt", accent_ink="#FFFFFF")
    # Build a clean deck using _FakeClient and verify slides_preview.html + Playwright Tier-2 preview
    plan = DeckPlan(
        deck_title="GridPulse Q4 Review",
        slides=[
            SlideItem(
                layout="cover",
                title="GridPulse Stabilized Four Regional Interconnects",
                subtitle="Sub-second telemetry lowered balancing cost.",
                metrics=[MetricItem(label="Availability", value="99.94%")],
            ),
            SlideItem(
                layout="split_metrics",
                title="Automated Dispatch Replaced Manual Reserves",
                subtitle="Live Q4 operations across substations",
                bullets=[
                    "Sub-200ms oscillation detection across links",
                    "Automated storage dispatch reduced spinning reserve",
                ],
                metrics=[
                    MetricItem(label="Capacity", value="1.4 GW"),
                    MetricItem(label="Growth", value="+42%"),
                ],
            ),
            SlideItem(
                layout="closing",
                title="Series B Capital Allocation Approved",
                subtitle="Expand regional interconnect nodes through 2027.",
                bullets=["Deploy North cluster", "Sign TSO telemetry pilots"],
            ),
        ],
    )
    fake_client = SimpleNamespace(
        models=SimpleNamespace(generate_content=lambda **kwargs: SimpleNamespace(text=plan.model_dump_json()))
    )
    pptx_path = build_ppt(
        "5-slide Q4 telemetry deck",
        spec,
        tmp_path,
        client=fake_client,  # type: ignore[arg-type]
    )
    assert (tmp_path / "slides_preview.html").is_file()
    assert audit_pptx_geometry(pptx_path) == []

    monkeypatch.setattr("refcraft.critic.shutil.which", lambda _: None)
    slide_pngs = asyncio.run(render_artifact_to_pngs(pptx_path, "ppt", tmp_path / "previews"))
    assert len(slide_pngs) == 3
    with Image.open(slide_pngs[0]) as img:
        assert img.size == (1280, 720)

    # Now craft a flawed PPTX with an empty textbox + colliding boxes
    bad_pptx = tmp_path / "bad.pptx"
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    slide.shapes.add_textbox(Inches(1), Inches(1), Inches(4), Inches(1))  # empty
    b1 = slide.shapes.add_textbox(Inches(1), Inches(2), Inches(4), Inches(2))
    b1.text_frame.text = "First box"
    b2 = slide.shapes.add_textbox(Inches(2), Inches(2.5), Inches(4), Inches(2))
    b2.text_frame.text = "Overlapping box"
    prs.save(str(bad_pptx))
    bad_issues = audit_pptx_geometry(bad_pptx)
    assert any("empty" in i.area for i in bad_issues)
    assert any("overlap" in i.area for i in bad_issues)

    # Verify deterministic high issue overrides VLM pass in critique_output
    res = critique_output(
        [slide_pngs[0]],
        [],
        spec,
        "Deck",
        client=SimpleNamespace(
            models=SimpleNamespace(
                generate_content=lambda **kwargs: SimpleNamespace(
                    text=CritiqueResult(
                        score=9, passed=True, slop_detected=[], issues=[], summary="Looks nice"
                    ).model_dump_json()
                )
            )
        ),  # type: ignore[arg-type]
        deterministic_issues=bad_issues,
    )
    assert res.passed is False
    assert res.score <= 6


def test_pinned_reference_bank_cli_and_relative_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src_img = tmp_path / "golden_card.png"
    Image.new("RGB", (600, 400), "#0B5D4E").save(src_img)
    cache_root = tmp_path / "cache_store"

    entry = pin_image_reference("web", "clean energy telemetry", src_img, title="Golden Ref", cache_dir=cache_root)
    assert entry.url.startswith("pinned://")
    assert entry.title == "Golden Ref"
    assert "#0B5D4E" in entry.colors_hex
    loaded = load_pinned_refs("web", "clean energy telemetry", cache_dir=cache_root)
    assert len(loaded) == 1
    assert clear_pinned_refs("web", "clean energy telemetry", cache_dir=cache_root) is True
    assert load_pinned_refs("web", "clean energy telemetry", cache_dir=cache_root) == []

    monkeypatch.setattr("refcraft.cache.settings.CACHE_DIR", cache_root)
    runner = CliRunner()
    res = runner.invoke(
        app,
        ["pin-ref", "--format", "web", "--niche", "saas", "--source", str(src_img), "--title", "SaaS UI"],
    )
    assert res.exit_code == 0
    assert "Pinned image reference" in res.stdout
    clear_res = runner.invoke(app, ["pin-ref", "--format", "web", "--niche", "saas", "--clear"])
    assert clear_res.exit_code == 0


def test_ssrf_guards_and_daily_quota_fast_skip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    assert is_public_http_url("https://example.com") is True
    assert is_public_http_url("http://127.0.0.1:8780") is False
    assert is_public_http_url("http://localhost:3000") is False
    assert is_public_http_url("http://169.254.169.254/latest/meta-data") is False
    assert is_public_http_url("http://10.0.0.5/admin") is False
    assert is_public_http_url("http://printer.local/") is False

    monkeypatch.setenv("REFCRAFT_ALLOW_LOCAL_REFS", "0")
    monkeypatch.setattr(mcp_server.settings, "REFCRAFT_ALLOW_LOCAL_REFS", False)
    with pytest.raises(ValueError, match="Non-public"):
        mcp_server._validate_mcp_urls(["http://127.0.0.1:8780"])

    dash = create_dashboard_app(output_dir=tmp_path)
    with TestClient(dash) as client:
        resp = client.post(
            "/api/build",
            json={
                "format": "web",
                "niche": "saas",
                "prompt": "Build page",
                "urls": ["http://169.254.169.254/latest/meta-data"],
            },
        )
        assert resp.status_code == 400

    # Daily quota exhaustion skips sleep immediately and remembers model in-session
    base_mod._EXHAUSTED_DAILY_MODELS.clear()
    sleep_calls: list[float] = []
    monkeypatch.setattr(base_mod.time, "sleep", lambda s: sleep_calls.append(s))

    seen_models: list[str] = []

    class _DailyQuotaModels:
        def generate_content(self, *, model: str, contents: Any, config: Any) -> SimpleNamespace:
            seen_models.append(model)
            if model == "gemini-4-hydrogen":
                raise RuntimeError("429 GenerateRequestsPerDayPerProjectPerModel-FreeTier retryDelay: 64400s")
            return SimpleNamespace(text="ok")

    c = SimpleNamespace(models=_DailyQuotaModels())
    r1 = base_mod.generate_content_with_retry(
        c,  # type: ignore[arg-type]
        model="gemini-4-hydrogen",
        contents="p",
        config=base_mod.types.GenerateContentConfig(temperature=0.1),
    )
    r2 = base_mod.generate_content_with_retry(
        c,  # type: ignore[arg-type]
        model="gemini-4-hydrogen",
        contents="p",
        config=base_mod.types.GenerateContentConfig(temperature=0.1),
    )
    assert r1.text == "ok" and r2.text == "ok"
    assert sleep_calls == []
    # Second call skipped calling exhausted gemini-4-hydrogen completely!
    assert seen_models == ["gemini-4-hydrogen", "gemini-3.5-flash-lite", "gemini-3.5-flash-lite"]
    base_mod._EXHAUSTED_DAILY_MODELS.clear()

    # Check expanded redaction for macOS/Linux/query params
    scrubbed = base_mod.redact_sensitive_text(
        "https://api.example.com/v1?key=supersecret123 /home/alice/secret.pdf D:\\" + "Users\\alice\\key.txt"
    )
    assert "supersecret123" not in scrubbed
    assert "alice" not in scrubbed


def test_enforce_palette_originality_shifts_close_accent_and_ignores_neutrals() -> None:
    spec = _spec("web", accent_ink="#111111")  # accent is #0B5D4E
    neutral_refs = [
        ExtractedStyles(url="https://example.com/1", colors_hex=["#FFFFFF", "#141413", "#F6F5F1", "#888888"])
    ]
    unchanged = enforce_palette_originality(spec, neutral_refs)
    assert unchanged.palette.accent == "#0B5D4E"

    clashing_refs = [
        ExtractedStyles(url="https://example.com/2", colors_hex=["#FFFFFF", "#0F6252"])  # RGB distance ~6.4 < 28
    ]
    shifted = enforce_palette_originality(spec, clashing_refs)
    assert shifted.palette.accent != "#0B5D4E"
    assert contrast_ratio(shifted.palette.accent_ink, shifted.palette.accent) >= 4.5

    bright_spec = _spec("web", accent_ink="#FFFFFF")  # accent is #FACC15 (fails AA with white ink)
    bright_clashing = [ExtractedStyles(url="https://example.com/3", colors_hex=["#F9CC18"])]
    bright_shifted = enforce_palette_originality(bright_spec, bright_clashing)
    assert bright_shifted.palette.accent != "#FACC15"
    assert contrast_ratio(bright_shifted.palette.accent_ink, bright_shifted.palette.accent) >= 4.5
