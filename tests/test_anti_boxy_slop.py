"""Tests for RefCraft's anti-CRUD, anti-boxy layout, and anti-robotic-copy enforcement."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from PIL import Image

from refcraft.builders.web_builder import build_web
from refcraft.critic import _build_critique_prompt, critique_output
from refcraft.quality_gate import audit_html_slop, audit_web_dom_slop
from refcraft.schemas import ColorPalette, CritiqueResult, DesignSpec, TypographySpec
from refcraft.synthesizer import _build_synthesis_prompt, synthesize_design_spec


def _sample_spec() -> DesignSpec:
    return DesignSpec(
        niche="Wood-fired neighborhood bistro",
        target_format="web",
        reference_urls=["https://example.org/bistro-ref"],
        palette=ColorPalette(
            bg="#F7F4EE",
            surface="#FFFFFF",
            surface_alt="#EFEAE0",
            ink="#191815",
            muted="#5F5B52",
            accent="#9B3B24",
            accent_ink="#FFFFFF",
            border="#DDD5C7",
        ),
        typography=TypographySpec(
            display_font="Newsreader",
            body_font="Plus Jakarta Sans",
            mono_font="JetBrains Mono",
            h1_size="clamp(2.5rem, 5vw, 4.25rem)",
            h2_size="2rem",
            body_size="1rem",
            line_height="1.5",
            letter_spacing_display="-0.025em",
        ),
        grid_columns=12,
        border_radius_card="8px",
        shadow_style="1px solid hairline border, flat elevation",
        section_cadence=["hero", "tasting-highlight", "evening-menu", "footer"],
        anti_slop_rules=["Ban neon gradients"],
    )


def test_audit_html_slop_flags_repetitive_cliche_and_three_comma_copy() -> None:
    spec = _sample_spec()
    cliche_html = """<!doctype html>
<html>
<head><style id="refcraft-design-tokens"></style></head>
<body>
  <main>
    <h1>Oak &amp; Ember Kitchen — Menu Table 07</h1>
    <p>Artisan sourdough flatbread served warm from the hearth.</p>
    <p>Artisan charred octopus with yuzu glaze.</p>
    <p>Elevated roasted carrots with spiced tahini.</p>
    <p>Smoked beet tartare, fennel pollen, crisp shallots.</p>
    <p>Charred cabbage wedge, miso butter, toasted sesame.</p>
    <p>Wood-roasted trout, caper emulsion, lemon thyme.</p>
    <p>Crisp maitake mushrooms, black garlic, herb oil.</p>
    <p>Seared duck breast, cherry reduction, charred scallion.</p>
  </main>
</body>
</html>"""

    issues = audit_html_slop(cliche_html, spec)
    copy_problems = [it.problem for it in issues if it.area == "Copy craft"]
    assert any("cliché" in p.lower() or "artisan" in p.lower() for p in copy_problems)
    assert any("3-part comma-list" in p for p in copy_problems)

    human_html = """<!doctype html>
<html>
<head><style id="refcraft-design-tokens"></style></head>
<body>
  <main>
    <h1>Evening Hearth Menu</h1>
    <p>We bake our naturally leavened country loaf at dawn and slice it thick beside cultured jersey butter.</p>
    <p>Whole black sea bass roasts over white oak coals until the skin blisters and pulls away cleanly from the bone.</p>
  </main>
</body>
</html>"""
    clean_issues = audit_html_slop(human_html, spec)
    assert [it for it in clean_issues if it.area == "Copy craft"] == []


def test_audit_web_dom_slop_catches_boxed_cards_and_bordered_filter_bars(tmp_path: Path) -> None:
    boxy_html = """<!doctype html>
