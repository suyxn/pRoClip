"""Unit tests for 4-digit bio verification and verified-handle uniqueness constraints."""

from __future__ import annotations

import pytest

from models import Platform
from services.base import ProfileBioUnavailableError, ServiceError, VideoInfo
from services.tracking import (
    AccountAlreadyClaimedError,
    AccountNotVerifiedError,
    VerificationCodeNotFoundError,
    create_campaign,
    register_pending_account,
    submit_video,
    verify_account_bio,
)


async def test_bio_verification_and_verified_uniqueness(db, fake_verifier) -> None:
    # User 1 registers @CreatorX as pending
    async with db.session() as session:
        pending_u1 = await register_pending_account(
            session,
            discord_id=30001,
            platform=Platform.INSTAGRAM,
            raw_handle="@CreatorX",
        )
    assert pending_u1.handle == "creatorx"
    assert len(pending_u1.verification_code) == 4
    assert pending_u1.verification_code.isdigit()

    # Bio missing code -> verification fails
    fake_verifier.instagram.bios["creatorx"] = "Just a normal bio without code"
    async with db.session() as session:
        with pytest.raises(VerificationCodeNotFoundError):
            await verify_account_bio(
                session,
                discord_id=30001,
                account_id=pending_u1.id,
                verifier=fake_verifier.verifier,
            )
    assert db.tables["social_verifications"][0]["verification_status"] == "failed"
    assert db.tables["social_verifications"][0]["verification_attempts"] == 1
    assert db.tables["social_verifications"][0]["last_attempt_at"] is not None
    assert db.tables["users"][0]["social_verification_status"] == "failed"
    assert db.tables["users"][0]["social_verification_attempts"] == 1

    # Another user (User 2) can still register while User 1 is unverified
    async with db.session() as session:
        pending_u2 = await register_pending_account(
            session,
            discord_id=30002,
            platform=Platform.INSTAGRAM,
            raw_handle="creatorx",
        )

    # User 1 puts code in bio and verifies
    fake_verifier.instagram.bios["creatorx"] = f"Official clips | {pending_u1.verification_code}"
    async with db.session() as session:
        verified_u1 = await verify_account_bio(
            session,
            discord_id=30001,
            account_id=pending_u1.id,
            verifier=fake_verifier.verifier,
        )
    assert verified_u1.is_verified is True
    assert verified_u1.verification_status == "verified"
    assert verified_u1.verification_attempts == 2
    assert verified_u1.verified_at is not None
    assert db.tables["users"][0]["social_verification_status"] == "verified"
    assert db.tables["users"][0]["social_verification_attempts"] == 2

    # Now User 2 cannot verify or re-register the same verified handle
    fake_verifier.instagram.bios["creatorx"] = f"{pending_u2.verification_code}"
    async with db.session() as session:
        with pytest.raises(AccountAlreadyClaimedError):
            await verify_account_bio(
                session,
                discord_id=30002,
                account_id=pending_u2.id,
                verifier=fake_verifier.verifier,
            )

    async with db.session() as session:
        with pytest.raises(AccountAlreadyClaimedError):
            await register_pending_account(
                session,
                discord_id=30002,
                platform=Platform.INSTAGRAM,
                raw_handle="@CreatorX",
            )


async def test_temporary_profile_lookup_failure_sets_needs_review(db, fake_verifier, monkeypatch) -> None:
    async with db.session() as session:
        account = await register_pending_account(
            session,
            discord_id=30003,
            platform=Platform.INSTAGRAM,
            raw_handle="review_creator",
        )

    async def fail_lookup(_handle: str):
        raise ServiceError(f"temporary platform failure for @{_handle}")

    monkeypatch.setattr(fake_verifier.instagram, "fetch_profile_bio", fail_lookup)
    async with db.session() as session:
        with pytest.raises(ServiceError):
            await verify_account_bio(
                session,
                discord_id=30003,
                account_id=account.id,
                verifier=fake_verifier.verifier,
            )

    assert db.tables["social_verifications"][0]["verification_status"] == "needs_review"
    assert db.tables["users"][0]["social_verification_status"] == "needs_review"
    assert db.tables["users"][0]["social_verification_attempts"] == 1


async def test_relinking_same_platform_resets_existing_verification_row(db, fake_verifier) -> None:
    account = await register_pending_account(
        db,
        discord_id=30005,
        platform=Platform.TIKTOK,
        raw_handle="old_creator",
    )
    fake_verifier.tiktok.bios["old_creator"] = "bio without the code"
    with pytest.raises(VerificationCodeNotFoundError):
        await verify_account_bio(
            db,
            discord_id=30005,
            account_id=account.id,
            verifier=fake_verifier.verifier,
        )

    updated = await register_pending_account(
        db,
        discord_id=30005,
        platform=Platform.TIKTOK,
        raw_handle="@NewCreator",
    )

    assert updated.id == account.id
    assert updated.handle == "newcreator"
    assert updated.verification_status == "pending"
    assert len(updated.verification_code) == 4
    saved = db.tables["social_verifications"][0]
    assert len(db.tables["social_verifications"]) == 1
    assert saved["handle"] == "newcreator"
    assert saved["verification_code"] == updated.verification_code
    assert saved["verification_attempts"] == 0
    assert saved["last_attempt_at"] is None


async def test_hidden_profile_data_needs_review_and_counts_attempt(db) -> None:
    class HiddenProfileVerifier:
        async def fetch_profile_bio(self, _platform: str, _handle: str):
            raise ProfileBioUnavailableError(
                f"public bio is unavailable for {_platform} @{_handle}"
            )

    account = await register_pending_account(
        db,
        discord_id=30004,
        platform=Platform.TIKTOK,
        raw_handle="@private_creator",
    )

    with pytest.raises(ProfileBioUnavailableError):
        await verify_account_bio(
            db,
            discord_id=30004,
            account_id=account.id,
            verifier=HiddenProfileVerifier(),
        )

    saved = db.tables["social_verifications"][0]
    user = db.tables["users"][0]
    assert saved["verification_status"] == "needs_review"
    assert saved["verification_attempts"] == 1
    assert user["social_verification_status"] == "needs_review"
    assert user["social_verification_attempts"] == 1


async def test_submission_requires_verified_matching_account(db, fake_verifier) -> None:
    async with db.session() as session:
        await create_campaign(session, name="IG Camp", view_cap=50_000, announcement_channel_id=1)

    reel_url = "https://www.instagram.com/reel/AbCdEf123"
    fake_verifier.instagram.videos[reel_url] = VideoInfo(
        platform=Platform.INSTAGRAM,
        normalized_url=reel_url,
        creator_handle="someone_else",
        view_count=900,
    )

    async with db.session() as session:
        with pytest.raises(AccountNotVerifiedError):
            await submit_video(
                session,
                discord_id=30099,
                campaign_name="IG Camp",
                raw_url=f"{reel_url}/?igsh=tracking123",
                verifier=fake_verifier.verifier,
                require_whop=False,
            )
