"""Stage 4 PPTX builder combining Gemini Structured Outputs with programmatic python-pptx rendering."""

from __future__ import annotations

import html as html_lib
from pathlib import Path
from typing import Literal

from google import genai
from google.genai import types
from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.util import Inches, Pt
from pydantic import BaseModel, ConfigDict, Field, model_validator

from refcraft.builders.base import (
    build_css_tokens,
    format_critique_patch,
    generate_content_with_retry,
    get_genai_client,
    primary_font_name,
    redact_sensitive_text,
    resolve_gemini_model,
    strip_code_fences,
)
from refcraft.schemas import CritiqueResult, DesignSpec

_SLIDE_WIDTH = Inches(13.333)
_SLIDE_HEIGHT = Inches(7.5)
_MARGIN_X = Inches(0.7)
_CONTENT_W = Inches(11.933)


class MetricItem(BaseModel):
    """Structured KPI label/value pair compatible with Gemini Developer API schemas."""

    model_config = ConfigDict(str_strip_whitespace=True)

    label: str = Field(default="Metric", description="Short descriptive metric label.")
    value: str = Field(default="—", description="Formatted numeric or KPI value.")

    @model_validator(mode="before")
    @classmethod
    def _coerce_legacy_dict(cls, data: object) -> object:
        if not isinstance(data, dict):
            return data
        lowered = {str(k).strip().lower(): str(v).strip() for k, v in data.items() if str(v).strip()}
        value = (
            lowered.get("value")
            or lowered.get("stat")
            or lowered.get("metric")
            or lowered.get("number")
            or ""
        )
        label = (
            lowered.get("label")
            or lowered.get("name")
            or lowered.get("title")
            or lowered.get("key")
            or lowered.get("description")
            or ""
        )
        if value or label:
            return {"label": label or "Metric", "value": value or "—"}
        items = [(str(k).strip(), str(v).strip()) for k, v in data.items() if str(v).strip()]
        if len(items) == 1:
            return {"label": items[0][0], "value": items[0][1]}
        if len(items) >= 2:
            return {"label": items[0][1], "value": items[1][1]}
        return {"label": "Metric", "value": "—"}


class SlideItem(BaseModel):
    """Structured content definition for a single widescreen slide archetype."""

    model_config = ConfigDict(str_strip_whitespace=True)

    layout: Literal["cover", "split_metrics", "two_column", "table", "closing"] = Field(
        description="Slide layout archetype."
    )
    title: str = Field(description="Declarative action headline for the slide.")
    subtitle: str = Field(default="", description="Concise supporting subheadline or context.")
    bullets: list[str] = Field(default_factory=list, description="Crisp executive bullet points.")
    metrics: list[MetricItem] = Field(
        default_factory=list,
        description="Metric pairs with label and value fields.",
    )
    table_rows: list[list[str]] = Field(
        default_factory=list,
        description="Rectangular table matrix where row 0 is the header row.",
    )


class DeckPlan(BaseModel):
    """Structured presentation plan produced by Gemini prior to programmatic PPTX layout."""

    model_config = ConfigDict(str_strip_whitespace=True)

    deck_title: str = Field(description="Overall title of the presentation deck.")
    slides: list[SlideItem] = Field(min_length=1, description="Ordered sequence of slides.")


def _hex_to_rgb(hex_color: str) -> RGBColor:
    """Convert a #RGB or #RRGGBB color string to a python-pptx RGBColor."""
    cleaned = hex_color.strip().lstrip("#")
    if len(cleaned) == 3:
        cleaned = "".join(ch * 2 for ch in cleaned)
    if len(cleaned) != 6:
        raise ValueError(f"Expected #RGB or #RRGGBB hex color, got {hex_color!r}")
    return RGBColor(int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))


def _card_shape_type(border_radius_card: str) -> MSO_SHAPE:
    """Choose sharp or subtly rounded card geometry from DesignSpec border_radius_card."""
    cleaned = border_radius_card.strip().lower()
    if cleaned.startswith("0"):
        return MSO_SHAPE.RECTANGLE
    return MSO_SHAPE.ROUNDED_RECTANGLE


def _add_card(
    slide,
    left: int,
    top: int,
    width: int,
    height: int,
    *,
    fill_rgb: RGBColor,
    border_rgb: RGBColor,
    shape_type: MSO_SHAPE,
):
    """Draw a flat tonal card with a hairline border and no muddy drop shadow."""
    shape = slide.shapes.add_shape(shape_type, left, top, width, height)
    shape.shadow.inherit = False
    if shape_type == MSO_SHAPE.ROUNDED_RECTANGLE and len(shape.adjustments) > 0:
        shape.adjustments[0] = 0.04
    shape.fill.solid()
    shape.fill.fore_color.rgb = fill_rgb
    shape.line.color.rgb = border_rgb
    shape.line.width = Pt(1)
    return shape


