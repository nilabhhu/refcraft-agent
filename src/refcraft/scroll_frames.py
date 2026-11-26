"""Google Flow (Veo) prompt generator and FFmpeg WebP scroll-band frame slicer."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from PIL import Image

from refcraft.builders.base import redact_sensitive_text
from refcraft.cache import slugify
from refcraft.quality_gate import parse_hex_rgb, relative_luminance
from refcraft.schemas import DesignSpec

_BAND_ARCHETYPES: tuple[tuple[str, str, str], ...] = (
    (
        "SIGNATURE HERO",
        "Continuous Optical Reveal",
        "Slow, steady 7-second orbital push-in around the central focal subject on a clean studio plinth, crisp architectural rim lighting, shallow depth of field, zero abrupt motion.",
    ),
    (
        "PRECISION CRAFT",
        "Tactile Detail & Material Flow",
        "Seamless 7-second macro tracking shot gliding smoothly past fine surface textures, precision joints, or fluid motion with calibrated specular highlights and calm pacing.",
    ),
    (
        "SPATIAL SCALE",
        "Wide Editorial Panorama",
        "Continuous 8-second elevated horizontal dolly pulling back smoothly across a minimalist architectural environment, balanced negative space on the lower-left quadrant for caption legibility.",
    ),
    (
        "MATERIAL FINISH",
        "Closing Cadence Motion",
        "Gentle 6-second focus pull and micro-tilt settling onto a tactile material detail under soft directional key lighting, holding clean framing through the final frame.",
    ),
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


def generate_flow_prompts(
    user_prompt: str,
    spec: DesignSpec,
    out_dir: Path,
    band_count: int = 3,
) -> Path:
    """Write ``flow_prompts.md`` with tailored Google Flow (Veo) prompts matched to DesignSpec."""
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
        tag, default_title, motion_desc = _BAND_ARCHETYPES[idx]
        band_num = f"{idx + 1:02d}"
        band_id = f"band_{band_num}"
        label = f"{band_num} / {tag}"
        cadence_hint = (
            spec.section_cadence[idx]
            if idx < len(spec.section_cadence)
            else default_title.lower().replace(" ", "-")
        )
        clip_rel = f"clips/{band_id}.mp4"

        veo_prompt = (
            f"Editorial studio cinematography for {safe_niche} ({safe_brief}; narrative beat: {cadence_hint}). "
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
            f'refcraft slice-video --video "{clip_rel}" --out "outputs/scroll_pack" --label "{label}" --title "{default_title}"'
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
    band_id: str,
    label: str,
    title: str,
    caption: str,
    out_dir: Path,
    fps: int = 16,
    max_frames: int = 96,
    max_width: int = 1280,
) -> dict[str, Any]:
    """Slice a video clip into WebP frames via FFmpeg and write ``manifest.json``."""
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

    safe_band_id = slugify(band_id or label or src_video.stem, max_length=32, context="band")
    frames_dir = out_dir / "frames" / safe_band_id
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

    rel_frames = [f"frames/{safe_band_id}/{frame_path.name}" for frame_path in frame_files]
    manifest: dict[str, Any] = {
        "band_id": safe_band_id,
        "label": label.strip() or f"01 / {safe_band_id.upper()}",
        "title": title.strip() or src_video.stem,
        "caption": caption.strip(),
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
        return f"band_{band_num}", default_label, title, default_caption, video_path

    if len(parts) == 2:
        label, path_str = parts
        video_path = Path(path_str)
        title = video_path.stem.replace("_", " ").replace("-", " ").strip().title() or f"Sequence {band_num}"
        return f"band_{band_num}", label or default_label, title, default_caption, video_path

    if len(parts) == 3:
        label, title, path_str = parts
        return (
            f"band_{band_num}",
            label or default_label,
            title or f"Sequence {band_num}",
            default_caption,
            Path(path_str),
        )

    label, title, caption, path_str = parts[0], parts[1], parts[2], parts[-1]
    return (
        f"band_{band_num}",
        label or default_label,
        title or f"Sequence {band_num}",
        caption or default_caption,
        Path(path_str),
    )


__all__ = [
    "generate_flow_prompts",
    "extract_scroll_band",
    "parse_scroll_video_spec",
]
