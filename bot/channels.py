"""Which channels can be swept, and the permissions the bot needs in them."""

from __future__ import annotations

from typing import Union

import discord

# Every channel that holds messages. Discord's slash-command and menu pickers
# are both built from these, so they always offer the same channels.
SweepableChannel = Union[
    discord.TextChannel,  # also announcement channels
    discord.VoiceChannel,
    discord.StageChannel,
    discord.ForumChannel,  # also media channels
    discord.Thread,
]
SWEEPABLE_TYPES = [
    discord.ChannelType.text,
    discord.ChannelType.news,
    discord.ChannelType.voice,
    discord.ChannelType.stage_voice,
    discord.ChannelType.forum,
    discord.ChannelType.media,
    discord.ChannelType.news_thread,
    discord.ChannelType.public_thread,
    discord.ChannelType.private_thread,
]

# Without Read Message History, Discord returns an empty history instead of an
# error, so permissions must be checked upfront.
_REQUIRED = {
    "view_channel": "View Channel",
    "read_message_history": "Read Message History",
    "manage_messages": "Manage Messages",
}
# Discord also requires Connect to read a voice channel's messages.
_REQUIRED_VOICE = {**_REQUIRED, "connect": "Connect"}

# Everything the bot needs across all channel types, for the invite link.
BOT_PERMISSIONS = discord.Permissions(**dict.fromkeys(_REQUIRED_VOICE, True))


def missing_permissions(channel: SweepableChannel) -> list[str]:
    """Display names of the permissions a sweep needs but doesn't have."""
    voice = isinstance(channel, (discord.VoiceChannel, discord.StageChannel))
    try:
        permissions = channel.permissions_for(channel.guild.me)
    except discord.ClientException:
        # A thread whose parent channel the bot can't see.
        return [_REQUIRED["view_channel"]]
    return [
        label
        for name, label in (_REQUIRED_VOICE if voice else _REQUIRED).items()
        if not getattr(permissions, name)
    ]


def grant_hint(client_id: int | None, guild_id: int) -> str:
    """How an admin can grant the bot its permissions in one click.

    A bot can't grant itself permissions; Discord requires an admin to approve.
    """
    if client_id is None:
        return ""
    url = discord.utils.oauth_url(
        client_id,
        permissions=BOT_PERMISSIONS,
        guild=discord.Object(id=guild_id),
        scopes=("bot", "applications.commands"),
        disable_guild_select=True,
    )
    return (
        f"🔧 [Grant the bot its permissions](<{url}>). If a channel still doesn't "
        "work, its own permission settings are blocking the bot."
    )


def permission_warning(channel: SweepableChannel, client_id: int | None) -> str:
    """A warning to append after saving a rule, or an empty string."""
    missing = missing_permissions(channel)
    if not missing:
        return ""
    return (
        f"\n\n⚠️ Cleanup won't work yet: I'm missing **{', '.join(missing)}** in "
        f"{channel.mention}.\n{grant_hint(client_id, channel.guild.id)}"
    )
