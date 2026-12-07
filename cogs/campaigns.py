"""Admin campaign management commands and 30-minute APScheduler view tracker."""

from __future__ import annotations

import logging
import math
import re
from typing import TYPE_CHECKING
from datetime import datetime, timezone

import discord
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger
from discord import app_commands
from discord.ext import commands

from cogs.submissions import (
    SubmissionsCog,
    SubmitClipModal,
    has_admin_role,
    send_budget_announcement,
)
from models import Campaign, CampaignStatus
from services.tracking import (
    CampaignAlreadyExistsError,
    CampaignClosedError,
    CampaignNotFoundError,
    create_campaign,
    get_campaign_by_id,
    get_campaign_by_name,
    get_campaign_stats,
    get_campaign_user_status,
    join_campaign,
    list_campaigns,
    normalize_campaign_platforms,
    refresh_open_campaigns,
    set_campaign_status,
    update_campaign_details,
)

if TYPE_CHECKING:
    from bot import ClippingBot

logger = logging.getLogger(__name__)


def _is_campaign_admin(interaction: discord.Interaction, bot: ClippingBot) -> bool:
    return has_admin_role(interaction, bot.config.admin_role_id)


async def _deny_campaign_access(interaction: discord.Interaction) -> None:
    await interaction.response.send_message(
        "❌ This campaign action is restricted to administrators (`ADMIN_ROLE_ID`).",
        ephemeral=True,
    )


def _campaign_embed(campaign: Campaign) -> discord.Embed:
    color = (
        discord.Color.green()
        if campaign.status == CampaignStatus.OPEN.value
        else discord.Color.orange()
    )
    embed = discord.Embed(
        title=campaign.name,
        description=campaign.description or "No description provided.",
        color=color,
    )
    if campaign.banner_image_url:
        embed.set_image(url=campaign.banner_image_url)
    platform_label = ", ".join(campaign.platforms or (campaign.platform,))
    embed.add_field(name="Status", value=campaign.status, inline=True)
    embed.add_field(name="Platforms", value=platform_label, inline=True)
    embed.add_field(name="View cap", value=f"{campaign.view_cap:,}", inline=True)
    rates = campaign.platform_rates or {}
    pay_label = (
        "\n".join(f"{key}: **${rate:,.2f} / 1K views**" for key, rate in rates.items())
        if rates
        else f"**${campaign.cpm:,.2f} / 1K views**"
        if campaign.cpm > 0
        else "Rate not set."
    )
    embed.add_field(name="Pay / CPM", value=pay_label[:1024], inline=False)
    if campaign.brief_url:
        embed.add_field(name="Brief", value=f"[Open campaign brief]({campaign.brief_url})", inline=False)
    embed.add_field(
        name="Requirements",
        value=campaign.requirements[:1024] or "None specified.",
        inline=False,
    )
    embed.add_field(
        name="Reward / payout",
        value=campaign.reward_details[:1024] or "None specified.",
        inline=False,
    )
    schedule = (
        f"Starts: {f'<t:{int(campaign.starts_at.timestamp())}:F>' if campaign.starts_at else 'Immediately'}\n"
        f"Ends: {f'<t:{int(campaign.ends_at.timestamp())}:F>' if campaign.ends_at else 'No end date'}"
    )
    embed.add_field(name="Schedule", value=schedule, inline=False)
    return embed


async def _publish_campaign_card(
    interaction: discord.Interaction,
    campaign: Campaign,
) -> bool:
    channel = interaction.channel
    if not isinstance(channel, discord.abc.Messageable):
        return False
    try:
        await channel.send(
            embed=_campaign_embed(campaign),
            view=CampaignDashboardView(campaign),
        )
    except discord.DiscordException:
        logger.exception("Could not publish campaign card for campaign %s", campaign.id)
        return False
    return True


def _parse_iso_datetime(value: str, label: str) -> datetime | None:
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        parsed = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{label} must be an ISO-8601 datetime, for example 2026-12-01T18:00:00Z.") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{label} must include a timezone, for example Z or +00:00.")
    return parsed.astimezone(timezone.utc)


