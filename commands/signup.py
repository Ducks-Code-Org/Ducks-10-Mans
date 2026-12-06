"Starts the signup process for a new match."

import asyncio
import logging
import random

import aiohttp
import discord
from discord.ext import commands

from commands import BotCommands
from commands.report import cleanup_match_resources
from database import users
from game.identity import canonical_riot_id, ensure_current_riot_identity
from game.nicknames import clear_member_nickname, sync_member_nickname
from game.ranks import SSR_NAME
from game.recent_queue import get_recent_queue, pingrecent_message
from services.riot_api import (
    get_account_by_puuid,
    riot_account_exists_async,
)
from views import release_match_resources
from views.signup_view import SignupView

log = logging.getLogger(__name__)

# Riot ID shown for players whose account vanished from Riot's side (account
# deleted, region migrated, or Riot data corruption). Their MMR stats are
# preserved — only the link is unset — and are restored as soon as they
# re-link with `/linkriot` (which matches on discord_id and keeps the mmr doc).
UNLINKED_NAME = "N/A"
UNLINKED_TAG = "N/A"

# Default hierarchy slot when Supersonic Radiant does not exist yet.
MATCH_ROLE_FALLBACK_POSITION = 5


def _match_role_position(guild) -> int:
    """Role position just above Supersonic Radiant, capped below the bot.

    The match role is hoisted and should sort above the rank ladder while a
    match is being set up. Discord only lets the bot move roles below its own
    top role, so a bot role that is too low degrades to the highest slot the
    bot can manage rather than failing the signup.
    """
    ssr = discord.utils.get(getattr(guild, "roles", []), name=SSR_NAME)
    position = ssr.position + 1 if ssr is not None else MATCH_ROLE_FALLBACK_POSITION
    top_role = getattr(getattr(guild, "me", None), "top_role", None)
    if top_role is None:
        return position
    if ssr is not None and top_role.position <= ssr.position:
        log.warning(
            "Bot role is below %s; match role cannot sort above it",
            SSR_NAME,
        )
    return min(position, top_role.position - 1)


def _unlink_user(doc) -> str:
    """Unset a dead Riot link but keep the player's MMR stats.

    The user doc keeps its discord_id but name/tag/puuid are dropped, so the
    player shows as N/A on leaderboards and cannot rejoin the queue (signup
    requires a linked Riot ID) until they run `/linkriot Name#Tag` again.
    `/linkriot` updates the same users doc keyed by discord_id, so the
    historic mmr_data doc (keyed by player_id) is picked up automatically —
    nothing is deleted and no stats are lost.
    Returns the now-dead Riot ID string for the purge announcement.
    """
    discord_id = str(doc.get("discord_id"))
    name = (doc.get("name") or "").strip()
    tag = (doc.get("tag") or "").strip()
    riot_id = f"{name}#{tag}"
    users.update_one(
        {"_id": doc["_id"]},
        {
            "$unset": {
                "name": "",
                "tag": "",
                "puuid": "",
                "riot_display_name": "",
            },
            "$set": {"discord_id": discord_id},
        },
    )
    log.info(
        "Unlinked dead Riot ID %s (%s); MMR stats preserved until re-link",
        riot_id,
        discord_id,
    )
    return riot_id


def _kick_from_queue(bot, discord_id: str) -> None:
    """Remove a purged player from any active signup queue, if present."""
    if not bot.signup_active:
        return
    if discord_id in [p["id"] for p in bot.queue]:
        bot.queue = [p for p in bot.queue if p["id"] != discord_id]
        view = getattr(bot, "signup_view", None)
        if view is not None:
            view.sign_up_button.label = f"Sign Up ({len(bot.queue)}/10)"
            log.info("Kicked purged player from queue (%s)", discord_id)
            # The signup message is refreshed by the periodic refresh task
            # and again after the background purge completes.


