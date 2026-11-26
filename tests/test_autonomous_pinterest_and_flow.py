"""Tests for 100% autonomous web+Pinterest discovery, Google Flow motion planning, and 60fps kinetic scroll bands."""

from __future__ import annotations

import asyncio
import io
import json
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from PIL import Image
from playwright.async_api import async_playwright
from typer.testing import CliRunner

from refcraft.builders.web_builder import build_web
from refcraft.capture import _capture_pinterest_pin
from refcraft.cli import app
from refcraft.config import PROJECT_ROOT, Settings
from refcraft.mcp_server import mcp as mcp_server_instance
from refcraft.schemas import ColorPalette, DesignSpec, TypographySpec
from refcraft.scroll_frames import (
    KineticTextBeat,
    MotionBandPlan,
    MotionPlan,
    extract_scroll_band,
    plan_motion_bands,
)
from refcraft.search import find_niche_references


def _sample_spec() -> DesignSpec:
    return DesignSpec(
        niche="Precision watchmaking atelier",
        target_format="web",
        reference_urls=[
            "https://godly.website/website/tourbillon-studio",
            "https://land-book.com/websites/horology",
            "https://www.pinterest.com/pin/4455667788/",
        ],
        palette=ColorPalette(
            bg="#111214",
            surface="#1A1C20",
            surface_alt="#23262C",
            ink="#F4F1EA",
            muted="#A6A095",
            accent="#D4843E",
            accent_ink="#111214",
            border="#2F333B",
        ),
        typography=TypographySpec(
            display_font="Cormorant Garamond",
            body_font="Plus Jakarta Sans",
            mono_font="JetBrains Mono",
            h1_size="clamp(2.75rem, 6vw, 4.75rem)",
            h2_size="2.25rem",
            body_size="1rem",
            line_height="1.5",
            letter_spacing_display="-0.025em",
        ),
        grid_columns=12,
        border_radius_card="10px",
        shadow_style="1px solid hairline border, flat tonal elevation",
        section_cadence=["hero", "movement", "caliber", "footer"],
        anti_slop_rules=["Zero neon gradients", "Zero placeholder copy"],
    )


def _png_bytes(color: tuple[int, int, int] = (212, 132, 62)) -> bytes:
    buf = io.BytesIO()
    img = Image.new("RGB", (64, 48), color=color)
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_autonomous_mixed_web_and_pinterest_search_when_urls_none(monkeypatch: pytest.MonkeyPatch) -> None:
    observed_queries: list[str] = []

    def fake_ddgs(query: str, max_results: int) -> list[dict[str, str]]:
        observed_queries.append(query)
        if "site:pinterest.com/pin" in query:
            return [
                {"url": "https://www.pinterest.com/login/", "title": "Login"},
                {"url": "https://www.pinterest.com/ideas/horology/", "title": "Ideas board"},
                {"url": "https://www.pinterest.com/pin/101010101/", "title": "Horology dial macro"},
                {"url": "https://in.pinterest.com/pin/202020202/", "title": "Brass gear typography"},
            ]
        return [
            {"url": "https://godly.website/website/atelier-one", "title": "Atelier One"},
            {"url": "https://godly.website/website/atelier-duplicate", "title": "Duplicate domain"},
            {"url": "https://awwwards.com/sites/chronometer", "title": "Chronometer"},
            {"url": "https://land-book.com/websites/fallback-site", "title": "Fallback Site"},
            {"url": "https://mobbin.com/login", "title": "Sign In"},
        ]

    monkeypatch.setattr("refcraft.search._search_ddgs", fake_ddgs)
    cfg = Settings(TAVILY_API_KEY="", SERPER_API_KEY="")

    # count=4 returns top 2 unique allowlisted domains + 2 public Pinterest /pin/ URLs autonomously.
    mixed_four = find_niche_references(
        "luxury watchmaking",
        "web",
        count=4,
        custom_urls=None,
        include_pinterest=True,
        active_settings=cfg,
    )
    urls_four = [item["url"] for item in mixed_four]
    assert urls_four == [
        "https://godly.website/website/atelier-one",
        "https://awwwards.com/sites/chronometer",
        "https://www.pinterest.com/pin/101010101/",
        "https://in.pinterest.com/pin/202020202/",
    ]
    assert any('site:pinterest.com/pin "luxury watchmaking" ui website design' in q for q in observed_queries)

    # count=3 (default) mixes 2 live allowlist sites + 1 Pinterest pin.
    mixed_three = find_niche_references(
        "luxury watchmaking",
        "web",
        count=3,
        custom_urls=None,
        include_pinterest=True,
        active_settings=cfg,
    )
    assert [item["url"] for item in mixed_three] == [
        "https://godly.website/website/atelier-one",
        "https://awwwards.com/sites/chronometer",
        "https://www.pinterest.com/pin/101010101/",
    ]


