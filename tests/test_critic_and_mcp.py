"""Tests for Stage 5 visual critic, pipeline auto-refine loop, CLI, and MCP server."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from PIL import Image
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.util import Inches, Pt
from typer.testing import CliRunner

from refcraft import mcp_server, pipeline as pipeline_mod
from refcraft.cli import app
from refcraft.config import PROJECT_ROOT
from refcraft.critic import critique_output, render_artifact_to_pngs
from refcraft.schemas import (
    ColorPalette,
    CritiqueIssue,
    CritiqueResult,
    DesignSpec,
    ExtractedStyles,
    ReferenceSourceNote,
    TypographySpec,
)


def _sample_spec(target_format: str = "web") -> DesignSpec:
    return DesignSpec(
        niche="Precision grid telemetry",
        target_format=target_format,  # type: ignore[arg-type]
        reference_urls=["https://example.com"],
        source_notes=[
            ReferenceSourceNote(
                url="https://example.com",
                dimension_borrowed="spacing_grid",
                what_was_abstracted="12-column density and vertical section padding",
                what_was_deliberately_changed="Different serif/sans typography and hue-shifted vermilion accent",
            )
        ],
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
            h1_size="3rem",
            h2_size="2rem",
            body_size="1rem",
            line_height="1.5",
            letter_spacing_display="-0.03em",
        ),
        grid_columns=12,
        border_radius_card="6px",
        shadow_style="1px solid hairline border, flat tonal elevation",
        section_cadence=["hero", "metrics", "footer"],
        anti_slop_rules=["No purple gradients", "No emoji 3-column card grids"],
        synthesis_notes="Editorial chalk surface with vermilion accent.",
    )


class _SingleResponseModels:
    def __init__(self, payload: str) -> None:
        self._payload = payload
        self.calls: list[dict[str, Any]] = []

    def generate_content(self, *, model: str, contents: Any, config: Any) -> SimpleNamespace:
        self.calls.append({"model": model, "contents": contents, "config": config})
        return SimpleNamespace(text=self._payload)


class _SingleResponseClient:
    def __init__(self, payload: str) -> None:
        self.models = _SingleResponseModels(payload)


class _SequencedModels:
    def __init__(self, responses: list[str]) -> None:
        self._responses = list(responses)
        self.calls: list[dict[str, Any]] = []

    def generate_content(self, *, model: str, contents: Any, config: Any) -> SimpleNamespace:
        self.calls.append({"model": model, "contents": contents, "config": config})
        if not self._responses:
            raise AssertionError("Unexpected extra Gemini call")
        return SimpleNamespace(text=self._responses.pop(0))


class _SequencedClient:
    def __init__(self, responses: list[str]) -> None:
        self.models = _SequencedModels(responses)


def test_render_artifact_to_pngs_html_and_pptx(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    html_file = tmp_path / "index.html"
    html_file.write_text(
        "<!DOCTYPE html><html><body style='background:#F6F5F1;color:#141413;margin:40px;'>"
        "<h1>Grid Dispatch Console</h1><p>Live substation inertia telemetry.</p></body></html>",
        encoding="utf-8",
    )

    web_pngs = asyncio.run(render_artifact_to_pngs(html_file, "web", tmp_path / "web_previews"))
    assert len(web_pngs) == 3
    assert all(p.is_file() and p.stat().st_size > 0 for p in web_pngs)
    with Image.open(web_pngs[0]) as vp_img:
        assert vp_img.size == (1440, 900)
    with Image.open(web_pngs[2]) as mob_img:
        assert mob_img.size == (390, 844)

    pptx_file = tmp_path / "deck.pptx"
    prs = Presentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    slide = prs.slides.add_slide(prs.slide_layouts[6])
    slide.background.fill.solid()
    slide.background.fill.fore_color.rgb = RGBColor(0xF6, 0xF5, 0xF1)
    box = slide.shapes.add_textbox(Inches(0.7), Inches(0.7), Inches(10), Inches(1.5))
    run = box.text_frame.paragraphs[0].add_run()
    run.text = "Substation Brief"
    run.font.size = Pt(32)
    prs.save(str(pptx_file))

    monkeypatch.setattr("refcraft.critic.shutil.which", lambda _: None)
    ppt_pngs = asyncio.run(render_artifact_to_pngs(pptx_file, "ppt", tmp_path / "ppt_previews"))
    assert len(ppt_pngs) == 1
    assert ppt_pngs[0].is_file()
    with Image.open(ppt_pngs[0]) as slide_img:
        assert slide_img.size == (1280, 720)


def test_critique_output_enforces_deterministic_pass_gate(tmp_path: Path) -> None:
    preview_png = tmp_path / "output_viewport.png"
    Image.new("RGB", (640, 360), "#F6F5F1").save(preview_png)
    ref_png = tmp_path / "ref.png"
    Image.new("RGB", (640, 360), "#FFFFFF").save(ref_png)

    spec = _sample_spec("web")
    refs = [ExtractedStyles(url="https://example.com", screenshot_paths=[str(ref_png)])]

    high_issue_payload = CritiqueResult(
        score=8,
        passed=True,  # Deliberately inconsistent model boolean; Python gate must override to False.
        slop_detected=[],
        issues=[
            CritiqueIssue(
                severity="high",
                area="Hero button",
                problem="Low contrast label",
                exact_fix="Use var(--accent-ink) on var(--accent)",
            )
        ],
        summary="Good overall but high-severity contrast issue blocks pass.",
    ).model_dump_json()

    res_fail = critique_output(
        [preview_png],
        refs,
        spec,
        "Telemetry page",
        client=_SingleResponseClient(high_issue_payload),  # type: ignore[arg-type]
    )
    assert res_fail.score == 8
    assert res_fail.passed is False

    low_issue_payload = CritiqueResult(
        score=8,
        passed=False,  # Deliberately false; score >= 8 and 0 high issues => must pass.
        slop_detected=[],
        issues=[
            CritiqueIssue(
                severity="medium",
                area="Footer",
                problem="Slightly generous bottom margin",
                exact_fix="Reduce footer padding-bottom by 8px",
            )
        ],
        summary="Strong visual hierarchy and token fidelity.",
    ).model_dump_json()

    res_pass = critique_output(
        [preview_png],
        refs,
        spec,
        "Telemetry page",
        client=_SingleResponseClient(low_issue_payload),  # type: ignore[arg-type]
    )
    assert res_pass.score == 8
    assert res_pass.passed is True

    score_seven_payload = CritiqueResult(
        score=7,
        passed=True,
        slop_detected=["cramped card grid"],
        issues=[],
        summary="Needs stronger hierarchy.",
    ).model_dump_json()

    res_low_score = critique_output(
        [preview_png],
        refs,
        spec,
        "Telemetry page",
        client=_SingleResponseClient(score_seven_payload),  # type: ignore[arg-type]
    )
    assert res_low_score.score == 7
    assert res_low_score.passed is False


def test_pipeline_auto_refine_loop_writes_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ref_png = tmp_path / "ref_shot.png"
    Image.new("RGB", (800, 450), "#F6F5F1").save(ref_png)
    spec = _sample_spec("web")

    monkeypatch.setattr(
        pipeline_mod,
        "find_niche_references",
        lambda **kwargs: [{"url": "https://example.com", "title": "Example"}],
    )

    async def fake_capture(urls, target_format, out_dir):
        return [
            ExtractedStyles(
                url="https://example.com",
                title="Example",
                screenshot_paths=[str(ref_png)],
                fonts=["Instrument Serif"],
                colors_hex=["#F6F5F1", "#141413", "#C8461E"],
            )
        ]

    monkeypatch.setattr(pipeline_mod, "capture_references", fake_capture)

    round1_html = "<!DOCTYPE html><html><body><h1>Draft 1</h1></body></html>"
    round1_critique = CritiqueResult(
        score=6,
        passed=False,
        slop_detected=["flat unstyled draft"],
        issues=[
            CritiqueIssue(
                severity="high",
                area="Hero",
                problem="Missing metrics card grid",
                exact_fix="Add surface metrics strip using var(--surface)",
            )
        ],
        summary="Needs structural refinement.",
    ).model_dump_json()
    round2_html = "<!DOCTYPE html><html><body><main><h1>Refined Telemetry</h1></main></body></html>"
    round2_critique = CritiqueResult(
        score=9,
        passed=True,
        slop_detected=[],
        issues=[],
        summary="Crisp hierarchy and zero slop.",
    ).model_dump_json()

    fake_client = _SequencedClient(
        [
            spec.model_dump_json(),
            round1_html,
            round1_critique,
            round2_html,
            round2_critique,
        ]
    )

    run_dir = tmp_path / "run_out"
    report = asyncio.run(
        pipeline_mod.run_build_pipeline(
            target_format="web",
            niche="Precision grid telemetry",
            user_prompt="Build a grid telemetry dashboard page",
            max_rounds=2,
            use_cache=False,
            out_dir=run_dir,
            client=fake_client,  # type: ignore[arg-type]
        )
    )

    assert report["final_score"] == 9
    assert report["passed"] is True
    assert len(report["rounds"]) == 2
    assert report["rounds"][0]["passed"] is False
    assert report["rounds"][1]["passed"] is True
    assert Path(report["artifact_path"]).is_file()
    assert (run_dir / "report.json").is_file()
    assert (run_dir / "design_spec.json").is_file()
    assert (run_dir / "SOURCES.md").is_file()
    assert report["sources_path"].endswith("SOURCES.md")
    assert report["clone_risk_score"] == 0

    sources_text = (run_dir / "SOURCES.md").read_text(encoding="utf-8")
    assert "https://example.com" in sources_text
    assert "spacing_grid" in sources_text
    assert "Clone Risk Score:** 0/10" in sources_text

    # Round 2 builder prompt (call index 3) must contain the round 1 critique patch.
    assert "Missing metrics card grid" in fake_client.models.calls[3]["contents"]


def test_critique_output_clone_risk_gate_blocks_derivative_output(tmp_path: Path) -> None:
    preview_png = tmp_path / "output_viewport.png"
    Image.new("RGB", (640, 360), "#F6F5F1").save(preview_png)
    spec = _sample_spec("web")

    high_clone_payload = CritiqueResult(
        score=9,
        passed=True,
        clone_risk_score=6,
        clone_flags=["copied split hero geometry"],
        slop_detected=[],
        issues=[],
        summary="Polished but visually resembles Ref 1.",
    ).model_dump_json()

    res_clone = critique_output(
        [preview_png],
        [],
        spec,
        "Telemetry page",
        client=_SingleResponseClient(high_clone_payload),  # type: ignore[arg-type]
    )
    assert res_clone.passed is False
    assert res_clone.score <= 6
    assert any(i.severity == "high" and i.area == "originality" for i in res_clone.issues)

    flag_only_payload = CritiqueResult(
        score=9,
        passed=True,
        clone_risk_score=3,
        clone_flags=["reused identical top nav layout"],
        slop_detected=[],
        issues=[],
        summary="Minor derivative nav.",
    ).model_dump_json()

    res_flag = critique_output(
        [preview_png],
        [],
        spec,
        "Telemetry page",
        client=_SingleResponseClient(flag_only_payload),  # type: ignore[arg-type]
    )
    assert res_flag.passed is False
    assert res_flag.score <= 6
    assert any(i.severity == "high" and i.area == "originality" for i in res_flag.issues)


def test_cli_build_displays_sources_and_originality(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    async def fake_pipeline(**kwargs: Any) -> dict[str, Any]:
        return {
            "niche": "Precision grid telemetry",
            "target_format": "web",
            "artifact_path": "outputs/demo/index.html",
            "design_spec_path": "outputs/demo/design_spec.json",
            "sources_path": "outputs/demo/SOURCES.md",
            "preview_pngs": [],
            "reference_urls": ["https://example.com"],
            "source_notes": [
                {
                    "url": "https://example.com",
                    "dimension_borrowed": "spacing_grid",
                    "what_was_abstracted": "12-col rhythm",
                    "what_was_deliberately_changed": "Font pairing & shifted accent",
                }
            ],
            "rounds": [
                {
                    "round": 1,
                    "score": 9,
                    "clone_risk_score": 1,
                    "clone_flags": [],
                    "passed": True,
                    "slop_detected": [],
                    "issues": [],
                }
            ],
            "final_score": 9,
            "clone_risk_score": 1,
            "clone_flags": [],
            "passed": True,
        }

    monkeypatch.setattr("refcraft.cli.run_build_pipeline", fake_pipeline)
    runner = CliRunner()
    res = runner.invoke(
        app,
        ["build", "--format", "web", "--niche", "Precision grid telemetry", "--prompt", "Build page"],
    )
    assert res.exit_code == 0
    assert "SOURCES.md" in res.stdout
    assert "1/10" in res.stdout
    assert "spacing_grid" in res.stdout


def test_mcp_server_registers_tools_and_cli_help() -> None:
    tools = asyncio.run(mcp_server.mcp.list_tools())
    tool_names = {tool.name for tool in tools}
    assert {"refcraft_inspect_refs", "refcraft_build"}.issubset(tool_names)

    runner = CliRunner()
    root_help = runner.invoke(app, ["--help"])
    assert root_help.exit_code == 0
    assert "build" in root_help.stdout
    assert "inspect-refs" in root_help.stdout
    assert "serve-mcp" in root_help.stdout

    build_help = runner.invoke(app, ["build", "--help"])
    assert build_help.exit_code == 0
    assert "--format" in build_help.stdout
    assert "--max-rounds" in build_help.stdout
    assert "--no-cache" in build_help.stdout

    mcp_cfg_path = PROJECT_ROOT / "integrations" / "mcp_configs.json"
    skill_path = PROJECT_ROOT / "integrations" / "SKILL.md"
    assert mcp_cfg_path.is_file()
    assert skill_path.is_file()

    cfg_data = json.loads(mcp_cfg_path.read_text(encoding="utf-8"))
    assert "antigravity_and_claude_desktop" in cfg_data
    assert "claude_code_cli" in cfg_data
    assert "chatgpt_and_codex_http" in cfg_data
    assert "<PATH_TO_REFCRAFT>" in mcp_cfg_path.read_text(encoding="utf-8")
    assert "<PATH_TO_REFCRAFT>" in skill_path.read_text(encoding="utf-8")
