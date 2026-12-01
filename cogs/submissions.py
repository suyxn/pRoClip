"""Discord commands, modals, and persistent admin review buttons for clip submissions."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from services.base import ServiceError, VideoUnavailableError
from services.tracking import (
    AccountNotVerifiedError,
    BudgetEvaluation,
    CampaignClosedError,
    CampaignNotFoundError,
    CampaignPlatformMismatchError,
    DailyLimitExceededError,
    DuplicateSubmissionError,
    SubmissionAlreadyRejectedError,
    SubmissionNotFoundError,
    WhopNotLinkedError,
    list_campaigns,
    reject_submission,
    submit_video,
)
from services.url_utils import InvalidVideoURLError, UnsupportedPlatformError

if TYPE_CHECKING:
    from bot import ClippingBot

logger = logging.getLogger(__name__)


def has_admin_role(interaction: discord.Interaction, admin_role_id: int) -> bool:
    """Return True if the invoking user holds the configured ADMIN_ROLE_ID."""
    if not isinstance(interaction.user, discord.Member):
        return False
    return any(role.id == admin_role_id for role in interaction.user.roles)


async def send_budget_announcement(bot: ClippingBot, budget: BudgetEvaluation) -> None:
    """Post campaign closure or reopen notices to the campaign's announcement channel."""
    if not budget.closed_now and not budget.reopened_now:
        return

    channel = bot.get_channel(budget.announcement_channel_id)
    if channel is None:
        try:
            channel = await bot.fetch_channel(budget.announcement_channel_id)
        except discord.DiscordException as exc:
            logger.warning(
                "Could not fetch announcement channel %s for campaign %s: %s",
                budget.announcement_channel_id,
                budget.campaign_name,
                exc,
            )
            return

    if not isinstance(channel, discord.abc.Messageable):
        return

    if budget.closed_now:
        embed = discord.Embed(
            title=f"🔒 Campaign Closed: {budget.campaign_name}",
            description=(
                f"This campaign has reached its view cap of **{budget.view_cap:,}** views "
                f"(current approved views: **{budget.total_views:,}**).\n\n"
                "Submissions are now **CLOSED**."
            ),
            color=discord.Color.orange(),
        )
    else:
        embed = discord.Embed(
            title=f"🔓 Campaign Reopened: {budget.campaign_name}",
            description=(
                f"Approved views dropped to **{budget.total_views:,} / {budget.view_cap:,}** "
                "after a submission review.\n\n"
                "Spots have reopened and submissions are now **OPEN** again!"
            ),
            color=discord.Color.green(),
        )

    try:
        await channel.send(embed=embed)
    except discord.DiscordException as exc:
        logger.warning(
            "Failed sending announcement to channel %s for campaign %s: %s",
            budget.announcement_channel_id,
            budget.campaign_name,
            exc,
        )


class RejectVideoButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"reject_video:(?P<submission_id>\d+)",
):
    """Persistent admin button to reject a clip and auto-reopen closed campaigns if under cap."""

    def __init__(self, submission_id: int, *, disabled: bool = False) -> None:
        super().__init__(
            discord.ui.Button(
                label="Rejected" if disabled else "Reject Video",
                style=discord.ButtonStyle.danger,
                custom_id=f"reject_video:{submission_id}",
                disabled=disabled,
            )
        )
        self.submission_id = submission_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
        /,
    ) -> RejectVideoButton:
        return cls(int(match.group("submission_id")), disabled=item.disabled)

    async def callback(self, interaction: discord.Interaction) -> None:
        bot: ClippingBot = interaction.client  # type: ignore[assignment]
        if not has_admin_role(interaction, bot.config.admin_role_id):
            await interaction.response.send_message(
                "❌ Only members with the configured Admin role can reject submissions.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        try:
            result = await reject_submission(bot.db, self.submission_id)
        except (SubmissionNotFoundError, SubmissionAlreadyRejectedError) as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        except Exception:
            logger.exception("Failed rejecting submission #%s", self.submission_id)
            await interaction.followup.send(
                "❌ Unexpected error rejecting submission.",
                ephemeral=True,
            )
            return

        # Update the review embed visually and disable the Reject button.
        if interaction.message is not None:
            embeds = interaction.message.embeds
            updated_embed = (
                embeds[0].copy()
                if embeds
                else discord.Embed(title=f"Submission #{self.submission_id}")
            )
            updated_embed.color = discord.Color.red()
            updated_embed.title = f"❌ Rejected Submission #{self.submission_id}"

            # Replace existing Status field if present, else add it.
            status_value = f"REJECTED by {interaction.user.mention}"
            new_fields = [
                (f.name, status_value if f.name == "Status" else f.value, f.inline)
                for f in updated_embed.fields
            ]
            if not any(f.name == "Status" for f in updated_embed.fields):
                new_fields.append(("Status", status_value, True))

            updated_embed.clear_fields()
            for name, value, inline in new_fields:
                updated_embed.add_field(name=name, value=value, inline=inline)

            disabled_view = RejectVideoView(self.submission_id, disabled=True)
            try:
                await interaction.message.edit(embed=updated_embed, view=disabled_view)
            except discord.DiscordException as exc:
                logger.warning("Could not edit review message for submission #%s: %s", self.submission_id, exc)

        if result.budget.reopened_now:
            await send_budget_announcement(bot, result.budget)

        reopen_note = " Campaign spots have been **REOPENED**!" if result.budget.reopened_now else ""
        await interaction.followup.send(
            f"✅ Submission **#{self.submission_id}** rejected. "
            f"Campaign **{result.campaign.name}** now has "
            f"**{result.budget.total_views:,} / {result.budget.view_cap:,}** approved views "
            f"(`{result.budget.status.value}`).{reopen_note}",
            ephemeral=True,
        )


class RejectVideoView(discord.ui.View):
    """Persistent view wrapper containing a single RejectVideoButton."""

    def __init__(self, submission_id: int, *, disabled: bool = False) -> None:
        super().__init__(timeout=None)
        self.add_item(RejectVideoButton(submission_id, disabled=disabled))


class SubmitClipModal(discord.ui.Modal, title="Submit Short-Form Clip"):
    """Interactive Modal prompted when /submit is called without arguments."""

    campaign_name = discord.ui.TextInput(
        label="Campaign Name",
        placeholder="e.g. Summer Launch",
        max_length=255,
        required=True,
    )
    video_url = discord.ui.TextInput(
        label="Video URL",
        placeholder="https://www.tiktok.com/@handle/video/...",
        max_length=1000,
        required=True,
    )

    def __init__(
        self,
        cog: SubmissionsCog,
        *,
        default_campaign: str = "",
        default_url: str = "",
    ) -> None:
        super().__init__()
        self.cog = cog
        if default_campaign:
            self.campaign_name.default = default_campaign
        if default_url:
            self.video_url.default = default_url

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.cog.handle_submission(
            interaction,
            campaign_name=str(self.campaign_name.value),
            raw_url=str(self.video_url.value),
        )


class SubmissionsCog(commands.Cog):
    """Handles /submit clip validation, review embeds, and admin rejection."""

    def __init__(self, bot: ClippingBot) -> None:
        self.bot = bot

    async def _campaign_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        campaigns = [
            campaign
            for campaign in await list_campaigns(self.bot.db)
            if campaign.is_accepting_submissions
        ]
        lowered = current.lower()
        matches = [c for c in campaigns if lowered in c.name.lower()][:25]
        return [app_commands.Choice(name=c.name, value=c.name) for c in matches]

    @app_commands.command(
        name="submit",
        description="Submit a clip to an open campaign (leave fields blank to open a form).",
    )
    @app_commands.describe(
        campaign="Campaign name",
        url="Video URL (YouTube Shorts, TikTok, or Instagram Reel)",
    )
    @app_commands.autocomplete(campaign=_campaign_autocomplete)
    async def submit(
        self,
        interaction: discord.Interaction,
        campaign: str | None = None,
        url: str | None = None,
    ) -> None:
        if not campaign or not url:
            modal = SubmitClipModal(
                self,
                default_campaign=campaign or "",
                default_url=url or "",
            )
            await interaction.response.send_modal(modal)
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.handle_submission(interaction, campaign_name=campaign, raw_url=url)

    async def handle_submission(
        self,
        interaction: discord.Interaction,
        *,
        campaign_name: str,
        raw_url: str,
    ) -> None:
        try:
            result = await submit_video(
                self.bot.db,
                discord_id=interaction.user.id,
                campaign_name=campaign_name,
                raw_url=raw_url,
                verifier=self.bot.verifier,
                require_whop=self.bot.config.require_whop_for_submission,
            )
        except DailyLimitExceededError as exc:
            reset_ts = int(exc.reset_at.timestamp())
            await interaction.followup.send(
                f"⏳ {exc} (<t:{reset_ts}:R>)",
                ephemeral=True,
            )
            return
        except (
            WhopNotLinkedError,
            CampaignNotFoundError,
            CampaignClosedError,
            CampaignPlatformMismatchError,
            UnsupportedPlatformError,
            InvalidVideoURLError,
            DuplicateSubmissionError,
            AccountNotVerifiedError,
            VideoUnavailableError,
        ) as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        except ServiceError as exc:
            await interaction.followup.send(
                f"⚠️ Could not verify video metadata right now: {exc}. Please try again shortly.",
                ephemeral=True,
            )
            return
        except Exception:
            logger.exception("Unexpected error submitting video %s", raw_url)
            await interaction.followup.send(
                "❌ An unexpected error occurred while processing your submission.",
                ephemeral=True,
            )
            return

        await self._post_review_embed(interaction, result)

        if result.budget.closed_now:
            await send_budget_announcement(self.bot, result.budget)

        whop_reminder = (
            "\n\n⚠️ **Payout Reminder:** You have not linked a Whop account yet. "
            "Run `/linkwhop <username>` so you can receive payouts."
            if result.whop_missing_reminder
            else ""
        )

        await interaction.followup.send(
            f"✅ Clip submitted to **{result.campaign.name}**!\n"
            f"• **Platform:** {result.submission.platform}\n"
            f"• **Handle:** `@{result.account.handle}`\n"
            f"• **Initial Views:** {result.submission.current_views:,}\n"
            f"• **Normalized URL:** {result.submission.normalized_url}"
            f"{whop_reminder}",
            ephemeral=True,
        )

    async def _post_review_embed(
        self,
        interaction: discord.Interaction,
        result,
    ) -> None:
        review_channel = self.bot.get_channel(self.bot.config.review_channel_id)
        if review_channel is None:
            try:
                review_channel = await self.bot.fetch_channel(self.bot.config.review_channel_id)
            except discord.DiscordException as exc:
                logger.warning("Could not fetch REVIEW_CHANNEL_ID %s: %s", self.bot.config.review_channel_id, exc)
                return

        if not isinstance(review_channel, discord.abc.Messageable):
            return

        embed = discord.Embed(
            title=f"🎬 New Clip Submission #{result.submission.id}",
            url=result.submission.normalized_url,
            color=discord.Color.green(),
            timestamp=result.submission.submitted_at,
        )
        embed.add_field(name="Creator", value=interaction.user.mention, inline=True)
        embed.add_field(name="Campaign", value=result.campaign.name, inline=True)
        embed.add_field(
            name="Account",
            value=f"{result.submission.platform} (`@{result.account.handle}`)",
            inline=True,
        )
        embed.add_field(name="Current Views", value=f"{result.submission.current_views:,}", inline=True)
        embed.add_field(name="Status", value="APPROVED", inline=True)
        embed.add_field(name="Video URL", value=result.submission.normalized_url, inline=False)

        try:
            await review_channel.send(
                embed=embed,
                view=RejectVideoView(result.submission.id),
            )
        except discord.DiscordException as exc:
            logger.warning("Failed sending review embed to channel %s: %s", self.bot.config.review_channel_id, exc)


async def setup(bot: ClippingBot) -> None:
    await bot.add_cog(SubmissionsCog(bot))