def test_autonomous_pinterest_pin_capture_with_mock_httpx(tmp_path: Path) -> None:
    img_data = _png_bytes((212, 132, 62))
    html = """<!doctype html>
<html>
  <head>
    <meta property="og:title" content="Swiss Caliber Escapement Pin" />
    <meta property="og:image" content="https://i.pinimg.com/1200x/ab/cd/ef/sample.jpg" />
  </head>
  <body><div>Pin preview</div></body>
</html>"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://www.pinterest.com/pin/4455667788/":
            return httpx.Response(200, text=html, headers={"content-type": "text/html"})
        if url == "https://i.pinimg.com/1200x/ab/cd/ef/sample.jpg":
            return httpx.Response(200, content=img_data, headers={"content-type": "image/png"})
        return httpx.Response(404)

    async def _run() -> object:
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), follow_redirects=False) as client:
            return await _capture_pinterest_pin(
                "https://www.pinterest.com/pin/4455667788/",
                tmp_path,
                http_client=client,
            )

    extracted = asyncio.run(_run())
    assert extracted is not None
    assert extracted.layout_summary == "Autonomous Pinterest visual moodboard reference"
    assert extracted.colors_hex
    assert (tmp_path / extracted.screenshot_paths[0]).is_file()


def test_plan_motion_bands_writes_plan_and_kinetic_beats(tmp_path: Path) -> None:
    # Ensure new Pydantic schemas never emit additionalProperties for Gemini Structured Outputs.
    for schema_cls in (KineticTextBeat, MotionBandPlan, MotionPlan):
        assert "additionalProperties" not in json.dumps(schema_cls.model_json_schema())

    spec = _sample_spec()
    mock_plan = MotionPlan(
        niche=spec.niche,
        bands=[
            MotionBandPlan(
                band_id="band-01",
                label="01 / SIGNATURE CRAFT",
                title="Tourbillon Bridge Architecture",
                caption="Scroll through 300fps slow-motion escapement rotation.",
                flow_mode="cinematic_broll",
                flow_prompt="Low-key macro orbital push-in over brushed titanium tourbillon bridge, #D4843E warm rim light, zero text.",
                kinetic_beats=[
                    KineticTextBeat(
                        at_percent=10,
                        eyebrow="01 / CALIBER 9",
                        headline="Zero Friction Escapement",
                        subtext="Silicone pallet fork oscillating cleanly at 28,800 vph.",
                        motion_style="slide_up_mask",
                    ),
                    KineticTextBeat(
                        at_percent=45,
                        eyebrow="TACTILE PRECISION",
                        headline="Hand-Beveled Bridges",
                        subtext="Anglage edges catching calibrated warm tungsten grazing light.",
                        motion_style="horizontal_parallax",
                    ),
                    KineticTextBeat(
                        at_percent=80,
                        eyebrow="CHRONOMETRY LOCK",
                        headline="Within Minus Two Seconds",
                        subtext="Six-position thermal regulation verified before casing.",
                        motion_style="scale_focus",
                    ),
                ],
            ),
            MotionBandPlan(
                band_id="band-02",
                label="02 / KINETIC TYPE",
                title="Dimensional Typographic Reveal",
                caption="Monolithic brass typography sweeping across matte obsidian.",
                flow_mode="kinetic_typography_3d",
                flow_prompt="Bold 3D brushed brass monolithic typography spelling 'CALIBER NINE' rotating slowly in obsidian studio haze.",
                kinetic_beats=[
                    KineticTextBeat(
                        at_percent=12,
                        eyebrow="FORM & LETTER",
                        headline="Sculpted Brass Numerals",
                        subtext="Serif apertures proportioned like classical observatory regulators.",
                        motion_style="split_reveal",
                    ),
                    KineticTextBeat(
                        at_percent=50,
                        eyebrow="OPTICAL RHYTHM",
                        headline="Sub-Millimeter Depth",
                        subtext="Scroll progress drives live lateral parallax across type planes.",
                        motion_style="horizontal_parallax",
                    ),
                    KineticTextBeat(
                        at_percent=82,
                        eyebrow="LEGACY STAMP",
                        headline="Numbered Edition 01/50",
                        subtext="Laser-engraved caseback synchronized to frame completion.",
                        motion_style="slide_up_mask",
                    ),
                ],
            ),
            MotionBandPlan(
                band_id="band-03",
                label="03 / FINISH",
                title="Sapphire Box Crystal Panorama",
                caption="Edge-to-edge dome reflections settling on dial indices.",
                flow_mode="cinematic_broll",
                flow_prompt="Smooth 7s low-angle dolly past double-domed sapphire crystal edge over textured dial.",
                kinetic_beats=[
                    KineticTextBeat(
                        at_percent=15,
                        eyebrow="CRYSTAL CLARITY",
                        headline="Anti-Reflective Sapphire",
                        subtext="Multi-layer optical coating eliminates off-axis glare.",
                        motion_style="scale_focus",
                    ),
                    KineticTextBeat(
                        at_percent=48,
                        eyebrow="DIAL TEXTURE",
                        headline="Micro-Blasted Ruthenium",
                        subtext="Matte grain absorbs stray highlights for crisp legibility.",
                        motion_style="slide_up_mask",
                    ),
                    KineticTextBeat(
                        at_percent=84,
                        eyebrow="ATELIER HANDOFF",
                        headline="Ready For The Wrist",
                        subtext="Engage Auto Loop or scroll back to re-inspect every frame.",
                        motion_style="split_reveal",
                    ),
                ],
            ),
        ],
    )

    fake_client = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=lambda **kwargs: SimpleNamespace(text=mock_plan.model_dump_json())
        )
    )

    plan = plan_motion_bands(
        "Build a precision tourbillon watch launch showcase",
        spec,
        tmp_path,
        band_count=3,
        client=fake_client,  # type: ignore[arg-type]
    )

    assert len(plan.bands) == 3
    assert any(b.flow_mode == "kinetic_typography_3d" for b in plan.bands)
    assert (tmp_path / "motion_plan.json").is_file()
    assert (tmp_path / "flow_prompts.md").is_file()
    prompts_md = (tmp_path / "flow_prompts.md").read_text(encoding="utf-8")
    assert "kinetic_typography_3d" in prompts_md
    assert "horizontal_parallax" in prompts_md


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="ffmpeg binary not available on PATH")
def test_extract_scroll_band_with_motion_band_plan(tmp_path: Path) -> None:
    ffmpeg_bin = shutil.which("ffmpeg")
    assert ffmpeg_bin is not None

    sample_mp4 = tmp_path / "flow_shot.mp4"
    proc = subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=duration=1:size=320x180:rate=12",
            "-pix_fmt",
            "yuv420p",
            str(sample_mp4),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if proc.returncode != 0 or not sample_mp4.is_file():
        pytest.skip("ffmpeg could not encode synthetic testsrc MP4.")

    band = MotionBandPlan(
        band_id="band-01",
        label="01 / KINETIC CRAFT",
        title="Escapement Macro Motion",
        caption="Scroll to scrub WebP frames synced with moving typography.",
        flow_mode="kinetic_typography_3d",
        flow_prompt="Bold 3D watchmaking typography sweep.",
        kinetic_beats=[
            KineticTextBeat(
                at_percent=15,
                eyebrow="01 / CALIBER",
                headline="Precision Escapement",
                subtext="Rendered directly inside the sticky viewport canvas.",
                motion_style="horizontal_parallax",
            )
        ],
    )

    manifest = extract_scroll_band(sample_mp4, band, tmp_path / "pack", fps=8, max_frames=8, max_width=320)
    assert manifest["band_id"] == "band-01"
    assert manifest["flow_mode"] == "kinetic_typography_3d"
    assert len(manifest["kinetic_beats"]) == 1
    assert manifest["kinetic_beats"][0]["motion_style"] == "horizontal_parallax"
    assert (tmp_path / "pack" / manifest["frames"][0]).is_file()
    assert (tmp_path / "pack" / "frames" / "band-01" / "manifest.json").is_file()


def test_build_web_renders_kinetic_moving_text_and_valid_js(tmp_path: Path) -> None:
    spec = _sample_spec()
    mock_html = """<!DOCTYPE html>
