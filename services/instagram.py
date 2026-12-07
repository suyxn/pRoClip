"""Instagram Reels metadata extraction using yt-dlp (no download) with httpx fallback."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
from typing import Any

import httpx
import yt_dlp

from models import Platform
from services.base import (
    MetadataExtractionError,
    ProfileInfo,
    ProfileBioUnavailableError,
    RateLimitedError,
    VideoInfo,
    VideoUnavailableError,
    normalize_handle,
    retry_async,
)
from services.url_utils import BROWSER_USER_AGENT

logger = logging.getLogger(__name__)

_META_TAG_RE = re.compile(
    r'<meta[^>]+(?:name|property)=["\'](description|og:description|og:title)["\'][^>]+content=["\'](.*?)["\']',
    re.DOTALL | re.IGNORECASE,
)
_META_TAG_REV_RE = re.compile(
    r'<meta[^>]+content=["\'](.*?)["\'][^>]+(?:name|property)=["\'](description|og:description|og:title)["\']',
    re.DOTALL | re.IGNORECASE,
)


class InstagramService:
    """Free public Instagram scraper using yt-dlp and lightweight httpx HTML/meta parsing."""

    def __init__(self, *, timeout: float = 15.0) -> None:
        self._timeout = timeout

    def _headers(self, *, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "User-Agent": BROWSER_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
        if extra:
            headers.update(extra)
        return headers

    async def fetch_profile_bio(self, handle: str) -> ProfileInfo:
        """Fetch an Instagram user's public profile bio."""
        normalized = normalize_handle(handle)

        async def _run() -> ProfileInfo:
            async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=True) as client:
                # Try public web profile JSON endpoint first.
                api_url = f"https://www.instagram.com/api/v1/users/web_profile_info/?username={normalized}"
                api_resp = await client.get(
                    api_url,
                    headers=self._headers(
                        extra={
                            "X-IG-App-ID": "936619743392459",
                            "Accept": "application/json",
                        }
                    ),
                )
                if api_resp.status_code == 404:
                    raise ProfileBioUnavailableError(
                        f"Instagram returned an inaccessible profile response (HTTP 404) "
                        f"for '@{normalized}'."
                    )
                if api_resp.status_code in {429, 503}:
                    raise RateLimitedError(
                        f"Instagram rate limited request (HTTP {api_resp.status_code})."
                    )
                if api_resp.status_code in {401, 403}:
                    raise ProfileBioUnavailableError(
                        f"Instagram blocked public profile access (HTTP {api_resp.status_code})."
                    )
                if api_resp.status_code >= 400:
                    raise MetadataExtractionError(
                        f"Instagram returned HTTP {api_resp.status_code} for @{normalized}."
                    )
                if api_resp.status_code == 200:
                    try:
                        payload = api_resp.json()
                        data = payload.get("data") if isinstance(payload, dict) else None
                        user = data.get("user") if isinstance(data, dict) else None
                        if isinstance(user, dict):
                            if user.get("is_private") is True:
                                raise ProfileBioUnavailableError(
                                    f"Instagram profile '@{normalized}' is private."
                                )
                            if not isinstance(user.get("biography"), str):
                                raise ProfileBioUnavailableError(
                                    f"Instagram did not expose a readable bio for '@{normalized}'."
                                )
                            return ProfileInfo(
                                platform=Platform.INSTAGRAM,
                                handle=normalize_handle(user.get("username") or normalized),
                                bio=user["biography"],
                                display_name=user.get("full_name"),
                            )
                    except ValueError:
                        logger.warning(
                            "Instagram returned invalid profile JSON for @%s; trying profile HTML",
                            normalized,
                        )

                # Fallback to public HTML page meta tags / embedded biography JSON.
                html_resp = await client.get(
                    f"https://www.instagram.com/{normalized}/",
                    headers=self._headers(),
                )

            if html_resp.status_code == 404:
                raise ProfileBioUnavailableError(
                    f"Instagram returned an inaccessible profile page (HTTP 404) "
                    f"for '@{normalized}'."
                )
            if html_resp.status_code in {429, 503}:
                raise RateLimitedError(
                    f"Instagram rate limited request (HTTP {html_resp.status_code})."
                )
            if html_resp.status_code >= 400:
                raise MetadataExtractionError(
                    f"Instagram returned HTTP {html_resp.status_code} for @{normalized}."
                )

            body = html_resp.text
            private_match = re.search(r'"is_private"\s*:\s*true', body, re.IGNORECASE)
            if private_match:
                raise ProfileBioUnavailableError(
                    f"Instagram profile '@{normalized}' is private."
                )
            bio_match = re.search(r'"biography"\s*:\s*("(?:\\.|[^"\\])*")', body)
            if bio_match:
                try:
                    bio_text = json.loads(bio_match.group(1))
                    if not isinstance(bio_text, str):
                        raise ProfileBioUnavailableError(
                            f"Instagram returned an unreadable bio for '@{normalized}'."
                        )
                    return ProfileInfo(
                        platform=Platform.INSTAGRAM,
                        handle=normalized,
                        bio=bio_text,
                    )
                except json.JSONDecodeError:
                    logger.warning(
                        "Instagram returned invalid embedded bio JSON for @%s",
                        normalized,
                    )

            raise ProfileBioUnavailableError(
                f"Instagram did not expose a readable public bio for '@{normalized}'."
            )

        return await retry_async(
            _run,
            retry_on=(RateLimitedError, httpx.RequestError, httpx.TimeoutException),
            operation_name=f"Instagram bio lookup (@{normalized})",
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
                raise VideoUnavailableError(f"Instagram Reel is unavailable or private: {exc}") from exc
            if any(token in msg for token in ("429", "rate limit", "login required", "wait a few minutes")):
                raise RateLimitedError(f"Instagram rate limited yt-dlp: {exc}") from exc
            raise MetadataExtractionError(f"yt-dlp failed for Instagram URL: {exc}") from exc

        if not info:
            raise VideoUnavailableError("Instagram Reel returned empty metadata.")

        creator_handle = _pick_instagram_handle(info)
        view_count = info.get("view_count")
        if view_count is None:
            view_count = info.get("play_count")
        if view_count is None:
            raise MetadataExtractionError("yt-dlp did not return view_count for Instagram Reel.")

        return VideoInfo(
            platform=Platform.INSTAGRAM,
            normalized_url=normalized_url,
            creator_handle=creator_handle,
            view_count=int(view_count),
            title=info.get("title") or info.get("description"),
        )

    async def _extract_httpx_fallback(self, normalized_url: str) -> VideoInfo:
        async with httpx.AsyncClient(timeout=self._timeout, follow_redirects=True) as client:
            response = await client.get(normalized_url, headers=self._headers())

        if response.status_code == 404:
            raise VideoUnavailableError(f"Instagram Reel not found: {normalized_url}")
        if response.status_code in {429, 503}:
            raise RateLimitedError(f"Instagram rate limited request (HTTP {response.status_code}).")
        if response.status_code >= 400:
            raise MetadataExtractionError(
                f"Instagram returned HTTP {response.status_code} for {normalized_url}."
            )

        body = response.text
        user_match = re.search(r'"username"\s*:\s*"([^"]+)"', body)
        views_match = re.search(r'"(?:video_view_count|play_count|view_count)"\s*:\s*(\d+)', body)

        if user_match and views_match:
            return VideoInfo(
                platform=Platform.INSTAGRAM,
                normalized_url=normalized_url,
                creator_handle=normalize_handle(user_match.group(1)),
                view_count=int(views_match.group(1)),
            )

        metas = _extract_meta_tags(body)
        og_desc = metas.get("og:description") or metas.get("description") or ""
        handle_in_meta = re.search(r"@([A-Za-z0-9._]+)", og_desc)
        if handle_in_meta and views_match:
            return VideoInfo(
                platform=Platform.INSTAGRAM,
                normalized_url=normalized_url,
                creator_handle=normalize_handle(handle_in_meta.group(1)),
                view_count=int(views_match.group(1)),
            )

        raise VideoUnavailableError(
            "Unable to extract Instagram Reel metadata (Reel may be private, deleted, or login-walled)."
        )

    async def fetch_video_info(self, normalized_url: str) -> VideoInfo:
        """Fetch Instagram Reel creator handle and view count via yt-dlp with httpx fallback."""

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
            operation_name=f"Instagram video lookup ({normalized_url})",
        )


def _extract_meta_tags(body: str) -> dict[str, str]:
    tags: dict[str, str] = {}
    for key, content in _META_TAG_RE.findall(body):
        tags[key.lower()] = html.unescape(content)
    for content, key in _META_TAG_REV_RE.findall(body):
        tags.setdefault(key.lower(), html.unescape(content))
    return tags


def _pick_instagram_handle(info: dict[str, Any]) -> str:
    for key in ("channel", "uploader", "creator", "uploader_id"):
        val = info.get(key)
        if isinstance(val, str) and val.strip() and not val.strip().isdigit():
            return normalize_handle(val)
    raise MetadataExtractionError("Could not determine Instagram creator handle from Reel metadata.")
