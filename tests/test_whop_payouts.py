"""Unit tests for Whop account linking, /submit Whop gating, and /payouts export."""

from __future__ import annotations

import csv
import io
from datetime import datetime, timezone

import pytest

from models import Platform
from services.base import VideoInfo
from services.tracking import (
    WhopNotLinkedError,
    approve_submission,
    create_campaign,
    format_payouts_csv,
    get_campaign_payouts,
    get_user_whop,
    link_whop_username,
    normalize_whop_username,
    register_pending_account,
    reject_submission,
    submit_video,
    verify_account_bio,
)


async def _verify_tiktok(db, fake_verifier, discord_id: int, handle: str) -> None:
    async with db.session() as session:
        acc = await register_pending_account(
            session,
            discord_id=discord_id,
            platform=Platform.TIKTOK,
            raw_handle=handle,
        )
        fake_verifier.tiktok.bios[handle] = f"bio {acc.verification_code}"
        await verify_account_bio(
            session,
            discord_id=discord_id,
            account_id=acc.id,
            verifier=fake_verifier.verifier,
        )


def _tiktok_video(fake_verifier, handle: str, video_id: int, views: int) -> str:
    url = f"https://www.tiktok.com/@{handle}/video/{video_id}"
    fake_verifier.tiktok.videos[url] = VideoInfo(
        platform=Platform.TIKTOK,
        normalized_url=url,
        creator_handle=handle,
        view_count=views,
    )
    return url


async def test_linkwhop_normalization_and_update(db) -> None:
    assert normalize_whop_username("  @WhopCreator_99  ") == "whopcreator_99"
    with pytest.raises(ValueError):
        normalize_whop_username("   @  ")
    with pytest.raises(ValueError):
        normalize_whop_username("has space")

    t1 = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 7, 2, 12, 0, tzinfo=timezone.utc)

    async with db.session() as session:
        user = await link_whop_username(
            session,
            discord_id=40001,
            raw_username="  @FirstWhop  ",
            now=t1,
        )
    assert user.whop_username == "firstwhop"
    assert user.whop_linked_at is not None

    async with db.session() as session:
        updated = await link_whop_username(
            session,
            discord_id=40001,
            raw_username="NewWhopName",
            now=t2,
        )
        fetched = await get_user_whop(session, 40001)

    assert updated.whop_username == "newwhopname"
    assert fetched is not None
    assert fetched.whop_username == "newwhopname"


async def test_submit_requires_or_reminds_whop_based_on_config(db, fake_verifier) -> None:
    user_id = 40002
    await _verify_tiktok(db, fake_verifier, user_id, "clipper_a")

    async with db.session() as session:
        await create_campaign(session, name="Whop Gate", view_cap=100_000, announcement_channel_id=1)

    # Default require_whop=True blocks submission before linking
    async with db.session() as session:
        with pytest.raises(WhopNotLinkedError):
            await submit_video(
                session,
                discord_id=user_id,
                campaign_name="Whop Gate",
                raw_url=_tiktok_video(fake_verifier, "clipper_a", 101, 500),
                verifier=fake_verifier.verifier,
                require_whop=True,
            )

    # Configurable require_whop=False allows submission with reminder flag
    async with db.session() as session:
        res_unlinked = await submit_video(
            session,
            discord_id=user_id,
            campaign_name="Whop Gate",
            raw_url=_tiktok_video(fake_verifier, "clipper_a", 102, 750),
            verifier=fake_verifier.verifier,
            require_whop=False,
        )
    assert res_unlinked.whop_missing_reminder is True

    # After linking Whop, submission succeeds with require_whop=True and no reminder
    async with db.session() as session:
        await link_whop_username(session, discord_id=user_id, raw_username="@ClipperAWhop")
        res_linked = await submit_video(
            session,
            discord_id=user_id,
            campaign_name="Whop Gate",
            raw_url=_tiktok_video(fake_verifier, "clipper_a", 103, 1_200),
            verifier=fake_verifier.verifier,
            require_whop=True,
        )
    assert res_linked.whop_missing_reminder is False


async def test_payout_aggregation_flags_missing_whop_and_excludes_rejected(
    db, fake_verifier
) -> None:
    u_linked = 40010
    u_missing = 40011

    await _verify_tiktok(db, fake_verifier, u_linked, "creator_linked")
    await _verify_tiktok(db, fake_verifier, u_missing, "creator_missing")

    async with db.session() as session:
        await link_whop_username(session, discord_id=u_linked, raw_username="@paidcreator")
        await create_campaign(
            session,
            name="Payout Camp",
            view_cap=500_000,
            announcement_channel_id=1,
        )

    async with db.session() as session:
        linked_one = await submit_video(
            session,
            discord_id=u_linked,
            campaign_name="Payout Camp",
            raw_url=_tiktok_video(fake_verifier, "creator_linked", 201, 10_000),
            verifier=fake_verifier.verifier,
        )
        linked_two = await submit_video(
            session,
            discord_id=u_linked,
            campaign_name="Payout Camp",
            raw_url=_tiktok_video(fake_verifier, "creator_linked", 202, 5_500),
            verifier=fake_verifier.verifier,
        )
        rej = await submit_video(
            session,
            discord_id=u_linked,
            campaign_name="Payout Camp",
            raw_url=_tiktok_video(fake_verifier, "creator_linked", 203, 99_000),
            verifier=fake_verifier.verifier,
        )
        await reject_submission(
            session,
            rej.submission.id,
            reason="The clip does not meet the campaign requirements.",
        )

        # User without Whop submits under require_whop=False
        missing_whop = await submit_video(
            session,
            discord_id=u_missing,
            campaign_name="Payout Camp",
            raw_url=_tiktok_video(fake_verifier, "creator_missing", 301, 4_000),
            verifier=fake_verifier.verifier,
            require_whop=False,
        )

    await approve_submission(db, linked_one.submission.id, reviewer_id=90010)
    await approve_submission(db, linked_two.submission.id, reviewer_id=90010)
    await approve_submission(db, missing_whop.submission.id, reviewer_id=90010)

    async with db.session() as session:
        report = await get_campaign_payouts(session, "Payout Camp")

    assert report.total_approved_submissions == 3
    assert report.total_views == 19_500
    assert report.missing_whop_discord_ids == [u_missing]
    assert len(report.rows) == 2

    first, second = report.rows
    assert first.discord_id == u_linked
    assert first.whop_username == "paidcreator"
    assert first.approved_submissions == 2
    assert first.total_views == 15_500

    assert second.discord_id == u_missing
    assert second.whop_username is None
    assert second.approved_submissions == 1
    assert second.total_views == 4_000

    csv_text = format_payouts_csv(report.rows)
    parsed = list(csv.reader(io.StringIO(csv_text)))
    assert parsed[0] == [
        "discord_id",
        "whop_username",
        "platform",
        "handle",
        "approved_submissions",
        "total_views",
    ]
    assert parsed[1] == [str(u_linked), "paidcreator", "TIKTOK", "creator_linked", "2", "15500"]
    assert parsed[2] == [str(u_missing), "", "TIKTOK", "creator_missing", "1", "4000"]