def _parse_schedule(value: str) -> tuple[datetime | None, datetime | None]:
    values: dict[str, str] = {}
    for line in value.splitlines():
        if not line.strip():
            continue
        key, separator, raw = line.partition("=")
        key = key.strip().lower()
        if not separator or key not in {"start", "end"} or key in values:
            raise ValueError("Schedule must use one `start=...` and one `end=...` line.")
        values[key] = raw.strip()
    starts_at = _parse_iso_datetime(values.get("start", ""), "Start time")
    ends_at = _parse_iso_datetime(values.get("end", ""), "End time")
    if starts_at and ends_at and ends_at <= starts_at:
        raise ValueError("Campaign end time must be after its start time.")
    return starts_at, ends_at


class CreateCampaignModal(discord.ui.Modal, title="Create Campaign"):
    """Collect the campaign's showcase details before asking for its view cap."""

    name_input = discord.ui.TextInput(
        label="Campaign name",
        placeholder="e.g. Summer Launch",
        max_length=100,
        required=True,
    )
    description_input = discord.ui.TextInput(
        label="One-line description",
        placeholder="A short summary for creators",
        max_length=250,
        required=True,
    )
    cpm_input = discord.ui.TextInput(
        label="CPM (pay per 1,000 views)",
        placeholder="2.50",
        max_length=20,
        required=True,
    )
    platforms_input = discord.ui.TextInput(
        label="Platforms (comma-separated or ANY)",
        placeholder="TikTok, Instagram",
        max_length=100,
        required=True,
    )
    brief_url_input = discord.ui.TextInput(
        label="Google Drive brief link (http(s) URL)",
        placeholder="https://drive.google.com/...",
        max_length=500,
        required=True,
    )

    def __init__(self, bot: ClippingBot) -> None:
        super().__init__()
        self.bot = bot

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not _is_campaign_admin(interaction, self.bot):
            await _deny_campaign_access(interaction)
            return

        try:
            platforms = normalize_campaign_platforms(str(self.platforms_input.value))
            cpm = float(str(self.cpm_input.value).strip())
            if not math.isfinite(cpm) or cpm <= 0:
                raise ValueError("CPM must be a positive number.")
        except ValueError as exc:
            await interaction.response.send_message(
                f"❌ {exc}",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            "Campaign details validated. Set the view cap and announcement channel to finish.",
            view=CreateCampaignLimitsView(
                self.bot,
                name=str(self.name_input.value).strip(),
                description=str(self.description_input.value).strip(),
                cpm=cpm,
                platforms=platforms,
                brief_url=str(self.brief_url_input.value).strip(),
            ),
            ephemeral=True,
        )


