"""Persistent onboarding panel, creator hub, and interactive account-connection modals."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from cogs.accounts import VerifyBioView
from cogs.submissions import has_admin_role
from models import Platform
from services.tracking import (
    AccountAlreadyClaimedError,
    AccountAlreadyVerifiedError,
    get_user_whop,
    link_whop_username,
    list_user_accounts,
    register_pending_account,
)

if TYPE_CHECKING:
    from bot import ClippingBot

logger = logging.getLogger(__name__)


async def build_onboarding_hub_embed(bot: ClippingBot, discord_id: int) -> discord.Embed:
    """Build an ephemeral status summary of a creator's Whop and social accounts."""
    user = await get_user_whop(bot.db, discord_id)
    accounts = await list_user_accounts(bot.db, discord_id)

    whop_status = (
        f"✅ `{user.whop_username}`"
        if user and user.whop_username
        else "⚠️ Not connected yet"
    )

    if accounts:
        social_lines = []
        for account in accounts:
            if account.is_verified:
                status_text = "Verified"
                emoji = "✅"
            elif account.verification_status == "failed":
                status_text = f"Rejected — code: `{account.verification_code}`"
                emoji = "❌"
            elif account.verification_status == "needs_review":
                status_text = f"Pending staff review — code: `{account.verification_code}`"
                emoji = "🔎"
            else:
                status_text = f"Pending code: `{account.verification_code}`"
                emoji = "⏳"
            social_lines.append(
                f"{emoji} **{account.platform}** — `@{account.handle}` *({status_text})*"
            )
        socials_text = "\n".join(social_lines)
    else:
        socials_text = "⚠️ No social accounts connected yet."

    embed = discord.Embed(
        title="Creator Onboarding Hub",
        description=(
            "Connect your **Whop** payout username and at least one verified **Social** account "
            "(TikTok, Instagram, or YouTube) to submit clips to open campaigns."
        ),
        color=discord.Color.green() if (user and user.whop_username and any(a.is_verified for a in accounts)) else discord.Color.blurple(),
    )
    embed.add_field(name="💰 Whop Payout Account", value=whop_status, inline=False)
    embed.add_field(name="📱 Connected Socials", value=socials_text, inline=False)
    embed.set_footer(text="Use the buttons below to connect or refresh your status.")
    return embed