def _add_accent_rule(slide, left: int, top: int, width: int, height: int, color_rgb: RGBColor) -> None:
    """Add a solid flat accent rule bar without outline or shadow."""
    bar = slide.shapes.add_shape(MSO_SHAPE.RECTANGLE, left, top, width, height)
    bar.shadow.inherit = False
    bar.fill.solid()
    bar.fill.fore_color.rgb = color_rgb
    bar.line.fill.background()


def _set_textbox_text(
    textbox,
    text: str,
    *,
    font_name: str,
    font_size_pt: float,
    color_rgb: RGBColor,
    bold: bool = False,
    align: PP_ALIGN = PP_ALIGN.LEFT,
    anchor: MSO_ANCHOR = MSO_ANCHOR.TOP,
) -> None:
    """Populate a single-paragraph textbox with explicit typography tokens."""
    tf = textbox.text_frame
    tf.word_wrap = True
    tf.vertical_anchor = anchor
    tf.margin_left = Inches(0.04)
    tf.margin_right = Inches(0.04)
    tf.margin_top = Inches(0.02)
    tf.margin_bottom = Inches(0.02)
    para = tf.paragraphs[0]
    para.alignment = align
    run = para.add_run()
    run.text = text
    run.font.name = font_name
    run.font.size = Pt(font_size_pt)
    run.font.bold = bold
    run.font.color.rgb = color_rgb


def _add_bullets_block(
    slide,
    left: int,
    top: int,
    width: int,
    height: int,
    bullets: list[str],
    *,
    font_name: str,
    ink_rgb: RGBColor,
    accent_rgb: RGBColor,
    font_size_pt: float = 14.5,
) -> None:
    """Render clean bulleted copy inside explicit non-overlapping bounds."""
    box = slide.shapes.add_textbox(left, top, width, height)
    tf = box.text_frame
    tf.word_wrap = True
    tf.margin_left = Inches(0.06)
    tf.margin_right = Inches(0.06)
    tf.margin_top = Inches(0.04)
    tf.margin_bottom = Inches(0.04)

    items = [b.strip() for b in bullets if b.strip()][:6]
    if not items:
        return

    for idx, bullet in enumerate(items):
        para = tf.paragraphs[0] if idx == 0 else tf.add_paragraph()
        para.space_after = Pt(10)
        para.line_spacing = 1.25

        marker = para.add_run()
        marker.text = "▪  "
        marker.font.name = font_name
        marker.font.size = Pt(font_size_pt)
        marker.font.bold = True
        marker.font.color.rgb = accent_rgb

        body = para.add_run()
        body.text = bullet
        body.font.name = font_name
        body.font.size = Pt(font_size_pt)
        body.font.color.rgb = ink_rgb


def _extract_metric_pair(metric: MetricItem | dict[str, str]) -> tuple[str, str]:
    """Normalize a flexible metric entry into (value, label)."""
    if isinstance(metric, MetricItem):
        return (metric.value or "—", metric.label or "Metric")
    coerced = MetricItem.model_validate(metric)
    return (coerced.value or "—", coerced.label or "Metric")


def _render_slide_header(
    slide,
    item: SlideItem,
    *,
    display_font: str,
    body_font: str,
    ink_rgb: RGBColor,
    muted_rgb: RGBColor,
    border_rgb: RGBColor,
) -> None:
    """Render standardized slide header and hairline divider at y=1.85in."""
    title_box = slide.shapes.add_textbox(_MARGIN_X, Inches(0.55), _CONTENT_W, Inches(0.78))
    _set_textbox_text(
        title_box,
        item.title,
        font_name=display_font,
        font_size_pt=26,
        color_rgb=ink_rgb,
        bold=True,
    )
    if item.subtitle:
        sub_box = slide.shapes.add_textbox(_MARGIN_X, Inches(1.32), _CONTENT_W, Inches(0.42))
        _set_textbox_text(
            sub_box,
            item.subtitle,
            font_name=body_font,
            font_size_pt=13,
            color_rgb=muted_rgb,
        )
    _add_accent_rule(slide, _MARGIN_X, Inches(1.85), _CONTENT_W, Pt(1), border_rgb)


def _render_footer(
    slide,
    deck_title: str,
    slide_number: int,
    total_slides: int,
    *,
    mono_font: str,
    muted_rgb: RGBColor,
) -> None:
    """Render quiet editorial slide footer below the main canvas area."""
    left_box = slide.shapes.add_textbox(_MARGIN_X, Inches(6.92), Inches(9.5), Inches(0.3))
    _set_textbox_text(
        left_box,
        deck_title,
        font_name=mono_font,
        font_size_pt=9.5,
        color_rgb=muted_rgb,
    )
    right_box = slide.shapes.add_textbox(Inches(11.1), Inches(6.92), Inches(1.533), Inches(0.3))
    _set_textbox_text(
        right_box,
        f"{slide_number:02d} / {total_slides:02d}",
        font_name=mono_font,
        font_size_pt=9.5,
        color_rgb=muted_rgb,
        align=PP_ALIGN.RIGHT,
    )


