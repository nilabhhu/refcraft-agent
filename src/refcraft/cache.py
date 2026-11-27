"""Local filesystem caching for captured niche references and extracted tokens."""

from __future__ import annotations

import hashlib
import logging
from collections import Counter
import re
import shutil
import unicodedata
from pathlib import Path

from PIL import Image
from pydantic import TypeAdapter, ValidationError

from refcraft.config import PROJECT_ROOT, settings
from refcraft.schemas import DesignSpec, ExtractedStyles, TargetFormat

logger = logging.getLogger(__name__)

_REFS_LIST_ADAPTER = TypeAdapter(list[ExtractedStyles])
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_STRICT_SLUG_RE = re.compile(r"^[a-z0-9-]+$")


def slugify(text: str, *, max_length: int = 64, context: str = "") -> str:
    """Convert arbitrary text into a strictly alphanumeric-and-hyphen slug up to max_length."""
    if max_length < 12:
        raise ValueError(f"max_length must be >= 12, got {max_length}")

    normalized = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    cleaned = _NON_ALNUM_RE.sub("-", normalized.lower()).strip("-")
    digest = hashlib.sha256(f"{context}:{text}".encode("utf-8")).hexdigest()[:8]

    if not cleaned:
        return f"ref-{digest}"[:max_length]

    if len(cleaned) <= max_length:
        return cleaned

    prefix_limit = max_length - len(digest) - 1
    prefix = cleaned[:prefix_limit].rstrip("-")
    return f"{prefix}-{digest}" if prefix else f"ref-{digest}"[:max_length]


def get_cache_dir(
    target_format: TargetFormat,
    niche: str,
    *,
    cache_dir: Path | None = None,
) -> Path:
    """Return the deterministic cache directory ``CACHE_DIR / target_format / slug``."""
    base_dir = settings.resolve_dir(cache_dir if cache_dir is not None else settings.CACHE_DIR)
    slug = slugify(niche, max_length=64, context=target_format)
    if not _STRICT_SLUG_RE.fullmatch(slug) or len(slug) > 64:
        raise ValueError(f"Generated invalid cache slug: {slug!r}")
    return base_dir / target_format / slug


def _screenshot_exists(raw_path: str, entry_dir: Path) -> bool:
    """Verify whether a screenshot path exists relative to cache dir, project root, or disk."""
    candidate = Path(raw_path)
    if candidate.is_absolute():
        return candidate.is_file()

    return (
        (entry_dir / candidate).is_file()
        or (PROJECT_ROOT / candidate).is_file()
        or candidate.is_file()
    )


def load_cached_refs(
    target_format: TargetFormat,
    niche: str,
    *,
    cache_dir: Path | None = None,
) -> list[ExtractedStyles] | None:
    """Load cached ExtractedStyles when ``refs.json`` and all referenced PNGs exist."""
    entry_dir = get_cache_dir(target_format, niche, cache_dir=cache_dir)
    refs_path = entry_dir / "refs.json"
    if not refs_path.is_file():
        return None

    try:
        raw_json = refs_path.read_text(encoding="utf-8")
        refs = _REFS_LIST_ADAPTER.validate_json(raw_json)
    except (OSError, ValidationError, ValueError) as exc:
        logger.warning("Ignoring invalid cache at %s: %s", refs_path, exc)
        return None

    if not refs:
        return None

    for ref in refs:
        for screenshot_path in ref.screenshot_paths:
            if not _screenshot_exists(screenshot_path, entry_dir):
                logger.info(
                    "Cache miss for (%s, %s): missing screenshot %s",
                    target_format,
                    niche,
                    screenshot_path,
                )
                return None

    return refs


def save_cached_refs(
    target_format: TargetFormat,
    niche: str,
    refs: list[ExtractedStyles],
    *,
    cache_dir: Path | None = None,
) -> Path:
    """Persist captured ExtractedStyles metadata into ``refs.json`` inside the niche cache dir."""
    entry_dir = get_cache_dir(target_format, niche, cache_dir=cache_dir)
    entry_dir.mkdir(parents=True, exist_ok=True)
    refs_path = entry_dir / "refs.json"
    payload = _REFS_LIST_ADAPTER.dump_json(refs, indent=2)
    refs_path.write_bytes(payload)
    return refs_path


