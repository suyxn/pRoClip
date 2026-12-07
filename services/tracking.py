"""Supabase-backed account verification, submissions, and campaign tracking."""

from __future__ import annotations

import asyncio
import csv
import io
import logging
import math
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from models import (
    Campaign,
    CampaignStatus,
    Platform,
    SocialAccount,
    Submission,
    SubmissionStatus,
    User,
    VerificationStatus,
    utcnow,
)
from services.base import (
    ProfileNotFoundError,
    ServiceError,
    VideoInfo,
    normalize_handle,
    normalize_youtube_handle,
)
from services.url_utils import normalize_video_url
from supabase_client import SupabaseClient, SupabaseQueryError

if TYPE_CHECKING:
    from services.verifier import PlatformVerifier

logger = logging.getLogger(__name__)

DAILY_SUBMISSION_LIMIT = 3


class TrackingError(Exception):
    """Base domain exception for clipping agency business rules."""


class AccountAlreadyClaimedError(TrackingError):
    """Raised when a social handle is already verified by another Discord user."""


class AccountAlreadyVerifiedError(TrackingError):
    """Raised when the user already has this social handle verified."""


class AccountOwnershipError(TrackingError):
    """Raised when a user clicks Verify Bio for another user's pending account."""


class AccountNotFoundError(TrackingError):
    """Raised when a referenced social account record does not exist."""


class VerificationCodeNotFoundError(TrackingError):
    """Raised when the 4-digit code is missing from the creator's public bio."""


class CampaignAlreadyExistsError(TrackingError):
    """Raised when creating a campaign whose name already exists."""


class CampaignNotFoundError(TrackingError):
    """Raised when a campaign cannot be found by name."""


class CampaignClosedError(TrackingError):
    """Raised when submitting to a closed campaign."""


class CampaignPlatformMismatchError(TrackingError):
    """Raised when a clip's platform is not allowed by its campaign."""


class DuplicateSubmissionError(TrackingError):
    """Raised when a normalized video URL has already been submitted."""


class AccountNotVerifiedError(TrackingError):
    """Raised when the video's creator handle is not a verified account of the submitter."""


class DailyLimitExceededError(TrackingError):
    """Raised when a user exceeds 3 submissions per campaign in the current UTC day."""

    def __init__(self, message: str, *, reset_at: datetime, count: int) -> None:
        super().__init__(message)
        self.reset_at = reset_at
        self.count = count


class SubmissionNotFoundError(TrackingError):
    """Raised when a submission ID does not exist."""


class SubmissionAlreadyRejectedError(TrackingError):
    """Raised when attempting to reject an already-rejected submission."""


class SubmissionAlreadyReviewedError(TrackingError):
    """Raised when attempting to review a submission that is no longer pending."""


class WhopNotLinkedError(TrackingError):
    """Raised when a creator attempts to submit without linking a Whop username."""


@dataclass(frozen=True, slots=True)
class BudgetEvaluation:
    """Result of evaluating a campaign's approved views against its cap."""

    campaign_id: int
    campaign_name: str
    announcement_channel_id: int
    view_cap: int
    total_views: int
    status: CampaignStatus
    closed_now: bool = False
    reopened_now: bool = False


@dataclass(frozen=True, slots=True)
class SubmissionResult:
    """Result of a successful clip submission."""

    submission: Submission
    campaign: Campaign
    account: SocialAccount
    video_info: VideoInfo
    budget: BudgetEvaluation
    whop_missing_reminder: bool = False


@dataclass(frozen=True, slots=True)
class PayoutRow:
    """Aggregated approved-view payout row per creator/account."""

    discord_id: int
    whop_username: str | None
    platform: str
    handle: str
    approved_submissions: int
    total_views: int


@dataclass(frozen=True, slots=True)
class CampaignPayoutReport:
    """Full campaign payout breakdown and missing-Whop flags."""

    campaign: Campaign
    rows: list[PayoutRow]
    missing_whop_discord_ids: list[int]
    total_approved_submissions: int
    total_views: int


@dataclass(frozen=True, slots=True)
class RejectionResult:
    """Result of an admin rejecting a clip submission."""

    submission: Submission
    campaign: Campaign
    budget: BudgetEvaluation


@dataclass(frozen=True, slots=True)
class ApprovalResult:
    """Result of approving a clip submission."""

    submission: Submission
    campaign: Campaign
    budget: BudgetEvaluation


@dataclass(frozen=True, slots=True)
class CampaignStats:
    """Aggregated campaign metrics for /campaign status."""

    campaign: Campaign
    approved_views: int
    approved_count: int
    rejected_count: int
    pending_count: int = 0


@dataclass(frozen=True, slots=True)
class CampaignUserStatus:
    """A creator's enrollment and submission summary for one campaign."""

    campaign: Campaign
    joined: bool
    verified_accounts: list[SocialAccount]
    pending_count: int
    approved_count: int
    rejected_count: int
    approved_views: int
    estimated_earnings: float
    rejection_reasons: list[str]


def _datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return None


def _user(row: dict[str, Any]) -> User:
    return User(
        discord_id=int(row["discord_id"]),
        whop_username=row.get("whop_username"),
        whop_linked_at=_datetime(row.get("whop_linked_at")),
        created_at=_datetime(row.get("created_at")),
        social_verification_status=str(
            row.get("social_verification_status", VerificationStatus.PENDING.value)
        ),
        social_verification_attempts=int(row.get("social_verification_attempts") or 0),
        last_social_verification_attempt_at=_datetime(
            row.get("last_social_verification_attempt_at")
        ),
        social_verification_updated_at=_datetime(row.get("social_verification_updated_at")),
    )