def _build_ppt_prompt(
    user_prompt: str,
    spec: DesignSpec,
    critique_feedback: CritiqueResult | None,
) -> str:
    """Construct the structured DeckPlan prompt enforcing executive brevity and cadence."""
    cadence = ", ".join(spec.section_cadence) if spec.section_cadence else "cover, thesis, metrics, comparison, closing"
    anti_slop = "\n".join(f"  - {rule}" for rule in spec.anti_slop_rules)
    critique_patch = format_critique_patch(critique_feedback)
    critique_section = f"\n\n{critique_patch}" if critique_patch else ""

    safe_prompt = redact_sensitive_text(user_prompt.strip())

    return (
        "You are an executive presentation strategist creating a tight, zero-slop widescreen deck plan.\n"
        f"NICHE: {spec.niche}\n"
        f"USER BRIEF: {safe_prompt}\n"
        f"DESIRED CADENCE: {cadence}\n"
        f"ANTI-SLOP CONSTRAINTS:\n{anti_slop or '  - No generic filler bullets or buzzwords.'}\n\n"
        "SLIDE CONTENT RULES:\n"
        "1. Return 5 to 7 slides using ONLY the 5 supported layouts: "
        "`cover`, `split_metrics`, `two_column`, `table`, `closing`.\n"
        "2. Slide 1 MUST use `cover`; final slide MUST use `closing`; vary the middle layouts across "
        "`split_metrics`, `two_column`, and `table`.\n"
        "3. Every layout MUST populate its core fields cleanly so no card renders blank:\n"
        "   - `cover`: action `title`, `subtitle`, and 2-3 key `metrics` highlights.\n"
        "   - `split_metrics`: MUST populate BOTH 3-4 concise `bullets` AND 3-4 `metrics` pairs.\n"
        "   - `two_column`: MUST populate 4-6 concise `bullets` (or bullets + metrics) balanced across columns.\n"
        "   - `table`: MUST populate 3-5 rectangular `table_rows` where row 0 is column headers.\n"
        "   - `closing`: decision-oriented `title`, `subtitle`, and 2-3 `bullets` as numbered next steps.\n"
        "4. Enforce a strict density budget: max 45 words per slide, declarative action titles (insight first, "
        "not generic labels like 'Overview' or 'Agenda'), concise bullets (<= 14 words each), and concrete "
        "domain metrics.\n"
        "5. Format `metrics` items as `{\"label\": \"...\", \"value\": \"...\"}`.\n"
        "6. Return valid JSON matching the DeckPlan schema."
        f"{critique_section}"
    )


