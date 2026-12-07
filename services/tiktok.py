"""TikTok metadata extraction using yt-dlp and public profile page data."""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any
from urllib.parse import urlparse

import httpx
import yt_dlp

from models import Platform
from services.base import (
    MetadataExtractionError,
    ProfileInfo,
    ProfileBioUnavailableError,
    ProfileNotFoundError,
    RateLimitedError,
    VideoInfo,
    VideoUnavailableError,
    normalize_handle,
    retry_async,
)
from services.url_utils import BROWSER_USER_AGENT

_REHYDRATION_RE = re.compile(
    r'<script[^>]*id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
    re.DOTALL | re.IGNORECASE,
)


class TikTokService:
    """Free public TikTok scraper using yt-dlp and lightweight httpx HTML parsing."""

    def __init__(self, *, timeout: float = 15.0) -> None:
        self._timeout = timeout

    def _headers(self) -> dict[str, str]:
        return {
            "User-Agent": BROWSER_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }

    async def _fetch_html(self, url: str) -> str:
        async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=True) as client:
            response = await client.get(url, headers=self._headers())

        if response.status_code == 404:
            raise ProfileBioUnavailableError(
                f"TikTok returned an inaccessible profile page (HTTP 404): {url}"
            )
        if response.status_code in {429, 503}:
            raise RateLimitedError(f"TikTok rate limited request (HTTP {response.status_code}).")
        if response.status_code in {401, 403}:
            raise ProfileBioUnavailableError(
                f"TikTok blocked public profile access (HTTP {response.status_code})."
            )
        if response.status_code >= 400:
            raise MetadataExtractionError(f"TikTok returned HTTP {response.status_code} for {url}")
        return response.text

    async def fetch_profile_bio(self, handle: str) -> ProfileInfo:
        """Fetch a TikTok user's public profile bio."""
        normalized = normalize_handle(handle)
        url = f"https://www.tiktok.com/@{normalized}"

        async def _run() -> ProfileInfo:
            body = await self._fetch_html(url)
            rehydration = _extract_rehydration_json(body)
            if rehydration is not None:
                default_scope = rehydration.get("__DEFAULT_SCOPE__")
                user_detail = (
                    default_scope.get("webapp.user-detail")
                    if isinstance(default_scope, dict)
                    else None
                )
                if not isinstance(user_detail, dict):
                    raise ProfileBioUnavailableError(
                        f"TikTok did not expose a readable public bio for '@{normalized}'."
                    )
                status_code = user_detail.get("statusCode")
                if status_code in {10202, 10221, 10222}:
                    raise ProfileNotFoundError(f"TikTok user '@{normalized}' does not exist or is banned.")
                user_info = user_detail.get("userInfo", {})
                user = user_info.get("user", {}) if isinstance(user_info, dict) else {}
                if isinstance(user, dict) and user:
                    if user.get("privateAccount") is True:
                        raise ProfileBioUnavailableError(
                            f"TikTok profile '@{normalized}' is private."
                        )
                    if not isinstance(user.get("signature"), str):
                        raise ProfileBioUnavailableError(
                            f"TikTok did not expose a readable bio for '@{normalized}'."
                        )
                    return ProfileInfo(
                        platform=Platform.TIKTOK,
                        handle=normalize_handle(user.get("uniqueId") or normalized),
                        bio=user["signature"],
                        display_name=user.get("nickname"),
                    )

            raise ProfileBioUnavailableError(
                f"TikTok did not expose a readable public bio for '@{normalized}'."
            )

        return await retry_async(
            _run,
            retry_on=(RateLimitedError, httpx.RequestError, httpx.TimeoutException),
            operation_name=f"TikTok bio lookup (@{normalized})",
        )

    def _extract_yt_dlp_sync(self, normalized_url: str) -> VideoInfo:
        ydl_opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "extract_flat": False,
            "socket_timeout": self._timeout,
        }
        try:
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(normalized_url, download=False)
        except yt_dlp.utils.DownloadError as exc:
            msg = str(exc).lower()
            if any(token in msg for token in ("404", "not found", "unavailable", "deleted", "private")):
                raise VideoUnavailableError(f"TikTok video is unavailable or private: {exc}") from exc
            if any(token in msg for token in ("429", "rate limit", "too many requests", "blocked")):
                raise RateLimitedError(f"TikTok rate limited yt-dlp: {exc}") from exc
            raise MetadataExtractionError(f"yt-dlp failed for TikTok URL: {exc}") from exc

        if not info:
            raise VideoUnavailableError("TikTok video returned empty metadata.")

        creator_handle = _pick_tiktok_handle(info, normalized_url)
        view_count = info.get("view_count")
        if view_count is None:
            raise MetadataExtractionError("yt-dlp did not return view_count for TikTok video.")

        return VideoInfo(
            platform=Platform.TIKTOK,
            normalized_url=normalized_url,
            creator_handle=creator_handle,
            view_count=int(view_count),
            title=info.get("title") or info.get("description"),
        )

    async def _extract_httpx_fallback(self, normalized_url: str) -> VideoInfo:
        body = await self._fetch_html(normalized_url)
        rehydration = _extract_rehydration_json(body)
        if rehydration is not None:
            detail = rehydration.get("__DEFAULT_SCOPE__", {}).get("webapp.video-detail", {})
            item = detail.get("itemInfo", {}).get("itemStruct", {})
            if item:
                author = item.get("author", {})
                stats = item.get("stats", {})
                handle = author.get("uniqueId") or _handle_from_tiktok_url(normalized_url)
                if handle and "playCount" in stats:
                    return VideoInfo(
                        platform=Platform.TIKTOK,
                        normalized_url=normalized_url,
                        creator_handle=normalize_handle(handle),
                        view_count=int(stats["playCount"]),
                        title=item.get("desc"),
                    )

        play_match = re.search(r'"playCount"\s*:\s*(\d+)', body)
        author_match = re.search(r'"uniqueId"\s*:\s*"([^"]+)"', body)
        handle = author_match.group(1) if author_match else _handle_from_tiktok_url(normalized_url)
        if handle and play_match:
            return VideoInfo(
                platform=Platform.TIKTOK,
                normalized_url=normalized_url,
                creator_handle=normalize_handle(handle),
                view_count=int(play_match.group(1)),
            )

        raise VideoUnavailableError(
            "Unable to extract TikTok video metadata (video may be private, deleted, or blocked)."
        )

    async def fetch_video_info(self, normalized_url: str) -> VideoInfo:
        """Fetch TikTok creator handle and view count via yt-dlp with httpx fallback."""

        async def _run() -> VideoInfo:
            try:
                return await asyncio.to_thread(self._extract_yt_dlp_sync, normalized_url)
            except VideoUnavailableError:
                raise
            except (MetadataExtractionError, RateLimitedError):
                return await self._extract_httpx_fallback(normalized_url)

        return await retry_async(
            _run,
            retry_on=(RateLimitedError, httpx.RequestError, httpx.TimeoutException),
            operation_name=f"TikTok video lookup ({normalized_url})",
        )


def _extract_rehydration_json(body: str) -> dict[str, Any] | None:
    match = _REHYDRATION_RE.search(body)
    if not match:
        return None
    try:
        value = json.loads(match.group(1))
        return value if isinstance(value, dict) else None
    except json.JSONDecodeError:
        return None


def _handle_from_tiktok_url(url: str) -> str | None:
    path = urlparse(url).path
    match = re.search(r"/@([^/]+)/", path)
    return match.group(1) if match else None


def _pick_tiktok_handle(info: dict[str, Any], normalized_url: str) -> str:
    for candidate_key in ("uploader", "channel", "creator", "uploader_id"):
        val = info.get(candidate_key)
        if isinstance(val, str) and val.strip() and not val.strip().isdigit():
            return normalize_handle(val)
    uploader_url = info.get("uploader_url") or normalized_url
    parsed_handle = _handle_from_tiktok_url(str(uploader_url))
    if parsed_handle:
        return normalize_handle(parsed_handle)
    raise MetadataExtractionError("Could not determine TikTok creator handle from video metadata.")
