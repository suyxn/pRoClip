"""YouTube Data API v3 integration for channel bio verification and video view counts."""

from __future__ import annotations

import asyncio
from typing import Any

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from models import Platform
from services.base import (
    MetadataExtractionError,
    ProfileInfo,
    ProfileBioUnavailableError,
    ProfileNotFoundError,
    RateLimitedError,
    VideoInfo,
    VideoUnavailableError,
    normalize_youtube_handle,
    retry_async,
)
from services.url_utils import extract_youtube_video_id


class YouTubeService:
    """Async wrapper around the official YouTube Data API v3 client."""

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key

    def _build_client(self) -> Any:
        return build("youtube", "v3", developerKey=self._api_key, cache_discovery=False)

    def _fetch_channel_sync(self, handle: str) -> ProfileInfo:
        normalized = normalize_youtube_handle(handle)
        youtube = self._build_client()
        try:
            if normalized.startswith("UC") and len(normalized) == 24:
                response = (
                    youtube.channels()
                    .list(part="snippet", id=normalized)
                    .execute()
                )
                items = response.get("items") or []
            else:
                response = (
                    youtube.channels()
                    .list(part="snippet", forHandle=f"@{normalized}")
                    .execute()
                )
                items = response.get("items") or []
                if not items:
                    response = (
                        youtube.channels()
                        .list(part="snippet", forUsername=normalized)
                        .execute()
                    )
                    items = response.get("items") or []
        except HttpError as exc:
            raise _map_http_error(exc, not_found_exc=ProfileNotFoundError) from exc

        if not items:
            raise ProfileBioUnavailableError(
                f"YouTube could not expose channel '@{normalized}' through its public API."
            )

        snippet = items[0].get("snippet")
        if not isinstance(snippet, dict) or not isinstance(snippet.get("description"), str):
            raise ProfileBioUnavailableError(
                f"YouTube did not return a readable bio for channel '@{normalized}'."
            )
        custom_url = snippet.get("customUrl") or normalized
        resolved_handle = normalize_youtube_handle(custom_url)
        return ProfileInfo(
            platform=Platform.YOUTUBE,
            handle=resolved_handle,
            bio=str(snippet["description"]),
            display_name=snippet.get("title"),
        )

    def _fetch_video_sync(self, normalized_url: str) -> VideoInfo:
        video_id = extract_youtube_video_id(normalized_url)
        youtube = self._build_client()
        try:
            video_resp = (
                youtube.videos()
                .list(part="snippet,statistics,status", id=video_id)
                .execute()
            )
            video_items = video_resp.get("items") or []
            if not video_items:
                raise VideoUnavailableError("YouTube video was not found, deleted, or is private.")

            video = video_items[0]
            status = video.get("status", {})
            if status.get("privacyStatus") == "private":
                raise VideoUnavailableError("YouTube video is private.")

            snippet = video.get("snippet", {})
            statistics = video.get("statistics", {})
            channel_id = snippet.get("channelId")
            if not channel_id:
                raise MetadataExtractionError("YouTube video metadata is missing channelId.")

            channel_resp = (
                youtube.channels()
                .list(part="snippet", id=channel_id)
                .execute()
            )
            channel_items = channel_resp.get("items") or []
            custom_url = None
            if channel_items:
                custom_url = channel_items[0].get("snippet", {}).get("customUrl")

            creator_handle = normalize_youtube_handle(custom_url or channel_id)
            view_count = int(statistics.get("viewCount", 0))
            return VideoInfo(
                platform=Platform.YOUTUBE,
                normalized_url=normalized_url,
                creator_handle=creator_handle,
                view_count=view_count,
                title=snippet.get("title"),
            )
        except HttpError as exc:
            raise _map_http_error(exc, not_found_exc=VideoUnavailableError) from exc

    async def fetch_profile_bio(self, handle: str) -> ProfileInfo:
        """Fetch a YouTube channel's description/bio by @handle."""
        return await retry_async(
            lambda: asyncio.to_thread(self._fetch_channel_sync, handle),
            operation_name=f"YouTube bio lookup ({handle})",
        )

    async def fetch_video_info(self, normalized_url: str) -> VideoInfo:
        """Fetch YouTube video creator handle and current view count."""
        return await retry_async(
            lambda: asyncio.to_thread(self._fetch_video_sync, normalized_url),
            operation_name=f"YouTube video lookup ({normalized_url})",
        )


def _map_http_error(
    exc: HttpError,
    *,
    not_found_exc: type[ProfileNotFoundError | VideoUnavailableError],
) -> Exception:
    status_code = getattr(exc.resp, "status", None)
    message = str(exc)
    if status_code == 404:
        return not_found_exc("YouTube resource not found.")
    if status_code in {403, 429} and (
        status_code == 429 or "quota" in message.lower() or "ratelimit" in message.lower()
    ):
        return RateLimitedError("YouTube Data API quota or rate limit exceeded.")
    return MetadataExtractionError(f"YouTube Data API error (HTTP {status_code}): {message}")
