"""Application configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from dotenv import load_dotenv


@dataclass(frozen=True, slots=True)
class Config:
    """Validated runtime configuration for the clipping agency bot."""

    discord_token: str
    supabase_url: str
    supabase_service_role_key: str = field(repr=False)
    youtube_api_key: str
    admin_role_id: int
    review_channel_id: int
    guild_id: int | None = None
    view_check_interval_minutes: int = 30
    require_whop_for_submission: bool = True
    reward_role_id: int | None = None


def _require_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"Missing required environment variable: {name}")
    return value


def _require_int_env(name: str) -> int:
    raw = _require_env(name)
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer, got: {raw!r}") from exc


def _optional_int_env(name: str) -> int | None:
    raw = os.getenv(name, "").strip()
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError as exc:
        raise ValueError(f"Environment variable {name} must be an integer, got: {raw!r}") from exc


def _optional_bool_env(name: str, *, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    if raw in {"1", "true", "yes", "on"}:
        return True
    if raw in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Environment variable {name} must be a boolean (true/false), got: {raw!r}")


def load_config(env_path: str | None = None) -> Config:
    """Load and validate configuration from .env and process environment."""
    load_dotenv(dotenv_path=env_path)

    interval_raw = os.getenv("VIEW_CHECK_INTERVAL_MINUTES", "30").strip()
    try:
        interval_minutes = int(interval_raw)
        if interval_minutes <= 0:
            raise ValueError
    except ValueError as exc:
        raise ValueError(
            f"VIEW_CHECK_INTERVAL_MINUTES must be a positive integer, got: {interval_raw!r}"
        ) from exc

    return Config(
        discord_token=_require_env("DISCORD_TOKEN"),
        supabase_url=_require_env("SUPABASE_URL"),
        supabase_service_role_key=_require_env("SUPABASE_SERVICE_ROLE_KEY"),
        youtube_api_key=_require_env("YOUTUBE_API_KEY"),
        admin_role_id=_require_int_env("ADMIN_ROLE_ID"),
        review_channel_id=_require_int_env("REVIEW_CHANNEL_ID"),
        guild_id=_optional_int_env("GUILD_ID"),
        view_check_interval_minutes=interval_minutes,
        require_whop_for_submission=_optional_bool_env(
            "REQUIRE_WHOP_FOR_SUBMISSION",
            default=True,
        ),
        reward_role_id=_optional_int_env("REWARD_ROLE_ID"),
    )
