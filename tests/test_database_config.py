"""Tests for Supabase configuration and shared client query handling."""

from __future__ import annotations

import logging

import httpx
import pytest

from config import load_config
from supabase_client import SupabaseClient, SupabaseQueryError


def test_load_config_keeps_service_role_key_out_of_repr(monkeypatch) -> None:
    monkeypatch.setenv("DISCORD_TOKEN", "discord-token")
    monkeypatch.setenv("SUPABASE_URL", "https://project.supabase.co")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "service-role-secret")
    monkeypatch.setenv("YOUTUBE_API_KEY", "youtube-key")
    monkeypatch.setenv("ADMIN_ROLE_ID", "123")
    monkeypatch.setenv("REVIEW_CHANNEL_ID", "456")
    monkeypatch.setenv("REWARD_ROLE_ID", "789")
    monkeypatch.setenv("VIEW_CHECK_INTERVAL_MINUTES", "30")

    config = load_config()

    assert config.supabase_url == "https://project.supabase.co"
    assert config.supabase_service_role_key == "service-role-secret"
    assert config.reward_role_id == 789
    assert "service-role-secret" not in repr(config)


async def test_shared_client_sends_service_credentials_and_returns_rows() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=[{"discord_id": 321}])

    client = SupabaseClient(
        "https://project.supabase.co",
        "server-only-key",
        transport=httpx.MockTransport(handler),
    )
    try:
        rows = await client.select("users", filters={"discord_id": 321})
    finally:
        await client.close()

    assert rows == [{"discord_id": 321}]
    assert requests[0].headers["apikey"] == "server-only-key"
    assert requests[0].headers["authorization"] == "Bearer server-only-key"
    assert requests[0].url.params["discord_id"] == "eq.321"


async def test_shared_client_logs_and_raises_supabase_errors(caplog) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"code": "42P01", "message": "table does not exist"},
        )

    client = SupabaseClient(
        "https://project.supabase.co",
        "server-only-key",
        transport=httpx.MockTransport(handler),
    )
    try:
        with caplog.at_level(logging.ERROR):
            with pytest.raises(SupabaseQueryError) as error:
                await client.select("campaigns")
    finally:
        await client.close()

    assert error.value.code == "42P01"
    assert "Supabase query returned an error" in caplog.text


async def test_shared_client_routes_verification_rpc_through_checked_request() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, json=[{"id": 5, "verification_attempts": 1}])

    client = SupabaseClient(
        "https://project.supabase.co",
        "server-only-key",
        transport=httpx.MockTransport(handler),
    )
    try:
        rows = await client.rpc(
            "record_social_verification_attempt",
            {"p_account_id": 5, "p_discord_id": 321},
        )
    finally:
        await client.close()

    assert rows == [{"id": 5, "verification_attempts": 1}]
    assert requests[0].url.path == "/rest/v1/rpc/record_social_verification_attempt"
    assert requests[0].read() == b'{"p_account_id":5,"p_discord_id":321}'