def _render_deck_pptx(plan: DeckPlan, spec: DesignSpec, out_path: Path) -> Path:
    """Render a DeckPlan deterministically into a 16:9 PPTX locked to DesignSpec tokens."""
    prs = Presentation()
    prs.slide_width = _SLIDE_WIDTH
    prs.slide_height = _SLIDE_HEIGHT
    blank_layout = prs.slide_layouts[6]

    p = spec.palette
    bg_rgb = _hex_to_rgb(p.bg)
    surface_rgb = _hex_to_rgb(p.surface)
    surface_alt_rgb = _hex_to_rgb(p.surface_alt)
    ink_rgb = _hex_to_rgb(p.ink)
    muted_rgb = _hex_to_rgb(p.muted)
    accent_rgb = _hex_to_rgb(p.accent)
    accent_ink_rgb = _hex_to_rgb(p.accent_ink)
    border_rgb = _hex_to_rgb(p.border)

    display_font = primary_font_name(spec.typography.display_font)
    body_font = primary_font_name(spec.typography.body_font)
    mono_font = primary_font_name(spec.typography.mono_font)
    card_shape = _card_shape_type(spec.border_radius_card)
    total_slides = len(plan.slides)

    for idx, item in enumerate(plan.slides, start=1):
        slide = prs.slides.add_slide(blank_layout)
        slide.background.fill.solid()
        slide.background.fill.fore_color.rgb = bg_rgb

        if item.layout == "cover":
            _add_accent_rule(slide, _MARGIN_X, Inches(1.05), Inches(1.15), Inches(0.07), accent_rgb)
            kicker_box = slide.shapes.add_textbox(_MARGIN_X, Inches(1.26), _CONTENT_W, Inches(0.35))
            _set_textbox_text(
                kicker_box,
                plan.deck_title.upper(),
                font_name=mono_font,
                font_size_pt=10.5,
                color_rgb=accent_rgb,
                bold=True,
            )
            title_box = slide.shapes.add_textbox(_MARGIN_X, Inches(1.78), Inches(11.1), Inches(2.25))
            _set_textbox_text(
                title_box,
                item.title,
                font_name=display_font,
                font_size_pt=40,
                color_rgb=ink_rgb,
                bold=True,
            )
            if item.subtitle:
                sub_box = slide.shapes.add_textbox(_MARGIN_X, Inches(4.15), Inches(9.8), Inches(1.15))
                _set_textbox_text(
                    sub_box,
                    item.subtitle,
                    font_name=body_font,
                    font_size_pt=17,
                    color_rgb=muted_rgb,
                )

            cover_cards = item.metrics[:3] if item.metrics else [{"label": "Focus", "value": b} for b in item.bullets[:3]]
            if cover_cards:
                gap = Inches(0.25)
                card_w = int((_CONTENT_W - gap * (len(cover_cards) - 1)) / len(cover_cards))
                for c_idx, metric in enumerate(cover_cards):
                    val, lbl = _extract_metric_pair(metric)
                    cx = _MARGIN_X + c_idx * (card_w + gap)
                    _add_card(
                        slide,
                        cx,
                        Inches(5.6),
                        card_w,
                        Inches(1.15),
                        fill_rgb=surface_rgb,
                        border_rgb=border_rgb,
                        shape_type=card_shape,
                    )
                    lbl_box = slide.shapes.add_textbox(cx + Inches(0.2), Inches(5.72), card_w - Inches(0.4), Inches(0.3))
                    _set_textbox_text(
                        lbl_box,
                        lbl.upper(),
                        font_name=mono_font,
                        font_size_pt=9.5,
                        color_rgb=muted_rgb,
                    )
                    val_box = slide.shapes.add_textbox(cx + Inches(0.2), Inches(6.05), card_w - Inches(0.4), Inches(0.55))
                    _set_textbox_text(
                        val_box,
                        val,
                        font_name=display_font,
                        font_size_pt=17,
                        color_rgb=ink_rgb,
                        bold=True,
                    )
            continue

        if item.layout == "closing":
            _add_card(
                slide,
                _MARGIN_X,
                Inches(0.95),
                _CONTENT_W,
                Inches(5.6),
                fill_rgb=surface_rgb,
                border_rgb=border_rgb,
                shape_type=card_shape,
            )
            _add_accent_rule(slide, Inches(1.15), Inches(1.45), Inches(0.08), Inches(2.5), accent_rgb)
            tag_box = slide.shapes.add_textbox(Inches(1.45), Inches(1.42), Inches(10.0), Inches(0.35))
            _set_textbox_text(
                tag_box,
                "NEXT STEPS & DECISION",
                font_name=mono_font,
                font_size_pt=10.5,
                color_rgb=accent_rgb,
                bold=True,
            )
            title_box = slide.shapes.add_textbox(Inches(1.45), Inches(1.85), Inches(10.4), Inches(1.55))
            _set_textbox_text(
                title_box,
                item.title,
                font_name=display_font,
                font_size_pt=34,
                color_rgb=ink_rgb,
                bold=True,
            )
            if item.subtitle:
                sub_box = slide.shapes.add_textbox(Inches(1.45), Inches(3.45), Inches(10.2), Inches(0.9))
                _set_textbox_text(
                    sub_box,
                    item.subtitle,
                    font_name=body_font,
                    font_size_pt=16,
                    color_rgb=muted_rgb,
                )
            closing_items = item.bullets[:3] if item.bullets else [
                f"{_extract_metric_pair(m)[1]}: {_extract_metric_pair(m)[0]}" for m in item.metrics[:3]
            ]
            if closing_items:
                gap = Inches(0.24)
                inner_w = Inches(10.7)
                card_w = int((inner_w - gap * (len(closing_items) - 1)) / len(closing_items))
                for b_idx, text in enumerate(closing_items):
                    bx = Inches(1.32) + b_idx * (card_w + gap)
                    _add_card(
                        slide,
                        bx,
                        Inches(4.75),
                        card_w,
                        Inches(1.35),
                        fill_rgb=surface_alt_rgb,
                        border_rgb=border_rgb,
                        shape_type=card_shape,
                    )
                    num_box = slide.shapes.add_textbox(bx + Inches(0.18), Inches(4.88), card_w - Inches(0.36), Inches(0.28))
                    _set_textbox_text(
                        num_box,
                        f"0{b_idx + 1}",
                        font_name=mono_font,
                        font_size_pt=10,
                        color_rgb=accent_rgb,
                        bold=True,
                    )
                    txt_box = slide.shapes.add_textbox(bx + Inches(0.18), Inches(5.18), card_w - Inches(0.36), Inches(0.82))
                    _set_textbox_text(
                        txt_box,
                        text,
                        font_name=body_font,
                        font_size_pt=12.5,
                        color_rgb=ink_rgb,
                    )
            _render_footer(slide, plan.deck_title, idx, total_slides, mono_font=mono_font, muted_rgb=muted_rgb)
            continue

        _render_slide_header(
            slide,
            item,
            display_font=display_font,
            body_font=body_font,
            ink_rgb=ink_rgb,
            muted_rgb=muted_rgb,
            border_rgb=border_rgb,
        )

        if item.layout == "split_metrics":
            _add_card(
                slide,
                _MARGIN_X,
                Inches(2.05),
                Inches(5.65),
                Inches(4.65),
                fill_rgb=surface_rgb,
                border_rgb=border_rgb,
                shape_type=card_shape,
            )
            kicker = slide.shapes.add_textbox(Inches(0.95), Inches(2.22), Inches(5.15), Inches(0.3))
            _set_textbox_text(
                kicker,
                "KEY INSIGHTS",
                font_name=mono_font,
                font_size_pt=10,
                color_rgb=accent_rgb,
                bold=True,
            )
            split_bullets = [b.strip() for b in item.bullets if b.strip()]
            if not split_bullets:
                if item.subtitle.strip():
                    split_bullets.append(item.subtitle.strip())
                for metric in item.metrics[:3]:
                    m_val, m_lbl = _extract_metric_pair(metric)
                    split_bullets.append(f"{m_lbl}: {m_val}")
            _add_bullets_block(
                slide,
                Inches(0.92),
                Inches(2.6),
                Inches(5.2),
                Inches(3.9),
                split_bullets,
                font_name=body_font,
                ink_rgb=ink_rgb,
                accent_rgb=accent_rgb,
                font_size_pt=14,
            )

            metric_list = item.metrics[:4] or [{"label": "Primary Metric", "value": "Verified"}]
            m_gap = Inches(0.18)
            total_h = Inches(4.65)
            m_height = int((total_h - m_gap * (len(metric_list) - 1)) / len(metric_list))
            for m_idx, metric in enumerate(metric_list):
                val, lbl = _extract_metric_pair(metric)
                my = Inches(2.05) + m_idx * (m_height + m_gap)
                _add_card(
                    slide,
                    Inches(6.65),
                    my,
                    Inches(5.983),
                    m_height,
                    fill_rgb=surface_alt_rgb,
                    border_rgb=border_rgb,
                    shape_type=card_shape,
                )
                _add_accent_rule(slide, Inches(6.65), my, Inches(0.08), m_height, accent_rgb)
                val_box = slide.shapes.add_textbox(Inches(6.95), my + Inches(0.12), Inches(2.2), m_height - Inches(0.24))
                _set_textbox_text(
                    val_box,
                    val,
                    font_name=mono_font,
                    font_size_pt=22,
                    color_rgb=accent_rgb,
                    bold=True,
                    anchor=MSO_ANCHOR.MIDDLE,
                )
                lbl_box = slide.shapes.add_textbox(Inches(9.2), my + Inches(0.12), Inches(3.25), m_height - Inches(0.24))
                _set_textbox_text(
                    lbl_box,
                    lbl,
                    font_name=body_font,
                    font_size_pt=13,
                    color_rgb=ink_rgb,
                    anchor=MSO_ANCHOR.MIDDLE,
                )

        elif item.layout == "two_column":
            col_w = Inches(5.81)
            _add_card(
                slide,
                _MARGIN_X,
                Inches(2.05),
                col_w,
                Inches(4.65),
                fill_rgb=surface_rgb,
                border_rgb=border_rgb,
                shape_type=card_shape,
            )
            _add_card(
                slide,
                Inches(6.82),
                Inches(2.05),
                col_w,
                Inches(4.65),
                fill_rgb=surface_alt_rgb,
                border_rgb=border_rgb,
                shape_type=card_shape,
            )

            all_bullets = [b.strip() for b in item.bullets if b.strip()]
            if item.metrics and all_bullets:
                left_bullets = all_bullets[:5]
                right_bullets = [
                    f"{_extract_metric_pair(m)[1]}: {_extract_metric_pair(m)[0]}" for m in item.metrics[:5]
                ]
            else:
                mid = max(1, (len(all_bullets) + 1) // 2)
                left_bullets = all_bullets[:mid]
                right_bullets = all_bullets[mid:]

            left_head = slide.shapes.add_textbox(Inches(0.95), Inches(2.22), Inches(5.3), Inches(0.3))
            _set_textbox_text(
                left_head,
                "CORE ARCHITECTURE",
                font_name=mono_font,
                font_size_pt=10,
                color_rgb=accent_rgb,
                bold=True,
            )
            _add_bullets_block(
                slide,
                Inches(0.92),
                Inches(2.6),
                Inches(5.35),
                Inches(3.9),
                left_bullets,
                font_name=body_font,
                ink_rgb=ink_rgb,
                accent_rgb=accent_rgb,
                font_size_pt=14,
            )

            right_head = slide.shapes.add_textbox(Inches(7.07), Inches(2.22), Inches(5.3), Inches(0.3))
            _set_textbox_text(
                right_head,
                "OPERATIONAL IMPACT",
                font_name=mono_font,
                font_size_pt=10,
                color_rgb=accent_rgb,
                bold=True,
            )
            _add_bullets_block(
                slide,
                Inches(7.04),
                Inches(2.6),
                Inches(5.35),
                Inches(3.9),
                right_bullets,
                font_name=body_font,
                ink_rgb=ink_rgb,
                accent_rgb=accent_rgb,
                font_size_pt=14,
            )

        elif item.layout == "table":
            rows = [r for r in item.table_rows if r]
            if rows:
                num_rows = min(len(rows), 7)
                num_cols = max(len(r) for r in rows[:num_rows])
                table_h = min(Inches(4.65), Inches(0.68) * num_rows)
                table_shape = slide.shapes.add_table(num_rows, num_cols, _MARGIN_X, Inches(2.05), _CONTENT_W, table_h)
                table = table_shape.table
                col_width = int(_CONTENT_W / num_cols)
                for c_idx in range(num_cols):
                    table.columns[c_idx].width = col_width

                for r_idx in range(num_rows):
                    row_vals = rows[r_idx]
                    is_header = r_idx == 0
                    row_bg = accent_rgb if is_header else (surface_rgb if r_idx % 2 == 1 else surface_alt_rgb)
                    row_fg = accent_ink_rgb if is_header else ink_rgb
                    for c_idx in range(num_cols):
                        cell = table.cell(r_idx, c_idx)
                        cell.fill.solid()
                        cell.fill.fore_color.rgb = row_bg
                        cell.vertical_anchor = MSO_ANCHOR.MIDDLE
                        cell.margin_left = Inches(0.14)
                        cell.margin_right = Inches(0.14)
                        cell.margin_top = Inches(0.08)
                        cell.margin_bottom = Inches(0.08)
                        cell_text = str(row_vals[c_idx]) if c_idx < len(row_vals) else ""
                        para = cell.text_frame.paragraphs[0]
                        para.alignment = PP_ALIGN.LEFT
                        run = para.add_run()
                        run.text = cell_text
                        run.font.name = mono_font if is_header else body_font
                        run.font.size = Pt(11.5 if is_header else 12)
                        run.font.bold = is_header
                        run.font.color.rgb = row_fg
            else:
                _add_card(
                    slide,
                    _MARGIN_X,
                    Inches(2.05),
                    _CONTENT_W,
                    Inches(4.65),
                    fill_rgb=surface_rgb,
                    border_rgb=border_rgb,
                    shape_type=card_shape,
                )
                _add_bullets_block(
                    slide,
                    Inches(0.95),
                    Inches(2.3),
                    Inches(11.4),
                    Inches(4.1),
                    item.bullets,
                    font_name=body_font,
                    ink_rgb=ink_rgb,
                    accent_rgb=accent_rgb,
                )

        _render_footer(slide, plan.deck_title, idx, total_slides, mono_font=mono_font, muted_rgb=muted_rgb)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(out_path))
    return out_path


