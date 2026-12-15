"""The chat says, before an approval is raised, whether its prompt is certain to offer Deny alone.

``approval_transport`` publishes that answer as ``cannot_show`` on the turn's notifier and on the
transport its background children keep. ``tools.approval_gateway_wait`` asks it first: a command the
chat cannot show whole (and no attached viewer could approve) goes back to the agent to be shortened,
instead of the user being handed a card they can only refuse.
"""
import asyncio
import threading
from concurrent.futures import Future
from types import SimpleNamespace

import pytest

import gateway.run  # load bootstrap before the per-test home I/O guard
from gateway.config import Platform
from gateway.platforms.base import BasePlatformAdapter, SendResult
from gateway.run_turn_runner import TurnRunner
from gateway.run_turn_runner_approval_transport import approval_transport
from gateway.session import SessionSource
from gateway.turn_context import TurnContext
from tools import approval, approval_context, approval_notify_lease

_SOURCE = SessionSource(platform=Platform.TELEGRAM, chat_id="a", chat_type="dm", user_id="u")
SESSION_KEY = "unshowable-chat"



def _script(lines: int, first: str = "rm -rf .git") -> str:
    return "\n".join([first] + [f"echo step {i}" for i in range(lines)])


SHORT = "rm -rf .git"
SPLITTABLE = _script(100)     # ~1,400 characters: too long for the card, sent whole above it in two messages
PAST_THE_CAP = _script(400)   # ~5,900 characters: more messages than the chat will split into
FENCED = _script(70, "rm -rf .git; echo '```'")  # cannot be quoted verbatim in a fenced block


class _Chat(BasePlatformAdapter):
    """A button chat with a 1,000-character message cap that splits into at most three messages."""

    MAX_MESSAGE_LENGTH = 1000
    MAX_SPLIT_MESSAGES = 3
    splits_long_messages = True

    def __init__(self, *, send_ok: bool = True) -> None:
        self.sent, self.prompts, self._send_ok = [], [], send_ok

    def _exec_approval_cmd_budget(self, description: str, smart_denied: bool) -> int:
        return 600

    async def connect(self):  # pragma: no cover - unused
        pass

    async def disconnect(self):  # pragma: no cover - unused
        pass

    async def get_chat_info(self, chat_id):  # pragma: no cover - unused
        return {}

    async def send(self, chat_id, content, reply_to=None, metadata=None):
        self.sent.append(content)
        return SendResult(success=self._send_ok, message_id="m1")

    async def _send_exec_approval_prompt(self, prompt):
        self.prompts.append(prompt)
        return SendResult(success=True, message_id="card")


class _TextChat(_Chat):
    """No buttons, and its send cuts long text instead of splitting it (ntfy, LINE)."""

    splits_long_messages = False
    _send_exec_approval_prompt = BasePlatformAdapter._send_exec_approval_prompt


def _turn(adapter):
    ctx = TurnContext(session_key=SESSION_KEY, source=_SOURCE, _status_adapter_pinned=adapter,
                      _status_chat_id="a", _run_still_current=lambda: True)
    return TurnRunner(None, ctx)


def _data(command):
    return {"command": command, "description": "recursive delete", "pattern_key": "k", "pattern_keys": ["k"]}


def _offered(adapter, command):
    """The choices the chat's card offers for ``command`` when it is raised the usual way."""
    asyncio.run(adapter.send_exec_approval("a", command, SESSION_KEY, description="recursive delete"))
    return [choice for _, choice, _ in adapter.prompts[-1].actions]


@pytest.mark.parametrize(("command", "unshowable"), [
    (SHORT, False), (SPLITTABLE, False), (PAST_THE_CAP, True), (FENCED, True),
], ids=["short", "splittable", "past-the-chunk-cap", "holds-a-fence"])
def test_the_answer_matches_what_the_card_would_offer(command, unshowable):
    """Bounced exactly when the card raised the usual way offers Deny alone, and nothing is sent to find out."""
    probing = _Chat()
    assert approval_transport(_turn(probing)).cannot_show(_data(command)) is unshowable
    assert probing.sent == [] and probing.prompts == []
    assert (_offered(_Chat(), command) == ["deny"]) is unshowable


def test_a_send_that_only_fails_once_tried_is_not_foreseen():
    """The full command fits but its send fails: that is not known ahead, so the Deny-only card stays."""
    assert approval_transport(_turn(_Chat(send_ok=False))).cannot_show(_data(SPLITTABLE)) is False
    assert _offered(_Chat(send_ok=False), SPLITTABLE) == ["deny"]


