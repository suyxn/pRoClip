"""Entrypoint for the short-form video clipping agency Discord bot."""

from __future__ import annotations

import asyncio
import logging

import discord
from discord.ext import commands

from cogs.accounts import VerifyBioButton
from cogs.campaigns import CampaignJoinButton, CampaignStatusButton, CampaignSubmitButton
from cogs.onboarding import OnboardingPanelView
from cogs.submissions import ApproveVideoButton, RejectVideoButton
from config import Config, load_config
from services.verifier import PlatformVerifier
from supabase_client import SupabaseClient

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
)
logger = logging.getLogger("clipping_bot")


class ClippingBot(commands.Bot):
    """Discord Bot managing creator bio verification, clip submissions, and campaign view caps."""

    def __init__(self, config: Config, db: SupabaseClient, verifier: PlatformVerifier) -> None:
        intents = discord.Intents.default()
        super().__init__(command_prefix="!", intents=intents)
        self.config = config
        self.db = db
        self.verifier = verifier

    async def setup_hook(self) -> None:
        """Check Supabase connectivity, register views, load cogs, and sync commands."""
        await self.db.select("users", limit=1)
        logger.info("Connected to Supabase.")

        self.add_view(OnboardingPanelView())
        self.add_dynamic_items(
            VerifyBioButton,
            ApproveVideoButton,
            RejectVideoButton,
            CampaignJoinButton,
            CampaignStatusButton,
            CampaignSubmitButton,
        )

        for extension in (
            "cogs.accounts",
            "cogs.onboarding",
            "cogs.submissions",
            "cogs.campaigns",
            "cogs.payouts",
        ):
            await self.load_extension(extension)
            logger.info("Loaded extension: %s", extension)

        if self.config.guild_id:
            guild = discord.Object(id=self.config.guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            logger.info("Synced slash commands to guild %s.", self.config.guild_id)
        else:
            await self.tree.sync()
            logger.info("Synced global slash commands.")

    async def on_ready(self) -> None:
        logger.info("Logged in as %s (ID: %s)", self.user, self.user.id if self.user else "unknown")

    async def close(self) -> None:
        await super().close()
        await self.db.close()


async def main() -> None:
    config = load_config()
    db = SupabaseClient(config.supabase_url, config.supabase_service_role_key)
    verifier = PlatformVerifier.from_api_keys(youtube_api_key=config.youtube_api_key)
    bot = ClippingBot(config=config, db=db, verifier=verifier)

    async with bot:
        await bot.start(config.discord_token)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        logger.info("Shutting down bot.")