def _render_slides_preview_html(plan: DeckPlan, spec: DesignSpec, out_path: Path) -> Path:
    """Emit a 1:1 1280x720 HTML/CSS slide mirror alongside deck.pptx for Playwright previewing."""
    tokens_block = build_css_tokens(spec)
    total_slides = len(plan.slides)
    esc = html_lib.escape

    slides_html: list[str] = []
    for idx, item in enumerate(plan.slides, start=1):
        footer = (
            f'<footer class="slide-footer">'
            f'<span>{esc(plan.deck_title)}</span>'
            f'<span>{idx:02d} / {total_slides:02d}</span>'
            f"</footer>"
        )
        if item.layout == "cover":
            cover_cards = item.metrics[:3] if item.metrics else [
                MetricItem(label="Focus", value=b) for b in item.bullets[:3]
            ]
            cards_html = "".join(
                f'<div class="cover-card"><div class="kicker-muted">{esc(_extract_metric_pair(m)[1])}</div>'
                f'<div class="cover-val">{esc(_extract_metric_pair(m)[0])}</div></div>'
                for m in cover_cards
            )
            body = (
                f'<div class="accent-bar"></div>'
                f'<div class="kicker-accent">{esc(plan.deck_title.upper())}</div>'
                f'<h1 class="cover-title">{esc(item.title)}</h1>'
                f'<p class="cover-sub">{esc(item.subtitle)}</p>'
                f'<div class="cover-grid">{cards_html}</div>'
            )
        elif item.layout == "closing":
            steps = [b.strip() for b in item.bullets if b.strip()][:3]
            steps_html = "".join(
                f'<div class="step-card"><div class="kicker-accent">0{i}</div>'
                f'<div class="step-text">{esc(s)}</div></div>'
                for i, s in enumerate(steps, start=1)
            )
            body = (
                f'<div class="closing-panel">'
                f'<div class="closing-head"><div class="v-bar"></div><div>'
                f'<div class="kicker-accent">NEXT STEPS &amp; DECISION</div>'
                f'<h2 class="closing-title">{esc(item.title)}</h2>'
                f'<p class="cover-sub">{esc(item.subtitle)}</p>'
                f'</div></div>'
                f'<div class="steps-grid">{steps_html}</div>'
                f"</div>"
            )
        else:
            header = (
                f'<header class="slide-header">'
                f'<h2 class="slide-title">{esc(item.title)}</h2>'
                + (f'<p class="slide-sub">{esc(item.subtitle)}</p>' if item.subtitle else "")
                + f'<div class="rule"></div></header>'
            )
            if item.layout == "split_metrics":
                bullets = [b.strip() for b in item.bullets if b.strip()]
                if not bullets:
                    if item.subtitle.strip():
                        bullets.append(item.subtitle.strip())
                    for m in item.metrics[:3]:
                        mv, ml = _extract_metric_pair(m)
                        bullets.append(f"{ml}: {mv}")
                bullets_li = "".join(f"<li>{esc(b)}</li>" for b in bullets[:6])
                metrics = item.metrics[:4] or [MetricItem(label="Primary Metric", value="Verified")]
                metrics_html = "".join(
                    f'<div class="metric-row"><div class="metric-val">{esc(_extract_metric_pair(m)[0])}</div>'
                    f'<div class="metric-lbl">{esc(_extract_metric_pair(m)[1])}</div></div>'
                    for m in metrics
                )
                content = (
                    f'<div class="split-body">'
                    f'<div class="surface-card"><div class="kicker-accent">KEY INSIGHTS</div>'
                    f'<ul class="bullets">{bullets_li}</ul></div>'
                    f'<div class="metric-stack">{metrics_html}</div>'
                    f"</div>"
                )
            elif item.layout == "two_column":
                all_b = [b.strip() for b in item.bullets if b.strip()]
                if item.metrics and all_b:
                    left_b = all_b[:5]
                    right_b = [f"{_extract_metric_pair(m)[1]}: {_extract_metric_pair(m)[0]}" for m in item.metrics[:5]]
                else:
                    mid = max(1, (len(all_b) + 1) // 2)
                    left_b, right_b = all_b[:mid], all_b[mid:]
                content = (
                    f'<div class="two-col">'
                    f'<div class="surface-card"><div class="kicker-accent">CORE ARCHITECTURE</div>'
                    f'<ul class="bullets">{"".join(f"<li>{esc(b)}</li>" for b in left_b)}</ul></div>'
                    f'<div class="surface-card alt"><div class="kicker-accent">OPERATIONAL IMPACT</div>'
                    f'<ul class="bullets">{"".join(f"<li>{esc(b)}</li>" for b in right_b)}</ul></div>'
                    f"</div>"
                )
            else:
                rows = [r for r in item.table_rows if r][:7]
                if rows:
                    head_cells = "".join(f"<th>{esc(str(c))}</th>" for c in rows[0])
                    body_rows = "".join(
                        "<tr>" + "".join(f"<td>{esc(str(c))}</td>" for c in r) + "</tr>"
                        for r in rows[1:]
                    )
                    content = (
                        f'<table class="slide-table"><thead><tr>{head_cells}</tr></thead>'
                        f"<tbody>{body_rows}</tbody></table>"
                    )
                else:
                    bullets_li = "".join(f"<li>{esc(b.strip())}</li>" for b in item.bullets if b.strip())
                    content = f'<div class="surface-card"><ul class="bullets">{bullets_li}</ul></div>'
            body = header + content

        slides_html.append(f'<section class="slide-stage" data-slide="{idx}">{body}{footer}</section>')

    doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{esc(plan.deck_title)} — Slide Preview</title>
{tokens_block}
<style>
  * {{ box-sizing: border-box; }}
  body {{
    margin: 0;
    padding: 24px;
    background: #1C1B19;
    display: flex;
    flex-direction: column;
    align-items: center;
    gap: 24px;
    font-family: var(--font-body);
  }}
  .slide-stage {{
    width: 1280px;
    height: 720px;
    flex: none;
    position: relative;
    background: var(--bg);
    color: var(--ink);
    padding: 50px 67px 62px;
    display: flex;
    flex-direction: column;
    overflow: hidden;
    border: 1px solid var(--border);
  }}
  .accent-bar {{ width: 110px; height: 7px; background: var(--accent); margin: 42px 0 18px; }}
  .kicker-accent {{ font-family: var(--font-mono); font-size: 13px; font-weight: 700; letter-spacing: 0.08em; color: var(--accent); }}
  .kicker-muted {{ font-family: var(--font-mono); font-size: 12px; letter-spacing: 0.06em; text-transform: uppercase; color: var(--muted); }}
  .cover-title {{ font-family: var(--font-display); font-size: 52px; line-height: 1.08; margin: 16px 0 18px; max-width: 1050px; letter-spacing: var(--letter-spacing-display); }}
  .cover-sub {{ font-size: 21px; color: var(--muted); margin: 0; max-width: 920px; line-height: 1.45; }}
  .cover-grid {{ margin-top: auto; margin-bottom: 24px; display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 22px; }}
  .cover-card {{ background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius-card); padding: 18px 20px; }}
  .cover-val {{ font-family: var(--font-display); font-size: 22px; font-weight: 700; margin-top: 8px; }}
  .slide-header {{ margin-bottom: 22px; }}
  .slide-title {{ font-family: var(--font-display); font-size: 34px; line-height: 1.15; margin: 0 0 8px; letter-spacing: var(--letter-spacing-display); }}
  .slide-sub {{ margin: 0 0 14px; font-size: 17px; color: var(--muted); }}
  .rule {{ height: 1px; background: var(--border); width: 100%; }}
  .split-body {{ flex: 1; display: grid; grid-template-columns: 540px 1fr; gap: 28px; min-height: 0; padding-bottom: 18px; }}
  .two-col {{ flex: 1; display: grid; grid-template-columns: 1fr 1fr; gap: 26px; min-height: 0; padding-bottom: 18px; }}
  .surface-card {{ background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius-card); padding: 22px 24px; }}
  .surface-card.alt {{ background: var(--surface-alt); }}
  .bullets {{ list-style: none; padding: 0; margin: 16px 0 0; display: flex; flex-direction: column; gap: 14px; font-size: 18px; line-height: 1.4; }}
  .bullets li::before {{ content: "▪  "; color: var(--accent); font-weight: 700; }}
  .metric-stack {{ display: flex; flex-direction: column; gap: 16px; justify-content: stretch; }}
  .metric-row {{ flex: 1; background: var(--surface-alt); border: 1px solid var(--border); border-left: 8px solid var(--accent); border-radius: var(--radius-card); padding: 14px 24px; display: grid; grid-template-columns: 200px 1fr; align-items: center; gap: 18px; }}
  .metric-val {{ font-family: var(--font-mono); font-size: 29px; font-weight: 700; color: var(--accent); }}
  .metric-lbl {{ font-size: 17px; color: var(--ink); font-weight: 500; }}
  .slide-table {{ width: 100%; border-collapse: collapse; font-size: 16px; }}
  .slide-table th {{ background: var(--accent); color: var(--accent-ink); font-family: var(--font-mono); text-align: left; padding: 14px 16px; font-size: 14px; }}
  .slide-table td {{ padding: 14px 16px; border-bottom: 1px solid var(--border); }}
  .slide-table tbody tr:nth-child(odd) {{ background: var(--surface); }}
  .slide-table tbody tr:nth-child(even) {{ background: var(--surface-alt); }}
  .closing-panel {{ flex: 1; background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius-card); padding: 40px 44px; margin: 14px 0 22px; display: flex; flex-direction: column; justify-content: space-between; }}
  .closing-head {{ display: flex; gap: 22px; align-items: stretch; }}
  .v-bar {{ width: 8px; background: var(--accent); flex: none; }}
  .closing-title {{ font-family: var(--font-display); font-size: 42px; margin: 10px 0 12px; line-height: 1.12; }}
  .steps-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 20px; }}
  .step-card {{ background: var(--surface-alt); border: 1px solid var(--border); border-radius: var(--radius-card); padding: 18px; }}
  .step-text {{ margin-top: 8px; font-size: 16px; line-height: 1.4; }}
  .slide-footer {{ position: absolute; left: 67px; right: 67px; bottom: 20px; display: flex; justify-content: space-between; font-family: var(--font-mono); font-size: 12px; color: var(--muted); }}
