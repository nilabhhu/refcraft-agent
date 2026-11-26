"""RefCraft — reference-driven design agent that eliminates AI slop across formats."""

from __future__ import annotations

from refcraft.config import DOMAIN_ALLOWLISTS, PROJECT_ROOT, Settings, load_settings, settings
from refcraft.schemas import (
    ColorPalette,
    CritiqueIssue,
    CritiqueResult,
    DesignSpec,
    ExtractedStyles,
    ReferenceSourceNote,
    TargetFormat,
    TypographySpec,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "PROJECT_ROOT",
    "DOMAIN_ALLOWLISTS",
    "Settings",
    "load_settings",
    "settings",
    "TargetFormat",
    "ExtractedStyles",
    "ColorPalette",
    "TypographySpec",
    "ReferenceSourceNote",
    "DesignSpec",
    "CritiqueIssue",
    "CritiqueResult",
]