class CreateCampaignLimitsView(discord.ui.View):
    def __init__(
        self,
        bot: ClippingBot,
        *,
        name: str,
        description: str,
        cpm: float,
        platforms: tuple[str, ...],
        brief_url: str,
    ) -> None:
        super().__init__(timeout=300)
        self.bot = bot
        self.name = name
        self.description = description
        self.cpm = cpm
        self.platforms = platforms
        self.brief_url = brief_url

    @discord.ui.button(label="Set campaign limits", style=discord.ButtonStyle.primary)
    async def set_limits(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        if not _is_campaign_admin(interaction, self.bot):
            await _deny_campaign_access(interaction)
            return
        await interaction.response.send_modal(
            CreateCampaignLimitsModal(
                self.bot,
                name=self.name,
                description=self.description,
                cpm=self.cpm,
                platforms=self.platforms,
                brief_url=self.brief_url,
            )
        )


class CreateCampaignLimitsModal(discord.ui.Modal, title="Campaign Limits"):
    """Collect the cap and announcement channel, then persist and publish the campaign."""

    view_cap_input = discord.ui.TextInput(
        label="Approved-view cap",
        placeholder="100000",
        max_length=20,
        required=True,
    )
    announcement_channel_input = discord.ui.TextInput(
        label="Announcement channel ID or mention",
        placeholder="#announcements or 123456789012345678",
        max_length=25,
        required=True,
    )

    def __init__(
        self,
        bot: ClippingBot,
        *,
        name: str,
        description: str,
        cpm: float,
        platforms: tuple[str, ...],
        brief_url: str,
    ) -> None:
        super().__init__()
        self.bot = bot
        self.name = name
        self.description = description
        self.cpm = cpm
        self.platforms = platforms
        self.brief_url = brief_url

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not _is_campaign_admin(interaction, self.bot):
            await _deny_campaign_access(interaction)
            return

        guild = interaction.guild
        if guild is None:
            await interaction.response.send_message(
                "❌ Campaigns can only be created inside a server.",
                ephemeral=True,
            )
            return
        channel_match = re.fullmatch(
            r"<#(\d+)>|(\d+)",
            str(self.announcement_channel_input.value).strip(),
        )
        if channel_match is None:
            await interaction.response.send_message(
                "❌ Enter a valid announcement channel mention or numeric channel ID.",
                ephemeral=True,
            )
            return
        channel_id = int(channel_match.group(1) or channel_match.group(2))
        channel = guild.get_channel(channel_id)
        if not isinstance(channel, discord.TextChannel):
            await interaction.response.send_message(
                "❌ The announcement channel must be a text channel in this server.",
                ephemeral=True,
            )
            return

        try:
            view_cap = int(str(self.view_cap_input.value).strip())
            if view_cap <= 0:
                raise ValueError("Approved-view cap must be greater than zero.")
        except ValueError as exc:
            await interaction.response.send_message(f"❌ {exc}", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            campaign = await create_campaign(
                self.bot.db,
                name=self.name,
                view_cap=view_cap,
                announcement_channel_id=channel.id,
                description=self.description,
                platforms=list(self.platforms),
                cpm=self.cpm,
                brief_url=self.brief_url,
                created_by=interaction.user.id,
            )
        except (ValueError, CampaignAlreadyExistsError) as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        except Exception:
            logger.exception("Failed creating campaign from the portal")
            await interaction.followup.send(
                "❌ Could not save the campaign. Please try again later.",
                ephemeral=True,
            )
            return

        published = await _publish_campaign_card(interaction, campaign)
        publish_note = (
            "The public campaign card was posted in this channel."
            if published
            else "Campaign saved, but the public card could not be posted in this channel."
        )
        await interaction.followup.send(
            f"✅ Campaign **{campaign.name}** was saved to Supabase. {publish_note}",
            embed=_campaign_embed(campaign),
            view=CampaignManageView(campaign.id, campaign.status),
            ephemeral=True,
        )


class EditCampaignModal(discord.ui.Modal, title="Edit Campaign Details"):
    """Edit persisted description, platform, requirements, rewards, and schedule."""

    description_input = discord.ui.TextInput(
        label="Campaign description",
        style=discord.TextStyle.paragraph,
        max_length=1000,
        required=False,
    )
    platform_input = discord.ui.TextInput(
        label="Platforms (comma-separated or ANY)",
        max_length=100,
        required=True,
    )
    requirements_input = discord.ui.TextInput(
        label="Creator requirements",
        style=discord.TextStyle.paragraph,
        max_length=1000,
        required=False,
    )
    reward_details_input = discord.ui.TextInput(
        label="Reward / payout details",
        style=discord.TextStyle.paragraph,
        max_length=1000,
        required=False,
    )
    schedule_input = discord.ui.TextInput(
        label="Schedule (start=... / end=... ISO-8601)",
        style=discord.TextStyle.paragraph,
        placeholder="start=2026-12-01T18:00:00Z\nend=2026-12-31T23:59:00Z",
        max_length=200,
        required=False,
    )

    def __init__(self, bot: ClippingBot, campaign: Campaign) -> None:
        super().__init__()
        self.bot = bot
        self.campaign_id = campaign.id
        self.description_input.default = campaign.description
        self.platform_input.default = ", ".join(
            campaign.platforms or (campaign.platform,)
        )
        self.requirements_input.default = campaign.requirements
        self.reward_details_input.default = campaign.reward_details
        self.schedule_input.default = "\n".join(
            (
                f"start={campaign.starts_at.isoformat() if campaign.starts_at else ''}",
                f"end={campaign.ends_at.isoformat() if campaign.ends_at else ''}",
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not _is_campaign_admin(interaction, self.bot):
            await _deny_campaign_access(interaction)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            starts_at, ends_at = _parse_schedule(str(self.schedule_input.value))
            campaign = await update_campaign_details(
                self.bot.db,
                campaign_id=self.campaign_id,
                description=str(self.description_input.value),
                platform=str(self.platform_input.value),
                requirements=str(self.requirements_input.value),
                reward_details=str(self.reward_details_input.value),
                starts_at=starts_at,
                ends_at=ends_at,
            )
        except (ValueError, CampaignNotFoundError) as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        except Exception:
            logger.exception("Failed updating Supabase campaign %s", self.campaign_id)
            await interaction.followup.send(
                "❌ Could not update the campaign. Please try again later.",
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            f"✅ Campaign **{campaign.name}** was updated in Supabase.",
            embed=_campaign_embed(campaign),
            view=CampaignManageView(campaign.id, campaign.status),
            ephemeral=True,
        )


class CampaignManageView(discord.ui.View):
    """Campaign edit and status controls for portal-created campaign messages."""

    def __init__(self, campaign_id: int, status: str) -> None:
        super().__init__(timeout=900)
        self.add_item(EditCampaignButton(campaign_id))
        self.add_item(ToggleCampaignStatusButton(campaign_id, status))


class EditCampaignButton(discord.ui.Button):
    def __init__(self, campaign_id: int) -> None:
        super().__init__(
            label="Edit details",
            style=discord.ButtonStyle.primary,
            custom_id=f"campaign_edit:{campaign_id}",
        )
        self.campaign_id = campaign_id

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: ClippingBot = interaction.client  # type: ignore[assignment]
        if not _is_campaign_admin(interaction, bot):
            await _deny_campaign_access(interaction)
            return
        try:
            campaign = await get_campaign_by_id(bot.db, self.campaign_id)
            if campaign is None:
                raise CampaignNotFoundError(f"Campaign ID {self.campaign_id} was not found.")
        except Exception:
            logger.exception("Could not load campaign %s for editing", self.campaign_id)
            await interaction.response.send_message(
                "❌ Could not load this campaign from Supabase.",
                ephemeral=True,
            )
            return
        await interaction.response.send_modal(EditCampaignModal(bot, campaign))


class ToggleCampaignStatusButton(discord.ui.Button):
    def __init__(self, campaign_id: int, status: str) -> None:
        is_open = status == CampaignStatus.OPEN.value
        super().__init__(
            label="Close campaign" if is_open else "Open campaign",
            style=discord.ButtonStyle.danger if is_open else discord.ButtonStyle.success,
            custom_id=f"campaign_toggle:{campaign_id}",
        )
        self.campaign_id = campaign_id

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: ClippingBot = interaction.client  # type: ignore[assignment]
        if not _is_campaign_admin(interaction, bot):
            await _deny_campaign_access(interaction)
            return

        await interaction.response.defer()
        try:
            campaign = await get_campaign_by_id(bot.db, self.campaign_id)
            if campaign is None:
                raise CampaignNotFoundError(f"Campaign ID {self.campaign_id} was not found.")
            new_status = (
                CampaignStatus.CLOSED
                if campaign.status == CampaignStatus.OPEN.value
                else CampaignStatus.OPEN
            )
            campaign = await set_campaign_status(
                bot.db,
                name=campaign.name,
                status=new_status,
            )
        except Exception:
            logger.exception("Failed changing status for Supabase campaign %s", self.campaign_id)
            await interaction.followup.send(
                "❌ Could not change the campaign status. Please try again later.",
                ephemeral=True,
            )
            return

        await interaction.edit_original_response(
            content=f"✅ Campaign **{campaign.name}** is now **{campaign.status}**.",
            embed=_campaign_embed(campaign),
            view=CampaignManageView(campaign.id, campaign.status),
        )


class CampaignPicker(discord.ui.Select):
    def __init__(self, campaigns: list[Campaign]) -> None:
        options = [
            discord.SelectOption(
                label=campaign.name[:100],
                value=str(campaign.id),
                description=f"{campaign.status} · {campaign.platform}"[:100],
            )
            for campaign in campaigns[:25]
        ]
        super().__init__(
            placeholder="Choose a campaign to manage",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: ClippingBot = interaction.client  # type: ignore[assignment]
        if not _is_campaign_admin(interaction, bot):
            await _deny_campaign_access(interaction)
            return
        campaign_id = int(self.values[0])
        try:
            campaign = await get_campaign_by_id(bot.db, campaign_id)
            if campaign is None:
                raise CampaignNotFoundError(f"Campaign ID {campaign_id} was not found.")
        except Exception:
            logger.exception("Failed loading selected campaign %s", campaign_id)
            await interaction.response.send_message(
                "❌ Could not load that campaign from Supabase.",
                ephemeral=True,
            )
            return
        await interaction.response.send_message(
            embed=_campaign_embed(campaign),
            view=CampaignManageView(campaign.id, campaign.status),
            ephemeral=True,
        )


class CampaignPickerView(discord.ui.View):
    def __init__(self, campaigns: list[Campaign]) -> None:
        super().__init__(timeout=900)
        self.add_item(CampaignPicker(campaigns))


class CampaignPortalView(discord.ui.View):
    """Admin portal entry points for campaign creation and browsing."""

    def __init__(self) -> None:
        super().__init__(timeout=900)

    @discord.ui.button(label="Create campaign", style=discord.ButtonStyle.success)
    async def create_campaign(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        bot: ClippingBot = interaction.client  # type: ignore[assignment]
        if not _is_campaign_admin(interaction, bot):
            await _deny_campaign_access(interaction)
            return
        await interaction.response.send_modal(CreateCampaignModal(bot))

    @discord.ui.button(label="Browse campaigns", style=discord.ButtonStyle.primary)
    async def browse_campaigns(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        bot: ClippingBot = interaction.client  # type: ignore[assignment]
        if not _is_campaign_admin(interaction, bot):
            await _deny_campaign_access(interaction)
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            campaigns = await list_campaigns(bot.db)
        except Exception:
            logger.exception("Failed listing campaigns from the portal")
            await interaction.followup.send(
                "❌ Could not load campaigns from Supabase.",
                ephemeral=True,
            )
            return
        if not campaigns:
            await interaction.followup.send(
                "No campaigns have been created yet. Use **Create campaign** to get started.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            f"Select a campaign below. Showing up to {min(len(campaigns), 25)} of {len(campaigns)}.",
            view=CampaignPickerView(campaigns),
            ephemeral=True,
        )


class CampaignJoinButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"campaign_join:(?P<campaign_id>\d+)",
):
    def __init__(self, campaign_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Join Campaign",
                style=discord.ButtonStyle.primary,
                custom_id=f"campaign_join:{campaign_id}",
            )
        )
        self.campaign_id = campaign_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
        /,
    ) -> CampaignJoinButton:
        return cls(int(match.group("campaign_id")))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: ClippingBot = interaction.client  # type: ignore[assignment]
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            campaign = await join_campaign(
                bot.db,
                campaign_id=self.campaign_id,
                discord_id=interaction.user.id,
            )
        except (CampaignNotFoundError, CampaignClosedError) as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        except Exception:
            logger.exception(
                "Could not enroll Discord user %s in campaign %s",
                interaction.user.id,
                self.campaign_id,
            )
            await interaction.followup.send(
                "❌ Could not join this campaign right now.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            f"✅ You joined **{campaign.name}**. Use **Campaign Status** to see your progress.",
            ephemeral=True,
        )


class CampaignStatusButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"campaign_status:(?P<campaign_id>\d+)",
):
    def __init__(self, campaign_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Campaign Status",
                style=discord.ButtonStyle.secondary,
                custom_id=f"campaign_status:{campaign_id}",
            )
        )
        self.campaign_id = campaign_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
        /,
    ) -> CampaignStatusButton:
        return cls(int(match.group("campaign_id")))

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: ClippingBot = interaction.client  # type: ignore[assignment]
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            status = await get_campaign_user_status(
                bot.db,
                campaign_id=self.campaign_id,
                discord_id=interaction.user.id,
            )
        except CampaignNotFoundError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        except Exception:
            logger.exception(
                "Could not load campaign status for user %s and campaign %s",
                interaction.user.id,
                self.campaign_id,
            )
            await interaction.followup.send(
                "❌ Could not load your campaign status right now.",
                ephemeral=True,
            )
            return

        accounts = (
            "\n".join(f"✅ {account.platform} — `@{account.handle}`" for account in status.verified_accounts)
            or "No verified social accounts linked."
        )
        embed = discord.Embed(
            title=f"Your Status: {status.campaign.name}",
            color=discord.Color.green() if status.joined else discord.Color.blurple(),
        )
        embed.add_field(
            name="Enrollment",
            value="✅ Joined" if status.joined else "Not joined yet",
            inline=True,
        )
        embed.add_field(
            name="Clips",
            value=(
                f"Pending: **{status.pending_count}** · "
                f"Approved: **{status.approved_count}** · "
                f"Rejected: **{status.rejected_count}**"
            ),
            inline=False,
        )
        embed.add_field(name="Verified accounts", value=accounts[:1024], inline=False)
        embed.add_field(
            name="Approved views / estimated earnings",
            value=f"**{status.approved_views:,}** views · **${status.estimated_earnings:,.2f}**",
            inline=False,
        )
        if status.rejection_reasons:
            reasons = "\n".join(f"• {reason}" for reason in status.rejection_reasons)
            embed.add_field(name="Rejection feedback", value=reasons[:1024], inline=False)
        await interaction.followup.send(embed=embed, ephemeral=True)


class CampaignSubmitButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"campaign_submit:(?P<campaign_id>\d+)",
):
    def __init__(self, campaign_id: int, campaign_name: str) -> None:
        super().__init__(
            discord.ui.Button(
                label=f"Clip for {campaign_name}"[:80],
                style=discord.ButtonStyle.success,
                custom_id=f"campaign_submit:{campaign_id}",
            )
        )
        self.campaign_id = campaign_id
        self.campaign_name = campaign_name

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
        /,
    ) -> CampaignSubmitButton:
        campaign_id = int(match.group("campaign_id"))
        name = (item.label or "Clip for campaign").removeprefix("Clip for ")
        return cls(campaign_id, name)

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: ClippingBot = interaction.client  # type: ignore[assignment]
        submissions_cog = bot.get_cog("SubmissionsCog")
        if not isinstance(submissions_cog, SubmissionsCog):
            await interaction.response.send_message(
                "❌ Clip submission is temporarily unavailable.",
                ephemeral=True,
            )
            return
        campaign_name = self.campaign_name
        if interaction.message and interaction.message.embeds:
            campaign_name = interaction.message.embeds[0].title or campaign_name
        await interaction.response.send_modal(
            SubmitClipModal(submissions_cog, default_campaign=campaign_name)
        )


