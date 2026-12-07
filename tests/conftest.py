"""Shared pytest fixtures and fake platform verifier for unit tests."""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from models import Platform
from services.base import ProfileInfo, ProfileNotFoundError, VideoInfo, VideoUnavailableError, normalize_handle
from services.verifier import PlatformClient, PlatformVerifier
from tests.fakes import FakeSupabaseDatabase


class FakePlatformClient(PlatformClient):
    """In-memory mock platform client for deterministic bio & view tests."""

    def __init__(self, platform: Platform) -> None:
        self.platform = platform
        self.bios: dict[str, str] = {}
        self.videos: dict[str, VideoInfo] = {}
        self.unavailable_urls: set[str] = set()

    async def fetch_profile_bio(self, handle: str) -> ProfileInfo:
        norm = normalize_handle(handle)
        if norm not in self.bios:
            raise ProfileNotFoundError(f"Profile @{norm} not found on {self.platform.value}")
        return ProfileInfo(platform=self.platform, handle=norm, bio=self.bios[norm])

    async def fetch_video_info(self, normalized_url: str) -> VideoInfo:
        if normalized_url in self.unavailable_urls or normalized_url not in self.videos:
            raise VideoUnavailableError(f"Video {normalized_url} is unavailable")
        return self.videos[normalized_url]


class FakeVerifierBundle:
    """Container exposing both PlatformVerifier and per-platform fake clients."""

    def __init__(self) -> None:
        self.youtube = FakePlatformClient(Platform.YOUTUBE)
        self.tiktok = FakePlatformClient(Platform.TIKTOK)
        self.instagram = FakePlatformClient(Platform.INSTAGRAM)
        self.verifier = PlatformVerifier(
            youtube=self.youtube,
            tiktok=self.tiktok,
            instagram=self.instagram,
        )

    def client_for(self, platform: Platform) -> FakePlatformClient:
        return {
            Platform.YOUTUBE: self.youtube,
            Platform.TIKTOK: self.tiktok,
            Platform.INSTAGRAM: self.instagram,
        }[platform]


@pytest.fixture
async def db() -> AsyncIterator[FakeSupabaseDatabase]:
    """Provide a fresh in-memory Supabase test double for each test."""
    yield FakeSupabaseDatabase()


@pytest.fixture
def fake_verifier() -> FakeVerifierBundle:
    """Provide a controllable fake PlatformVerifier for tests."""
    return FakeVerifierBundle()
