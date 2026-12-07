"""Unit tests for view-cap closure, 30-min refresh closure, and rejection auto-reopen."""

from __future__ import annotations

import pytest

from models import CampaignStatus, Platform
from services.base import VideoInfo
from services.tracking import (
    CampaignClosedError,
    approve_submission,
    create_campaign,
    link_whop_username,
    refresh_open_campaigns,
    register_pending_account,
    reject_submission,
    set_campaign_status,
    submit_video,
    verify_account_bio,
)


async def _setup_user_youtube(db, fake_verifier, discord_id: int, handle: str) -> None:
    async with db.session() as session:
        await link_whop_username(session, discord_id=discord_id, raw_username=f"{handle}_whop")
        acc = await register_pending_account(
            session,
            discord_id=discord_id,
            platform=Platform.YOUTUBE,
            raw_handle=handle,
        )
        fake_verifier.youtube.bios[handle] = f"Code {acc.verification_code}"
        await verify_account_bio(
            session,
            discord_id=discord_id,
            account_id=acc.id,
            verifier=fake_verifier.verifier,
        )


def _yt_video(fake_verifier, video_id: str, handle: str, views: int) -> str:
    canonical = f"https://www.youtube.com/watch?v={video_id}"
    fake_verifier.youtube.videos[canonical] = VideoInfo(
        platform=Platform.YOUTUBE,
        normalized_url=canonical,
        creator_handle=handle,
        view_count=views,
    )
    return f"https://youtube.com/shorts/{video_id}"


async def test_budget_closure_and_auto_reopen_on_rejection(db, fake_verifier) -> None:
    await _setup_user_youtube(db, fake_verifier, 20001, "creatorone")
    await _setup_user_youtube(db, fake_verifier, 20002, "creatortwo")

    async with db.session() as session:
        await create_campaign(
            session,
            name="Launch Cap 10k",
            view_cap=10_000,
            announcement_channel_id=777,
        )

    # First submission: 6,000 views -> stays OPEN
    async with db.session() as session:
        res1 = await submit_video(
            session,
            discord_id=20001,
            campaign_name="Launch Cap 10k",
            raw_url=_yt_video(fake_verifier, "vid00000001", "creatorone", 6_000),
            verifier=fake_verifier.verifier,
        )
    assert res1.budget.status == CampaignStatus.OPEN
    assert res1.budget.closed_now is False
    assert res1.budget.total_views == 0
    async with db.session() as session:
        approved1 = await approve_submission(session, res1.submission.id, reviewer_id=90001)
    assert approved1.budget.total_views == 6_000

    # Second submission: 4,500 views -> total 10,500 >= 10,000 -> auto-closes
    async with db.session() as session:
        res2 = await submit_video(
            session,
            discord_id=20002,
            campaign_name="Launch Cap 10k",
            raw_url=_yt_video(fake_verifier, "vid00000002", "creatortwo", 4_500),
            verifier=fake_verifier.verifier,
        )
    assert res2.budget.status == CampaignStatus.OPEN
    async with db.session() as session:
        approved2 = await approve_submission(session, res2.submission.id, reviewer_id=90001)
    assert approved2.budget.status == CampaignStatus.CLOSED
    assert approved2.budget.closed_now is True
    assert approved2.budget.total_views == 10_500

    # Third submission while CLOSED -> blocked
    async with db.session() as session:
        with pytest.raises(CampaignClosedError):
            await submit_video(
                session,
                discord_id=20001,
                campaign_name="Launch Cap 10k",
                raw_url=_yt_video(fake_verifier, "vid00000003", "creatorone", 100),
                verifier=fake_verifier.verifier,
            )

    # Admin rejects submission 2 -> total drops to 6,000 < 10,000 -> auto-reopens!
    async with db.session() as session:
        rej = await reject_submission(
            session,
            res2.submission.id,
            reason="Does not match the campaign brief.",
            reviewer_id=90001,
        )

    assert rej.budget.total_views == 6_000
    assert rej.budget.status == CampaignStatus.OPEN
    assert rej.budget.reopened_now is True

    # New submission is accepted again now that campaign reopened
    async with db.session() as session:
        res3 = await submit_video(
            session,
            discord_id=20001,
            campaign_name="Launch Cap 10k",
            raw_url=_yt_video(fake_verifier, "vid00000003", "creatorone", 500),
            verifier=fake_verifier.verifier,
        )
    assert res3.budget.total_views == 6_000
    async with db.session() as session:
        approved3 = await approve_submission(session, res3.submission.id, reviewer_id=90001)
    assert approved3.budget.total_views == 6_500
    assert approved3.budget.status == CampaignStatus.OPEN


async def test_scheduled_refresh_updates_views_closes_on_cap_and_handles_unavailable(
    db, fake_verifier
) -> None:
    await _setup_user_youtube(db, fake_verifier, 20003, "refresher")

    async with db.session() as session:
        await create_campaign(session, name="Refresh Camp", view_cap=20_000, announcement_channel_id=888)
        await create_campaign(session, name="Manual Closed", view_cap=20_000, announcement_channel_id=889)
        await set_campaign_status(session, name="Manual Closed", status=CampaignStatus.CLOSED)

    url1 = _yt_video(fake_verifier, "refvid00001", "refresher", 5_000)
    url2 = _yt_video(fake_verifier, "refvid00002", "refresher", 3_000)

    async with db.session() as session:
        first = await submit_video(
            session,
            discord_id=20003,
            campaign_name="Refresh Camp",
            raw_url=url1,
            verifier=fake_verifier.verifier,
        )
        second = await submit_video(
            session,
            discord_id=20003,
            campaign_name="Refresh Camp",
            raw_url=url2,
            verifier=fake_verifier.verifier,
        )

    await approve_submission(db, first.submission.id, reviewer_id=90002)
    await approve_submission(db, second.submission.id, reviewer_id=90002)

    # Simulate vid 1 going viral (18,000 views) and vid 2 becoming unavailable (keeps 3,000)
    canon1 = "https://www.youtube.com/watch?v=refvid00001"
    canon2 = "https://www.youtube.com/watch?v=refvid00002"
    fake_verifier.youtube.videos[canon1] = VideoInfo(
        platform=Platform.YOUTUBE,
        normalized_url=canon1,
        creator_handle="refresher",
        view_count=18_000,
    )
    fake_verifier.youtube.unavailable_urls.add(canon2)

    evaluations = await refresh_open_campaigns(db, fake_verifier.verifier)

    # Only the OPEN campaign should be evaluated; manually closed stays untouched.
    assert len(evaluations) == 1
    eval_open = evaluations[0]
    assert eval_open.campaign_name == "Refresh Camp"
    assert eval_open.total_views == 21_000
    assert eval_open.status == CampaignStatus.CLOSED
    assert eval_open.closed_now is True