def compute_design_spec_cache_key(
    target_format: TargetFormat,
    niche: str,
    reference_urls: list[str],
    model: str,
    user_prompt: str = "",
) -> str:
    """Build a deterministic hash key over ``(niche, format, reference_urls, model, brief)``."""
    canonical_urls = "|".join(u.strip() for u in reference_urls if u.strip())
    normalized_brief = " ".join(user_prompt.strip().lower().split())
    brief_hash = hashlib.sha256(normalized_brief.encode("utf-8")).hexdigest()[:8] if normalized_brief else "nobrief"
    raw_key = f"{target_format}|{niche.strip().lower()}|{canonical_urls}|{model.strip()}|{brief_hash}"
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()[:16]


def load_cached_design_spec(
    target_format: TargetFormat,
    niche: str,
    reference_urls: list[str],
    model: str,
    user_prompt: str = "",
    *,
    cache_dir: Path | None = None,
) -> DesignSpec | None:
    """Load a cached DesignSpec matching ``(niche, format, reference_urls_hash, model, brief_hash)``."""
    entry_dir = get_cache_dir(target_format, niche, cache_dir=cache_dir)
    key = compute_design_spec_cache_key(target_format, niche, reference_urls, model, user_prompt=user_prompt)
    keyed_path = entry_dir / f"design_spec.{key}.json"
    if not keyed_path.is_file():
        return None
    try:
        return DesignSpec.model_validate_json(keyed_path.read_text(encoding="utf-8"))
    except (OSError, ValidationError, ValueError) as exc:
        logger.warning("Ignoring invalid cached DesignSpec %s: %s", keyed_path.name, exc)
        return None


def save_cached_design_spec(
    target_format: TargetFormat,
    niche: str,
    reference_urls: list[str],
    model: str,
    spec: DesignSpec,
    user_prompt: str = "",
    *,
    cache_dir: Path | None = None,
) -> Path:
    """Persist DesignSpec next to cached reference screenshots under its keyed filename."""
    entry_dir = get_cache_dir(target_format, niche, cache_dir=cache_dir)
    entry_dir.mkdir(parents=True, exist_ok=True)
    key = compute_design_spec_cache_key(target_format, niche, reference_urls, model, user_prompt=user_prompt)
    keyed_path = entry_dir / f"design_spec.{key}.json"
    serialized = spec.model_dump_json(indent=2)
    keyed_path.write_text(serialized, encoding="utf-8")
    (entry_dir / "design_spec.json").write_text(serialized, encoding="utf-8")
    return keyed_path


def get_pinned_dir(
    target_format: TargetFormat,
    niche: str,
    *,
    cache_dir: Path | None = None,
) -> Path:
    """Return the deterministic pinned-reference directory ``CACHE_DIR / _pinned / target_format / slug``."""
    base_dir = settings.resolve_dir(cache_dir if cache_dir is not None else settings.CACHE_DIR)
    slug = slugify(niche, max_length=64, context=target_format)
    if not _STRICT_SLUG_RE.fullmatch(slug) or len(slug) > 64:
        raise ValueError(f"Generated invalid cache slug: {slug!r}")
    return base_dir / "_pinned" / target_format / slug


def _extract_png_hex_colors(image_path: Path, limit: int = 8) -> list[str]:
    """Sample dominant hex colors from an image via Pillow without network access."""
    try:
        with Image.open(image_path) as img:
            rgb = img.convert("RGB").resize((80, 80), Image.Resampling.BILINEAR)
            quantized = rgb.quantize(colors=max(2, min(limit, 16)))
            palette = quantized.getpalette() or []
            pixel_data = (
                quantized.get_flattened_data()
                if hasattr(quantized, "get_flattened_data")
                else quantized.getdata()
            )
            counts = Counter(pixel_data)
            hexes: list[str] = []
            for color_idx, _ in counts.most_common(limit):
                base = color_idx * 3
                if base + 2 < len(palette):
                    r, g, b = palette[base], palette[base + 1], palette[base + 2]
                    hx = f"#{r:02X}{g:02X}{b:02X}"
                    if hx not in hexes:
                        hexes.append(hx)
            return hexes
    except Exception:
        return []