<html lang="en">
<head><title>Atelier Showcase</title></head>
<body>
  <section id="hero"><h1>Caliber Nine</h1></section>
  <!-- REFCRAFT_SCROLL_BAND_1 -->
  <footer>Swiss Atelier</footer>
</body>
</html>"""

    fake_client = SimpleNamespace(
        models=SimpleNamespace(
            generate_content=lambda **kwargs: SimpleNamespace(text=mock_html)
        )
    )

    band = {
        "band_id": "band-01",
        "label": "01 / SIGNATURE CRAFT",
        "title": "Tourbillon Cage Motion",
        "caption": "Scrub every 60fps kinetic frame.",
        "frames": ["frames/band-01/frame_0001.webp"],
        "kinetic_beats": [
            {
                "at_percent": 10,
                "eyebrow": "CALIBER 09",
                "headline": "Zero Gravity Balance",
                "subtext": "Slide-up mask reveal synchronized with opening frame.",
                "motion_style": "slide_up_mask",
            },
            {
                "at_percent": 50,
                "eyebrow": "LATERAL DRIFT",
                "headline": "Parallel Escapement Beat",
                "subtext": "GPU horizontal parallax typography tracks scroll velocity.",
                "motion_style": "horizontal_parallax",
            },
            {
                "at_percent": 82,
                "eyebrow": "APERTURE LOCK",
                "headline": "Observatory Standard",
                "subtext": "Scale focus beat settles cleanly over closing silhouette.",
                "motion_style": "scale_focus",
            },
        ],
    }

    html_path = build_web(
        "Design an editorial watchmaking launch page",
        spec,
        tmp_path / "web_kinetic",
        client=fake_client,  # type: ignore[arg-type]
        scroll_bands=[band],
    )
    rendered = html_path.read_text(encoding="utf-8")
    assert "<canvas" in rendered
    assert "rc-kinetic-stage" in rendered
    assert "rc-kinetic-beat" in rendered
    assert "renderKineticBeats" in rendered
    assert "horizontal_parallax" in rendered
    assert "SCROLL TO EXPLORE" in rendered
    assert "Auto Loop" in rendered
    assert "@media (prefers-reduced-motion: reduce)" in rendered

    # Execute generated page in headless Chromium to guarantee zero JS syntax/runtime errors.
    js_errors: list[str] = []

    async def _check_dom() -> None:
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True)
            try:
                page = await browser.new_page(viewport={"width": 1280, "height": 800})
                page.on("pageerror", lambda err: js_errors.append(str(err)))
                await page.set_content(rendered, wait_until="domcontentloaded")
                beat_count = await page.locator(".rc-kinetic-beat").count()
                assert beat_count == 3
                btn_text = await page.locator(".rc-auto-loop-btn").inner_text()
                assert "AUTO LOOP" in btn_text.upper()
            finally:
                await browser.close()

    asyncio.run(_check_dom())
    assert js_errors == []


def test_cli_plan_motion_and_mcp_registration() -> None:
    tools = asyncio.run(mcp_server_instance.list_tools())
    tool_names = {tool.name for tool in tools}
    assert {
        "refcraft_inspect_refs",
        "refcraft_plan_motion_bands",
        "refcraft_prepare_scroll_frames",
        "refcraft_build",
    }.issubset(tool_names)

    runner = CliRunner()
    pm_help = runner.invoke(app, ["plan-motion", "--help"])
    assert pm_help.exit_code == 0
    assert "--niche" in pm_help.stdout
    assert "--bands" in pm_help.stdout

    build_help = runner.invoke(app, ["build", "--help"], env={"COLUMNS": "160"})
    assert build_help.exit_code == 0
    assert "--plan-motion" in build_help.stdout
    assert "--include-pinterest" in build_help.stdout

    skill_text = (PROJECT_ROOT / "integrations" / "SKILL.md").read_text(encoding="utf-8")
    assert "refcraft_plan_motion_bands" in skill_text
    assert "Google Flow" in skill_text
