"""Self-checks for the /signup interaction-deadline fix and timeout-cancel cleanup.

Regression (10062 Unknown interaction): /signup did multi-second work (Riot
identity refresh, stale cleanup, channel/role creation) before its first
ctx.send, blowing Discord's 3-second interaction deadline — the token died and
every reply failed with "The application did not respond". The command must
defer BEFORE anything slow; every later send rides the followup webhook.

Regression (stale leftovers after a signup timeout): SignupView.cancel_signup
(the 10-min-empty / 2-hour-inactivity path) deleted the match channel/role but
left the bot attributes pointing at the deleted objects, so the next /signup
logged "Stale match resources found at signup" and paid extra delete
round-trips. The timeout path must null them like cleanup_match_resources.
"""

import asyncio
import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Stub modules with import-time side effects (Mongo connection) before
# importing commands.signup.
_database_stub = types.ModuleType("database")
_database_stub.users = types.SimpleNamespace(
    find_one=lambda *a, **k: None,
    find=lambda *a, **k: [],
    update_one=lambda *a, **k: None,
)
_database_stub.mmr_collection = types.SimpleNamespace(
    update_one=lambda *a, **k: None,
    find_one=lambda *a, **k: None,
)
_database_stub.seasons = types.SimpleNamespace(find_one=lambda *a, **k: None)
_database_stub.all_matches = types.SimpleNamespace(find_one=lambda *a, **k: None)
_database_stub.recent_queue = types.SimpleNamespace(update_one=lambda *a, **k: None)
_database_stub.coin_escrow = types.SimpleNamespace(
    update_one=lambda *a, **k: None, find_one=lambda *a, **k: None
)
sys.modules["database"] = _database_stub

sys.modules["globals"] = types.SimpleNamespace(
    API_KEY=None,
    feature_enabled=lambda *a, **k: False,
    BOT_CONFIG=None,
    BOT_FEATURES=types.SimpleNamespace(getboolean=lambda *a, **k: None),
)

import commands.signup as signup_mod

_ORIGINAL_ENSURE_PERMS = signup_mod.ensure_perms
_ORIGINAL_ENSURE_IDENTITY = signup_mod.ensure_current_riot_identity


class FakeCtx:
    def __init__(self, order=None):
        self.sent = []
        self.send_kwargs = []
        self.defer_calls = []
        self.order = order
        self.author = types.SimpleNamespace(id=1, name="owner")
        self.guild = None
        self.channel = types.SimpleNamespace(category=None)

    async def defer(self, *, ephemeral=False):
        self.defer_calls.append(ephemeral)
        if self.order is not None:
            self.order.append("defer")

    async def send(self, msg=None, **kw):
        self.sent.append(msg)
        self.send_kwargs.append(kw)

    def public_messages(self):
        return [
            msg
            for msg, kw in zip(self.sent, self.send_kwargs)
            if not kw.get("ephemeral", False)
        ]


class _Role:
    async def delete(self):
        pass


class _Guild:
    """Creates the match role, then fails creating the channel: the
    realistic half-built error path (role exists, channel missing)."""

    default_role = object()

    async def create_role(self, **kw):
        return _Role()

    async def edit_role_positions(self, **kw):
        pass

    async def create_text_channel(self, **kw):
        raise RuntimeError("channel creation failed")


def make_bot():
    bot = types.SimpleNamespace()
    bot.signup_lock = asyncio.Lock()
    bot.signup_active = False
    bot.signup_view = None
    bot.background_purge_task = None
    bot.setup_generation = 0
    bot.match_setup_generation = None
    bot.match_ongoing = False
    bot.match_not_reported = False
    bot.selected_map = None
    bot.chosen_mode = None
    bot.current_teams_message = None
    bot.current_signup_message = None
    bot.queue = []
    bot.match_channel = None
    bot.match_role = None
    bot.load_mmr_data = lambda: None
    return bot


