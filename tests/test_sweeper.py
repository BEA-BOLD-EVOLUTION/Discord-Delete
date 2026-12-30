"""No-network tests for the sweeper's per-message delete outcomes."""

import datetime as dt
from types import SimpleNamespace

import discord
import pytest

from bot.cogs.sweeper_cog import (
    ClearConfirmView,
    SweeperCog,
    SweepResult,
)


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
        self.guild = SimpleNamespace(me=object(), id=111)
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
        return SweepResult(
            errors=1,
            problems=[f"<#{rule.channel_id}>: nope"],
            needs_permissions=True,
        )

    cog = _make_cog()
    cog.bot = SimpleNamespace(application_id=5)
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
    assert "client_id=5" in sent[0] and "guild_id=111" in sent[0]
    assert len(sent[0]) < 2000


class ClearableChannel(FakeTextChannel):
    """Holds messages of mixed ages, one of them pinned."""

    __slots__ = ("messages", "gone")

    def __init__(self, perms=None):
        super().__init__(perms or discord.Permissions(**ALL_REQUIRED))
        self.guild.id = 111
        self.gone = []
        now = dt.datetime.now(dt.timezone.utc)
        self.messages = [
            self._message(1, now - dt.timedelta(days=400)),
            self._message(2, now - dt.timedelta(days=2), pinned=True),
            self._message(3, now - dt.timedelta(seconds=5)),
        ]

    def _message(
        self, id_, created_at, pinned=False, type_=discord.MessageType.default
    ):
        async def delete():
            self.gone.append(id_)

        return SimpleNamespace(
            id=id_,
            created_at=created_at,
            pinned=pinned,
            delete=delete,
            type=type_,
        )

    async def history(self, *, before, **kwargs):
        for message in self.messages:
            if message.created_at < before:
                yield message

    async def delete_messages(self, messages):
        self.gone.extend(m.id for m in messages)


class ClearInteraction:
    def __init__(self):
        self.user = SimpleNamespace(id=7)
        self.response = self.followup = self
        self.sent = []
        self.view = None

    async def send_message(self, text, *, view=None, **kwargs):
        self.sent.append(text)
        self.view = view

    async def edit_message(self, *, content, **kwargs):
        self.sent.append(content)

    async def send(self, text, **kwargs):
        self.sent.append(text)


async def _open_clear(channel, include_pinned=False):
    logged = []

    async def log_deletion(**kwargs):
        logged.append(kwargs)

    cog = _make_cog()
    cog._active_channels = set()
    cog.retention_days = 90
    # No rule methods here: /clear must never touch the saved schedule.
    cog.db = SimpleNamespace(log_deletion=log_deletion)
    cog.bot = SimpleNamespace(get_channel=lambda _id: channel, application_id=5)
    interaction = ClearInteraction()
    mode = discord.app_commands.Choice(name="Delete only", value="delete")
    await SweeperCog.clear.callback(cog, interaction, channel, mode, include_pinned)
    return interaction, logged


@pytest.mark.asyncio
@pytest.mark.parametrize("include_pinned,expected", [(False, [1, 3]), (True, [1, 2, 3])])
async def test_clear_deletes_everything_after_confirmation(include_pinned, expected):
    channel = ClearableChannel()
    interaction, logged = await _open_clear(channel, include_pinned)
    assert isinstance(interaction.view, ClearConfirmView)
    assert channel.gone == []

    await interaction.view.confirm.callback(interaction)
    assert sorted(channel.gone) == expected
    assert logged[0]["message_count"] == len(expected)
    assert f"Deleted: **{len(expected)}**" in interaction.sent[-1]


@pytest.mark.asyncio
async def test_clear_cancel_deletes_nothing():
    channel = ClearableChannel()
    interaction, logged = await _open_clear(channel)
    await interaction.view.cancel.callback(interaction)
    assert channel.gone == [] and logged == []


@pytest.mark.asyncio
async def test_clear_reports_missing_bot_permission():
    channel = ClearableChannel(discord.Permissions(view_channel=True))
    interaction, _ = await _open_clear(channel)
    assert interaction.view is None
    assert "I'm missing" in interaction.sent[0]


@pytest.mark.asyncio
async def test_clear_is_admin_only():
    (check,) = [
        c for c in SweeperCog.clear.checks if "has_permissions" in c.__qualname__
    ]
    admin = SimpleNamespace(permissions=discord.Permissions.all())
    assert await discord.utils.maybe_coroutine(check, admin) is True

    # Every permission except Administrator is still not enough.
    perms = discord.Permissions.all()
    perms.administrator = False
    with pytest.raises(discord.app_commands.MissingPermissions) as caught:
        await discord.utils.maybe_coroutine(check, SimpleNamespace(permissions=perms))

    sent = []

    async def send_message(text, **kwargs):
        sent.append(text)

    interaction = SimpleNamespace(
        response=SimpleNamespace(is_done=lambda: False, send_message=send_message)
    )
    await _make_cog().cog_app_command_error(interaction, caught.value)
    assert "**Administrator**" in sent[0]


def _post(channel, id_, pinned=False):
    """A forum post holding one old message."""
    post = ClearableChannel()
    post.id = id_
    post.messages = post.messages[:1]
    return SimpleNamespace(
        id=id_,
        flags=SimpleNamespace(pinned=pinned),
        history=post.history,
        delete_messages=post.delete_messages,
        gone=post.gone,
    )


class FakeForum(discord.ForumChannel):
    __slots__ = ("active", "archived")

    def __init__(self):
        self.id = 222
        self.guild = SimpleNamespace(me=object(), id=111)
        self.active = [_post(self, 1), _post(self, 2, pinned=True)]
        # Post 1 is also listed as archived, as if archived mid-listing.
        self.archived = [self.active[0], _post(self, 3)]

    @property
    def threads(self):
        return self.active

    async def archived_threads(self, *, limit):
        for post in self.archived:
            yield post

    def permissions_for(self, member):
        return discord.Permissions(**ALL_REQUIRED)


@pytest.mark.asyncio
@pytest.mark.parametrize("skip_pinned,deleted", [(True, 2), (False, 3)])
async def test_forum_sweep_covers_active_and_archived_posts(skip_pinned, deleted):
    forum = FakeForum()
    cog = _make_cog()
    cog._active_channels = set()
    cog.bot = SimpleNamespace(get_channel=lambda _id: forum)
    rule = SimpleNamespace(
        channel_id=222, max_age_seconds=0, mode="delete", skip_pinned=skip_pinned
    )
    result = await cog._run_sweep(rule)
    assert (result.deleted, result.errors) == (deleted, 0)
    assert bool(forum.active[1].gone) is not skip_pinned


@pytest.mark.asyncio
async def test_undeletable_system_messages_are_skipped():
    channel = ClearableChannel()
    channel.messages = [
        channel._message(
            9,
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1),
            type_=discord.MessageType.thread_starter_message,
        )
    ]
    result = await _sweep(channel)
    assert result == SweepResult() and channel.gone == []