def _account(row: dict[str, Any]) -> SocialAccount:
    status = row.get("verification_status")
    if not status:
        status = (
            VerificationStatus.VERIFIED.value
            if row.get("is_verified")
            else VerificationStatus.PENDING.value
        )
    return SocialAccount(
        id=int(row["id"]),
        discord_id=int(row["discord_id"]),
        platform=str(row["platform"]),
        handle=str(row["handle"]),
        verification_code=str(row.get("verification_code") or ""),
        verification_status=str(status),
        discord_username=(
            str(row["discord_username"]) if row.get("discord_username") else None
        ),
        created_at=_datetime(row.get("created_at")),
        verification_attempts=int(row.get("verification_attempts") or 0),
        last_attempt_at=_datetime(row.get("last_attempt_at")),
        status_updated_at=_datetime(row.get("status_updated_at")),
        verified_at=_datetime(row.get("verified_at")),
    )


def _campaign(row: dict[str, Any]) -> Campaign:
    platform = str(row.get("platform") or "ANY").upper()
    raw_platforms = row.get("platforms")
    platforms = (
        tuple(str(value).upper() for value in raw_platforms if value)
        if isinstance(raw_platforms, (list, tuple))
        else ()
    )
    if not platforms:
        platforms = (platform,)
    raw_rates = row.get("platform_rates")
    platform_rates = (
        {str(key).upper(): float(value) for key, value in raw_rates.items()}
        if isinstance(raw_rates, dict)
        else {}
    )
    return Campaign(
        id=int(row["id"]),
        name=str(row["name"]),
        view_cap=int(row["view_cap"]),
        status=str(row["status"]),
        announcement_channel_id=int(row["announcement_channel_id"]),
        created_at=_datetime(row.get("created_at")),
        description=str(row.get("description") or ""),
        platform=platform,
        requirements=str(row.get("requirements") or ""),
        reward_details=str(row.get("reward_details") or ""),
        starts_at=_datetime(row.get("starts_at")),
        ends_at=_datetime(row.get("ends_at")),
        created_by=int(row["created_by"]) if row.get("created_by") is not None else None,
        cpm=float(row.get("cpm") or 0),
        platforms=platforms,
        platform_rates=platform_rates,
        brief_url=str(row["brief_url"]) if row.get("brief_url") else None,
        banner_image_url=(
            str(row["banner_image_url"]) if row.get("banner_image_url") else None
        ),
    )


def _submission(row: dict[str, Any]) -> Submission:
    submitted_at = _datetime(row.get("submitted_at"))
    if submitted_at is None:
        raise ValueError(f"Supabase submission row {row.get('id')} has no submitted_at timestamp")
    return Submission(
        id=int(row["id"]),
        campaign_id=int(row["campaign_id"]),
        discord_id=int(row["discord_id"]),
        account_id=int(row["account_id"]),
        normalized_url=str(row["normalized_url"]),
        platform=str(row["platform"]),
        current_views=int(row.get("current_views") or 0),
        status=str(row["status"]),
        submitted_at=submitted_at,
        reviewed_by=(
            int(row["reviewed_by"]) if row.get("reviewed_by") is not None else None
        ),
        reviewed_at=_datetime(row.get("reviewed_at")),
        rejection_reason=(
            str(row["rejection_reason"]) if row.get("rejection_reason") else None
        ),
    )


def _required_row(rows: list[dict[str, Any]], table: str) -> dict[str, Any]:
    if not rows:
        raise SupabaseQueryError(f"Supabase did not return the expected {table} row")
    return rows[0]


def generate_verification_code() -> str:
    """Generate a random 4-digit numeric verification code (1000-9999)."""
    return str(secrets.randbelow(9000) + 1000)


def utc_day_bounds(now: datetime | None = None) -> tuple[datetime, datetime]:
    """Return midnight UTC and the following midnight for the given timestamp."""
    current = (now or utcnow()).astimezone(timezone.utc)
    day_start = current.replace(hour=0, minute=0, second=0, microsecond=0)
    return day_start, day_start + timedelta(days=1)


async def ensure_user(db: SupabaseClient, discord_id: int) -> User:
    """Fetch or create a Supabase user row for a Discord user ID."""
    rows = await db.select("users", filters={"discord_id": discord_id}, limit=1)
    if rows:
        return _user(rows[0])
    return _user(
        await db.upsert(
            "users",
            {"discord_id": discord_id},
            on_conflict="discord_id",
        )
    )


def normalize_whop_username(raw_username: str) -> str:
    """Normalize a Whop username by trimming whitespace, stripping leading '@', and lowercasing."""
    cleaned = raw_username.strip().lstrip("@").strip().lower()
    if not cleaned:
        raise ValueError("Whop username cannot be empty.")
    if any(ch.isspace() for ch in cleaned):
        raise ValueError("Whop username cannot contain spaces.")
    return cleaned


async def link_whop_username(
    db: SupabaseClient,
    *,
    discord_id: int,
    raw_username: str,
    now: datetime | None = None,
) -> User:
    """Create or update a user's Supabase Whop username and timestamp."""
    await ensure_user(db, discord_id)
    values = {
        "whop_username": normalize_whop_username(raw_username),
        "whop_linked_at": (now or utcnow()).astimezone(timezone.utc).isoformat(),
    }
    rows = await db.update("users", values, filters={"discord_id": discord_id})
    return _user(_required_row(rows, "users"))


async def get_user_whop(db: SupabaseClient, discord_id: int) -> User | None:
    """Fetch a Supabase user row, including Whop linking details."""
    rows = await db.select("users", filters={"discord_id": discord_id}, limit=1)
    return _user(rows[0]) if rows else None


