import discord
import pytest

from bot.cogs.sweeper_cog import SweeperCog
from bot.duration import DurationError, parse_duration
from bot.ui.config_panel import (
    DEFAULT_MAX_AGE,
    DEFAULT_MODE,
    DEFAULT_RUN_EVERY,
    MODE_LABELS,
    ConfigPanelView,
    PanelState,
    build_panel_embed,
    persist_state,
)


class FakeDB:
    """Records upsert_rule calls so we can assert what would be saved."""

    def __init__(self):
        self.calls = []

    async def upsert_rule(self, **kwargs):
        self.calls.append(("upsert_rule", kwargs))


def test_defaults_are_sensible():
    state = PanelState()
    assert state.max_age_seconds == DEFAULT_MAX_AGE
    assert state.run_every_seconds == DEFAULT_RUN_EVERY
    assert state.mode == DEFAULT_MODE
    assert state.skip_pinned is True


def test_is_complete_requires_channel_and_age():
    assert PanelState().is_complete() is False  # no channel yet
    assert PanelState(channel_id=42).is_complete() is True
    assert PanelState(channel_id=42, max_age_seconds=None).is_complete() is False


def test_to_upsert_kwargs_matches_db_signature():
    state = PanelState(
        channel_id=222,
        max_age_seconds=7 * 86_400,
        mode="archive_delete",
        run_every_seconds=3 * 86_400,
        skip_pinned=False,
    )
    kwargs = state.to_upsert_kwargs(guild_id=111)
    assert kwargs == {
        "guild_id": 111,
        "channel_id": 222,
        "max_age_seconds": 7 * 86_400,
        "mode": "archive_delete",
        "skip_pinned": False,
        "run_every_seconds": 3 * 86_400,
    }


@pytest.mark.asyncio
async def test_persist_state_calls_upsert_once():
    db = FakeDB()
    state = PanelState(channel_id=222)
    await persist_state(db, guild_id=111, state=state)
    assert len(db.calls) == 1
    name, kwargs = db.calls[0]
    assert name == "upsert_rule"
    assert kwargs["guild_id"] == 111
    assert kwargs["channel_id"] == 222
    assert kwargs["mode"] == DEFAULT_MODE


def test_build_panel_embed_reflects_state():
    state = PanelState(
        channel_id=222,
        max_age_seconds=3 * 86_400,
        mode="delete",
        run_every_seconds=86_400,
        skip_pinned=True,
    )
    embed = build_panel_embed(state)
    fields = {f.name: f.value for f in embed.fields}
    assert fields["Channel"] == "<#222>"
    assert fields["Delete messages older than"] == "3d"
    assert fields["Action"] == MODE_LABELS["delete"]
    assert fields["Runs every"] == "1d"
    assert fields["Skip pinned"] == "Yes"


def test_build_panel_embed_incomplete_has_footer():
    embed = build_panel_embed(PanelState())  # no channel selected
    assert embed.fields[0].value == "*none selected*"
    assert embed.footer.text is not None


def test_build_panel_embed_includes_instructions():
    # The panel must explain itself so it's usable without external docs.
    desc = build_panel_embed(PanelState()).description
    assert "How to use" in desc
    assert "Pick a channel" in desc
    assert "Custom" in desc  # mentions the custom-duration option


@pytest.mark.parametrize("text", ["45m", "2d", "1w3d"])
def test_custom_duration_parses(text):
    assert parse_duration(text) > 0


def test_custom_duration_rejects_bad_input():
    with pytest.raises(DurationError):
        parse_duration("nonsense")


class FakeInteraction:
    """Records acknowledgements and edits, sharing an event log with the DB."""

    def __init__(self, events):
        self.events = events
        self.response = self
        self._done = False
        self.view = None

    def is_done(self):
        return self._done

    async def defer(self, **kwargs):
        self._done = True
        self.events.append("ack")

    async def edit_original_response(self, **kwargs):
        self.events.append("edit")
        self.view = kwargs["view"]


class EventDB:
    def __init__(self, events, fail=False):
        self.events = events
        self.fail = fail

    async def _record(self):
        self.events.append("db")
        if self.fail:
            raise RuntimeError("db down")

    async def get_rule(self, channel_id):
        await self._record()

    async def upsert_rule(self, **kwargs):
        await self._record()

    async def disable_rule(self, channel_id):
        await self._record()
        return True


@pytest.mark.asyncio
async def test_channel_selection_acks_first_and_stays_selected():
    events = []
    view = ConfigPanelView(EventDB(events), 111, 1, PanelState())
    interaction = FakeInteraction(events)
    await view.on_channel_selected(interaction, 222)
    assert events == ["ack", "db", "edit"]
    menu = interaction.view.channel_select.to_component_dict()
    assert [d["id"] for d in menu["default_values"]] == [222]
    assert view.save_button.disabled is False


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["on_save", "on_disable"])
async def test_save_and_disable_ack_before_db(action):
    events = []
    view = ConfigPanelView(EventDB(events), 111, 1, PanelState(channel_id=222))
    await getattr(view, action)(FakeInteraction(events))
    assert events == ["ack", "db", "edit"]


@pytest.mark.asyncio
async def test_failed_lookup_leaves_channel_unselected():
    # Otherwise Save could overwrite an existing rule the user never saw.
    events = []
    view = ConfigPanelView(EventDB(events, fail=True), 111, 1, PanelState())
    with pytest.raises(RuntimeError):
        await view.on_channel_selected(FakeInteraction(events), 222)
    assert view.state.channel_id is None


def test_channel_menu_offers_same_types_as_slash_commands():
    # Announcement channels were selectable in commands but not in the panel.
    tree = discord.app_commands.CommandTree(
        discord.Client(intents=discord.Intents.none())
    )
    option = SweeperCog.sweep_now.to_dict(tree)["options"][0]
    menu = ConfigPanelView(None, 111, 1, PanelState()).channel_select
    assert menu.to_component_dict()["channel_types"] == option["channel_types"]
    assert discord.ChannelType.news.value in option["channel_types"]