class ConnectAccountModal(discord.ui.Modal, title="Connect your account"):
    """Modal with a platform dropdown and @username input matching the Clippy-style UX."""

    def __init__(self) -> None:
        super().__init__()
        self.platform_select = discord.ui.Select(
            placeholder="Select a platform",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label="Connect TikTok",
                    value=Platform.TIKTOK.value,
                    emoji="🎵",
                ),
                discord.SelectOption(
                    label="Connect Instagram",
                    value=Platform.INSTAGRAM.value,
                    emoji="📸",
                ),
                discord.SelectOption(
                    label="Connect YouTube",
                    value=Platform.YOUTUBE.value,
                    emoji="▶️",
                ),
            ],
        )
        self.username_input = discord.ui.TextInput(
            placeholder="@username",
            max_length=255,
            required=True,
        )
        self.add_item(
            discord.ui.Label(
                text="Select a platform to connect your account",
                component=self.platform_select,
            )
        )
        self.add_item(
            discord.ui.Label(
                text="Enter your account name",
                component=self.username_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        bot: ClippingBot = interaction.client  # type: ignore[assignment]

        selected_platform = Platform(self.platform_select.values[0])
        raw_handle = str(self.username_input.value)

        try:
            account = await register_pending_account(
                bot.db,
                discord_id=interaction.user.id,
                platform=selected_platform,
                raw_handle=raw_handle,
            )
        except (ValueError, AccountAlreadyVerifiedError, AccountAlreadyClaimedError) as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        except Exception:
            logger.exception("Failed connecting %s account %s", selected_platform.value, raw_handle)
            await interaction.followup.send(
                "❌ Failed to create verification request. Please try again later.",
                ephemeral=True,
            )
            return

        embed = discord.Embed(
            title="Verify Your Bio",
            description=(
                f"To verify ownership of **@{account.handle}** on **{account.platform}**:\n\n"
                f"1. Add this 4-digit code anywhere in your public profile bio:\n"
                f"   **`{account.verification_code}`**\n"
                f"2. Save your bio, then click **Verify Bio** below."
            ),
            color=discord.Color.blurple(),
        )
        discord_username = (
            account.discord_username
            or getattr(interaction.user, "name", None)
            or f"Discord user {interaction.user.id}"
        )
        embed.set_footer(
            text=f"Requested by {discord_username} · Once verified, you may remove the code from your bio."
        )
        await interaction.followup.send(
            embed=embed,
            view=VerifyBioView(account.id),
            ephemeral=True,
        )


class ConnectWhopModal(discord.ui.Modal, title="Connect your Whop account"):
    """Modal for linking a creator's Whop username for payouts."""

    def __init__(self) -> None:
        super().__init__()
        self.whop_input = discord.ui.TextInput(
            placeholder="@whop_username",
            max_length=255,
            required=True,
        )
        self.add_item(
            discord.ui.Label(
                text="Enter your Whop username for payouts",
                component=self.whop_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        bot: ClippingBot = interaction.client  # type: ignore[assignment]
        raw_username = str(self.whop_input.value)

        try:
            user = await link_whop_username(
                bot.db,
                discord_id=interaction.user.id,
                raw_username=raw_username,
            )
        except ValueError as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        except Exception:
            logger.exception("Failed linking Whop username for user %s", interaction.user.id)
            await interaction.followup.send(
                "❌ Failed to save your Whop username. Please try again later.",
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            f"✅ Linked Whop username: **`{user.whop_username}`**.\n"
            "⚠️ Please double-check that this matches your exact Whop account — "
            "an inaccurate Whop username can delay payouts.",
            ephemeral=True,
        )


class OnboardingHubView(discord.ui.View):
    """Ephemeral hub with buttons to open the Social or Whop connection modals."""

    def __init__(self) -> None:
        super().__init__(timeout=300)

    @discord.ui.button(
        label="Connect Social",
        style=discord.ButtonStyle.primary,
        emoji="🔗",
    )
    async def connect_social(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await interaction.response.send_modal(ConnectAccountModal())

    @discord.ui.button(
        label="Connect Whop",
        style=discord.ButtonStyle.success,
        emoji="💰",
    )
    async def connect_whop(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await interaction.response.send_modal(ConnectWhopModal())

    @discord.ui.button(
        label="Refresh",
        style=discord.ButtonStyle.secondary,
        emoji="🔄",
    )
    async def refresh_status(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await interaction.response.defer()
        bot: ClippingBot = interaction.client  # type: ignore[assignment]
        embed = await build_onboarding_hub_embed(bot, interaction.user.id)
        await interaction.edit_original_response(embed=embed, view=self)


class OnboardingPanelView(discord.ui.View):
    """Persistent channel panel button that opens the ephemeral creator onboarding hub."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="Join & Start Earning",
        style=discord.ButtonStyle.success,
        emoji="💰",
        custom_id="onboarding:start",
    )
    async def start_onboarding(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        bot: ClippingBot = interaction.client  # type: ignore[assignment]
        embed = await build_onboarding_hub_embed(bot, interaction.user.id)
        await interaction.followup.send(
            embed=embed,
            view=OnboardingHubView(),
            ephemeral=True,
        )


class OnboardingCog(commands.Cog):
    """Admin command to post the persistent onboarding panel in a channel."""

    def __init__(self, bot: ClippingBot) -> None:
        self.bot = bot

    @app_commands.command(
        name="panel",
        description="Post the persistent creator onboarding panel in a channel (Admin only).",
    )
    @app_commands.describe(channel="Target channel (defaults to current channel)")
    async def panel(
        self,
        interaction: discord.Interaction,
        channel: discord.TextChannel | None = None,
    ) -> None:
        if not has_admin_role(interaction, self.bot.config.admin_role_id):
            await interaction.response.send_message(
                "❌ This command is restricted to administrators (`ADMIN_ROLE_ID`).",
                ephemeral=True,
            )
            return

        target = channel or interaction.channel
        if not isinstance(target, discord.abc.Messageable):
            await interaction.response.send_message(
                "❌ Cannot send messages to that channel.",
                ephemeral=True,
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        embed = discord.Embed(
            title="Creator Accounts",
            description=(
                "Connect your payout account and social profiles to unlock campaign access. "
                "Use the button below to open your private onboarding panel."
            ),
            color=discord.Color.blurple(),
        )
        embed.add_field(
            name="Get started",
            value="Link your Whop account, then verify at least one YouTube, TikTok, or Instagram profile.",
            inline=False,
        )
        embed.set_footer(text="Your account details and verification codes are only shown to you.")
        await target.send(embed=embed, view=OnboardingPanelView())
        await interaction.followup.send(
            f"✅ Posted the onboarding panel in {target.mention}.",
            ephemeral=True,
        )


async def setup(bot: ClippingBot) -> None:
    await bot.add_cog(OnboardingCog(bot))