async def register_pending_account(
    db: SupabaseClient,
    *,
    discord_id: int,
    platform: Platform,
    raw_handle: str,
) -> SocialAccount:
    """Create or refresh a pending bio-verification row in Supabase."""
    await ensure_user(db, discord_id)
    handle = (
        normalize_youtube_handle(raw_handle)
        if platform is Platform.YOUTUBE
        else normalize_handle(raw_handle)
    )
    matching_handles = await db.select(
        "social_verifications",
        filters={"platform": platform.value, "handle": handle},
    )

    verified = [
        row for row in matching_handles
        if row.get("verification_status") == VerificationStatus.VERIFIED.value
        or (not row.get("verification_status") and row.get("is_verified"))
    ]
    if verified:
        if int(verified[0]["discord_id"]) == discord_id:
            raise AccountAlreadyVerifiedError(
                f"Your {platform.value} account `@{handle}` is already verified."
            )
        raise AccountAlreadyClaimedError(
            f"The {platform.value} account `@{handle}` is already verified by another user."
        )

    owned_rows = await db.select(
        "social_verifications",
        filters={"discord_id": discord_id, "platform": platform.value},
        order_by=("created_at", True),
    )
    pending = next(
        (row for row in owned_rows if row.get("verification_status") != "verified"),
        owned_rows[0] if owned_rows else None,
    )
    code = generate_verification_code()
    refresh_values = {
        "verification_code": code,
        "verification_status": VerificationStatus.PENDING.value,
        "is_verified": False,
        "verification_attempts": 0,
        "last_attempt_at": None,
        "status_updated_at": utcnow().isoformat(),
        "verified_at": None,
        "handle": handle,
    }
    if pending is not None:
        rows = await db.update(
            "social_verifications",
            refresh_values,
            filters={"id": int(pending["id"])},
        )
        row = _required_row(rows, "social_verifications")
        return await _set_verification_status(
            db,
            int(row["id"]),
            discord_id,
            VerificationStatus.PENDING,
        )

    try:
        row = await db.insert(
            "social_verifications",
            {
                "discord_id": discord_id,
                "platform": platform.value,
                "handle": handle,
                **refresh_values,
            },
        )
    except SupabaseQueryError as exc:
        if exc.code != "23505":
            raise
        concurrent_rows = await db.select(
            "social_verifications",
            filters={"discord_id": discord_id, "platform": platform.value},
            order_by=("created_at", True),
            limit=1,
        )
        if not concurrent_rows:
            raise
        updated_rows = await db.update(
            "social_verifications",
            refresh_values,
            filters={"id": int(concurrent_rows[0]["id"])},
        )
        row = _required_row(updated_rows, "social_verifications")
    return await _set_verification_status(
        db,
        int(row["id"]),
        discord_id,
        VerificationStatus.PENDING,
    )


async def _set_verification_status(
    db: SupabaseClient,
    account_id: int,
    discord_id: int,
    status: VerificationStatus,
) -> SocialAccount:
    rows = await db.rpc(
        "set_social_verification_status",
        {
            "p_account_id": account_id,
            "p_discord_id": discord_id,
            "p_status": status.value,
        },
    )
    return _account(_required_row(rows, "social_verifications"))


async def verify_account_bio(
    db: SupabaseClient,
    *,
    discord_id: int,
    account_id: int,
    verifier: PlatformVerifier,
) -> SocialAccount:
    """Verify a bio code and persist the resulting verification status."""
    rows = await db.select(
        "social_verifications",
        filters={"id": account_id},
        limit=1,
    )
    if not rows:
        raise AccountNotFoundError("That registration request could not be found.")
    account = _account(rows[0])
    if account.discord_id != discord_id:
        raise AccountOwnershipError("You can only verify your own social account registration.")
    if account.is_verified:
        return account

    claimed = await db.select(
        "social_verifications",
        filters={
            "platform": account.platform,
            "handle": account.handle,
            "verification_status": VerificationStatus.VERIFIED.value,
        },
    )
    if any(int(row["id"]) != account.id for row in claimed):
        raise AccountAlreadyClaimedError(
            f"The {account.platform} account `@{account.handle}` was already verified by another user."
        )

    attempt_rows = await db.rpc(
        "record_social_verification_attempt",
        {"p_account_id": account.id, "p_discord_id": discord_id},
    )
    if not attempt_rows:
        latest_rows = await db.select(
            "social_verifications",
            filters={"id": account.id, "discord_id": discord_id},
            limit=1,
        )
        if latest_rows and _account(latest_rows[0]).is_verified:
            return _account(latest_rows[0])
        raise AccountNotFoundError("That registration request is no longer available to verify.")
    account = _account(attempt_rows[0])

    try:
        profile = await verifier.fetch_profile_bio(account.platform, account.handle)
    except ProfileNotFoundError:
        await _set_verification_status(
            db, account.id, discord_id, VerificationStatus.FAILED
        )
        raise
    except ServiceError:
        await _set_verification_status(
            db, account.id, discord_id, VerificationStatus.NEEDS_REVIEW
        )
        raise
    except Exception:
        await _set_verification_status(
            db, account.id, discord_id, VerificationStatus.NEEDS_REVIEW
        )
        raise

    if account.verification_code not in (profile.bio or ""):
        await _set_verification_status(
            db, account.id, discord_id, VerificationStatus.FAILED
        )
        raise VerificationCodeNotFoundError(
            f"Could not find verification code `{account.verification_code}` in the bio of "
            f"`@{account.handle}` on {account.platform}. Please add it to your bio and try again."
        )

    try:
        return await _set_verification_status(
            db, account.id, discord_id, VerificationStatus.VERIFIED
        )
    except SupabaseQueryError as exc:
        if exc.code == "23505":
            raise AccountAlreadyClaimedError(
                f"The {account.platform} account `@{account.handle}` is already verified by another user."
            ) from exc
        raise