<html>
<head>
<style id="refcraft-design-tokens"></style>
<style>
  body { margin: 0; background: #F7F4EE; color: #191815; font-family: sans-serif; }
  .filters { display: flex; flex-wrap: wrap; gap: 8px; padding: 16px; }
  .filters button { border: 1px solid #CCCCCC; background: #FFFFFF; padding: 8px 14px; border-radius: 8px; }
  .grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 16px; padding: 16px; }
  .card { border: 1px solid #D5CEC2; background: #FFFFFF; padding: 16px; border-radius: 10px; }
</style>
</head>
<body>
  <nav class="filters">
    <button>All</button><button>Starters</button><button>Mains</button><button>Pasta</button>
    <button>Grill</button><button>Vegan</button><button>Desserts</button><button>Drinks</button>
  </nav>
  <section class="grid">
    <div class="card"><h3>Item 1</h3><p>Rich warm broth with ginger.</p></div>
    <div class="card"><h3>Item 2</h3><p>Hearth bread served warm.</p></div>
    <div class="card"><h3>Item 3</h3><p>Crisp greens with citrus.</p></div>
    <div class="card"><h3>Item 4</h3><p>Roasted squash with sage.</p></div>
    <div class="card"><h3>Item 5</h3><p>Braises slow-cooked over oak.</p></div>
    <div class="card"><h3>Item 6</h3><p>Sea bass roasted whole.</p></div>
    <div class="card"><h3>Item 7</h3><p>Dark chocolate tart slice.</p></div>
    <div class="card"><h3>Item 8</h3><p>Espresso semifreddo cup.</p></div>
  </section>
</body>
</html>"""
    boxy_path = tmp_path / "boxy.html"
    boxy_path.write_text(boxy_html, encoding="utf-8")

    boxy_issues = asyncio.run(audit_web_dom_slop(boxy_path))
    assert any(it.area == "layout_authenticity" and "boxy CRUD" in it.problem for it in boxy_issues)
    assert any(it.area == "layout_authenticity" and "bordered buttons" in it.problem for it in boxy_issues)

    # Open canvas hairline rows + borderless underline tabs must pass with zero box-slop issues.
    editorial_html = """<!doctype html>
<html>
<head>
<style id="refcraft-design-tokens"></style>
<style>
  body { margin: 0; background: #F7F4EE; color: #191815; font-family: sans-serif; }
  .tabs { display: flex; gap: 20px; padding: 16px; border-bottom: 1px solid #DDD5C7; }
  .tabs button { border: none; border-bottom: 2px solid transparent; background: transparent; padding: 6px 2px; }
  .tabs button.active { border-bottom-color: #9B3B24; }
  .menu-list { display: grid; grid-template-columns: repeat(2, 1fr); gap: 24px; padding: 24px; }
  .menu-row { border: none; border-bottom: 1px solid #DDD5C7; background: transparent; padding: 12px 0; }
</style>
</head>
<body>
  <nav class="tabs">
    <button class="active">All</button><button>Starters</button><button>Mains</button><button>Pasta</button>
    <button>Grill</button><button>Vegan</button><button>Desserts</button><button>Drinks</button>
  </nav>
  <section class="menu-list">
    <div class="menu-row"><h3>Item 1</h3><p>Rich warm broth with ginger.</p></div>
    <div class="menu-row"><h3>Item 2</h3><p>Hearth bread served warm.</p></div>
    <div class="menu-row"><h3>Item 3</h3><p>Crisp greens with citrus.</p></div>
    <div class="menu-row"><h3>Item 4</h3><p>Roasted squash with sage.</p></div>
    <div class="menu-row"><h3>Item 5</h3><p>Braised short rib over polenta.</p></div>
    <div class="menu-row"><h3>Item 6</h3><p>Sea bass roasted whole.</p></div>
    <div class="menu-row"><h3>Item 7</h3><p>Dark chocolate tart slice.</p></div>
    <div class="menu-row"><h3>Item 8</h3><p>Espresso semifreddo cup.</p></div>
  </section>
</body>
</html>"""
    editorial_path = tmp_path / "editorial.html"
    editorial_path.write_text(editorial_html, encoding="utf-8")
    assert asyncio.run(audit_web_dom_slop(editorial_path)) == []


def test_critic_blocks_boxy_crud_and_filter_bar_slop(tmp_path: Path) -> None:
    preview_png = tmp_path / "preview.png"
    Image.new("RGB", (640, 360), "#F7F4EE").save(preview_png)
    spec = _sample_spec()

    prompt = _build_critique_prompt(spec, "Bistro showcase", 1, 0)
    assert "boxy_crud_cards" in prompt
    assert "boxy_filter_bar" in prompt
    assert "robotic_ai_copy" in prompt

    for marker in ("boxy_crud_cards", "boxy_filter_bar", "robotic_ai_copy"):
        payload = CritiqueResult(
            score=9,
            passed=True,
            clone_risk_score=1,
            clone_flags=[],
            slop_detected=[marker],
            issues=[],
            summary="Looks clean except template structure.",
        ).model_dump_json()
        fake_client = SimpleNamespace(
            models=SimpleNamespace(generate_content=lambda **kwargs: SimpleNamespace(text=payload))
        )
        res = critique_output([preview_png], [], spec, "Bistro showcase", client=fake_client)  # type: ignore[arg-type]
        assert res.passed is False
        assert res.score <= 6
        assert any(it.area == "layout_authenticity" and it.severity == "high" for it in res.issues)


def test_synthesizer_and_web_builder_enforce_borderless_open_layouts(tmp_path: Path) -> None:
    synth_prompt = _build_synthesis_prompt("Wood-fired bistro", "web", "Evening dining experience", [])
    assert "Boxy Filter/Tab Bars" in synth_prompt
    assert "Box-in-a-Box Card Grids" in synth_prompt
    assert "Robotic AI Copywriting" in synth_prompt

    spec = _sample_spec()
    fake_synth_client = SimpleNamespace(
        models=SimpleNamespace(generate_content=lambda **kwargs: SimpleNamespace(text=spec.model_dump_json()))
    )
    synthesized = synthesize_design_spec(
        niche="Wood-fired neighborhood bistro",
        target_format="web",
        user_prompt="Build an atmospheric wood-fired dining site",
        refs=[],
        client=fake_synth_client,  # type: ignore[arg-type]
    )
    joined_rules = " ".join(synthesized.anti_slop_rules).lower()
    assert "boxy filter" in joined_rules
    assert "crud card" in joined_rules
    assert "robotic ai copy" in joined_rules

    captured_prompts: list[str] = []

    def _fake_generate(*, model: str, contents: Any, config: Any) -> SimpleNamespace:
        captured_prompts.append(str(contents))
        return SimpleNamespace(text="<!DOCTYPE html><html><head><title>Bistro</title></head><body><main><h1>Bistro</h1></main></body></html>")

    fake_web_client = SimpleNamespace(models=SimpleNamespace(generate_content=_fake_generate))
    build_web(
        "Build a seasonal restaurant menu and reservation page",
        synthesized,
        tmp_path / "web",
        client=fake_web_client,  # type: ignore[arg-type]
    )

    assert len(captured_prompts) == 1
    web_prompt = captured_prompts[0]
    assert "horizontal borderless typographic tab strip" in web_prompt
    assert "open canvas composition" in web_prompt
    assert "hairline horizontal dividers" in web_prompt
    assert "underlined `Add +` link" in web_prompt
