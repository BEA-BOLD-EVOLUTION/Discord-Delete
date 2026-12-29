"""Every command and the setup panel must be administrator-only."""

from types import SimpleNamespace

import discord
import pytest

from bot.cogs.config_cog import ConfigCog
from bot.cogs.logs_cog import LogsCog
from bot.cogs.sweeper_cog import SweeperCog
from bot.ui.config_panel import ConfigPanelView, PanelState

ADMIN = discord.Permissions.all()
# Every permission except Administrator is still not enough.
NOT_ADMIN = discord.Permissions.all()
NOT_ADMIN.administrator = False


def _top_level():
    return [
        command
        for cog in (ConfigCog, LogsCog, SweeperCog)
        for command in cog.__cog_app_commands__
    ]


def _runnable():
    for command in _top_level():
        if isinstance(command, discord.app_commands.Group):
            yield from command.walk_commands()
        else:
            yield command


def test_all_commands_are_covered():
    assert {c.qualified_name for c in _runnable()} == {
        "aging set",
        "aging disable",
        "aging status",
        "aging list",
        "setup",
        "sweep",
        "clear",
        "logs",
    }


@pytest.mark.parametrize("command", _top_level(), ids=lambda c: c.name)
def test_commands_are_hidden_from_non_admins(command):
    assert command.default_permissions == discord.Permissions(administrator=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("command", list(_runnable()), ids=lambda c: c.qualified_name)
async def test_commands_refuse_non_admins(command):
    # Servers can override visibility, so the bot must enforce this itself.
    (check,) = [c for c in command.checks if "has_permissions" in c.__qualname__]

    async def run(permissions):
        return await discord.utils.maybe_coroutine(
            check, SimpleNamespace(permissions=permissions)
        )

    assert await run(ADMIN) is True
    with pytest.raises(discord.app_commands.MissingPermissions):
        await run(NOT_ADMIN)


@pytest.mark.asyncio
@pytest.mark.parametrize("permissions,allowed", [(ADMIN, True), (NOT_ADMIN, False)])
async def test_setup_panel_refuses_non_admins(permissions, allowed):
    sent = []

    async def send_message(text, **kwargs):
        sent.append(text)

    interaction = SimpleNamespace(
        user=SimpleNamespace(id=1, guild_permissions=permissions),
        response=SimpleNamespace(send_message=send_message),
    )
    view = ConfigPanelView(None, 111, 1, PanelState())
    assert await view.interaction_check(interaction) is allowed
    assert bool(sent) is not allowed