async def list_user_accounts(db: SupabaseClient, discord_id: int) -> list[SocialAccount]:
    """Return social verification rows for a Supabase user."""
    rows = await db.select(
        "social_verifications",
        filters={"discord_id": discord_id},
        order_by=("created_at", True),
    )
    accounts = [_account(row) for row in rows]
    return sorted(
        accounts,
        key=lambda account: (
            account.is_verified,
            account.created_at or datetime.min.replace(tzinfo=timezone.utc),
        ),
        reverse=True,
    )


async def list_campaigns(db: SupabaseClient) -> list[Campaign]:
    """Fetch campaigns from Supabase ordered by their display name."""
    rows = await db.select("campaigns", order_by=("name", False))
    return [_campaign(row) for row in rows]


async def get_campaign_by_name(db: SupabaseClient, name: str) -> Campaign | None:
    """Lookup a campaign case-insensitively by name."""
    cleaned = name.strip()
    if not cleaned:
        return None
    campaigns = await list_campaigns(db)
    return next((campaign for campaign in campaigns if campaign.name.casefold() == cleaned.casefold()), None)


async def create_campaign(
    db: SupabaseClient,
    *,
    name: str,
    view_cap: int,
    announcement_channel_id: int,
    description: str = "",
    platform: str = "ANY",
    platforms: str | list[str] | tuple[str, ...] | None = None,
    cpm: float | None = None,
    platform_rates: dict[str, float] | None = None,
    brief_url: str | None = None,
    banner_image_url: str | None = None,
    requirements: str = "",
    reward_details: str = "",
    starts_at: datetime | None = None,
    ends_at: datetime | None = None,
    created_by: int | None = None,
) -> Campaign:
    """Create a new OPEN campaign directly in Supabase."""
    cleaned = name.strip()
    if not cleaned:
        raise ValueError("Campaign name cannot be empty.")
    if len(cleaned) > 100:
        raise ValueError("Campaign name cannot exceed 100 characters.")
    if view_cap <= 0:
        raise ValueError("View cap must be greater than zero.")
    if announcement_channel_id <= 0:
        raise ValueError("Announcement channel ID must be positive.")
    normalized_platforms = normalize_campaign_platforms(
        platforms if platforms is not None else platform
    )
    normalized_platform = (
        normalized_platforms[0] if len(normalized_platforms) == 1 else "ANY"
    )
    normalized_cpm = _normalize_cpm(cpm) if cpm is not None else 0.0
    normalized_rates = _normalize_platform_rates(
        platform_rates or {}, normalized_platforms
    )
    normalized_brief_url = _normalize_http_url(brief_url, "Brief link", required=False)
    normalized_banner_image_url = _normalize_http_url(
        banner_image_url, "Banner image URL", required=False
    )
    normalized_description = _campaign_text(description, "Description")
    normalized_requirements = _campaign_text(requirements, "Requirements")
    normalized_reward_details = _campaign_text(reward_details, "Reward details")
    normalized_starts_at, normalized_ends_at = _campaign_schedule(starts_at, ends_at)

    existing = await get_campaign_by_name(db, cleaned)
    if existing is not None:
        raise CampaignAlreadyExistsError(f"Campaign `{existing.name}` already exists.")

    if created_by is not None:
        await ensure_user(db, created_by)

    try:
        row = await db.insert(
            "campaigns",
            {
                "name": cleaned,
                "view_cap": view_cap,
                "status": CampaignStatus.OPEN.value,
                "announcement_channel_id": announcement_channel_id,
                "description": normalized_description,
                "platform": normalized_platform,
                "platforms": list(normalized_platforms),
                "cpm": normalized_cpm,
                "platform_rates": normalized_rates,
                "brief_url": normalized_brief_url,
                "banner_image_url": normalized_banner_image_url,
                "requirements": normalized_requirements,
                "reward_details": normalized_reward_details,
                "starts_at": normalized_starts_at.isoformat() if normalized_starts_at else None,
                "ends_at": normalized_ends_at.isoformat() if normalized_ends_at else None,
                "created_by": created_by,
            },
        )
    except SupabaseQueryError as exc:
        if exc.code == "23505":
            raise CampaignAlreadyExistsError(f"Campaign `{cleaned}` already exists.") from exc
        raise
    return _campaign(row)


def normalize_campaign_platforms(
    platforms: str | list[str] | tuple[str, ...],
) -> tuple[str, ...]:
    """Normalize one or more campaign platforms to the database's uppercase values."""
    values = platforms.split(",") if isinstance(platforms, str) else platforms
    normalized_values = tuple(
        dict.fromkeys(str(value).strip().upper() for value in values if str(value).strip())
    )
    allowed = {"ANY", *(member.value for member in Platform)}
    if not normalized_values:
        raise ValueError("Select at least one campaign platform.")
    if any(value not in allowed for value in normalized_values):
        raise ValueError("Platform must be ANY, YOUTUBE, TIKTOK, or INSTAGRAM.")
    if "ANY" in normalized_values and len(normalized_values) > 1:
        raise ValueError("ANY cannot be combined with specific platforms.")
    return normalized_values


def _normalize_cpm(value: float) -> float:
    try:
        normalized = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("CPM must be a positive number.") from exc
    if not math.isfinite(normalized) or normalized <= 0:
        raise ValueError("CPM must be a positive finite number.")
    return normalized


