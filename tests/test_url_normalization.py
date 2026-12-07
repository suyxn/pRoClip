"""Unit tests for URL normalization, query-param stripping, and short-link resolution."""

from __future__ import annotations

import httpx
import pytest

from models import Platform
from services.base import normalize_youtube_handle
from services.url_utils import (
    InvalidVideoURLError,
    UnsupportedPlatformError,
    normalize_video_url,
    normalize_video_url_sync,
)


def test_youtube_urls_canonicalize_to_same_watch_url() -> None:
    expected = (Platform.YOUTUBE, "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    variants = [
        "https://www.youtube.com/shorts/dQw4w9WgXcQ?feature=share",
        "https://youtube.com/shorts/dQw4w9WgXcQ/",
        "https://youtu.be/dQw4w9WgXcQ?si=xyz123&t=15",
        "https://m.youtube.com/watch?v=dQw4w9WgXcQ&list=PL123&index=2",
        "youtube.com/embed/dQw4w9WgXcQ",
    ]
    for raw in variants:
        assert normalize_video_url_sync(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("@CreatorName", "creatorname"),
        ("https://www.youtube.com/@CreatorName/videos", "creatorname"),
        (
            "https://www.youtube.com/channel/UCAbCdEfGhIjKlMnOpQrStUv",
            "UCAbCdEfGhIjKlMnOpQrStUv",
        ),
        ("https://www.youtube.com/user/LegacyCreator", "legacycreator"),
    ],
)
def test_normalize_youtube_profile_references(raw: str, expected: str) -> None:
    assert normalize_youtube_handle(raw) == expected


def test_tiktok_strips_tracking_params_and_lowercases_handle() -> None:
    url = "https://www.tiktok.com/@ClipCreator/video/7321098765432109876/?is_from_webapp=1&sender_device=pc#frag"
    platform, normalized = normalize_video_url_sync(url)
    assert platform == Platform.TIKTOK
    assert normalized == "https://www.tiktok.com/@clipcreator/video/7321098765432109876"


def test_instagram_strips_igsh_normalizes_reels_and_removes_username_prefix() -> None:
    expected = (Platform.INSTAGRAM, "https://www.instagram.com/reel/CxYz123AbC")
    variants = [
        "https://www.instagram.com/reel/CxYz123AbC/?igsh=MzRlODBiNWFlZA==",
        "https://instagram.com/reels/CxYz123AbC/",
        "https://www.instagram.com/somecreator/reel/CxYz123AbC/?utm_source=ig_web_copy_link",
    ]
    for raw in variants:
        assert normalize_video_url_sync(raw) == expected


async def test_tiktok_short_link_resolution_prevents_duplicates() -> None:
    canonical_target = "https://www.tiktok.com/@ClipCreator/video/7321098765432109876?is_from_webapp=1&_r=1"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "vm.tiktok.com":
            return httpx.Response(301, headers={"Location": canonical_target})
        return httpx.Response(200)

    transport = httpx.MockTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        platform, normalized = await normalize_video_url(
            "https://vm.tiktok.com/ZM9999999/",
            client=client,
        )

    assert platform == Platform.TIKTOK
    assert normalized == "https://www.tiktok.com/@clipcreator/video/7321098765432109876"


def test_unsupported_or_malformed_urls_raise() -> None:
    with pytest.raises(UnsupportedPlatformError):
        normalize_video_url_sync("https://vimeo.com/123456")

    with pytest.raises(InvalidVideoURLError):
        normalize_video_url_sync("https://www.tiktok.com/@onlyprofile")

    with pytest.raises(InvalidVideoURLError):
        normalize_video_url_sync("https://www.instagram.com/onlyprofile/")