class CampaignDashboardView(discord.ui.View):
    """Persistent creator controls attached to a campaign showcase card."""

    def __init__(self, campaign: Campaign) -> None:
        super().__init__(timeout=None)
        self.add_item(CampaignJoinButton(campaign.id))
        self.add_item(CampaignStatusButton(campaign.id))
        self.add_item(CampaignSubmitButton(campaign.id, campaign.name))
        if campaign.brief_url:
            self.add_item(
                discord.ui.Button(
                    label="Open Brief",
                    style=discord.ButtonStyle.link,
                    url=campaign.brief_url,
                )
            )


class CampaignBrowserSelect(discord.ui.Select):
    def __init__(self, campaigns: list[Campaign]) -> None:
        super().__init__(
            placeholder="Choose a campaign to view",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label=campaign.name[:100],
                    value=str(campaign.id),
                    description=", ".join(campaign.platforms or (campaign.platform,))[:100],
                )
                for campaign in campaigns[:25]
            ],
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: ClippingBot = interaction.client  # type: ignore[assignment]
        campaign_id = int(self.values[0])
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            campaign = await get_campaign_by_id(bot.db, campaign_id)
        except Exception:
            logger.exception("Could not load campaign %s for public listing", campaign_id)
            await interaction.followup.send(
                "❌ Could not load this campaign right now.",
                ephemeral=True,
            )
            return
        if campaign is None:
            await interaction.followup.send(
                "❌ This campaign could not be found.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            embed=_campaign_embed(campaign),
            view=CampaignDashboardView(campaign),
            ephemeral=True,
        )