def _normalize_platform_rates(
    rates: dict[str, float],
    platforms: tuple[str, ...],
) -> dict[str, float]:
    normalized: dict[str, float] = {}
    for platform, rate in rates.items():
        key = platform.strip().upper()
        if key not in platforms or key == "ANY":
            raise ValueError("Per-platform CPM rates must match a selected specific platform.")
        normalized[key] = _normalize_cpm(rate)
    return normalized


def _normalize_http_url(
    value: str | None,
    label: str,
    *,
    required: bool,
) -> str | None:
    cleaned = (value or "").strip()
    if not cleaned:
        if required:
            raise ValueError(f"{label} is required.")
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError(f"{label} must be a valid http(s) URL.")
    return cleaned


def _campaign_text(value: str, label: str) -> str:
    cleaned = value.strip()
    if len(cleaned) > 4000:
        raise ValueError(f"{label} cannot exceed 4000 characters.")
    return cleaned


def _campaign_schedule(
    starts_at: datetime | None,
    ends_at: datetime | None,
) -> tuple[datetime | None, datetime | None]:
    for label, value in (("Start", starts_at), ("End", ends_at)):
        if value is not None and value.tzinfo is None:
            raise ValueError(f"{label} time must include a timezone.")
    normalized_start = starts_at.astimezone(timezone.utc) if starts_at else None
    normalized_end = ends_at.astimezone(timezone.utc) if ends_at else None
    if normalized_start and normalized_end and normalized_end <= normalized_start:
        raise ValueError("Campaign end time must be after its start time.")
    return normalized_start, normalized_end


async def set_campaign_status(
    db: SupabaseClient,
    *,
    name: str,
    status: CampaignStatus,
) -> Campaign:
    """Manually set a Supabase campaign's status to OPEN or CLOSED."""
    campaign = await get_campaign_by_name(db, name)
    if campaign is None:
        raise CampaignNotFoundError(f"Campaign `{name}` was not found.")
    rows = await db.update(
        "campaigns",
        {"status": status.value},
        filters={"id": campaign.id},
    )
    return _campaign(_required_row(rows, "campaigns"))


async def get_campaign_by_id(db: SupabaseClient, campaign_id: int) -> Campaign | None:
    """Fetch one campaign by its Supabase primary key."""
    rows = await db.select("campaigns", filters={"id": campaign_id}, limit=1)
    return _campaign(rows[0]) if rows else None


async def join_campaign(
    db: SupabaseClient,
    *,
    campaign_id: int,
    discord_id: int,
) -> Campaign:
    """Enroll a Discord user in an open campaign, safely reactivating prior membership."""
    campaign = await get_campaign_by_id(db, campaign_id)
    if campaign is None:
        raise CampaignNotFoundError(f"Campaign ID {campaign_id} was not found.")
    if not campaign.is_accepting_submissions:
        raise CampaignClosedError(f"Campaign `{campaign.name}` is not currently open.")
    await ensure_user(db, discord_id)
    await db.upsert(
        "campaign_members",
        {
            "campaign_id": campaign.id,
            "discord_id": discord_id,
            "status": "JOINED",
            "joined_at": utcnow().isoformat(),
        },
        on_conflict="campaign_id,discord_id",
    )
    return campaign


async def get_campaign_user_status(
    db: SupabaseClient,
    *,
    campaign_id: int,
    discord_id: int,
) -> CampaignUserStatus:
    """Summarize campaign membership, linked accounts, approved views, and estimated pay."""
    campaign = await get_campaign_by_id(db, campaign_id)
    if campaign is None:
        raise CampaignNotFoundError(f"Campaign ID {campaign_id} was not found.")

    memberships = await db.select(
        "campaign_members",
        filters={
            "campaign_id": campaign.id,
            "discord_id": discord_id,
            "status": "JOINED",
        },
        limit=1,
    )
    submissions = await db.select(
        "submissions",
        filters={"campaign_id": campaign.id, "discord_id": discord_id},
    )
    approved = [
        row for row in submissions if row.get("status") == SubmissionStatus.APPROVED.value
    ]
    estimated_earnings = sum(
        int(row.get("current_views") or 0)
        * (campaign.platform_rates or {}).get(
            str(row.get("platform") or "").upper(), campaign.cpm
        )
        / 1000
        for row in approved
    )

    return CampaignUserStatus(
        campaign=campaign,
        joined=bool(memberships),
        verified_accounts=[
            account
            for account in await list_user_accounts(db, discord_id)
            if account.is_verified
        ],
        pending_count=sum(
            row.get("status") == SubmissionStatus.PENDING.value for row in submissions
        ),
        approved_count=len(approved),
        rejected_count=sum(
            row.get("status") == SubmissionStatus.REJECTED.value for row in submissions
        ),
        approved_views=sum(int(row.get("current_views") or 0) for row in approved),
        estimated_earnings=round(estimated_earnings, 2),
        rejection_reasons=[
            str(row["rejection_reason"])
            for row in submissions
            if row.get("status") == SubmissionStatus.REJECTED.value
            and row.get("rejection_reason")
        ],
    )


async def update_campaign_details(
    db: SupabaseClient,
    *,
    campaign_id: int,
    description: str,
    platform: str,
    requirements: str,
    reward_details: str,
    starts_at: datetime | None,
    ends_at: datetime | None,
) -> Campaign:
    """Update editable campaign details in Supabase."""
    starts_at, ends_at = _campaign_schedule(starts_at, ends_at)
    normalized_platforms = normalize_campaign_platforms(platform)
    normalized_platform = (
        normalized_platforms[0] if len(normalized_platforms) == 1 else "ANY"
    )
    rows = await db.update(
        "campaigns",
        {
            "description": _campaign_text(description, "Description"),
            "platform": normalized_platform,
            "platforms": list(normalized_platforms),
            "requirements": _campaign_text(requirements, "Requirements"),
            "reward_details": _campaign_text(reward_details, "Reward details"),
            "starts_at": starts_at.isoformat() if starts_at else None,
            "ends_at": ends_at.isoformat() if ends_at else None,
        },
        filters={"id": campaign_id},
    )
    if not rows:
        raise CampaignNotFoundError(f"Campaign ID {campaign_id} was not found.")
    return _campaign(rows[0])


