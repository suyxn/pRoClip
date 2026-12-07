"""Data models and domain enums for Supabase-backed bot records."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from enum import StrEnum


def utcnow() -> datetime:
    """Return the current timezone-aware UTC datetime."""
    return datetime.now(timezone.utc)


class Platform(StrEnum):
    """Supported short-form video platforms."""

    YOUTUBE = "YOUTUBE"
    TIKTOK = "TIKTOK"
    INSTAGRAM = "INSTAGRAM"


class CampaignStatus(StrEnum):
    """Lifecycle status of a clipping campaign."""

    OPEN = "OPEN"
    CLOSED = "CLOSED"


class SubmissionStatus(StrEnum):
    """Moderation status of a video submission."""

    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class VerificationStatus(StrEnum):
    """Bio verification workflow state persisted in Supabase."""

    PENDING = "pending"
    VERIFIED = "verified"
    FAILED = "failed"
    NEEDS_REVIEW = "needs_review"


@dataclass(slots=True)
class User:
    """Registered Discord user row."""

    discord_id: int
    whop_username: str | None = None
    whop_linked_at: datetime | None = None
    created_at: datetime | None = None
    social_verification_status: str = VerificationStatus.PENDING.value
    social_verification_attempts: int = 0
    last_social_verification_attempt_at: datetime | None = None
    social_verification_updated_at: datetime | None = None


@dataclass(slots=True)
class SocialAccount:
    """Creator social account and persisted bio-verification state."""

    id: int
    discord_id: int
    platform: str
    handle: str
    verification_code: str
    verification_status: str
    discord_username: str | None = None
    created_at: datetime | None = None
    verification_attempts: int = 0
    last_attempt_at: datetime | None = None
    status_updated_at: datetime | None = None
    verified_at: datetime | None = None

    @property
    def is_verified(self) -> bool:
        return self.verification_status == VerificationStatus.VERIFIED.value


@dataclass(slots=True)
class Campaign:
    """Clipping campaign with an automatic view-cap budget lock."""

    id: int
    name: str
    view_cap: int
    status: str
    announcement_channel_id: int
    created_at: datetime | None = None
    description: str = ""
    platform: str = "ANY"
    requirements: str = ""
    reward_details: str = ""
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    created_by: int | None = None
    cpm: float = 0.0
    platforms: tuple[str, ...] = ()
    platform_rates: dict[str, float] | None = None
    brief_url: str | None = None
    banner_image_url: str | None = None

    @property
    def is_accepting_submissions(self) -> bool:
        now = utcnow()
        return (
            self.status == CampaignStatus.OPEN.value
            and (self.starts_at is None or self.starts_at <= now)
            and (self.ends_at is None or self.ends_at > now)
        )


@dataclass(slots=True)
class Submission:
    """Clip submission tied to a campaign, user, and verified social account."""

    id: int
    campaign_id: int
    discord_id: int
    account_id: int
    normalized_url: str
    platform: str
    current_views: int
    status: str
    submitted_at: datetime
    reviewed_by: int | None = None
    reviewed_at: datetime | None = None
    rejection_reason: str | None = None
