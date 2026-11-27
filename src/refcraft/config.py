"""Typed application configuration, environment loading, and format domain allowlists."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from dotenv import dotenv_values, load_dotenv
from pydantic import BaseModel, ConfigDict, Field

from refcraft.schemas import TargetFormat

PROJECT_ROOT: Path = Path(__file__).resolve().parents[2]

DOMAIN_ALLOWLISTS: dict[TargetFormat, list[str]] = {
    "web": ["godly.website", "awwwards.com", "land-book.com", "lapa.ninja", "mobbin.com"],
    "apk": ["mobbin.com", "screenlane.com", "dribbble.com", "pttrns.com"],
    "ppt": ["pitch.com", "speakerdeck.com", "behance.net", "slideshare.net"],
    "pdf": ["behance.net", "issuu.com", "stripe.com", "arxiv.org"],
}


def _read_env_value(env_map: Mapping[str, str | None], key: str, default: str = "") -> str:
    """Return a trimmed environment value or fallback default when unset or blank."""
    raw = env_map.get(key)
    if raw is None:
        return default
    cleaned = raw.strip()
    return cleaned if cleaned else default


class Settings(BaseModel):
    """Typed runtime settings loaded from environment variables and `.env`."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    GEMINI_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-4-hydrogen"
    GEMINI_FALLBACK_MODEL: str = "gemini-4-hydrogen,gemini-3.5-flash-lite"
    GEMINI_CRITIC_MODEL: str = "gemini-4-hydrogen"
    TAVILY_API_KEY: str = ""
    SERPER_API_KEY: str = ""
    REFCRAFT_HTTP_TOKEN: str = ""
    REFCRAFT_ALLOW_LOCAL_REFS: bool = False
    CACHE_DIR: Path = Path("./cache")
    OUTPUT_DIR: Path = Path("./outputs")
    DOMAIN_ALLOWLISTS: dict[TargetFormat, list[str]] = Field(
        default_factory=lambda: {fmt: list(domains) for fmt, domains in DOMAIN_ALLOWLISTS.items()}
    )

    def resolve_dir(self, path: Path) -> Path:
        """Resolve relative paths against the project root without hardcoding user directories."""
        return path if path.is_absolute() else (PROJECT_ROOT / path).resolve()

    def get_allowlist(self, target_format: TargetFormat) -> list[str]:
        """Return a defensive copy of the curated reference domains for a format."""
        return list(self.DOMAIN_ALLOWLISTS[target_format])


def load_settings(env_file: Path | None = None) -> Settings:
    """Load `.env` files via python-dotenv and construct typed Settings."""
    if env_file is not None:
        file_values = dotenv_values(env_file) if env_file.exists() else {}
        merged: dict[str, str | None] = dict(file_values)
        merged.update(os.environ)
        env_source: Mapping[str, str | None] = merged
    else:
        cwd_env = Path.cwd() / ".env"
        root_env = PROJECT_ROOT / ".env"
        if root_env.exists():
            load_dotenv(dotenv_path=root_env, override=False)
        if cwd_env.exists() and cwd_env.resolve() != root_env.resolve():
            load_dotenv(dotenv_path=cwd_env, override=False)
        env_source = os.environ

    return Settings(
        GEMINI_API_KEY=_read_env_value(env_source, "GEMINI_API_KEY", ""),
        GEMINI_MODEL=_read_env_value(env_source, "GEMINI_MODEL", "gemini-4-hydrogen"),
        GEMINI_FALLBACK_MODEL=_read_env_value(
            env_source, "GEMINI_FALLBACK_MODEL", "gemini-4-hydrogen,gemini-3.5-flash-lite"
        ),
        GEMINI_CRITIC_MODEL=_read_env_value(env_source, "GEMINI_CRITIC_MODEL", "gemini-4-hydrogen"),
        TAVILY_API_KEY=_read_env_value(env_source, "TAVILY_API_KEY", ""),
        SERPER_API_KEY=_read_env_value(env_source, "SERPER_API_KEY", ""),
        REFCRAFT_HTTP_TOKEN=_read_env_value(env_source, "REFCRAFT_HTTP_TOKEN", ""),
        REFCRAFT_ALLOW_LOCAL_REFS=_read_env_value(env_source, "REFCRAFT_ALLOW_LOCAL_REFS", "0").lower()
        in {"1", "true", "yes", "on"},
        CACHE_DIR=Path(_read_env_value(env_source, "CACHE_DIR", "./cache")),
        OUTPUT_DIR=Path(_read_env_value(env_source, "OUTPUT_DIR", "./outputs")),
    )


settings: Settings = load_settings()

__all__ = [
    "PROJECT_ROOT",
    "DOMAIN_ALLOWLISTS",
    "Settings",
    "load_settings",
    "settings",
]
