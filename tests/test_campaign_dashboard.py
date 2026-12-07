"""Tests for campaign enrollment, user status, and moderator review state."""

from __future__ import annotations

import pytest

from services.tracking import (
    approve_submission,
    create_campaign,
    get_campaign_user_status,
    join_campaign,
    reject_submission,
    ensure_user,
)


async def test_campaign_metadata_enrollment_and_creator_status(db) -> None:
    campaign = await create_campaign(
        db,
        name="Creator Showcase",
        view_cap=100_000,
        announcement_channel_id=321,
        description="A one-line campaign description",
        platforms="TikTok, YouTube",
        cpm=2.5,
        platform_rates={"tiktok": 5.0},
        brief_url="https://drive.google.com/brief",
        banner_image_url="https://example.com/banner.png",
    )
    await join_campaign(db, campaign_id=campaign.id, discord_id=567)
    await db.insert(
        "social_verifications",
        {
            "discord_id": 567,
            "platform": "TIKTOK",
            "handle": "creator",
            "verification_code": "1234",
            "is_verified": True,
            "verification_status": "verified",
        },
    )
    await db.insert(
        "submissions",
        {
            "campaign_id": campaign.id,
            "discord_id": 567,
            "account_id": 1,
            "normalized_url": "https://tiktok.com/video/1",
            "platform": "TIKTOK",
            "current_views": 10_000,
            "status": "APPROVED",
        },
    )

    status = await get_campaign_user_status(
        db,
        campaign_id=campaign.id,
        discord_id=567,
    )

    assert campaign.platform == "ANY"
    assert campaign.platforms == ("TIKTOK", "YOUTUBE")
    assert campaign.cpm == 2.5
    assert campaign.platform_rates == {"TIKTOK": 5.0}
    assert campaign.brief_url == "https://drive.google.com/brief"
    assert status.joined
    assert [account.handle for account in status.verified_accounts] == ["creator"]
    assert status.approved_views == 10_000
    assert status.estimated_earnings == 50.0


async def test_submission_review_persists_approval_and_rejection_reason(db) -> None:
    campaign = await create_campaign(
        db,
        name="Review Queue",
        view_cap=10_000,
        announcement_channel_id=654,
    )
    await ensure_user(db, 1001)
    await ensure_user(db, 1002)
    approved_row = await db.insert(
        "submissions",
        {
            "campaign_id": campaign.id,
            "discord_id": 1001,
            "account_id": 1,
            "normalized_url": "https://tiktok.com/video/approved",
            "platform": "TIKTOK",
            "current_views": 800,
            "status": "PENDING",
        },
    )
    rejected_row = await db.insert(
        "submissions",
        {
            "campaign_id": campaign.id,
            "discord_id": 1002,
            "account_id": 2,
            "normalized_url": "https://tiktok.com/video/rejected",
            "platform": "TIKTOK",
            "current_views": 500,
            "status": "PENDING",
        },
    )

    approved = await approve_submission(db, int(approved_row["id"]), reviewer_id=900)
    rejected = await reject_submission(
        db,
        int(rejected_row["id"]),
        reason="The clip does not follow the brief.",
        reviewer_id=901,
    )

    assert approved.submission.status == "APPROVED"
    assert approved.submission.reviewed_by == 900
    assert approved.submission.reviewed_at is not None
    assert rejected.submission.status == "REJECTED"
    assert rejected.submission.rejection_reason == "The clip does not follow the brief."
    assert rejected.submission.reviewed_by == 901
    assert rejected.submission.reviewed_at is not None
    status = await get_campaign_user_status(
        db,
        campaign_id=campaign.id,
        discord_id=1002,
    )
    assert status.rejection_reasons == ["The clip does not follow the brief."]
    with pytest.raises(ValueError, match="reason is required"):
        await reject_submission(db, 999, reason="  ")