# --- /signup defers before the first slow await -----------------------------
# Order is the whole bug: identity refresh (which stalls on the rate limiter)
# must not run before the interaction is acknowledged. The defer must be
# public because Discord edits that placeholder with the first follow-up and
# preserves its ephemeral state.
async def _run_defer_order():
    bot = make_bot()
    order = []

    from commands.signup import SignupCommand

    cog = SignupCommand.__new__(SignupCommand)
    cog.bot = bot
    ctx = FakeCtx(order)
    ctx.guild = _Guild()

    async def _spy_identity(discord_id):
        order.append("identity")
        return (True, "", {"discord_id": "1"})

    async def _perms(_ctx):
        order.append("perm-check")
        return True

    signup_mod.ensure_perms = _perms
    signup_mod.ensure_current_riot_identity = _spy_identity

    # Identity (the slowest pre-reply await) runs; the flow then dies creating
    # the match channel, after the role was already made, and lands in the
    # error path.
    try:
        await SignupCommand.signup.callback(cog, ctx)
    finally:
        signup_mod.ensure_perms = _ORIGINAL_ENSURE_PERMS
        signup_mod.ensure_current_riot_identity = _ORIGINAL_ENSURE_IDENTITY

    assert ctx.defer_calls == [
        False
    ], f"/signup must defer publicly exactly once first, got {ctx.defer_calls}"
    # Defer must be the FIRST event: it has to appear in the shared order
    # before the permission check and the identity refresh, or a regression
    # moving it after slow work would pass unnoticed.
    assert order == [
        "defer",
        "perm-check",
        "identity",
    ], f"defer must precede every slow await, got {order}"
    assert any(
        "Could not start the queue" in (m or "") for m in ctx.public_messages()
    ), f"expected a public error reply, got {ctx.sent}"
    # The error path must forget the created-then-deleted role or the next
    # /signup logs the stale-leftovers warning this issue is about.
    assert bot.match_role is None and bot.match_channel is None, (
        f"error path must forget deleted refs, got "
        f"role={bot.match_role!r} channel={bot.match_channel!r}"
    )
    assert bot.match_setup_generation is None, "leftovers must look stale"


asyncio.run(_run_defer_order())


# --- A later gate still replies (via the followup) and returns --------------
async def _run_already_active():
    bot = make_bot()
    bot.signup_active = True

    from commands.signup import SignupCommand

    cog = SignupCommand.__new__(SignupCommand)
    cog.bot = bot
    ctx = FakeCtx()

    async def _perms(_ctx):
        return True

    signup_mod.ensure_perms = _perms
    try:
        await SignupCommand.signup.callback(cog, ctx)
    finally:
        signup_mod.ensure_perms = _ORIGINAL_ENSURE_PERMS

    assert ctx.defer_calls == [False], "defer must happen even for rejections"
    assert any(
        "already in progress" in (m or "") for m in ctx.public_messages()
    ), f"expected the already-active public reply, got {ctx.sent}"
    assert bot.queue == [], "no queue side effects on rejection"


asyncio.run(_run_already_active())


# --- Every other early exit is public too -----------------------------------
async def _run_unreported_match_is_public():
    bot = make_bot()
    bot.match_not_reported = True

    from commands.signup import SignupCommand

    cog = SignupCommand.__new__(SignupCommand)
    cog.bot = bot
    ctx = FakeCtx()

    original = signup_mod.ensure_perms

    async def _perms(_ctx):
        return True

    signup_mod.ensure_perms = _perms
    try:
        await SignupCommand.signup.callback(cog, ctx)
    finally:
        signup_mod.ensure_perms = original

    assert any(
        "Report the last match" in (m or "") for m in ctx.public_messages()
    ), f"expected a public unreported-match reply, got {ctx.sent}"


asyncio.run(_run_unreported_match_is_public())


