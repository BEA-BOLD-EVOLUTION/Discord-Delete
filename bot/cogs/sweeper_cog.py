"""Background sweep loop plus the manual ``/sweep`` command."""

from __future__ import annotations

import datetime as dt
import logging
from collections import defaultdict
from dataclasses import dataclass, field
from typing import get_args

import discord
from discord import app_commands
from discord.ext import commands, tasks

from .. import archive
from ..channels import SweepableChannel, grant_hint, missing_permissions
from ..db import ChannelRule, Database
from ..ui.config_panel import MODE_LABELS

log = logging.getLogger(__name__)

# Discord only allows bulk deletion of messages younger than 14 days.
BULK_DELETE_MAX_AGE = dt.timedelta(days=14)
BULK_DELETE_BATCH = 100

# Keeps the /sweep summary under Discord's 2000-character message limit.
MAX_PROBLEMS_SHOWN = 10

# System messages Discord never allows anyone to delete.
UNDELETABLE_TYPES = frozenset(
    {
        discord.MessageType.recipient_add,
        discord.MessageType.recipient_remove,
        discord.MessageType.call,
        discord.MessageType.channel_name_change,
        discord.MessageType.channel_icon_change,
        discord.MessageType.thread_starter_message,
    }
)


@dataclass
class SweepResult:
    archived: int = 0
    deleted: int = 0
    errors: int = 0
    # User-facing reasons a channel could not be swept.
    problems: list[str] = field(default_factory=list)
    # Whether granting the bot permissions would help.
    needs_permissions: bool = False

    def add(self, other: "SweepResult") -> None:
        self.archived += other.archived
        self.deleted += other.deleted
        self.errors += other.errors
        self.problems.extend(other.problems)
        self.needs_permissions |= other.needs_permissions


def build_summary(title: str, total: SweepResult, hint: str = "") -> str:
    """Render a sweep's outcome for the admin who ran it."""
    summary = (
        f"{title}\n"
        f"• Archived: **{total.archived}**\n"
        f"• Deleted: **{total.deleted}**"
    )
    if total.errors:
        summary += f"\n• Errors: **{total.errors}** (see logs)"
    if total.problems:
        summary += "\n\n⚠️ **Not swept:**"
        for problem in total.problems[:MAX_PROBLEMS_SHOWN]:
            summary += f"\n• {problem}"
        hidden = len(total.problems) - MAX_PROBLEMS_SHOWN
        if hidden > 0:
            summary += f"\n• …and {hidden} more"
    if total.needs_permissions and hint:
        summary += f"\n\n{hint}"
    return summary


