"""Tests for fail-closed public-profile verification lookups."""

from __future__ import annotations

import json

import httpx
import pytest

from services.base import ProfileBioUnavailableError
from services.instagram import InstagramService
from services.tiktok import TikTokService


class MockAsyncClient:
    def __init__(self, responses: list[httpx.Response], **kwargs: object) -> None:
        self.responses = responses
        self.options = kwargs
        self.requests: list[tuple[str, dict[str, object]]] = []

    async def __aenter__(self) -> MockAsyncClient:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> bool:
        return exc_type is None and exc is None and tb is None

    async def get(self, url: str, **kwargs: object) -> httpx.Response:
        self.requests.append((url, kwargs))
        return self.responses.pop(0)


def _html_response(body: str, status_code: int = 200) -> httpx.Response:
    return httpx.Response(status_code, text=body)


async def test_tiktok_blocked_or_meta_only_profile_requires_review(monkeypatch) -> None:
    monkeypatch.setattr(
        "services.tiktok.httpx.AsyncClient",
        lambda **kwargs: MockAsyncClient([_html_response("blocked", 403)], **kwargs),
    )
    with pytest.raises(ProfileBioUnavailableError):
        await TikTokService().fetch_profile_bio("creator")

    page_with_only_meta = (
        '<meta name="description" content="creator 1234 profile description">'
    )
    monkeypatch.setattr(
        "services.tiktok.httpx.AsyncClient",
        lambda **kwargs: MockAsyncClient([_html_response(page_with_only_meta)], **kwargs),
    )
    with pytest.raises(ProfileBioUnavailableError):
        await TikTokService().fetch_profile_bio("creator")


async def test_tiktok_private_profile_requires_review(monkeypatch) -> None:
    rehydration = {
        "__DEFAULT_SCOPE__": {
            "webapp.user-detail": {
                "userInfo": {
                    "user": {
                        "uniqueId": "creator",
                        "privateAccount": True,
                        "signature": "1234",
                    }
                }
            }
        }
    }
    page = (
        '<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__">'
        f"{json.dumps(rehydration)}</script>"
    )
    monkeypatch.setattr(
        "services.tiktok.httpx.AsyncClient",
        lambda **kwargs: MockAsyncClient([_html_response(page)], **kwargs),
    )

    with pytest.raises(ProfileBioUnavailableError):
        await TikTokService().fetch_profile_bio("creator")


async def test_instagram_private_or_blocked_profile_requires_review(monkeypatch) -> None:
    private_response = httpx.Response(
        200,
        json={"data": {"user": {"username": "creator", "is_private": True, "biography": "1234"}}},
    )
    monkeypatch.setattr(
        "services.instagram.httpx.AsyncClient",
        lambda **kwargs: MockAsyncClient([private_response], **kwargs),
    )
    with pytest.raises(ProfileBioUnavailableError):
        await InstagramService().fetch_profile_bio("creator")

    blocked_response = _html_response("blocked", 403)
    monkeypatch.setattr(
        "services.instagram.httpx.AsyncClient",
        lambda **kwargs: MockAsyncClient([blocked_response], **kwargs),
    )
    with pytest.raises(ProfileBioUnavailableError):
        await InstagramService().fetch_profile_bio("creator")


async def test_instagram_meta_only_page_does_not_confirm_code(monkeypatch) -> None:
    api_response = httpx.Response(200, json={})
    html_response = _html_response(
        '<meta property="og:description" content="creator profile 1234">'
    )
    monkeypatch.setattr(
        "services.instagram.httpx.AsyncClient",
        lambda **kwargs: MockAsyncClient([api_response, html_response], **kwargs),
    )

    with pytest.raises(ProfileBioUnavailableError):
        await InstagramService().fetch_profile_bio("creator")