async def purge_invalid_riot_ids(bot=None) -> list[str]:
    """Unlink Riot accounts that no longer exist on Riot's side.

    All account checks are issued in parallel against the API. Returns the
    display names of the unlinked players. Inconclusive checks (network/API
    errors) are skipped so flaky API responses never purge data.

    A confirmed 404 on the stored Riot ID no longer deletes anything right
    away: the stored puuid is checked first, and when it still resolves the
    link is treated as a rename and refreshed (issue #182). Only an account
    that is gone entirely (no puuid or puuid also 404s) is unlinked: the
    Riot ID fields are cleared but the player's MMR stats are kept — they
    reappear (restored) as soon as they re-link with `/linkriot`.
    """
    docs = [
        doc
        for doc in users.find()
        if (doc.get("name") or "").strip() and (doc.get("tag") or "").strip()
    ]
    if not docs:
        return []

    log.info("Checking %s linked Riot ID(s) for validity", len(docs))
    removed: list[str] = []
    async with aiohttp.ClientSession() as session:
        # One shared semaphore caps concurrent API calls so we don't hit rate limits.
        sem = asyncio.Semaphore(5)

        async def check(doc):
            async with sem:
                return await riot_account_exists_async(
                    session, doc.get("name"), doc.get("tag")
                )

        results = await asyncio.gather(*(check(doc) for doc in docs))

    for doc, exists in zip(docs, results):
        # exists is False only on a confirmed 404; None (inconclusive) and
        # True (account exists) both keep the link.
        if exists is not False:
            continue
        # The stored Riot ID is gone — but that's what a rename looks like.
        # Resolve via puuid before destroying any stats (issue #182).
        puuid = (doc.get("puuid") or "").strip()
        if puuid:
            try:
                acc = await get_account_by_puuid(session, puuid)
            except Exception as e:
                # Network/API errors are inconclusive, never "account gone";
                # keep the link so a flaky response can't wipe stats.
                log.warning("PUUID resolve failed for %s during purge: %s", puuid, e)
                continue
            if acc and acc.get("gameName") and acc.get("tagLine"):
                new_name = acc["gameName"].lower().strip()
                new_tag = acc["tagLine"].lower().strip()
                users.update_one(
                    {"_id": doc["_id"]},
                    {
                        "$set": {
                            "name": new_name,
                            "tag": new_tag,
                            "puuid": puuid,
                            "riot_display_name": canonical_riot_id(
                                acc, acc["gameName"], acc["tagLine"]
                            ),
                        }
                    },
                )
                log.info(
                    "Riot ID renamed: %s#%s -> %s#%s (%s); stats preserved",
                    doc.get("name"),
                    doc.get("tag"),
                    new_name,
                    new_tag,
                    doc.get("discord_id"),
                )
                continue
        discord_id = str(doc.get("discord_id"))
        if bot is not None:
            _kick_from_queue(bot, discord_id)
            # Clear before the doc loses its Riot ID, so only a nickname that
            # still carries that ID is removed (flag-gated).
            for guild in getattr(bot, "guilds", []):
                try:
                    await clear_member_nickname(guild, discord_id)
                except Exception as e:
                    log.error(
                        "Nickname clear failed for %s: %s", discord_id, e, exc_info=e
                    )
        removed.append(_unlink_user(doc))

    return removed


async def _run_background_purge(bot, ctx) -> None:
    """Background purge that refreshes the signup message afterwards."""
    try:
        removed = await purge_invalid_riot_ids(bot)
        if removed:
            try:
                await ctx.send(
                    "Unlinked "
                    + ", ".join(f"`{r}`" for r in removed)
                    + " (Riot account no longer exists). Their stats are kept; "
                    "re-link with `/linkriot Name#Tag` to play again."
                )
            except discord.HTTPException:
                pass
            view = getattr(bot, "signup_view", None)
            if view is not None and view.bot.current_signup_message:
                try:
                    await view.bot.current_signup_message.edit(
                        embed=view.get_signup_embed(), view=view
                    )
                except discord.HTTPException:
                    pass
    except asyncio.CancelledError:
        # A new signup or !cancel superseded this purge run; stop quietly.
        raise
    except Exception as e:
        log.error("Background purge failed: %s", e, exc_info=e)