@pytest.mark.parametrize(("capabilities", "unshowable"), [
    ({"session:read", "session:approve"}, False),  # they can read the whole command in the app and approve it
    ({"session:read"}, True),                      # a viewer who cannot approve changes nothing
], ids=["viewer-can-approve", "viewer-read-only"])
def test_a_viewer_who_can_approve_keeps_the_prompt(capabilities, unshowable):
    turn = _turn(_Chat())
    live = SimpleNamespace(event_stream=SimpleNamespace(lock=threading.Lock()),
                           subscribers={"sub": SimpleNamespace(capabilities=frozenset(capabilities))})
    turn._approval_owner = (SimpleNamespace(sessions={"s1": live}), "s1", 1)
    assert approval_transport(turn).cannot_show(_data(PAST_THE_CAP)) is unshowable


def test_a_background_child_asks_the_chat_it_came_from():
    notify = approval_transport(_turn(_Chat()))
    assert notify.background_notify.cannot_show(_data(PAST_THE_CAP)) is True
    assert notify.background_notify.cannot_show(_data(SHORT)) is False


@pytest.mark.parametrize(("command", "unshowable"), [(SHORT, False), (PAST_THE_CAP, True)], ids=["short", "long"])
def test_a_text_only_chat_answers_from_its_own_prompt(command, unshowable):
    """Bounced exactly when the plain-text prompt would be marked Deny-only."""
    from gateway.run_turn_runner_approval_text import approval_text_prompt
    adapter = _TextChat()
    assert approval_transport(_turn(adapter)).cannot_show(_data(command)) is unshowable
    text = approval_text_prompt(adapter, "a", SESSION_KEY, None, command, "recursive delete", "/")
    assert ("only Deny is offered" in text) is unshowable


def test_discord_bounces_what_it_cannot_split_and_shows_what_it_can():
    """The real Discord limits: a pasted file's worth of command is bounced, a long script is still shown."""
    from plugins.platforms.discord.adapter import DiscordAdapter
    adapter = DiscordAdapter.__new__(DiscordAdapter)
    adapter._approval_mention_content = lambda: ""
    cannot_show = approval_transport(_turn(adapter)).cannot_show
    assert cannot_show(_data(_script(6000))) is True    # ~90,000 characters
    assert cannot_show(_data(PAST_THE_CAP)) is False     # ~5,900 characters: sent whole above the card
    assert cannot_show(_data(FENCED)) is False           # ~1,000 characters: fits the card itself
    assert cannot_show(_data(_script(200, "rm -rf .git; echo '```'"))) is True  # cut preview, cannot be fenced


def test_an_adapter_with_its_own_prompt_flow_is_not_read_ahead():
    """Only the shared renderers are read ahead: a relay-style duck type keeps deciding for itself."""
    class Relay:
        async def send_exec_approval(self, **kwargs):  # pragma: no cover - never called
            return SendResult(success=True)

    assert approval_transport(_turn(Relay())).cannot_show(_data(PAST_THE_CAP)) is False


@pytest.fixture
def gateway_session(monkeypatch):
    approval._gateway_queues.clear()
    approval._gateway_notify_cbs.clear()
    approval._session_approved.clear()
    for name in ("HERMES_CRON_SESSION", "HERMES_YOLO_MODE", "HERMES_INTERACTIVE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    monkeypatch.setenv("HERMES_SESSION_KEY", SESSION_KEY)
    monkeypatch.setattr(approval, "_YOLO_MODE_FROZEN", False)
    monkeypatch.setattr(approval_context, "_get_approval_config", lambda: {"mode": "manual", "timeout": 1})

    def schedule(self, coro, *args):
        fut = Future()
        fut.set_result(asyncio.run(coro))
        return fut

    monkeypatch.setattr(TurnRunner, "_schedule", schedule)
    yield
    approval._gateway_queues.clear()
    approval._gateway_notify_cbs.clear()


def test_a_subagents_oversized_command_reaches_no_chat_and_comes_back_to_be_shortened(gateway_session):
    """The whole path for a delegate_task child: real gate, real lease, real transport, real renderer."""
    adapter = _Chat()
    approval.register_gateway_notify(SESSION_KEY, approval_transport(_turn(adapter)))
    lease = approval_notify_lease.acquire(SESSION_KEY)

    result = approval_notify_lease.run(lease, lambda: approval.check_all_command_guards(PAST_THE_CAP, "local"))

    assert adapter.prompts == [] and adapter.sent == []  # no card, and no part of the command, reached the chat
    assert result["approved"] is False and result["outcome"] == "unshowable"
    assert "was not asked" in result["message"] and "Do NOT retry" not in result["message"]
    assert not approval.has_blocking_approval(SESSION_KEY)