async def calculate_campaign_approved_views(db: SupabaseClient, campaign_id: int) -> int:
    """Sum current_views across APPROVED Supabase submissions for a campaign."""
    rows = await db.select(
        "submissions",
        filters={
            "campaign_id": campaign_id,
            "status": SubmissionStatus.APPROVED.value,
        },
    )
    return sum(int(row.get("current_views") or 0) for row in rows)


async def get_campaign_stats(db: SupabaseClient, name: str) -> CampaignStats:
    """Return current approved views and submission counts for a campaign."""
    campaign = await get_campaign_by_name(db, name)
    if campaign is None:
        raise CampaignNotFoundError(f"Campaign `{name}` was not found.")
    submissions = await db.select("submissions", filters={"campaign_id": campaign.id})
    approved = [
        row for row in submissions if row.get("status") == SubmissionStatus.APPROVED.value
    ]
    rejected = [
        row for row in submissions if row.get("status") == SubmissionStatus.REJECTED.value
    ]
    pending = [
        row for row in submissions if row.get("status") == SubmissionStatus.PENDING.value
    ]
    return CampaignStats(
        campaign=campaign,
        approved_views=sum(int(row.get("current_views") or 0) for row in approved),
        approved_count=len(approved),
        rejected_count=len(rejected),
        pending_count=len(pending),
    )


async def close_if_cap_reached(db: SupabaseClient, campaign_id: int) -> BudgetEvaluation:
    """Close an OPEN campaign if approved Supabase views reached its cap."""
    rows = await db.select("campaigns", filters={"id": campaign_id}, limit=1)
    if not rows:
        raise CampaignNotFoundError(f"Campaign ID {campaign_id} was not found.")
    campaign = _campaign(rows[0])
    total_views = await calculate_campaign_approved_views(db, campaign.id)
    closed_now = campaign.status == CampaignStatus.OPEN.value and total_views >= campaign.view_cap
    if closed_now:
        updated = await db.update(
            "campaigns",
            {"status": CampaignStatus.CLOSED.value},
            filters={"id": campaign.id},
        )
        campaign = _campaign(_required_row(updated, "campaigns"))
    return BudgetEvaluation(
        campaign_id=campaign.id,
        campaign_name=campaign.name,
        announcement_channel_id=campaign.announcement_channel_id,
        view_cap=campaign.view_cap,
        total_views=total_views,
        status=CampaignStatus(campaign.status),
        closed_now=closed_now,
        reopened_now=False,
    )


async def count_daily_submissions(
    db: SupabaseClient,
    *,
    discord_id: int,
    campaign_id: int,
    now: datetime | None = None,
) -> int:
    """Count all submissions by a user and campaign since midnight UTC today."""
    day_start, _ = utc_day_bounds(now)
    rows = await db.select(
        "submissions",
        filters={"discord_id": discord_id, "campaign_id": campaign_id},
        gte={"submitted_at": day_start},
    )
    return len(rows)