def cancel_background_purge(bot) -> None:
    """Cancel any in-flight background Riot-ID purge task."""
    task = getattr(bot, "background_purge_task", None)
    if task is not None and not task.done():
        task.cancel()
    bot.background_purge_task = None


async def setup(bot):
    if not hasattr(bot, "signup_lock"):
        bot.signup_lock = asyncio.Lock()
    await bot.add_cog(SignupCommand(bot))
    await bot.add_cog(PingRecentCommand(bot))


class SignupCommand(BotCommands):
    @commands.hybrid_command(
        name="signup",
        description="Start a new 10 mans signup session",
    )
    async def signup(self, ctx):
        # Acknowledge the interaction before any slow work (Riot identity
        # refresh, stale cleanup, channel/role creation — all multi-second).
        # Without this, the 3-second interaction deadline (Discord 10062)
        # kills the token and every later ctx.send fails; with it, all later
        # sends ride the long-lived followup webhook.
        #
        # The defer must be public: Discord's first follow-up edits this
        # placeholder, and it keeps the defer's ephemeral state. An ephemeral
        # defer would make every first reply — including "Queue started!" and
        # every refusal — sender-only.
        await ctx.defer(ephemeral=False)
        # Every /signup call must leave a publicly visible reply, including
        # refusals; an ephemeral-only rejection is invisible to the channel.
        async with self.bot.signup_lock:
            if not await ensure_perms(ctx):
                return

            if self.bot.signup_active:
                await ctx.send("A signup is already in progress.")
                return

            if self.bot.match_not_reported:
                await ctx.send("Report the last match before starting another one.")
                return

            # A stale purge from a previous signup may still be hogging the
            # rate-limit budget; drop it now that we know we're proceeding.
            cancel_background_purge(self.bot)

            ok, msg, _db_user = await ensure_current_riot_identity(ctx.author.id)
            if not ok:
                await ctx.send(msg)
                return

            self.bot.load_mmr_data()
            log.debug("Reloaded MMR data at start of signup")

            # Riot may have reported a changed Riot ID during the identity
            # refresh; keep the managed nickname current (flag-gated).
            try:
                await sync_member_nickname(self.bot, ctx.guild, ctx.author.id)
            except Exception as e:
                log.error(
                    "Nickname sync failed for %s: %s",
                    ctx.author.id,
                    e,
                    exc_info=e,
                )

            # Refuse to touch match resources owned by a LIVE setup cycle.
            # Between the queue filling and the report, every flag !signup
            # checks is False (signup_active flipped False by finalize_signup,
            # match_not_reported/match_ongoing only set when the map vote
            # ends) — a second !signup in that window would otherwise treat
            # the live match channel/role as stale leftovers and delete them
            # out from under the running match setup, deadlocking both
            # signups (issue #218). Resources whose generation doesn't match
            # the current one are genuinely stale (bot restarted mid-match,
            # report never ran) and still get cleaned up below.
            if (
                self.bot.match_channel is not None
                or self.bot.match_role is not None
                or self.bot.current_teams_message is not None
            ):
                if self.bot.match_setup_generation == self.bot.setup_generation:
                    await ctx.send(
                        "A match is being set up right now (voting/draft in "
                        "progress). Wait for it to finish, report it, or use "
                        "`/cancel` to abort it."
                    )
                    return
                log.warning(
                    "Stale match resources found at signup: channel=%r role=%r — cleaning up",
                    self.bot.match_channel,
                    self.bot.match_role,
                )
                await cleanup_match_resources(self.bot, cancelled=True)
                self.bot.current_teams_message = None

        # Fire off the invalid-Riot-ID purge in the background so the signup
        # isn't blocked by the (potentially slow) round of API checks. It
        # removes purged players from the queue as they're detected.
        self.bot.background_purge_task = asyncio.create_task(
            _run_background_purge(self.bot, ctx)
        )

        # Reset all match related states
        # Bump the setup generation so any stale views from a previous
        # match-setup cycle are invalidated.
        self.bot.setup_generation += 1
        # Stamp the new match resources with this cycle's generation.
        self.bot.match_setup_generation = self.bot.setup_generation
        self.bot.signup_active = True
        self.bot.queue = []
        self.bot.captain1 = None
        self.bot.captain2 = None
        self.bot.team1 = []
        self.bot.team2 = []
        self.bot.chosen_mode = None
        self.bot.selected_map = None

        self.bot.match_name = f"match-{random.randrange(1, 10**4):04}"
        log.info("Starting signup for %s", self.bot.match_name)

        try:
            self.bot.match_role = await ctx.guild.create_role(
                name=self.bot.match_name, hoist=True
            )
            position = _match_role_position(ctx.guild)
            if position > 0:
                try:
                    await ctx.guild.edit_role_positions(
                        positions={self.bot.match_role: position}
                    )
                except (discord.Forbidden, discord.HTTPException) as e:
                    log.warning(
                        "Could not position match role %s at %s: %s",
                        self.bot.match_name,
                        position,
                        e,
                    )

            match_channel_permissions = {
                ctx.guild.default_role: discord.PermissionOverwrite(
                    send_messages=False
                ),
                self.bot.match_role: discord.PermissionOverwrite(send_messages=True),
            }

            self.bot.match_channel = await ctx.guild.create_text_channel(
                name=self.bot.match_name,
                category=ctx.channel.category,
                position=0,
                overwrites=match_channel_permissions,
            )

            self.bot.signup_view = SignupView(ctx, self.bot)

            self.bot.current_signup_message = await self.bot.match_channel.send(
                embed=self.bot.signup_view.get_signup_embed(), view=self.bot.signup_view
            )

            await ctx.send(
                f"Queue started! Signup: <#{self.bot.match_channel.id}>", silent=True
            )
        except Exception as e:
            # Cleanup: delete whatever was created, then forget the deleted
            # refs so the next /signup sees no stale leftovers (issue #259).
            self.bot.signup_active = False
            if getattr(self.bot, "match_role", None):
                try:
                    await self.bot.match_role.delete()
                except discord.HTTPException:
                    pass
            if getattr(self.bot, "match_channel", None):
                try:
                    await self.bot.match_channel.delete()
                except discord.HTTPException:
                    pass
            release_match_resources(self.bot)
            log.error("Error setting up queue: %s", e, exc_info=e)
            await ctx.send("Could not start the queue; the error has been logged.")
            return

        # Auto-signup the /signup runner: they've already verified their Riot
        # identity above, so their doc is passed straight through (no second
        # API round-trip). Failures just surface as a normal reply.
        author_id = str(ctx.author.id)
        added = await self.bot.signup_view.signup_player(
            author_id,
            ctx.author.name,
            guild=ctx.guild,
            verified_user=_db_user,
            notify=lambda msg: ctx.send(msg, ephemeral=True),
            channel=ctx.channel,
        )
        # Only confirm when the add actually survived; a !cancel landing on
        # any of signup_player's awaits returns False and has already sent
        # its own cancellation notice (issue #236).
        if added:
            await ctx.send(
                f"You have been automatically added to the queue! ({len(self.bot.queue)}/10)",
                ephemeral=True,
            )


async def ensure_perms(ctx) -> bool:
    me = ctx.guild.me
    missing = []
    if not me.guild_permissions.manage_roles:
        missing.append("Manage Roles")
    if not me.guild_permissions.manage_channels:
        missing.append("Manage Channels")
    if missing:
        await ctx.send(
            f"I need the following permissions in this server: {', '.join(missing)}"
        )
        return False
    return True


class PingRecentCommand(BotCommands):
    @commands.hybrid_command(
        name="pingrecent",
        description="Ping everyone who was in the most recently cancelled/finished queue",
    )
    async def pingrecent(self, ctx):
        """Pings everyone who was in the most recently cancelled/finished queue."""
        recent_ids, cancelled = get_recent_queue()
        if not recent_ids:
            await ctx.send("No recent queue found to ping.", ephemeral=True)
            return
        log.info("%s pinged %s recent queue player(s)", ctx.author, len(recent_ids))
        await ctx.send(pingrecent_message(recent_ids, cancelled))
