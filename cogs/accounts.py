"""Discord commands and persistent UI for social account registration and bio verification."""

from __future__ import annotations

import logging
import re
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from models import Platform
from services.base import ProfileNotFoundError, ServiceError
from services.tracking import (
    AccountAlreadyClaimedError,
    AccountAlreadyVerifiedError,
    AccountNotFoundError,
    AccountOwnershipError,
    VerificationCodeNotFoundError,
    get_user_whop,
    link_whop_username,
    list_user_accounts,
    register_pending_account,
    verify_account_bio,
)

if TYPE_CHECKING:
    from bot import ClippingBot

logger = logging.getLogger(__name__)


class VerifyBioButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"verify_bio:(?P<account_id>\d+)",
):
    """Persistent button verifying the 4-digit code in a creator's public bio."""

    def __init__(self, account_id: int) -> None:
        super().__init__(
            discord.ui.Button(
                label="Verify Bio",
                style=discord.ButtonStyle.success,
                custom_id=f"verify_bio:{account_id}",
            )
        )
        self.account_id = account_id

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button,
        match: re.Match[str],
        /,
    ) -> VerifyBioButton:
        return cls(int(match.group("account_id")))

    async def callback(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        bot: ClippingBot = interaction.client  # type: ignore[assignment]

        try:
            account = await verify_account_bio(
                bot.db,
                discord_id=interaction.user.id,
                account_id=self.account_id,
                verifier=bot.verifier,
            )
        except (
            AccountNotFoundError,
            AccountOwnershipError,
            AccountAlreadyClaimedError,
            VerificationCodeNotFoundError,
            ProfileNotFoundError,
        ) as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        except ServiceError as exc:
            await interaction.followup.send(
                f"🔎 Your verification was saved for staff review because the public profile "
                f"bio could not be confirmed: {exc}",
                ephemeral=True,
            )
            return
        except Exception:
            logger.exception("Unexpected error during bio verification for account %s", self.account_id)
            await interaction.followup.send(
                "❌ An unexpected error occurred while verifying your bio. Please try again later.",
                ephemeral=True,
            )
            return

        await interaction.followup.send(
            f"✅ Verified **{account.platform}** account `@{account.handle}`! "
            f"{await _assign_reward_role(interaction, bot.config.reward_role_id)} "
            "You can now submit clips from this account using `/submit`.",
            ephemeral=True,
        )


async def _assign_reward_role(
    interaction: discord.Interaction,
    role_id: int | None,
) -> str:
    if role_id is None:
        logger.error("REWARD_ROLE_ID is not configured; verified user %s received no role", interaction.user.id)
        return "The reward role could not be assigned because it is not configured."

    guild = interaction.guild
    if guild is None:
        logger.error("Cannot assign reward role %s outside a guild", role_id)
        return "The reward role could not be assigned in this server."

    role = guild.get_role(role_id)
    if role is None:
        logger.error("Configured reward role %s was not found in guild %s", role_id, guild.id)
        return "The reward role could not be found; please contact a server administrator."

    try:
        member = (
            interaction.user
            if isinstance(interaction.user, discord.Member)
            else await guild.fetch_member(interaction.user.id)
        )
        if role in member.roles:
            return "Your reward role is already assigned."
        if not role.is_assignable():
            logger.error("Reward role %s is not assignable by the bot", role_id)
            return "Your account is verified, but the reward role is not assignable yet."
        await member.add_roles(role, reason="Social account bio verification completed")
    except discord.HTTPException:
        logger.exception(
            "Failed to assign reward role %s to verified Discord user %s",
            role_id,
            interaction.user.id,
        )
        return "Your account is verified, but Discord could not assign the reward role."

    return "Your reward role has been assigned."


class VerifyBioView(discord.ui.View):
    """Persistent view wrapper containing a single VerifyBioButton."""

    def __init__(self, account_id: int) -> None:
        super().__init__(timeout=None)
        self.add_item(VerifyBioButton(account_id))


class AccountsCog(commands.Cog):
    """Handles /register and /myaccounts creator social account commands."""

    def __init__(self, bot: ClippingBot) -> None:
        self.bot = bot

    @app_commands.command(
        name="register",
        description="Link a YouTube, TikTok, or Instagram account via 4-digit bio verification.",
    )
    @app_commands.describe(
        platform="Social platform of your creator account",
        username="Your handle/username (e.g. @creator or creator)",
    )
    @app_commands.choices(
        platform=[
            app_commands.Choice(name="YouTube", value=Platform.YOUTUBE.value),
            app_commands.Choice(name="TikTok", value=Platform.TIKTOK.value),
            app_commands.Choice(name="Instagram", value=Platform.INSTAGRAM.value),
        ]
    )
    async def register(
        self,
        interaction: discord.Interaction,
        platform: app_commands.Choice[str],
        username: str,
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        selected_platform = Platform(platform.value)

        try:
            account = await register_pending_account(
                self.bot.db,
                discord_id=interaction.user.id,
                platform=selected_platform,
                raw_handle=username,
            )
        except (ValueError, AccountAlreadyVerifiedError, AccountAlreadyClaimedError) as exc:
            await interaction.followup.send(f"❌ {exc}", ephemeral=True)
            return
        except Exception:
            logger.exception("Failed to register account %s on %s", username, selected_platform.value)
            await interaction.followup.send(
                "❌ Failed to create registration request. Please try again later.",
                ephemeral=True,
            )
            return

        embed = discord.Embed(
            title="Social Account Bio Verification",
            description=(
                f"To verify ownership of **@{account.handle}** on **{account.platform}**:\n\n"
                f"1. Add this 4-digit code anywhere in your public profile bio:\n"
                f"   **`{account.verification_code}`**\n"
                f"2. Save your profile bio, then click **Verify Bio** below."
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

    @app_commands.command(
        name="myaccounts",
        description="View your linked social media accounts and Whop payout status.",
    )
    async def myaccounts(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        accounts = await list_user_accounts(self.bot.db, interaction.user.id)
        user = await get_user_whop(self.bot.db, interaction.user.id)

        whop_line = (
            f"💰 **Whop Payout Account:** `{user.whop_username}`"
            if user and user.whop_username
            else "⚠️ **Whop Payout Account:** *Not linked — run `/linkwhop <username>`*"
        )

        if not accounts:
            await interaction.followup.send(
                f"{whop_line}\n\nYou haven't linked any social accounts yet. Use `/register` to link one!",
                ephemeral=True,
            )
            return

        lines: list[str] = [whop_line, ""]
        for acc in accounts:
            if acc.is_verified:
                lines.append(f"✅ **{acc.platform}** — `@{acc.handle}` *(Verified)*")
            elif acc.verification_status == "failed":
                lines.append(
                    f"❌ **{acc.platform}** — `@{acc.handle}` "
                    f"*(Rejected — code: `{acc.verification_code}`)*"
                )
            elif acc.verification_status == "needs_review":
                lines.append(
                    f"🔎 **{acc.platform}** — `@{acc.handle}` "
                    f"*(Pending staff review — code: `{acc.verification_code}`)*"
                )
            else:
                lines.append(
                    f"⏳ **{acc.platform}** — `@{acc.handle}` *(Pending — bio code: `{acc.verification_code}`)*"
                )

        embed = discord.Embed(
            title="Your Linked Accounts",
            description="\n".join(lines),
            color=discord.Color.green(),
        )
        await interaction.followup.send(embed=embed, ephemeral=True)

    @app_commands.command(
        name="linkwhop",
        description="Link your Whop username for campaign payouts.",
    )
    @app_commands.describe(whop_username="Your Whop username (e.g. @creator or creator)")
    async def linkwhop(
        self,
        interaction: discord.Interaction,
        whop_username: str,
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            user = await link_whop_username(
                self.bot.db,
                discord_id=interaction.user.id,
                raw_username=whop_username,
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

    @app_commands.command(
        name="mywhop",
        description="Check the Whop username currently linked to your Discord account.",
    )
    async def mywhop(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        user = await get_user_whop(self.bot.db, interaction.user.id)

        if not user or not user.whop_username:
            await interaction.followup.send(
                "⚠️ You do not have a Whop account linked yet. Run `/linkwhop <username>` to link one.",
                ephemeral=True,
            )
            return

        linked_ts = (
            f" (linked <t:{int(user.whop_linked_at.timestamp())}:R>)"
            if user.whop_linked_at
            else ""
        )
        await interaction.followup.send(
            f"💰 Your linked Whop username is **`{user.whop_username}`**{linked_ts}.",
            ephemeral=True,
        )


async def setup(bot: ClippingBot) -> None:
    await bot.add_cog(AccountsCog(bot))
