"""Admin payout export command (/payouts) aggregating approved views by Whop account."""

from __future__ import annotations

import io
import re
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from cogs.submissions import has_admin_role
from services.tracking import (
    CampaignNotFoundError,
    format_payouts_csv,
    get_campaign_payouts,
    list_campaigns,
)

if TYPE_CHECKING:
    from bot import ClippingBot


def _slugify_filename(name: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", name.strip()).strip("_").lower()
    return slug or "campaign"


class PayoutsCog(commands.Cog):
    """Admin-only payout summary and CSV export commands."""

    def __init__(self, bot: ClippingBot) -> None:
        self.bot = bot

    async def _campaign_autocomplete(
        self,
        interaction: discord.Interaction,
        current: str,
    ) -> list[app_commands.Choice[str]]:
        campaigns = await list_campaigns(self.bot.db)
        lowered = current.lower()
        matches = [c for c in campaigns if lowered in c.name.lower()][:25]
        return [app_commands.Choice(name=c.name, value=c.name) for c in matches]

    @app_commands.command(
        name="payouts",
        description="Export approved views per creator/Whop account for a campaign (Admin only).",
    )
    @app_commands.describe(campaign_name="Campaign name to generate payouts for")
    @app_commands.autocomplete(campaign_name=_campaign_autocomplete)
    async def payouts(self, interaction: discord.Interaction, campaign_name: str) -> None:
        if not has_admin_role(interaction, self.bot.config.admin_role_id):
            await interaction.response.send_message(
                "❌ This command is restricted to administrators (`ADMIN_ROLE_ID`).",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)

        try:
            report = await get_campaign_payouts(self.bot.db, campaign_name)
        except CampaignNotFoundError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return

        if not report.rows:
            await interaction.followup.send(
                f"ℹ️ Campaign **{report.campaign.name}** has no `APPROVED` submissions yet.",
                ephemeral=True,
            )
            return

        lines: list[str] = []
        for row in report.rows[:20]:
            whop_label = f"`{row.whop_username}`" if row.whop_username else "⚠️ **MISSING WHOP**"
            lines.append(
                f"• <@{row.discord_id}> | Whop: {whop_label} | "
                f"{row.platform} `@{row.handle}` — "
                f"**{row.total_views:,}** views ({row.approved_submissions} clip(s))"
            )
        if len(report.rows) > 20:
            lines.append(f"*...and {len(report.rows) - 20} more rows in the attached CSV.*")

        embed = discord.Embed(
            title=f"💸 Payout Summary: {report.campaign.name}",
            description="\n".join(lines),
            color=discord.Color.gold() if report.missing_whop_discord_ids else discord.Color.green(),
        )
        embed.add_field(
            name="Totals",
            value=f"**{report.total_views:,}** approved views across **{report.total_approved_submissions}** clip(s)",
            inline=False,
        )

        if report.missing_whop_discord_ids:
            missing_mentions = ", ".join(f"<@{uid}>" for uid in report.missing_whop_discord_ids[:25])
            embed.add_field(
                name=f"⚠️ Missing Whop Username ({len(report.missing_whop_discord_ids)})",
                value=missing_mentions,
                inline=False,
            )

        csv_content = format_payouts_csv(report.rows)
        filename = f"{_slugify_filename(report.campaign.name)}_payouts.csv"
        csv_file = discord.File(io.BytesIO(csv_content.encode("utf-8")), filename=filename)

        await interaction.followup.send(embed=embed, file=csv_file, ephemeral=True)


async def setup(bot: ClippingBot) -> None:
    await bot.add_cog(PayoutsCog(bot))