class ClearConfirmView(discord.ui.View):
    """Confirmation for ``/clear``. Nothing is deleted until it's pressed."""

    def __init__(
        self, cog: "SweeperCog", channel: SweepableChannel, rule: ChannelRule
    ) -> None:
        super().__init__(timeout=60)
        self.cog = cog
        self.channel = channel
        self.rule = rule

    @discord.ui.button(label="Delete messages", style=discord.ButtonStyle.danger)
    async def confirm(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        # Stop first so a double-click can't start a second run.
        self.stop()
        await interaction.response.edit_message(
            content=f"🧹 Clearing {self.channel.mention}… Messages over 14 days "
            "old are deleted one at a time, so this can take a while.",
            view=None,
        )
        await self.cog.clear_channel(interaction, self.channel, self.rule)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(
        self, interaction: discord.Interaction, button: discord.ui.Button
    ) -> None:
        self.stop()
        await interaction.response.edit_message(
            content="Cancelled. Nothing was deleted.", view=None
        )


class SweeperCog(commands.Cog):
    def __init__(
        self,
        bot: commands.Bot,
        db: Database,
        interval_minutes: int,
        retention_days: int,
    ) -> None:
        self.bot = bot
        self.db = db
        self.retention_days = retention_days
        # Channels currently being swept — prevents a manual /sweep from
        # colliding with the scheduled sweep (double deletes / 404 churn).
        self._active_channels: set[int] = set()
        self.sweep_loop.change_interval(minutes=interval_minutes)

    async def cog_load(self) -> None:
        self.sweep_loop.start()
        self.purge_loop.start()

    async def cog_unload(self) -> None:
        self.sweep_loop.cancel()
        self.purge_loop.cancel()

    # -- scheduled loops --------------------------------------------------

    @tasks.loop(minutes=60)
    async def sweep_loop(self) -> None:
        rules = await self.db.list_all_enabled_rules()
        # Only sweep channels whose per-channel cadence (run_every) is due.
        now = dt.datetime.now(dt.timezone.utc)
        due = [rule for rule in rules if rule.is_due(now)]
        if not due:
            return

        # Group by guild so one guild's failure is isolated from the others.
        by_guild: dict[int, list[ChannelRule]] = defaultdict(list)
        for rule in due:
            by_guild[rule.guild_id].append(rule)

        log.info(
            "Scheduled sweep starting: %d due channel(s) across %d guild(s).",
            len(due),
            len(by_guild),
        )
        grand_total = SweepResult()
        for guild_id, guild_rules in by_guild.items():
            guild_total = SweepResult()
            try:
                for rule in guild_rules:
                    result = await self._run_sweep(rule)
                    guild_total.add(result)
                    # Record the run so the cadence clock resets for this channel.
                    await self.db.mark_rule_ran(rule.channel_id)
                    # Audit-log every channel where messages were actually removed.
                    if result.deleted > 0:
                        try:
                            await self.db.log_deletion(
                                guild_id=guild_id,
                                channel_id=rule.channel_id,
                                user_id=0,
                                user_name="[scheduled sweep]",
                                message_count=result.deleted,
                                deletion_type="scheduled",
                                criteria=(
                                    f"max_age={rule.max_age_seconds}s"
                                    f" mode={rule.mode}"
                                ),
                            )
                        except Exception:  # noqa: BLE001
                            log.exception(
                                "Failed to write deletion log for channel %d.",
                                rule.channel_id,
                            )
            except Exception:  # noqa: BLE001 - never let one guild break the loop
                log.exception("Unexpected error sweeping guild %d.", guild_id)
                guild_total.errors += 1
            log.info(
                "Guild %d sweep: archived=%d deleted=%d errors=%d",
                guild_id,
                guild_total.archived,
                guild_total.deleted,
                guild_total.errors,
            )
            grand_total.add(guild_total)

        log.info(
            "Scheduled sweep done: archived=%d deleted=%d errors=%d",
            grand_total.archived,
            grand_total.deleted,
            grand_total.errors,
        )

    @sweep_loop.before_loop
    async def _before_sweep(self) -> None:
        await self.bot.wait_until_ready()

    @tasks.loop(hours=24)
    async def purge_loop(self) -> None:
        """Daily purge of archived messages past the retention window."""
        purged = await self.db.purge_old_archives(self.retention_days)
        if purged:
            log.info(
                "Retention purge: removed %d archived message(s) older than %d days.",
                purged,
                self.retention_days,
            )

    @purge_loop.before_loop
    async def _before_purge(self) -> None:
        await self.bot.wait_until_ready()

    # -- core sweep -------------------------------------------------------

    async def _run_sweep(self, rule: ChannelRule) -> SweepResult:
        """Age out messages for a single channel rule. Never raises."""
        result = SweepResult()

        # Skip if this channel is already being swept (e.g. the scheduled sweep
        # is mid-run and a manual /sweep arrives) — avoids double deletes.
        if rule.channel_id in self._active_channels:
            log.info(
                "Channel %d is already being swept; skipping this run.",
                rule.channel_id,
            )
            result.problems.append(
                f"<#{rule.channel_id}>: another sweep is already running here."
            )
            return result
        self._active_channels.add(rule.channel_id)
        try:
            channel = self.bot.get_channel(rule.channel_id)
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(rule.channel_id)
                except (
                    discord.NotFound,
                    discord.Forbidden,
                    discord.HTTPException,
                ) as exc:
                    log.warning("Cannot access channel %d: %s", rule.channel_id, exc)
                    result.errors += 1
                    result.problems.append(
                        f"<#{rule.channel_id}>: I can't open this channel. "
                        "Check that I have **View Channel**."
                    )
                    result.needs_permissions = True
                    return result

            if not isinstance(channel, get_args(SweepableChannel)):
                result.errors += 1
                result.problems.append(
                    f"<#{rule.channel_id}>: this type of channel has no messages."
                )
                return result

            missing = missing_permissions(channel)
            if missing:
                log.warning(
                    "Channel %d not swept; missing permissions: %s",
                    rule.channel_id,
                    ", ".join(missing),
                )
                result.errors += 1
                result.problems.append(
                    f"<#{rule.channel_id}>: I'm missing **{', '.join(missing)}**."
                )
                result.needs_permissions = True
                return result

            try:
                # One cutoff for every post, so nothing sent mid-sweep is deleted.
                now = dt.datetime.now(dt.timezone.utc)
                targets = await self._targets(channel, rule)
            except discord.HTTPException as exc:
                log.warning("Cannot list posts in %d: %s", rule.channel_id, exc)
                result.errors += 1
                return result
            for target in targets:
                await self._sweep_messages(target, rule, now, result)
        finally:
            self._active_channels.discard(rule.channel_id)

        return result

    async def _targets(
        self, channel: SweepableChannel, rule: ChannelRule
    ) -> list[discord.abc.Messageable]:
        """The places holding this channel's messages.

        A forum has no messages of its own; they live in its posts. Archived
        posts are included, since Discord allows deleting messages in them.
        """
        if not isinstance(channel, discord.ForumChannel):
            return [channel]
        posts = {post.id: post for post in channel.threads}
        async for post in channel.archived_threads(limit=None):
            posts.setdefault(post.id, post)
        return [
            post
            for post in posts.values()
            if not (rule.skip_pinned and post.flags.pinned)
        ]

    async def _sweep_messages(
        self,
        channel: discord.abc.Messageable,
        rule: ChannelRule,
        now: dt.datetime,
        result: SweepResult,
    ) -> None:
        """Age out one place's messages, adding the outcome to ``result``."""
        cutoff = now - dt.timedelta(seconds=rule.max_age_seconds)
        recent_batch: list[discord.Message] = []

        try:
            async for message in channel.history(
                before=cutoff, limit=None, oldest_first=True
            ):
                if rule.skip_pinned and message.pinned:
                    continue
                if message.type in UNDELETABLE_TYPES:
                    continue

                if rule.mode == "archive_delete":
                    try:
                        await self.db.archive_message(archive.serialize(message))
                        result.archived += 1
                    except Exception:  # noqa: BLE001 - don't delete if archive failed
                        log.exception(
                            "Failed to archive message %d; skipping delete.",
                            message.id,
                        )
                        result.errors += 1
                        continue

                age = now - message.created_at
                if age < BULK_DELETE_MAX_AGE:
                    recent_batch.append(message)
                    if len(recent_batch) >= BULK_DELETE_BATCH:
                        result.deleted += await self._bulk_delete(
                            channel, recent_batch
                        )
                        recent_batch = []
                else:
                    outcome = await self._delete_one(message)
                    if outcome is True:
                        result.deleted += 1
                    elif outcome is False:
                        result.errors += 1
                    # outcome is None -> already gone; not counted.

                # Progress log for large backlogs (old messages delete slowly
                # one-by-one under Discord's rate limits).
                processed = result.deleted + result.errors
                if processed and processed % 250 == 0:
                    log.info(
                        "Channel %d sweep in progress: %d deleted so far.",
                        channel.id,
                        result.deleted,
                    )

            if recent_batch:
                result.deleted += await self._bulk_delete(channel, recent_batch)
        except discord.Forbidden:
            log.warning(
                "Missing permissions to read history in %d.", channel.id
            )
            result.errors += 1
            result.problems.append(f"<#{channel.id}>: Discord refused me access.")
            result.needs_permissions = True
        except discord.HTTPException as exc:
            log.warning(
                "HTTP error sweeping channel %d: %s", channel.id, exc
            )
            result.errors += 1

    async def _bulk_delete(
        self, channel: discord.abc.Messageable, messages: list[discord.Message]
    ) -> int:
        try:
            await channel.delete_messages(messages)
            return len(messages)
        except discord.HTTPException as exc:
            log.warning("Bulk delete failed (%s); falling back to per-message.", exc)
            deleted = 0
            for message in messages:
                if await self._delete_one(message):
                    deleted += 1
            return deleted

    async def _delete_one(self, message: discord.Message) -> bool | None:
        """Delete one message.

        Returns ``True`` if deleted, ``None`` if it was already gone (a 404 —
        common when a rate-limited delete actually succeeded server-side and the
        retry misses), and ``False`` on a real failure.
        """
        try:
            await message.delete()
            return True
        except discord.NotFound:
            return None
        except discord.HTTPException as exc:
            log.warning("Failed to delete message %d: %s", message.id, exc)
            return False

    # -- manual command ---------------------------------------------------

    @app_commands.command(
        name="sweep",
        description="Run the aging sweep now for one channel or the whole server.",
    )
    @app_commands.describe(
        channel="Sweep just this channel (defaults to all configured channels)."
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(administrator=True)
    async def sweep_now(
        self,
        interaction: discord.Interaction,
        channel: SweepableChannel | None = None,
    ) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)

        if channel is not None:
            rule = await self.db.get_rule(channel.id)
            if rule is None or not rule.enabled:
                await interaction.followup.send(
                    f"ℹ️ {channel.mention} has no active aging rule.", ephemeral=True
                )
                return
            rules = [rule]
        else:
            rules = await self.db.list_rules(
                interaction.guild_id, enabled_only=True
            )
            if not rules:
                await interaction.followup.send(
                    "ℹ️ No active aging rules in this server.", ephemeral=True
                )
                return

        total = SweepResult()
        for rule in rules:
            result = await self._run_sweep(rule)
            total.add(result)
            # A manual run also resets the channel's cadence clock.
            await self.db.mark_rule_ran(rule.channel_id)
            # Log the deletion for each channel that had messages removed.
            if result.deleted > 0:
                try:
                    await self.db.log_deletion(
                        guild_id=interaction.guild_id,
                        channel_id=rule.channel_id,
                        user_id=interaction.user.id,
                        user_name=str(interaction.user),
                        message_count=result.deleted,
                        deletion_type="manual",
                        criteria=f"max_age={rule.max_age_seconds}s mode={rule.mode}",
                    )
                except Exception:  # noqa: BLE001
                    log.exception(
                        "Failed to write deletion log for channel %d.", rule.channel_id
                    )

        summary = build_summary(
            f"🧹 Sweep complete across **{len(rules)}** channel(s):",
            total,
            grant_hint(self.bot.application_id, interaction.guild_id),
        )
        await interaction.followup.send(summary, ephemeral=True)

    @app_commands.command(
        name="clear",
        description="Delete all messages of any age in a channel, once. Asks you to confirm.",
    )
    @app_commands.describe(
        channel="The channel to empty.",
        mode="Whether to save a copy of the messages first.",
        include_pinned="Also delete pinned messages (default: no, pins are kept).",
    )
    @app_commands.choices(
        mode=[
            app_commands.Choice(name=label, value=value)
            for value, label in MODE_LABELS.items()
        ]
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(administrator=True)
    async def clear(
        self,
        interaction: discord.Interaction,
        channel: SweepableChannel,
        mode: app_commands.Choice[str],
        include_pinned: bool = False,
    ) -> None:
        missing = missing_permissions(channel)
        if missing:
            await interaction.response.send_message(
                f"⚠️ I can't clear {channel.mention}. I'm missing "
                f"**{', '.join(missing)}** there.\n"
                f"{grant_hint(self.bot.application_id, channel.guild.id)}",
                ephemeral=True,
            )
            return

        # A one-off rule that is never saved: age 0 matches every message.
        rule = ChannelRule(
            guild_id=channel.guild.id,
            channel_id=channel.id,
            max_age_seconds=0,
            mode=mode.value,
            skip_pinned=not include_pinned,
            enabled=True,
            run_every_seconds=0,
            last_run_at=None,
        )
        target = (
            "every message, **including pinned ones,**"
            if include_pinned
            else "every message **except pinned ones**"
        )
        copy = (
            f"A copy is kept in the bot's database for {self.retention_days} days."
            if mode.value == "archive_delete"
            else "**No copy is kept.**"
        )
        posts = (
            " The forum's posts will stay, but empty."
            if isinstance(channel, discord.ForumChannel)
            else ""
        )
        await interaction.response.send_message(
            f"⚠️ Delete {target} in {channel.mention}, however old or new? {copy} "
            f"This can't be undone in Discord.{posts}",
            view=ClearConfirmView(self, channel, rule),
            ephemeral=True,
        )

    async def clear_channel(
        self,
        interaction: discord.Interaction,
        channel: SweepableChannel,
        rule: ChannelRule,
    ) -> None:
        """Empty a channel after confirmation, then record and report it."""
        result = await self._run_sweep(rule)
        log.info(
            "Cleared channel %d: archived=%d deleted=%d errors=%d",
            channel.id,
            result.archived,
            result.deleted,
            result.errors,
        )
        if result.deleted > 0:
            try:
                await self.db.log_deletion(
                    guild_id=rule.guild_id,
                    channel_id=channel.id,
                    user_id=interaction.user.id,
                    user_name=str(interaction.user),
                    message_count=result.deleted,
                    deletion_type="manual",
                    criteria=f"all messages mode={rule.mode}",
                )
            except Exception:  # noqa: BLE001
                log.exception(
                    "Failed to write deletion log for channel %d.", channel.id
                )
        try:
            await interaction.followup.send(
                build_summary(
                    f"🧹 Finished clearing {channel.mention}:",
                    result,
                    grant_hint(self.bot.application_id, rule.guild_id),
                ),
                ephemeral=True,
            )
        except discord.HTTPException:
            # Discord only accepts replies for 15 minutes; /logs has the result.
            log.info("Could not report the finished clear of channel %d.", channel.id)

    async def cog_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        if isinstance(error, app_commands.MissingPermissions):
            needed = ", ".join(
                name.replace("_", " ").title() for name in error.missing_permissions
            )
            message = f"🚫 You need the **{needed}** permission to do that."
        else:
            log.exception("Unhandled app command error", exc_info=error)
            message = "⚠️ Something went wrong handling that command."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)


async def setup(bot: commands.Bot) -> None:  # pragma: no cover - wired in main
    await bot.add_cog(
        SweeperCog(
            bot,
            bot.db,
            bot.sweep_interval_minutes,
            bot.archive_retention_days,
        )
    )
