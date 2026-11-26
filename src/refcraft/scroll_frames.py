"""Google Flow (Veo) motion + kinetic-typography planner and FFmpeg WebP scroll-band slicer."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, Literal

from google import genai
from google.genai import types
from PIL import Image
from pydantic import BaseModel, ConfigDict, Field

from refcraft.builders.base import (
    generate_content_with_retry,
    get_genai_client,
    redact_sensitive_text,
    resolve_gemini_model,
    strip_code_fences,
)
from refcraft.cache import slugify
from refcraft.quality_gate import parse_hex_rgb, relative_luminance
from refcraft.schemas import DesignSpec, NonEmptyStr

MotionStyle = Literal["slide_up_mask", "horizontal_parallax", "scale_focus", "split_reveal"]
FlowMode = Literal["cinematic_broll", "kinetic_typography_3d"]


class KineticTextBeat(BaseModel):
    """Scroll-driven typography beat synchronized to progress percentage inside a band."""

    model_config = ConfigDict(str_strip_whitespace=True)

    at_percent: int = Field(
        ge=0,
        le=100,
        description="Target scroll progress percentage (0-100) where this beat reaches full focus.",
    )
    eyebrow: str = Field(description="Concise uppercase mono kicker shown above the headline.")
    headline: NonEmptyStr = Field(description="Short high-impact display phrase (2-6 words).")
    subtext: str = Field(description="Brief supporting copy (6-14 words).")
    motion_style: MotionStyle = Field(
        description="Scroll-driven GPU-composited motion choreography for this typography beat."
    )


class MotionBandPlan(BaseModel):
    """Single Google Flow video band specification plus scroll-synced kinetic typography."""

    model_config = ConfigDict(str_strip_whitespace=True)

    band_id: NonEmptyStr = Field(description="Filesystem-safe slug identifier such as 'band-01'.")
    label: NonEmptyStr = Field(description="Eyebrow pill label e.g. '01 / SIGNATURE CRAFT'.")
    title: NonEmptyStr = Field(description="Title displayed in the bottom-left floating scroll card.")
    caption: str = Field(description="Concise caption inside the bottom-left progress card.")
    flow_mode: FlowMode = Field(
        description="Google Flow generation mode: tactile B-roll footage or bold 3D kinetic typography."
    )
    flow_prompt: NonEmptyStr = Field(description="Complete prompt ready for Google Flow video generation.")
    kinetic_beats: list[KineticTextBeat] = Field(
        default_factory=list,
        description="Three scroll-synced typography beats (around 10%, 45%, 80%).",
    )


class MotionPlan(BaseModel):
    """Structured multi-band Google Flow and kinetic moving-text production plan."""

    model_config = ConfigDict(str_strip_whitespace=True)

    niche: NonEmptyStr = Field(description="Target visual or domain niche.")
    bands: list[MotionBandPlan] = Field(description="Ordered list of 1-4 scroll-scrubbed storytelling bands.")


_BAND_ARCHETYPES: tuple[tuple[str, str, FlowMode, str], ...] = (
    (
        "SIGNATURE HERO",
        "Continuous Optical Reveal",
        "cinematic_broll",
        "Slow, steady 7-second orbital push-in around the central focal subject on a clean studio plinth, crisp architectural rim lighting, shallow depth of field, zero abrupt motion.",
    ),
    (
        "KINETIC TYPE",
        "Dimensional Moving Type",
        "kinetic_typography_3d",
        "Minimalist 6-second camera sweep across bold monolithic 1-2 word matte-sculpted display letterforms suspended in clean studio haze, crisp directional key light, subtle parallax depth, zero extra watermarks.",
    ),
    (
        "SPATIAL SCALE",
        "Wide Editorial Panorama",
        "cinematic_broll",
        "Continuous 8-second elevated horizontal dolly pulling back smoothly across a minimalist architectural environment, balanced negative space on the lower-left quadrant for caption legibility.",
    ),
    (
        "MATERIAL FINISH",
        "Closing Cadence Motion",
        "cinematic_broll",
        "Gentle 6-second focus pull and micro-tilt settling onto a tactile material detail under soft directional key lighting, holding clean framing through the final frame.",
    ),
)

_DEFAULT_STYLES: tuple[MotionStyle, ...] = (
    "slide_up_mask",
    "horizontal_parallax",
    "scale_focus",
    "split_reveal",
)


def _describe_lighting_temperature(spec: DesignSpec) -> str:
    """Derive studio lighting direction and color mood strictly from DesignSpec palette tokens."""
    bg_rgb = parse_hex_rgb(spec.palette.bg)
    lum = relative_luminance(bg_rgb)
    warmth = bg_rgb[0] - bg_rgb[2]

    polarity = "low-key moody obsidian studio lighting" if lum < 0.25 else "airy high-key editorial daylight"
    if warmth > 14:
        temp = "warm 3400K tungsten-limestone warmth"
    elif warmth < -14:
        temp = "crisp 5800K cool slate daylight"
    else:
        temp = "neutral 4800K calibrated gallery lighting"

    return (
        f"{polarity} with {temp}, subtle tonal backdrop harmonizing with {spec.palette.bg} / "
        f"{spec.palette.surface}, and restrained practical highlights echoing {spec.palette.accent}"
    )


def _fallback_beats(label: str, title: str, caption: str, index: int) -> list[KineticTextBeat]:
    """Build three default scroll-synced KineticTextBeat items for a band."""
    clean_title = redact_sensitive_text(title.strip() or f"Sequence {index:02d}")
    clean_cap = redact_sensitive_text(caption.strip() or "Precision-paced detail revealed progressively on scroll.")
    clean_label = redact_sensitive_text(label.strip() or f"{index:02d} / CRAFT")
    words = [w for w in clean_title.split() if w]
    short_phrase = " ".join(words[:3]) if words else f"Phase {index:02d}"
    return [
        KineticTextBeat(
            at_percent=10,
            eyebrow=clean_label,
            headline=short_phrase,
            subtext="Establishing frame calibrated directly to visual reference proportions.",
            motion_style="slide_up_mask",
        ),
        KineticTextBeat(
            at_percent=45,
            eyebrow="IN MOTION",
            headline="Tactile Structural Rhythm",
            subtext=clean_cap,
            motion_style=_DEFAULT_STYLES[index % len(_DEFAULT_STYLES)],
        ),
        KineticTextBeat(
            at_percent=80,
            eyebrow="PRECISION LOCK",
            headline="Crafted Without Compromise",
            subtext="Continuous scroll-scrubbed pacing with automatic loop handoff.",
            motion_style="scale_focus",
        ),
    ]


def _build_motion_planner_prompt(
    user_prompt: str,
    spec: DesignSpec,
    band_count: int,
    lighting: str,
) -> str:
    """Construct Gemini Structured Outputs prompt for multi-band Google Flow + kinetic typography planning."""
    cadence = ", ".join(spec.section_cadence[:6]) or "hero, proof, showcase, footer"
    safe_brief = redact_sensitive_text(user_prompt.strip())
    safe_niche = redact_sensitive_text(spec.niche.strip())

    return (
        "You are RefCraft's Motion Director designing an original multi-band scroll-scrubbed storytelling plan "
        "powered by Google Flow (Veo) video clips and 60fps scroll-driven HTML kinetic typography.\n\n"
        f"NICHE: {safe_niche}\n"
        f"USER BRIEF: {safe_brief}\n"
        f"BAND COUNT: {band_count}\n"
        f"PALETTE TOKENS: bg={spec.palette.bg}, surface={spec.palette.surface}, ink={spec.palette.ink}, "
        f"accent={spec.palette.accent}, border={spec.palette.border}\n"
        f"TYPOGRAPHY: display={spec.typography.display_font}, body={spec.typography.body_font}, "
        f"mono={spec.typography.mono_font}\n"
        f"SECTION CADENCE: {cadence}\n"
        f"STUDIO LIGHTING DIRECTION: {lighting}\n\n"
        "STRICT MOTION PLANNING RULES:\n"
        f"1. Produce exactly {band_count} distinct bands (`band-01` .. `band-0{band_count}`).\n"
        "2. Mode mix requirement: AT LEAST ONE band MUST use `flow_mode=\"kinetic_typography_3d\"` describing a clean, "
        "bold 1-2 word matte-sculpted 3D typographic motion prompt tailored for Google Flow (evoking "
        f"`{spec.typography.display_font}` aesthetics and `{spec.palette.bg}`/`{spec.palette.accent}` mood, "
        "no watermarks). Remaining bands MUST use `flow_mode=\"cinematic_broll\"` describing smooth 6-8s 16:9 "
        "continuous studio motion with matching lighting and zero text/logos/watermarks.\n"
        "3. Every band MUST contain 3 `kinetic_beats` placed around `at_percent=10`, `45`, and `80`, mixing styles "
        "from `slide_up_mask`, `horizontal_parallax`, `scale_focus`, and `split_reveal` with domain-authentic copy.\n"
        "4. Never output generic AI slop cliches ('Next-gen future', 'Unlock seamless efficiency') or hardcode hex "
        "drift away from the DesignSpec palette.\n\n"
        "Return valid JSON matching the `MotionPlan` schema."
    )


def _normalize_motion_plan(
    raw_plan: MotionPlan,
    user_prompt: str,
    spec: DesignSpec,
    band_count: int,
) -> MotionPlan:
    """Enforce band count, slug safety, kinetic_typography_3d presence, and beat coverage."""
    lighting = _describe_lighting_temperature(spec)
    safe_niche = redact_sensitive_text(raw_plan.niche.strip() or spec.niche.strip())

    raw_bands = list(raw_plan.bands[:band_count])
    while len(raw_bands) < band_count:
        idx = len(raw_bands)
        tag, default_title, mode, motion_desc = _BAND_ARCHETYPES[idx]
        band_num = f"{idx + 1:02d}"
        band_slug = f"band-{band_num}"
        label = f"{band_num} / {tag}"
        flow_prompt = (
            f"Editorial studio cinematography for {safe_niche} ({redact_sensitive_text(user_prompt.strip())}). "
            f"{motion_desc} Lighting: {lighting}. Clean 16:9 composition, 24fps continuous motion."
        )
        raw_bands.append(
            MotionBandPlan(
                band_id=band_slug,
                label=label,
                title=default_title,
                caption="Scroll to inspect every visual transition.",
                flow_mode=mode,
                flow_prompt=flow_prompt,
                kinetic_beats=_fallback_beats(label, default_title, user_prompt[:80], idx + 1),
            )
        )

    normalized_bands: list[MotionBandPlan] = []
    for idx, band in enumerate(raw_bands, start=1):
        safe_id = slugify(band.band_id or f"band-{idx:02d}", max_length=32, context=f"band-{idx:02d}")
        clean_label = redact_sensitive_text(band.label.strip() or f"{idx:02d} / SIGNATURE MOTION")
        clean_title = redact_sensitive_text(band.title.strip() or f"Sequence {idx:02d}")
        clean_caption = redact_sensitive_text(
            band.caption.strip() or "Scroll smoothly through the sequence or toggle Auto Loop."
        )
        clean_prompt = redact_sensitive_text(band.flow_prompt.strip())

        beats = [
            KineticTextBeat(
                at_percent=max(0, min(100, int(beat.at_percent))),
                eyebrow=redact_sensitive_text(beat.eyebrow.strip() or clean_label),
                headline=redact_sensitive_text(beat.headline.strip() or clean_title),
                subtext=redact_sensitive_text(beat.subtext.strip() or clean_caption),
                motion_style=beat.motion_style,
            )
            for beat in band.kinetic_beats
        ]
        beats.sort(key=lambda item: item.at_percent)
        if not beats:
            beats = _fallback_beats(clean_label, clean_title, clean_caption, idx)

        normalized_bands.append(
            MotionBandPlan(
                band_id=safe_id,
                label=clean_label,
                title=clean_title,
                caption=clean_caption,
                flow_mode=band.flow_mode,
                flow_prompt=clean_prompt,
                kinetic_beats=beats,
            )
        )

    if normalized_bands and not any(b.flow_mode == "kinetic_typography_3d" for b in normalized_bands):
        target_idx = 1 if len(normalized_bands) >= 2 else 0
        target_band = normalized_bands[target_idx]
        headline_hint = (
            target_band.kinetic_beats[0].headline if target_band.kinetic_beats else target_band.title
        )
        two_words = " ".join(headline_hint.split()[:2]).upper() or "CRAFT"
        updated_prompt = (
            f"Bold monolithic matte 3D typographic motion piece spelling '{two_words}' tuned to "
            f"{spec.typography.display_font} geometry under {lighting}. Smooth 6s camera drift, zero extra text/watermarks."
        )
        normalized_bands[target_idx] = target_band.model_copy(
            update={
                "flow_mode": "kinetic_typography_3d",
                "flow_prompt": updated_prompt,
            }
        )

    return MotionPlan(niche=safe_niche, bands=normalized_bands)


def _render_flow_prompts_markdown(
    plan: MotionPlan,
    user_prompt: str,
    spec: DesignSpec,
) -> str:
    """Format a MotionPlan cleanly into human- and agent-readable flow_prompts.md."""
    safe_brief = redact_sensitive_text(user_prompt.strip())
    safe_niche = redact_sensitive_text(plan.niche.strip() or spec.niche.strip())

    lines: list[str] = [
        "# Google Flow (Veo) + Kinetic Typography Motion Plan",
        "",
        f"- **Niche:** {safe_niche}",
        f"- **Project Brief:** {safe_brief}",
        f"- **Palette Mood:** `bg={spec.palette.bg}`, `surface={spec.palette.surface}`, `accent={spec.palette.accent}`",
        "",
        "Generate each clip in Google Flow (16:9 landscape, 6-8s duration), save into `clips/`, slice via `refcraft slice-video`, and pass manifests into `refcraft build`.",
        "",
    ]

    slice_hints: list[str] = []
    build_flags: list[str] = []

    for band in plan.bands:
        clip_rel = f"clips/{band.band_id}.mp4"
        manifest_rel = f"outputs/scroll_pack/frames/{band.band_id}/manifest.json"
        lines.extend(
            [
                f"## `{band.band_id}` — {band.label}",
                f"- **Mode:** `{band.flow_mode}`",
                f"- **Title:** {band.title}",
                f"- **Caption:** {band.caption}",
                "",
                "```text",
                band.flow_prompt,
                "```",
                "",
                "**Scroll-Synced Kinetic Text Beats:**",
            ]
        )
        for beat in band.kinetic_beats:
            lines.append(
                f"- `{beat.at_percent}%` (`{beat.motion_style}`) — **{beat.eyebrow}**: {beat.headline} — {beat.subtext}"
            )
        lines.append("")

        slice_hints.append(
            f'refcraft slice-video --video "{clip_rel}" --out "outputs/scroll_pack" '
            f'--band-id "{band.band_id}" --label "{band.label}" --title "{band.title}"'
        )
        build_flags.append(f'--scroll-video "{manifest_rel}"')

    lines.extend(
        [
            "## Windows PowerShell Execution",
            "",
            "1. Slice downloaded Google Flow `.mp4` clips into WebP frames:",
            "```powershell",
            *slice_hints,
            "```",
            "",
            "2. Build the scroll-scrubbed page with kinetic moving typography:",
            "```powershell",
            f'refcraft build --format web --niche "{safe_niche}" --prompt "{safe_brief}" {" ".join(build_flags)}',
            "```",
            "",
        ]
    )

    return "\n".join(lines)


def plan_motion_bands(
    user_prompt: str,
    spec: DesignSpec,
    out_dir: Path,
    band_count: int = 3,
    client: genai.Client | None = None,
    model: str | None = None,
) -> MotionPlan:
    """Plan Google Flow clips + kinetic moving-text beats via Gemini Structured Outputs."""
    if not 1 <= band_count <= 4:
        raise ValueError(f"band_count must be between 1 and 4, got {band_count}")

    active_client = get_genai_client(client)
    active_model = resolve_gemini_model(model)
    lighting = _describe_lighting_temperature(spec)
    prompt = _build_motion_planner_prompt(user_prompt, spec, band_count, lighting)

    response = generate_content_with_retry(
        active_client,
        model=active_model,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=MotionPlan,
            temperature=0.35,
        ),
    )

    parsed_obj = getattr(response, "parsed", None)
    if isinstance(parsed_obj, MotionPlan):
        raw_plan = parsed_obj
    else:
        raw_text = getattr(response, "text", None)
        if not raw_text or not str(raw_text).strip():
            raise ValueError("Gemini returned an empty response while planning motion bands.")
        raw_plan = MotionPlan.model_validate_json(strip_code_fences(str(raw_text)))

    plan = _normalize_motion_plan(raw_plan, user_prompt, spec, band_count)

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "motion_plan.json").write_text(plan.model_dump_json(indent=2), encoding="utf-8")
    (out_dir / "flow_prompts.md").write_text(
        _render_flow_prompts_markdown(plan, user_prompt, spec),
        encoding="utf-8",
    )
    return plan


def generate_flow_prompts(
    user_prompt: str,
    spec: DesignSpec,
    out_dir: Path,
    band_count: int = 3,
) -> Path:
    """Synchronously generate deterministic ``flow_prompts.md`` from DesignSpec without an API call."""
    if not 1 <= band_count <= 4:
        raise ValueError(f"band_count must be between 1 and 4, got {band_count}")

    out_dir.mkdir(parents=True, exist_ok=True)
    safe_brief = redact_sensitive_text(user_prompt.strip())
    safe_niche = redact_sensitive_text(spec.niche.strip())
    lighting = _describe_lighting_temperature(spec)

    lines: list[str] = [
        "# Google Flow (Veo) Multi-Band Video Prompts",
        "",
        f"- **Niche:** {safe_niche}",
        f"- **Project Brief:** {safe_brief}",
        f"- **Palette Mood:** `bg={spec.palette.bg}`, `surface={spec.palette.surface}`, `accent={spec.palette.accent}`",
        "",
        "Generate each clip below in Google Flow (16:9 landscape, 6-8s duration), download the `.mp4` files into a local `clips/` folder, and attach them to RefCraft.",
        "",
    ]

    slice_hints: list[str] = []
    build_flags: list[str] = []

    for idx in range(band_count):
        tag, default_title, mode, motion_desc = _BAND_ARCHETYPES[idx]
        band_num = f"{idx + 1:02d}"
        band_id = f"band-{band_num}"
        label = f"{band_num} / {tag}"
        cadence_hint = (
            spec.section_cadence[idx]
            if idx < len(spec.section_cadence)
            else default_title.lower().replace(" ", "-")
        )
        clip_rel = f"clips/{band_id}.mp4"

        veo_prompt = (
            f"Editorial studio cinematography for {safe_niche} ({safe_brief}; narrative beat: {cadence_hint}; mode: {mode}). "
            f"{motion_desc} Lighting: {lighting}. "
            "Clean 16:9 composition, 24fps smooth continuous camera motion, high dynamic range, photorealistic materials. "
            "Strict negative constraints: zero text, zero titles, zero watermarks, zero logos, zero UI overlays, no jump cuts."
        )

        lines.extend(
            [
                f"## Band {band_num} — {label}",
                f"- **Suggested Title:** {default_title}",
                f"- **Narrative Beat:** `{cadence_hint}`",
                "",
                "```text",
                veo_prompt,
                "```",
                "",
            ]
        )

        slice_hints.append(
            f'refcraft slice-video --video "{clip_rel}" --out "outputs/scroll_pack" --band-id "{band_id}" --label "{label}" --title "{default_title}"'
        )
        build_flags.append(f'--scroll-video "{label}|{default_title}|{clip_rel}"')

    lines.extend(
        [
            "## Next Steps (Windows PowerShell)",
            "",
            "1. Optional standalone frame slicing:",
            "```powershell",
            *slice_hints,
            "```",
            "",
            "2. Build the full scroll-scrubbed web experience in one command:",
            "```powershell",
            f'refcraft build --format web --niche "{safe_niche}" --prompt "{safe_brief}" {" ".join(build_flags)}',
            "```",
            "",
        ]
    )

    prompts_path = out_dir / "flow_prompts.md"
    prompts_path.write_text("\n".join(lines), encoding="utf-8")
    return prompts_path


def extract_scroll_band(
    video_path: Path,
    band: MotionBandPlan | str | None = None,
    out_dir: Path | str | None = None,
    *legacy_args: Any,
    band_id: str | None = None,
    label: str = "01 / SIGNATURE CRAFT",
    title: str = "",
    caption: str = "",
    flow_mode: FlowMode = "cinematic_broll",
    kinetic_beats: list[KineticTextBeat] | list[dict[str, Any]] | None = None,
    fps: int = 16,
    max_frames: int = 96,
    max_width: int = 1280,
) -> dict[str, Any]:
    """Slice a Google Flow video clip into WebP frames via FFmpeg and write ``manifest.json``."""
    resolved_band_id: str
    resolved_label: str
    resolved_title: str
    resolved_caption: str
    resolved_mode: FlowMode
    raw_beats: list[Any]
    resolved_out_dir: Path

    if isinstance(band, MotionBandPlan):
        if out_dir is None:
            raise ValueError("out_dir must be provided when calling extract_scroll_band(video_path, band, out_dir).")
        resolved_band_id = band.band_id
        resolved_label = band.label
        resolved_title = band.title
        resolved_caption = band.caption
        resolved_mode = band.flow_mode
        raw_beats = [b.model_dump() for b in band.kinetic_beats]
        resolved_out_dir = Path(out_dir)
    elif isinstance(band, str) and isinstance(out_dir, str) and len(legacy_args) >= 3:
        # Legacy positional signature: (video_path, band_id, label, title, caption, out_dir)
        resolved_band_id = band
        resolved_label = out_dir
        resolved_title = str(legacy_args[0])
        resolved_caption = str(legacy_args[1])
        resolved_out_dir = Path(legacy_args[2])
        resolved_mode = flow_mode
        raw_beats = list(kinetic_beats or [])
    else:
        if out_dir is None:
            raise ValueError("out_dir must be provided to extract_scroll_band.")
        resolved_out_dir = Path(out_dir)
        resolved_band_id = band_id or (band if isinstance(band, str) else "band-01")
        resolved_label = label
        resolved_title = title
        resolved_caption = caption
        resolved_mode = flow_mode
        raw_beats = list(kinetic_beats or [])

    src_video = Path(video_path)
    if not src_video.is_file():
        raise FileNotFoundError(f"Source video not found: {src_video}")
    if fps < 1:
        raise ValueError(f"fps must be >= 1, got {fps}")
    if max_frames < 1:
        raise ValueError(f"max_frames must be >= 1, got {max_frames}")
    if max_width < 16:
        raise ValueError(f"max_width must be >= 16, got {max_width}")

    ffmpeg_bin = shutil.which("ffmpeg") or shutil.which("ffmpeg.exe")
    if not ffmpeg_bin:
        raise RuntimeError(
            "ffmpeg was not found on PATH. Install FFmpeg on Windows via: "
            "winget install Gyan.FFmpeg"
        )

    safe_band_id = slugify(resolved_band_id or resolved_label or src_video.stem, max_length=32, context="band")
    frames_dir = resolved_out_dir / "frames" / safe_band_id
    frames_dir.mkdir(parents=True, exist_ok=True)
    for stale in frames_dir.glob("frame_*.webp"):
        stale.unlink()

    vf = f"fps={fps},scale='min({max_width},iw)':-2"
    output_pattern = frames_dir / "frame_%04d.webp"
    cmd = [
        ffmpeg_bin,
        "-y",
        "-i",
        str(src_video),
        "-vf",
        vf,
        "-frames:v",
        str(max_frames),
        "-c:v",
        "libwebp",
        "-q:v",
        "80",
        str(output_pattern),
    ]

    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180, check=False)
    if proc.returncode != 0:
        err_tail = redact_sensitive_text((proc.stderr or proc.stdout or "").strip()[-400:])
        raise RuntimeError(f"ffmpeg failed with exit code {proc.returncode}: {err_tail}")

    frame_files = sorted(frames_dir.glob("frame_*.webp"))
    if not frame_files:
        raise RuntimeError(f"ffmpeg produced zero WebP frames from {src_video}")

    with Image.open(frame_files[0]) as first_img:
        width, height = first_img.size

    serialized_beats: list[dict[str, Any]] = []
    for beat in raw_beats:
        if isinstance(beat, KineticTextBeat):
            serialized_beats.append(beat.model_dump())
        elif isinstance(beat, dict):
            serialized_beats.append(KineticTextBeat.model_validate(beat).model_dump())

    rel_frames = [f"frames/{safe_band_id}/{frame_path.name}" for frame_path in frame_files]
    manifest: dict[str, Any] = {
        "band_id": safe_band_id,
        "label": resolved_label.strip() or f"01 / {safe_band_id.upper()}",
        "title": resolved_title.strip() or src_video.stem,
        "caption": resolved_caption.strip(),
        "flow_mode": resolved_mode,
        "kinetic_beats": serialized_beats,
        "frame_count": len(rel_frames),
        "width": width,
        "height": height,
        "frames": rel_frames,
    }

    manifest_path = frames_dir / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def parse_scroll_video_spec(raw_spec: str, index: int) -> tuple[str, str, str, str, Path]:
    """Parse ``path/to/clip.mp4`` or ``Label|Title|path/to/clip.mp4`` (or with Caption) cleanly."""
    cleaned = raw_spec.strip()
    if not cleaned:
        raise ValueError("Scroll video specification cannot be empty.")

    parts = [part.strip() for part in cleaned.split("|")]
    band_num = f"{index:02d}"
    default_label = f"{band_num} / SIGNATURE CRAFT"
    default_caption = "Scroll through the sequence or toggle Auto Loop for continuous motion."

    if len(parts) == 1:
        video_path = Path(parts[0])
        title = video_path.stem.replace("_", " ").replace("-", " ").strip().title() or f"Sequence {band_num}"
        return f"band-{band_num}", default_label, title, default_caption, video_path

    if len(parts) == 2:
        label, path_str = parts
        video_path = Path(path_str)
        title = video_path.stem.replace("_", " ").replace("-", " ").strip().title() or f"Sequence {band_num}"
        return f"band-{band_num}", label or default_label, title, default_caption, video_path

    if len(parts) == 3:
        label, title, path_str = parts
        return (
            f"band-{band_num}",
            label or default_label,
            title or f"Sequence {band_num}",
            default_caption,
            Path(path_str),
        )

    label, title, caption, path_str = parts[0], parts[1], parts[2], parts[-1]
    return (
        f"band-{band_num}",
        label or default_label,
        title or f"Sequence {band_num}",
        caption or default_caption,
        Path(path_str),
    )


__all__ = [
    "FlowMode",
    "KineticTextBeat",
    "MotionBandPlan",
    "MotionPlan",
    "MotionStyle",
    "extract_scroll_band",
    "generate_flow_prompts",
    "parse_scroll_video_spec",
    "plan_motion_bands",
]
