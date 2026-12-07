"""Unit tests for the 3-per-day midnight UTC submission rate limit."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from models import Platform
from services.base import VideoInfo
from services.tracking import (
    DailyLimitExceededError,
    create_campaign,
    link_whop_username,
    register_pending_account,
    reject_submission,
    submit_video,
    verify_account_bio,
)


async def _setup_verified_tiktok(db, fake_verifier, discord_id: int = 1111) -> None:
    async with db.session() as session:
        await link_whop_username(session, discord_id=discord_id, raw_username=f"whop_{discord_id}")
        acc = await register_pending_account(
            session,
            discord_id=discord_id,
            platform=Platform.TIKTOK,
            raw_handle="@clipper",
        )
        fake_verifier.tiktok.bios["clipper"] = f"clips {acc.verification_code}"
        await verify_account_bio(
            session,
            discord_id=discord_id,
            account_id=acc.id,
            verifier=fake_verifier.verifier,
        )


def _register_fake_video(fake_verifier, video_id: int, views: int = 100) -> str:
    url = f"https://www.tiktok.com/@clipper/video/{video_id}"
    fake_verifier.tiktok.videos[url] = VideoInfo(
        platform=Platform.TIKTOK,
        normalized_url=url,
        creator_handle="clipper",
        view_count=views,
    )
    return url


async def test_daily_limit_counts_rejected_submissions_and_resets_at_midnight_utc(
    db, fake_verifier
) -> None:
    user_id = 10001
    await _setup_verified_tiktok(db, fake_verifier, discord_id=user_id)

    async with db.session() as session:
        await create_campaign(
            session,
            name="Spring Promo",
            view_cap=1_000_000,
            announcement_channel_id=999,
        )

    day_one_morning = datetime(2026, 6, 15, 10, 0, tzinfo=timezone.utc)
    day_one_late = datetime(2026, 6, 15, 23, 55, tzinfo=timezone.utc)
    day_two_after_midnight = datetime(2026, 6, 16, 0, 0, 1, tzinfo=timezone.utc)

    # Submit 3 clips on Day 1.
    async with db.session() as session:
        r1 = await submit_video(
            session,
            discord_id=user_id,
            campaign_name="Spring Promo",
            raw_url=_register_fake_video(fake_verifier, 1),
            verifier=fake_verifier.verifier,
            now=day_one_morning,
        )
        r2 = await submit_video(
            session,
            discord_id=user_id,
            campaign_name="Spring Promo",
            raw_url=_register_fake_video(fake_verifier, 2),
            verifier=fake_verifier.verifier,
            now=day_one_morning,
        )
        await submit_video(
            session,
            discord_id=user_id,
            campaign_name="Spring Promo",
            raw_url=_register_fake_video(fake_verifier, 3),
            verifier=fake_verifier.verifier,
            now=day_one_morning,
        )

    # Admin rejects submission #1; slot MUST remain consumed until 00:00 UTC.
    async with db.session() as session:
        await reject_submission(
            session,
            r1.submission.id,
            reason="Clip is not eligible.",
        )

    assert r2.submission.id != r1.submission.id

    async with db.session() as session:
        with pytest.raises(DailyLimitExceededError) as exc_info:
            await submit_video(
                session,
                discord_id=user_id,
                campaign_name="Spring Promo",
                raw_url=_register_fake_video(fake_verifier, 4),
                verifier=fake_verifier.verifier,
                now=day_one_late,
            )

    assert exc_info.value.count == 3
    assert exc_info.value.reset_at == datetime(2026, 6, 16, 0, 0, tzinfo=timezone.utc)

    # After 00:00 UTC on Day 2, submissions reset and succeed.
    async with db.session() as session:
        r5 = await submit_video(
            session,
            discord_id=user_id,
            campaign_name="Spring Promo",
            raw_url=_register_fake_video(fake_verifier, 5),
            verifier=fake_verifier.verifier,
            now=day_two_after_midnight,
        )
    assert r5.submission.id > 0


async def test_daily_limit_is_scoped_per_campaign(db, fake_verifier) -> None:
    user_id = 10002
    await _setup_verified_tiktok(db, fake_verifier, discord_id=user_id)

    async with db.session() as session:
        await create_campaign(session, name="Camp A", view_cap=100_000, announcement_channel_id=1)
        await create_campaign(session, name="Camp B", view_cap=100_000, announcement_channel_id=1)

    now = datetime(2026, 6, 15, 12, 0, tzinfo=timezone.utc)

    async with db.session() as session:
        for vid in (10, 11, 12):
            await submit_video(
                session,
                discord_id=user_id,
                campaign_name="Camp A",
                raw_url=_register_fake_video(fake_verifier, vid),
                verifier=fake_verifier.verifier,
                now=now,
            )

        # Submitting to Camp B on the same UTC day still succeeds.
        res_b = await submit_video(
            session,
            discord_id=user_id,
            campaign_name="Camp B",
            raw_url=_register_fake_video(fake_verifier, 13),
            verifier=fake_verifier.verifier,
            now=now,
        )
    assert res_b.campaign.name == "Camp B"
