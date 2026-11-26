"""Local filesystem caching for captured niche references and extracted tokens."""

from __future__ import annotations

import hashlib
import logging
import re
import unicodedata
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from refcraft.config import PROJECT_ROOT, settings
from refcraft.schemas import ExtractedStyles, TargetFormat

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


__all__ = [
    "slugify",
    "get_cache_dir",
    "load_cached_refs",
    "save_cached_refs",
]
