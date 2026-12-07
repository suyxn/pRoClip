"""Shared service types, exceptions, handle normalization, and async retry helpers."""

from __future__ import annotations

import asyncio
import logging
import random
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar
from urllib.parse import urlparse

from models import Platform

logger = logging.getLogger(__name__)

T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class ProfileInfo:
    """Normalized public profile metadata retrieved from a social platform."""

    platform: Platform
    handle: str
    bio: str
    display_name: str | None = None


@dataclass(frozen=True, slots=True)
class VideoInfo:
    """Normalized video metadata retrieved from a social platform."""

    platform: Platform
    normalized_url: str
    creator_handle: str
    view_count: int
    title: str | None = None


class ServiceError(Exception):
    """Base exception for external social platform service failures."""


class ProfileNotFoundError(ServiceError):
    """Raised when a platform explicitly confirms that a creator profile does not exist."""


class ProfileBioUnavailableError(ServiceError):
    """Raised when a profile exists but its public bio cannot be inspected."""


class VideoUnavailableError(ServiceError):
    """Raised when a video is deleted, private, or cannot be found."""


class RateLimitedError(ServiceError):
    """Raised when an upstream platform throttles or blocks requests."""


class MetadataExtractionError(ServiceError):
    """Raised when metadata could not be extracted from the upstream platform."""


def normalize_handle(raw: str) -> str:
    """Normalize a username/handle or profile URL to lowercase without leading '@'."""
    value = raw.strip()
    if not value:
        raise ValueError("Username/handle cannot be empty.")

    if "://" in value or value.startswith(("www.", "youtube.com", "tiktok.com", "instagram.com")):
        candidate = value if "://" in value else f"https://{value}"
        parsed = urlparse(candidate)
        path_parts = [part for part in parsed.path.split("/") if part]
        if path_parts:
            # Handle /@user or /user
            if path_parts[0].startswith("@"):
                value = path_parts[0]
            elif path_parts[0].lower() in {"c", "user", "channel"} and len(path_parts) > 1:
                value = path_parts[1]
            else:
                value = path_parts[0]

    value = value.strip().lstrip("@").strip("/")
    # Remove any trailing query/fragment if raw string wasn't parsed as URL
    value = re.split(r"[?#/\s]", value, maxsplit=1)[0].lower()
    if not value:
        raise ValueError(f"Could not extract a valid handle from {raw!r}.")
    return value


def normalize_youtube_handle(raw: str) -> str:
    """Normalize a YouTube handle or channel URL without changing channel-ID case."""
    value = raw.strip()
    if not value:
        raise ValueError("Username/handle cannot be empty.")

    if "://" in value or value.startswith(("www.", "youtube.com", "m.youtube.com")):
        candidate = value if "://" in value else f"https://{value}"
        parsed = urlparse(candidate)
        parts = [part for part in parsed.path.split("/") if part]
        if parts:
            if parts[0].lower() in {"channel", "user", "c"} and len(parts) > 1:
                value = parts[1]
            else:
                value = parts[0]

    value = value.strip().lstrip("@").strip("/")
    value = re.split(r"[?#/\s]", value, maxsplit=1)[0]
    if not value:
        raise ValueError(f"Could not extract a valid YouTube handle from {raw!r}.")
    if re.fullmatch(r"UC[A-Za-z0-9_-]{22}", value):
        return value
    return value.lower()


async def retry_async(
    operation: Callable[[], Awaitable[T]],
    *,
    attempts: int = 3,
    base_delay: float = 1.0,
    max_delay: float = 8.0,
    retry_on: tuple[type[BaseException], ...] = (RateLimitedError,),
    operation_name: str = "service call",
) -> T:
    """Execute an async callable with exponential backoff and jitter on transient errors."""
    last_exc: BaseException | None = None
    for attempt in range(1, attempts + 1):
        try:
            return await operation()
        except retry_on as exc:
            last_exc = exc
            if attempt >= attempts:
                break
            delay = min(max_delay, base_delay * (2 ** (attempt - 1)))
            jitter = random.uniform(0.0, delay * 0.25)
            sleep_for = delay + jitter
            logger.warning(
                "%s failed on attempt %d/%d (%s); retrying in %.2fs",
                operation_name,
                attempt,
                attempts,
                exc,
                sleep_for,
            )
            await asyncio.sleep(sleep_for)
    assert last_exc is not None
    raise last_exc
