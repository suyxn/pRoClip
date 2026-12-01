"""Tests for Supabase-backed campaign creation and detail updates."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from models import CampaignStatus, Platform
from services.tracking import (
    CampaignPlatformMismatchError,
    CampaignClosedError,
    create_campaign,
    get_campaign_by_name,
    list_campaigns,
    submit_video,
    update_campaign_details,
)


async def test_campaign_details_persist_and_are_immediately_listed(db) -> None:
    starts_at = datetime.now(timezone.utc) + timedelta(days=1)
    ends_at = starts_at + timedelta(days=7)
    created = await create_campaign(
        db,
        name="Summer Launch",
        view_cap=100_000,
        announcement_channel_id=789,
        description="Promote the summer launch.",
        platform=Platform.TIKTOK.value,
        created_by=456,
    )

    listed = await list_campaigns(db)
    fetched = await get_campaign_by_name(db, "summer launch")
    assert listed == [created]
    assert fetched == created
    assert created.status == CampaignStatus.OPEN.value
    assert created.platform == Platform.TIKTOK.value
    assert created.description == "Promote the summer launch."
    assert created.created_by == 456
    assert created.starts_at is None

    updated = await update_campaign_details(
        db,
        campaign_id=created.id,
        description="Updated campaign summary.",
        platform="ANY",
        requirements="Use original audio.",
        reward_details="$2 per 1,000 approved views.",
        starts_at=starts_at,
        ends_at=ends_at,
    )

    assert updated.description == "Updated campaign summary."
    assert updated.platform == "ANY"
    assert updated.requirements == "Use original audio."
    assert updated.reward_details == "$2 per 1,000 approved views."
    assert updated.starts_at == starts_at
    assert updated.ends_at == ends_at
    assert await get_campaign_by_name(db, "Summer Launch") == updated
    assert db.tables["users"][0]["discord_id"] == 456


async def test_campaign_creation_rejects_invalid_platform_and_schedule(db) -> None:
    with pytest.raises(ValueError, match="Platform must be"):
        await create_campaign(
            db,
            name="Bad Platform",
            view_cap=100,
            announcement_channel_id=789,
            platform="TWITCH",
        )

    starts_at = datetime.now(timezone.utc)
    with pytest.raises(ValueError, match="end time must be after"):
        await create_campaign(
            db,
            name="Bad Schedule",
            view_cap=100,
            announcement_channel_id=789,
            starts_at=starts_at,
            ends_at=starts_at,
        )


def test_scheduled_campaign_acceptance_window() -> None:
    from models import Campaign

    starts_at = datetime.now(timezone.utc) + timedelta(hours=1)
    campaign = Campaign(
        id=1,
        name="Scheduled",
        view_cap=100,
        status=CampaignStatus.OPEN.value,
        announcement_channel_id=789,
        starts_at=starts_at,
    )
    assert not campaign.is_accepting_submissions


async def test_campaign_platform_and_start_time_are_enforced(db, fake_verifier) -> None:
    starts_at = datetime.now(timezone.utc) + timedelta(days=1)
    await create_campaign(
        db,
        name="TikTok Only",
        view_cap=100,
        announcement_channel_id=789,
        platform="TIKTOK",
        starts_at=starts_at,
    )

    with pytest.raises(CampaignClosedError, match="starts at"):
        await submit_video(
            db,
            discord_id=456,
            campaign_name="TikTok Only",
            raw_url="https://www.tiktok.com/@creator/video/1234567890123456789",
            verifier=fake_verifier.verifier,
            now=datetime.now(timezone.utc),
            require_whop=False,
        )

    with pytest.raises(CampaignPlatformMismatchError, match="only accepts TIKTOK"):
        await submit_video(
            db,
            discord_id=456,
            campaign_name="TikTok Only",
            raw_url="https://www.youtube.com/shorts/dQw4w9WgXcQ",
            verifier=fake_verifier.verifier,
            now=starts_at + timedelta(minutes=1),
            require_whop=False,
        )
