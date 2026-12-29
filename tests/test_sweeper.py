"""No-network tests for the sweeper's per-message delete outcomes."""

from types import SimpleNamespace

import discord
import pytest

from bot.cogs.sweeper_cog import SweeperCog, SweepResult, missing_permissions


def _make_cog():
    # Bypass __init__ (which touches the tasks loop); we only exercise _delete_one.
    return SweeperCog.__new__(SweeperCog)


def _fake_message(delete_exc=None):
    async def delete():
        if delete_exc is not None:
            raise delete_exc

    return SimpleNamespace(id=123, delete=delete)


@pytest.mark.asyncio
async def test_delete_one_success_returns_true():
    cog = _make_cog()
    assert await cog._delete_one(_fake_message()) is True


@pytest.mark.asyncio
async def test_delete_one_not_found_returns_none():
    # A 404 means the message is already gone — not a failure.
    exc = discord.NotFound(
        SimpleNamespace(status=404, reason="Not Found"), "Unknown Message"
    )
    cog = _make_cog()
    assert await cog._delete_one(_fake_message(delete_exc=exc)) is None


@pytest.mark.asyncio
async def test_delete_one_http_error_returns_false():
    exc = discord.HTTPException(
        SimpleNamespace(status=500, reason="Server Error"), "boom"
    )
    cog = _make_cog()
    assert await cog._delete_one(_fake_message(delete_exc=exc)) is False


class FakeTextChannel(discord.TextChannel):
    """A TextChannel with fixed permissions and an empty history."""

    __slots__ = ("perms", "history_read")

    def __init__(self, perms):
        self.id = 222
        self.guild = SimpleNamespace(me=object())
        self.perms = perms
        self.history_read = False

    def permissions_for(self, member):
        return self.perms

    async def history(self, **kwargs):
        self.history_read = True
        for message in ():
            yield message


ALL_REQUIRED = {
    "view_channel": True,
    "read_message_history": True,
    "manage_messages": True,
}


async def _sweep(channel):
    cog = _make_cog()
    cog._active_channels = set()
    cog.bot = SimpleNamespace(get_channel=lambda _id: channel)
    rule = SimpleNamespace(
        channel_id=222, max_age_seconds=60, mode="delete", skip_pinned=True
    )
    result = await cog._run_sweep(rule)
    assert cog._active_channels == set()
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "denied,label",
    [
        ("view_channel", "View Channel"),
        ("read_message_history", "Read Message History"),
        ("manage_messages", "Manage Messages"),
    ],
)
async def test_sweep_reports_missing_permission(denied, label):
    channel = FakeTextChannel(discord.Permissions(**{**ALL_REQUIRED, denied: False}))
    result = await _sweep(channel)
    assert result.errors == 1
    assert result.problems == [f"<#222>: I'm missing **{label}**."]
    assert channel.history_read is False


@pytest.mark.asyncio
async def test_sweep_runs_with_required_permissions():
    channel = FakeTextChannel(discord.Permissions(**ALL_REQUIRED))
    result = await _sweep(channel)
    assert result == SweepResult()
    assert channel.history_read is True


def test_administrator_has_every_required_permission():
    # permissions_for() resolves Administrator to all permissions.
    assert missing_permissions(discord.Permissions.all()) == []


@pytest.mark.asyncio
async def test_sweep_command_shows_missing_permission():
    sent = []

    async def noop(*args, **kwargs):
        pass

    async def send(text, **kwargs):
        sent.append(text)

    async def list_rules(guild_id, enabled_only):
        return [SimpleNamespace(channel_id=i) for i in range(12)]

    async def run_sweep(rule):
        return SweepResult(errors=1, problems=[f"<#{rule.channel_id}>: nope"])

    cog = _make_cog()
    cog.db = SimpleNamespace(list_rules=list_rules, mark_rule_ran=noop)
    cog._run_sweep = run_sweep
    interaction = SimpleNamespace(
        guild_id=111,
        response=SimpleNamespace(defer=noop),
        followup=SimpleNamespace(send=send),
    )
    await SweeperCog.sweep_now.callback(cog, interaction)
    assert "Not swept" in sent[0]
    assert "<#0>: nope" in sent[0]
    assert "…and 2 more" in sent[0]