def load_pinned_refs(
    target_format: TargetFormat,
    niche: str,
    *,
    cache_dir: Path | None = None,
) -> list[ExtractedStyles]:
    """Load user-pinned golden references for ``(target_format, niche)``."""
    pinned_dir = get_pinned_dir(target_format, niche, cache_dir=cache_dir)
    refs_path = pinned_dir / "refs.json"
    if not refs_path.is_file():
        return []
    try:
        refs = _REFS_LIST_ADAPTER.validate_json(refs_path.read_text(encoding="utf-8"))
    except (OSError, ValidationError, ValueError) as exc:
        logger.warning("Ignoring invalid pinned refs at %s: %s", refs_path, exc)
        return []

    valid: list[ExtractedStyles] = []
    for ref in refs:
        if all(_screenshot_exists(shot, pinned_dir) for shot in ref.screenshot_paths):
            valid.append(ref)
    return valid


def save_pinned_refs(
    target_format: TargetFormat,
    niche: str,
    refs: list[ExtractedStyles],
    *,
    cache_dir: Path | None = None,
) -> Path:
    """Persist user-pinned golden references cleanly without storing host user paths."""
    pinned_dir = get_pinned_dir(target_format, niche, cache_dir=cache_dir)
    pinned_dir.mkdir(parents=True, exist_ok=True)
    refs_path = pinned_dir / "refs.json"
    refs_path.write_bytes(_REFS_LIST_ADAPTER.dump_json(refs, indent=2))
    return refs_path


def clear_pinned_refs(
    target_format: TargetFormat,
    niche: str,
    *,
    cache_dir: Path | None = None,
) -> bool:
    """Remove all pinned golden references for ``(target_format, niche)``."""
    pinned_dir = get_pinned_dir(target_format, niche, cache_dir=cache_dir)
    if pinned_dir.exists():
        shutil.rmtree(pinned_dir)
        return True
    return False


def pin_image_reference(
    target_format: TargetFormat,
    niche: str,
    image_path: Path,
    *,
    title: str = "",
    cache_dir: Path | None = None,
) -> ExtractedStyles:
    """Copy a local reference screenshot into the golden bank and register its tokens."""
    if not image_path.is_file():
        raise FileNotFoundError(f"Reference image not found: {image_path}")

    pinned_dir = get_pinned_dir(target_format, niche, cache_dir=cache_dir)
    pinned_dir.mkdir(parents=True, exist_ok=True)
    existing = load_pinned_refs(target_format, niche, cache_dir=cache_dir)
    stem_slug = slugify(image_path.stem or "pinned", max_length=24, context="pin")
    dest_name = f"pinned_{len(existing) + 1:02d}_{stem_slug}.png"
    dest_path = pinned_dir / dest_name

    with Image.open(image_path) as img:
        rgb = img.convert("RGB")
        rgb.save(dest_path, format="PNG")

    resolved_root = PROJECT_ROOT.resolve()
    try:
        stored_shot = dest_path.resolve().relative_to(resolved_root).as_posix()
    except ValueError:
        stored_shot = dest_name

    entry = ExtractedStyles(
        url=f"pinned://{dest_name}",
        title=title.strip() or image_path.stem,
        screenshot_paths=[stored_shot],
        colors_hex=_extract_png_hex_colors(dest_path, limit=8),
        layout_summary=f"User-pinned {target_format} golden reference ({image_path.suffix.lstrip('.').lower()}).",
    )
    save_pinned_refs(target_format, niche, [*existing, entry], cache_dir=cache_dir)
    return entry


__all__ = [
    "slugify",
    "get_cache_dir",
    "get_pinned_dir",
    "compute_design_spec_cache_key",
    "load_cached_design_spec",
    "save_cached_design_spec",
    "load_cached_refs",
    "save_cached_refs",
    "load_pinned_refs",
    "save_pinned_refs",
    "clear_pinned_refs",
    "pin_image_reference",
]
