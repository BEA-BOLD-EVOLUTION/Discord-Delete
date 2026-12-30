"""Every channel type is offered everywhere, with the right permissions."""

from pathlib import Path
from types import SimpleNamespace

import discord
import pytest

from bot.channels import (
    BOT_PERMISSIONS,
    SWEEPABLE_TYPES,
    grant_hint,
    missing_permissions,
    permission_warning,
)
from bot.cogs.config_cog import ConfigCog
from bot.cogs.sweeper_cog import SweeperCog
from bot.ui.config_panel import ConfigPanelView, PanelState

NO_MESSAGES = {"private", "group", "category"}
BASIC = {"view_channel": True, "read_message_history": True, "manage_messages": True}


def _channel(cls, permissions=None, error=None):
    def permissions_for(self, member):
        if error is not None:
            raise error
        return permissions

    fake = type("Fake", (cls,), {"permissions_for": permissions_for, "__slots__": ()})
    channel = fake.__new__(fake)
    channel.id = 222
    channel.guild = SimpleNamespace(me=object(), id=111)
    return channel


def test_every_server_channel_type_with_messages_is_supported():
    expected = {t for t in discord.ChannelType if t.name not in NO_MESSAGES}
    assert set(SWEEPABLE_TYPES) == expected


def test_pickers_offer_every_type():
    tree = discord.app_commands.CommandTree(
        discord.Client(intents=discord.Intents.none())
    )
    expected = {t.value for t in SWEEPABLE_TYPES}
    commands = [
        SweeperCog.sweep_now,
        SweeperCog.clear,
        ConfigCog.setup_panel,
        ConfigCog.set_rule,
        ConfigCog.disable_rule,
        ConfigCog.status,
    ]
    for command in commands:
        (option,) = [
            o for o in command.to_dict(tree)["options"] if o["name"] == "channel"
        ]
        assert set(option["channel_types"]) == expected, command.name
    menu = ConfigPanelView(None, 111, 1, PanelState()).channel_select
    assert set(menu.to_component_dict()["channel_types"]) == expected


@pytest.mark.parametrize(
    "cls,missing",
    [
        (discord.TextChannel, []),
        (discord.ForumChannel, []),
        (discord.VoiceChannel, ["Connect"]),
        (discord.StageChannel, ["Connect"]),
    ],
)
def test_only_voice_channels_need_connect(cls, missing):
    assert missing_permissions(_channel(cls, discord.Permissions(**BASIC))) == missing


def test_thread_with_hidden_parent_reports_view_channel():
    channel = _channel(discord.Thread, error=discord.ClientException("no parent"))
    assert missing_permissions(channel) == ["View Channel"]


def test_warning_only_when_permissions_are_missing():
    allowed = _channel(discord.TextChannel, discord.Permissions.all())
    assert permission_warning(allowed, 5) == ""
    denied = _channel(discord.TextChannel, discord.Permissions.none())
    warning = permission_warning(denied, 5)
    assert "Manage Messages" in warning
    assert f"permissions={BOT_PERMISSIONS.value}" in warning


def test_grant_link_never_asks_for_administrator():
    assert BOT_PERMISSIONS.administrator is False
    assert "guild_id=111" in grant_hint(5, 111)


def test_readme_invite_matches_required_permissions():
    readme = Path(__file__).parent.parent.joinpath("README.md").read_text("utf-8")
    assert f"permissions={BOT_PERMISSIONS.value}\n" in readme