async def submit_video(
    db: SupabaseClient,
    *,
    discord_id: int,
    campaign_name: str,
    raw_url: str,
    verifier: PlatformVerifier,
    now: datetime | None = None,
    require_whop: bool = True,
) -> SubmissionResult:
    """Validate a clip and persist its submission and campaign state in Supabase."""
    user = await ensure_user(db, discord_id)
    whop_missing = not bool(user.whop_username)
    if whop_missing and require_whop:
        raise WhopNotLinkedError(
            "You must link your Whop account before submitting clips. "
            "Run `/linkwhop <username>` first."
        )

    campaign = await get_campaign_by_name(db, campaign_name)
    if campaign is None:
        raise CampaignNotFoundError(f"Campaign `{campaign_name}` was not found.")
    if campaign.status != CampaignStatus.OPEN.value:
        raise CampaignClosedError(
            f"Campaign `{campaign.name}` is currently **CLOSED** and not accepting submissions."
        )
    submission_time = (now or utcnow()).astimezone(timezone.utc)
    if campaign.starts_at and submission_time < campaign.starts_at:
        raise CampaignClosedError(
            f"Campaign `{campaign.name}` starts at "
            f"<t:{int(campaign.starts_at.timestamp())}:F> and is not accepting submissions yet."
        )
    if campaign.ends_at and submission_time >= campaign.ends_at:
        raise CampaignClosedError(
            f"Campaign `{campaign.name}` ended at "
            f"<t:{int(campaign.ends_at.timestamp())}:F> and is no longer accepting submissions."
        )

    platform, normalized_url = await normalize_video_url(raw_url)
    allowed_platforms = campaign.platforms or (campaign.platform,)
    if "ANY" not in allowed_platforms and platform.value not in allowed_platforms:
        raise CampaignPlatformMismatchError(
            f"Campaign `{campaign.name}` only accepts {', '.join(allowed_platforms)} submissions."
        )
    duplicate = await db.select(
        "submissions",
        filters={"normalized_url": normalized_url},
        limit=1,
    )
    if duplicate:
        raise DuplicateSubmissionError(
            f"This video (`{normalized_url}`) has already been submitted."
        )

    video_info = await verifier.fetch_video_info(platform, normalized_url)
    creator_handle = (
        normalize_youtube_handle(video_info.creator_handle)
        if platform is Platform.YOUTUBE
        else normalize_handle(video_info.creator_handle)
    )
    verified_rows = await db.select(
        "social_verifications",
        filters={
            "discord_id": discord_id,
            "platform": platform.value,
            "handle": creator_handle,
            "verification_status": VerificationStatus.VERIFIED.value,
        },
        limit=1,
    )
    if not verified_rows:
        raise AccountNotVerifiedError(
            f"This {platform.value} clip belongs to `@{creator_handle}`, which is not a verified "
            f"account linked to your Discord user. Run `/register` first and verify your bio."
        )

    submitted_at = (now or utcnow()).astimezone(timezone.utc)
    _, next_reset = utc_day_bounds(submitted_at)
    daily_count = await count_daily_submissions(
        db,
        discord_id=discord_id,
        campaign_id=campaign.id,
        now=submitted_at,
    )
    if daily_count >= DAILY_SUBMISSION_LIMIT:
        raise DailyLimitExceededError(
            f"Daily limit reached ({daily_count}/{DAILY_SUBMISSION_LIMIT} submissions for "
            f"`{campaign.name}`, including rejected clips). Your limit resets at **00:00 UTC**.",
            reset_at=next_reset,
            count=daily_count,
        )

    try:
        submission_row = await db.insert(
            "submissions",
            {
                "campaign_id": campaign.id,
                "discord_id": discord_id,
                "account_id": int(verified_rows[0]["id"]),
                "normalized_url": normalized_url,
                "platform": platform.value,
                "current_views": max(0, int(video_info.view_count)),
                "status": SubmissionStatus.PENDING.value,
                "submitted_at": submitted_at.isoformat(),
            },
        )
    except SupabaseQueryError as exc:
        if exc.code == "23505":
            raise DuplicateSubmissionError(
                f"This video (`{normalized_url}`) has already been submitted."
            ) from exc
        raise

    budget = await close_if_cap_reached(db, campaign.id)
    return SubmissionResult(
        submission=_submission(submission_row),
        campaign=campaign,
        account=_account(verified_rows[0]),
        video_info=video_info,
        budget=budget,
        whop_missing_reminder=whop_missing,
    )


async def get_campaign_payouts(
    db: SupabaseClient,
    campaign_name: str,
) -> CampaignPayoutReport:
    """Aggregate APPROVED Supabase submissions per creator/account."""
    campaign = await get_campaign_by_name(db, campaign_name)
    if campaign is None:
        raise CampaignNotFoundError(f"Campaign `{campaign_name}` was not found.")

    submission_rows = await db.select(
        "submissions",
        filters={
            "campaign_id": campaign.id,
            "status": SubmissionStatus.APPROVED.value,
        },
    )
    user_ids = sorted({int(row["discord_id"]) for row in submission_rows})
    account_ids = sorted({int(row["account_id"]) for row in submission_rows})
    user_rows = (
        await db.select("users", in_filters={"discord_id": user_ids}) if user_ids else []
    )
    account_rows = (
        await db.select("social_verifications", in_filters={"id": account_ids})
        if account_ids
        else []
    )
    users = {int(row["discord_id"]): row for row in user_rows}
    accounts = {int(row["id"]): row for row in account_rows}

    grouped: dict[tuple[int, str, str], list[dict[str, Any]]] = {}
    for row in submission_rows:
        account = accounts.get(int(row["account_id"]))
        if account is None:
            logger.error(
                "Supabase submission %s refers to missing social verification %s",
                row.get("id"),
                row.get("account_id"),
            )
            continue
        key = (int(row["discord_id"]), str(row["platform"]), str(account["handle"]))
        grouped.setdefault(key, []).append(row)

    payout_rows = [
        PayoutRow(
            discord_id=discord_id,
            whop_username=users.get(discord_id, {}).get("whop_username"),
            platform=platform,
            handle=handle,
            approved_submissions=len(submissions),
            total_views=sum(int(row.get("current_views") or 0) for row in submissions),
        )
        for (discord_id, platform, handle), submissions in grouped.items()
    ]
    payout_rows.sort(key=lambda row: row.total_views, reverse=True)

    missing_ids = sorted({row.discord_id for row in payout_rows if not row.whop_username})
    return CampaignPayoutReport(
        campaign=campaign,
        rows=payout_rows,
        missing_whop_discord_ids=missing_ids,
        total_approved_submissions=sum(row.approved_submissions for row in payout_rows),
        total_views=sum(row.total_views for row in payout_rows),
    )


