"""Unified platform dispatcher for profile bio verification and video view lookups."""

from __future__ import annotations

from typing import Protocol

from models import Platform
from services.base import ProfileInfo, VideoInfo
from services.instagram import InstagramService
from services.tiktok import TikTokService


class PlatformClient(Protocol):
    """Protocol implemented by each social platform scraper/API service."""

    async def fetch_profile_bio(self, handle: str) -> ProfileInfo: ...

    async def fetch_video_info(self, normalized_url: str) -> VideoInfo: ...


class PlatformVerifier:
    """Routes profile bio and video metadata requests to the appropriate platform service."""

    def __init__(
        self,
        *,
        youtube: PlatformClient,
        tiktok: PlatformClient,
        instagram: PlatformClient,
    ) -> None:
        self._services: dict[Platform, PlatformClient] = {
            Platform.YOUTUBE: youtube,
            Platform.TIKTOK: tiktok,
            Platform.INSTAGRAM: instagram,
        }

    @classmethod
    def from_api_keys(cls, *, youtube_api_key: str) -> PlatformVerifier:
        """Construct the default verifier using free public platform integrations."""
        from services.youtube import YouTubeService

        return cls(
            youtube=YouTubeService(youtube_api_key),
            tiktok=TikTokService(),
            instagram=InstagramService(),
        )

    def _get_service(self, platform: Platform | str) -> PlatformClient:
        resolved = Platform(platform)
        return self._services[resolved]

    async def fetch_profile_bio(self, platform: Platform | str, handle: str) -> ProfileInfo:
        """Fetch public profile bio for a creator handle on the given platform."""
        return await self._get_service(platform).fetch_profile_bio(handle)

    async def fetch_video_info(self, platform: Platform | str, normalized_url: str) -> VideoInfo:
        """Fetch creator handle and current view count for a normalized video URL."""
        return await self._get_service(platform).fetch_video_info(normalized_url)