async def _run_identity_failure_is_public():
    bot = make_bot()

    from commands.signup import SignupCommand

    cog = SignupCommand.__new__(SignupCommand)
    cog.bot = bot
    ctx = FakeCtx()

    original_perms = signup_mod.ensure_perms
    original_identity = signup_mod.ensure_current_riot_identity

    async def _perms(_ctx):
        return True

    async def _no_identity(_discord_id):
        return (False, "You need to link your Riot account first.", None)

    signup_mod.ensure_perms = _perms
    signup_mod.ensure_current_riot_identity = _no_identity
    try:
        await SignupCommand.signup.callback(cog, ctx)
    finally:
        signup_mod.ensure_perms = original_perms
        signup_mod.ensure_current_riot_identity = original_identity

    assert any(
        "link your Riot account" in (m or "") for m in ctx.public_messages()
    ), f"expected a public identity reply, got {ctx.sent}"


asyncio.run(_run_identity_failure_is_public())


async def _run_permission_failure_is_public():
    class _Perms:
        manage_roles = False
        manage_channels = True

    class _Me:
        guild_permissions = _Perms()

    ctx = FakeCtx()
    ctx.guild = types.SimpleNamespace(me=_Me())
    ok = await _ORIGINAL_ENSURE_PERMS(ctx)
    assert not ok
    assert any(
        "Manage Roles" in (m or "") for m in ctx.public_messages()
    ), f"expected a public permission reply, got {ctx.sent}"


asyncio.run(_run_permission_failure_is_public())


# --- cancel_signup nulls the deleted resources ------------------------------
# The 10-minute-empty timeout path must leave the refs None, like every other
# cancel path, or the next /signup pays for cleanup of deleted objects.
async def _run_timeout_cancels_clean():
    from views.signup_view import SignupView

    class _Role:
        async def delete(self):
            pass

    class _Channel:
        async def delete(self):
            pass

    bot = make_bot()
    bot.match_role = _Role()
    bot.match_channel = _Channel()
    bot.current_signup_message = object()
    bot.match_setup_generation = bot.setup_generation

    view = SignupView.__new__(SignupView)  # bare instance, no real ctx
    view.bot = bot
    view.ctx = FakeCtx()
    view.setup_generation = bot.setup_generation
    view.stop = lambda: None
    view.cancel_refresh_signup_task = lambda: None
    view.cancel_channel_rename_task = lambda: None
    view.cancel_signup_queue_task = lambda: None
    view.cancel_timeout_monitor_task = lambda: None

    await view.cancel_signup("Queue has been empty for more than 10 minutes.")

    assert bot.match_role is None, "timeout must null the deleted match role"
    assert bot.match_channel is None, "timeout must null the deleted match channel"
    assert (
        bot.current_signup_message is None
    ), "timeout must null the deleted signup message"
    assert (
        bot.match_setup_generation is None
    ), "leftovers must look stale to the next /signup"
    assert bot.signup_active is False and bot.queue == [], "queue state reset"
    assert any(
        "Signup cancelled" in (m or "") for m in view.ctx.sent
    ), "cancellation notice still sent"


asyncio.run(_run_timeout_cancels_clean())


# --- match role sorts just above Supersonic Radiant -------------------------
class _PositionRole:
    def __init__(self, name, position):
        self.name = name
        self.position = position


class _PositionGuild:
    def __init__(self, ssr_position=None, bot_position=12):
        self.roles = (
            []
            if ssr_position is None
            else [_PositionRole("Supersonic Radiant", ssr_position)]
        )
        self.me = types.SimpleNamespace(top_role=_PositionRole("bot", bot_position))


assert signup_mod._match_role_position(_PositionGuild(9, 12)) == 10
assert signup_mod._match_role_position(_PositionGuild(11, 12)) == 11
assert signup_mod._match_role_position(_PositionGuild(None, 12)) == 5
assert signup_mod._match_role_position(_PositionGuild(12, 12)) == 11
assert signup_mod._match_role_position(_PositionGuild(9, 10)) == 9
assert signup_mod._match_role_position(_PositionGuild(9, 1)) == 0
print("match-role position checks passed")

print("all signup interaction-deadline self-checks passed")