</style>
</head>
<body>
{"".join(slides_html)}
</body>
</html>
"""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(doc, encoding="utf-8")
    return out_path


def build_ppt(
    user_prompt: str,
    spec: DesignSpec,
    out_dir: Path,
    critique_feedback: CritiqueResult | None = None,
    model: str | None = None,
    client: genai.Client | None = None,
) -> Path:
    """Plan an executive deck via Gemini Structured Outputs and render deck.pptx with python-pptx."""
    active_client = get_genai_client(client)
    active_model = resolve_gemini_model(model)
    prompt = _build_ppt_prompt(user_prompt, spec, critique_feedback)

    response = generate_content_with_retry(
        active_client,
        model=active_model,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=DeckPlan,
            temperature=0.3,
        ),
    )

    raw_json = getattr(response, "text", None)
    if not raw_json or not str(raw_json).strip():
        raise ValueError("Gemini returned empty DeckPlan JSON during PPTX generation.")

    plan = DeckPlan.model_validate_json(strip_code_fences(str(raw_json)))
    out_path = out_dir / "deck.pptx"
    rendered = _render_deck_pptx(plan, spec, out_path)
    _render_slides_preview_html(plan, spec, out_dir / "slides_preview.html")
    return rendered


__all__ = [
    "MetricItem",
    "SlideItem",
    "DeckPlan",
    "build_ppt",
]