def format_payouts_csv(rows: list[PayoutRow]) -> str:
    """Format payout aggregation rows as CSV for Whop payout processing."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "discord_id",
            "whop_username",
            "platform",
            "handle",
            "approved_submissions",
            "total_views",
        ]
    )
    for row in rows:
        writer.writerow(
            [
                row.discord_id,
                row.whop_username or "",
                row.platform,
                row.handle,
                row.approved_submissions,
                row.total_views,
            ]
        )
    return buffer.getvalue()


async def approve_submission(
    db: SupabaseClient,
    submission_id: int,
    *,
    reviewer_id: int,
) -> ApprovalResult:
    """Approve a pending submission and close its campaign if the view cap is reached."""
    rows = await db.select("submissions", filters={"id": submission_id}, limit=1)
    if not rows:
        raise SubmissionNotFoundError(f"Submission #{submission_id} was not found.")
    current_status = rows[0].get("status")
    if current_status != SubmissionStatus.PENDING.value:
        raise SubmissionAlreadyReviewedError(
            f"Submission #{submission_id} is no longer pending review."
        )
    await ensure_user(db, reviewer_id)
    updated_submission = await db.update(
        "submissions",
        {
            "status": SubmissionStatus.APPROVED.value,
            "reviewed_by": reviewer_id,
            "reviewed_at": utcnow().isoformat(),
            "rejection_reason": None,
        },
        filters={"id": submission_id, "status": SubmissionStatus.PENDING.value},
    )
    if not updated_submission:
        raise SubmissionAlreadyReviewedError(
            f"Submission #{submission_id} is no longer pending review."
        )
    submission = _submission(_required_row(updated_submission, "submissions"))
    budget = await close_if_cap_reached(db, submission.campaign_id)
    campaign = await get_campaign_by_id(db, submission.campaign_id)
    if campaign is None:
        raise CampaignNotFoundError(f"Campaign ID {submission.campaign_id} was not found.")
    return ApprovalResult(submission=submission, campaign=campaign, budget=budget)


async def reject_submission(
    db: SupabaseClient,
    submission_id: int,
    *,
    reason: str,
    reviewer_id: int | None = None,
) -> RejectionResult:
    """Reject a pending Supabase submission with a required reason."""
    cleaned_reason = reason.strip()
    if not cleaned_reason:
        raise ValueError("A rejection reason is required.")

    rows = await db.select("submissions", filters={"id": submission_id}, limit=1)
    if not rows:
        raise SubmissionNotFoundError(f"Submission #{submission_id} was not found.")
    if rows[0].get("status") == SubmissionStatus.REJECTED.value:
        raise SubmissionAlreadyRejectedError(f"Submission #{submission_id} is already rejected.")
    current_status = rows[0].get("status")
    if current_status not in {
        SubmissionStatus.PENDING.value,
        SubmissionStatus.APPROVED.value,
    }:
        raise SubmissionAlreadyReviewedError(
            f"Submission #{submission_id} is no longer pending review."
        )
    if reviewer_id is not None:
        await ensure_user(db, reviewer_id)
    review_values: dict[str, object] = {
        "status": SubmissionStatus.REJECTED.value,
        "rejection_reason": cleaned_reason,
        "reviewed_at": utcnow().isoformat(),
    }
    if reviewer_id is not None:
        review_values["reviewed_by"] = reviewer_id
    updated_submission = await db.update(
        "submissions",
        review_values,
        filters={"id": submission_id, "status": current_status},
    )
    if not updated_submission:
        raise SubmissionAlreadyReviewedError(
            f"Submission #{submission_id} is no longer pending review."
        )
    submission = _submission(_required_row(updated_submission, "submissions"))

    campaign_rows = await db.select(
        "campaigns",
        filters={"id": submission.campaign_id},
        limit=1,
    )
    if not campaign_rows:
        raise CampaignNotFoundError(f"Campaign ID {submission.campaign_id} was not found.")
    campaign = _campaign(campaign_rows[0])

    total_views = await calculate_campaign_approved_views(db, campaign.id)
    reopened_now = campaign.status == CampaignStatus.CLOSED.value and total_views < campaign.view_cap
    if reopened_now:
        updated_campaign = await db.update(
            "campaigns",
            {"status": CampaignStatus.OPEN.value},
            filters={"id": campaign.id},
        )
        campaign = _campaign(_required_row(updated_campaign, "campaigns"))

    budget = BudgetEvaluation(
        campaign_id=campaign.id,
        campaign_name=campaign.name,
        announcement_channel_id=campaign.announcement_channel_id,
        view_cap=campaign.view_cap,
        total_views=total_views,
        status=CampaignStatus(campaign.status),
        reopened_now=reopened_now,
    )
    return RejectionResult(submission=submission, campaign=campaign, budget=budget)


async def refresh_open_campaigns(
    db: SupabaseClient,
    verifier: PlatformVerifier,
    *,
    concurrency: int = 5,
) -> list[BudgetEvaluation]:
    """Refresh approved clip views from platforms and persist them to Supabase."""
    campaign_rows = await db.select(
        "campaigns",
        filters={"status": CampaignStatus.OPEN.value},
    )
    open_campaigns = [_campaign(row) for row in campaign_rows]
    semaphore = asyncio.Semaphore(concurrency)
    evaluations: list[BudgetEvaluation] = []

    async def _fetch_one(row: dict[str, Any]) -> tuple[int, int | None]:
        submission = _submission(row)
        async with semaphore:
            try:
                info = await verifier.fetch_video_info(
                    submission.platform,
                    submission.normalized_url,
                )
                return submission.id, max(0, int(info.view_count))
            except ServiceError as exc:
                logger.warning(
                    "View refresh failed for submission #%d (%s): %s",
                    submission.id,
                    submission.normalized_url,
                    exc,
                )
                return submission.id, None
            except Exception:
                logger.exception(
                    "Unexpected error refreshing submission #%d (%s)",
                    submission.id,
                    submission.normalized_url,
                )
                return submission.id, None

    for campaign in open_campaigns:
        try:
            submissions = await db.select(
                "submissions",
                filters={
                    "campaign_id": campaign.id,
                    "status": SubmissionStatus.APPROVED.value,
                },
            )
            updates = await asyncio.gather(*[_fetch_one(row) for row in submissions])
            for submission_id, current_views in updates:
                if current_views is not None:
                    await db.update(
                        "submissions",
                        {"current_views": current_views},
                        filters={"id": submission_id},
                    )
            evaluations.append(await close_if_cap_reached(db, campaign.id))
        except Exception:
            logger.exception("Failed refreshing Supabase campaign %s", campaign.name)

    return evaluations