class CampaignBrowserView(discord.ui.View):
    def __init__(self, campaigns: list[Campaign]) -> None:
        super().__init__(timeout=900)
        self.add_item(CampaignBrowserSelect(campaigns))


class CampaignsCog(commands.GroupCog, group_name="campaign", description="Manage clipping campaigns."):
    """Admin campaign controls and periodic background view tracking."""

    def __init__(self, bot: ClippingBot) -> None:
        self.bot = bot
        self.scheduler = AsyncIOScheduler(timezone="UTC")

    async def cog_load(self) -> None:
        self.scheduler.add_job(
            self.run_view_tracker,
            trigger=IntervalTrigger(minutes=self.bot.config.view_check_interval_minutes),
            id="campaign_view_tracker",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        self.scheduler.start()
        logger.info(
            "Started APScheduler view tracker (interval=%d minutes).",
            self.bot.config.view_check_interval_minutes,
        )

    async def cog_unload(self) -> None:
        if self.scheduler.running:
            self.scheduler.shutdown(wait=False)

    async def run_view_tracker(self) -> None:
        """Refresh views for all OPEN campaigns and close any that hit their view cap."""
        await self.bot.wait_until_ready()
        logger.info("Running scheduled campaign view tracker...")
        try:
            evaluations = await refresh_open_campaigns(self.bot.db, self.bot.verifier)
            for evaluation in evaluations:
                if evaluation.closed_now:
                    await send_budget_announcement(self.bot, evaluation)
            logger.info("Completed view tracker run across %d open campaign(s).", len(evaluations))
        except Exception:
            logger.exception("Scheduled view tracker job encountered an error.")

    async def _all_campaigns_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        campaigns = await list_campaigns(self.bot.db)
        lowered = current.lower()
        matches = [c for c in campaigns if lowered in c.name.lower()][:25]
        return [app_commands.Choice(name=c.name, value=c.name) for c in matches]

    async def _require_admin(self, interaction: discord.Interaction) -> bool:
        if has_admin_role(interaction, self.bot.config.admin_role_id):
            return True
        await interaction.response.send_message(
            "❌ This command is restricted to administrators (`ADMIN_ROLE_ID`).",
            ephemeral=True,
        )
        return False

    @app_commands.command(name="portal", description="Open the interactive campaign creation and management portal.")
    async def portal(self, interaction: discord.Interaction) -> None:
        if not await self._require_admin(interaction):
            return
        await interaction.response.send_message(
            "## Campaign Portal\nCreate campaigns or browse existing Supabase records to edit details and status.",
            view=CampaignPortalView(),
            ephemeral=True,
        )

    @app_commands.command(name="list", description="List open campaigns and their creator requirements.")
    async def browse(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            campaigns = [
                campaign
                for campaign in await list_campaigns(self.bot.db)
                if campaign.is_accepting_submissions
            ]
        except Exception:
            logger.exception("Failed listing campaigns for Discord users")
            await interaction.followup.send(
                "❌ Could not load campaigns from Supabase. Please try again later.",
                ephemeral=True,
            )
            return

        if not campaigns:
            await interaction.followup.send(
                "There are no open campaigns available right now.",
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            "Choose a campaign to open its showcase card and creator dashboard.",
            view=CampaignBrowserView(campaigns),
            ephemeral=True,
        )

    @app_commands.command(name="create", description="Create a new clipping campaign.")
    @app_commands.describe(
        name="Unique campaign name",
        description="One-line campaign summary",
        cpm="Rate paid per 1,000 approved views",
        platforms="Comma-separated platforms or ANY",
        brief_url="Google Drive campaign brief URL (http or https)",
        view_cap="Maximum total approved views before auto-closing",
        announcement_channel="Channel where open/close announcements will be posted",
        requirements="Creator requirements",
        reward_details="Payout or reward terms",
        starts_at="Optional ISO-8601 start datetime with timezone",
        ends_at="Optional ISO-8601 end datetime with timezone",
        banner_image_url="Optional campaign card banner URL",
    )
    async def create(
        self,
        interaction: discord.Interaction,
        name: str,
        description: app_commands.Range[str, 1, 250],
        cpm: app_commands.Range[float, 0.01],
        platforms: str,
        brief_url: str,
        view_cap: app_commands.Range[int, 1],
        announcement_channel: discord.TextChannel,
        banner_image_url: str | None = None,
        requirements: str | None = None,
        reward_details: str | None = None,
        starts_at: str | None = None,
        ends_at: str | None = None,
    ) -> None:
        if not await self._require_admin(interaction):
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            campaign = await create_campaign(
                self.bot.db,
                name=name,
                view_cap=view_cap,
                announcement_channel_id=announcement_channel.id,
                description=description,
                platforms=platforms,
                cpm=cpm,
                brief_url=brief_url,
                banner_image_url=banner_image_url,
                requirements=requirements or "",
                reward_details=reward_details or "",
                starts_at=_parse_iso_datetime(starts_at or "", "Start time"),
                ends_at=_parse_iso_datetime(ends_at or "", "End time"),
                created_by=interaction.user.id,
            )
        except (ValueError, CampaignAlreadyExistsError) as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        except Exception:
            logger.exception("Failed creating campaign %s", name)
            await interaction.followup.send(
                "❌ Could not save the campaign. Please try again later.",
                ephemeral=True,
            )
            return

        published = await _publish_campaign_card(interaction, campaign)
        publish_note = (
            "The showcase card was posted in this channel."
            if published
            else "Campaign saved, but the showcase card could not be posted in this channel."
        )
        await interaction.followup.send(
            f"✅ Campaign **{campaign.name}** was created in Supabase. {publish_note}",
            embed=_campaign_embed(campaign),
            view=CampaignManageView(campaign.id, campaign.status),
            ephemeral=True,
        )

    @app_commands.command(name="edit", description="Open campaign details and management buttons.")
    @app_commands.describe(name="Campaign name")
    @app_commands.autocomplete(name=_all_campaigns_autocomplete)
    async def edit(self, interaction: discord.Interaction, name: str) -> None:
        if not await self._require_admin(interaction):
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            campaign = await get_campaign_by_name(self.bot.db, name)
            if campaign is None:
                raise CampaignNotFoundError(f"Campaign `{name}` was not found.")
        except CampaignNotFoundError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        except Exception:
            logger.exception("Failed loading campaign %s for editing", name)
            await interaction.followup.send(
                "❌ Could not load the campaign from Supabase.",
                ephemeral=True,
            )
            return
        await interaction.followup.send(
            embed=_campaign_embed(campaign),
            view=CampaignManageView(campaign.id, campaign.status),
            ephemeral=True,
        )

    @app_commands.command(name="status", description="Show views, cap, and submission counts for a campaign.")
    @app_commands.describe(name="Campaign name")
    @app_commands.autocomplete(name=_all_campaigns_autocomplete)
    async def status(self, interaction: discord.Interaction, name: str) -> None:
        if not await self._require_admin(interaction):
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            stats = await get_campaign_stats(self.bot.db, name)
        except CampaignNotFoundError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        camp = stats.campaign
        pct = (stats.approved_views / camp.view_cap * 100) if camp.view_cap else 0.0
        color = discord.Color.green() if camp.status == CampaignStatus.OPEN.value else discord.Color.orange()
        embed = discord.Embed(title=f"📊 Campaign Status: {camp.name}", color=color)
        embed.add_field(name="Status", value=camp.status, inline=True)
        embed.add_field(
            name="Approved Views",
            value=f"{stats.approved_views:,} / {camp.view_cap:,} ({pct:.1f}%)",
            inline=True,
        )
        embed.add_field(
            name="Submissions",
            value=(
                f"Pending: **{stats.pending_count}** | "
                f"Approved: **{stats.approved_count}** | "
                f"Rejected: **{stats.rejected_count}**"
            ),
            inline=False,
        )
        embed.add_field(
            name="Announcement Channel",
            value=f"<#{camp.announcement_channel_id}>",
            inline=True,
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(name="close", description="Manually close a campaign to new submissions.")
    @app_commands.describe(name="Campaign name")
    @app_commands.autocomplete(name=_all_campaigns_autocomplete)
    async def close(self, interaction: discord.Interaction, name: str) -> None:
        if not await self._require_admin(interaction):
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            campaign = await set_campaign_status(
                self.bot.db,
                name=name,
                status=CampaignStatus.CLOSED,
            )
        except CampaignNotFoundError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        await interaction.followup.send(
            f"🔒 Campaign **{campaign.name}** has been manually set to **CLOSED**.",
            ephemeral=True,
        )

    @app_commands.command(name="open", description="Manually open a campaign to accept submissions.")
    @app_commands.describe(name="Campaign name")
    @app_commands.autocomplete(name=_all_campaigns_autocomplete)
    async def open(self, interaction: discord.Interaction, name: str) -> None:
        if not await self._require_admin(interaction):
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            campaign = await set_campaign_status(
                self.bot.db,
                name=name,
                status=CampaignStatus.OPEN,
            )
        except CampaignNotFoundError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        await interaction.followup.send(
            f"🔓 Campaign **{campaign.name}** has been manually set to **OPEN**.",
            ephemeral=True,
        )


async def setup(bot: ClippingBot) -> None:
    await bot.add_cog(CampaignsCog(bot))
