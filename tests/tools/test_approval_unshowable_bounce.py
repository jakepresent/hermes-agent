"""A command that needs approval where the chat is certain it cannot show it whole goes back to the agent.

The chat used to be sent a prompt offering Deny alone, and the agent then got the hard "Do NOT retry"
stop of a denial or a timeout: the person had nothing they could approve, and the agent had no way
forward. Now the surface is asked first (``cannot_show`` on the notifier, or on the lease a background
child holds). When it says so, nothing is raised (no prompt, no hook, no queue entry) and the agent is
told to bring the work back in a shape a person can read.
"""
import threading
from types import SimpleNamespace

import pytest

from tools import approval as mod
from tools import approval_context, approval_notify_lease
from tools import human_input_hooks

SESSION_KEY = "test-unshowable-bounce"
FLAGGED = "rm -rf .git"  # a real finding; whether it can be shown is the notifier's answer, not its length


@pytest.fixture
def session(monkeypatch):
    """A manual-mode gateway session with a one-second approval window, recording every observer hook."""
    mod._gateway_queues.clear()
    mod._gateway_notify_cbs.clear()
    mod._session_approved.clear()
    mod._denial_tally.pop(SESSION_KEY, None)
    for name in ("HERMES_CRON_SESSION", "HERMES_YOLO_MODE", "HERMES_INTERACTIVE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HERMES_GATEWAY_SESSION", "1")
    monkeypatch.setenv("HERMES_SESSION_KEY", SESSION_KEY)
    monkeypatch.setattr(mod, "_YOLO_MODE_FROZEN", False)
    monkeypatch.setattr(approval_context, "_get_approval_config", lambda: {"mode": "manual", "timeout": 1})
    seen = SimpleNamespace(approval_hooks=[], human_hooks=[], notified=[])
    original = approval_context._fire_approval_hook
    monkeypatch.setattr(approval_context, "_fire_approval_hook",
                        lambda name, **kw: (seen.approval_hooks.append(name), original(name, **kw)))
    monkeypatch.setattr(human_input_hooks, "_fire", lambda name, payload: seen.human_hooks.append(name))
    yield seen
    mod._gateway_queues.clear()
    mod._gateway_notify_cbs.clear()
    mod._denial_tally.pop(SESSION_KEY, None)


def _notifier(seen, cannot_show, sent=None):
    def notify(data):
        seen.notified.append(data)
        if sent is not None:
            sent.set()
    if cannot_show is not None:
        notify.cannot_show = cannot_show
    return notify


def _assert_bounced(result, seen, noun="command"):
    assert result["approved"] is False
    message = result["message"]
    assert message.startswith("BLOCKED")
    # What happened, in the agent's terms: nobody was asked, and that is not a refusal.
    assert f"this {noun} needs the user's approval" in message
    assert "was not asked" in message and "not refused" in message
    # A way forward, where a denial or a timeout gives none.
    assert "file-writing tool" in message and "smaller steps" in message
    assert "Do NOT retry" not in message and "NOT consented" not in message
    # The same bar as every other refusal: no hiding the same commands in a script.
    assert "script file" in message
    # Not the user's answer, so no consent key; the person reading the tool line gets one sentence.
    assert "user_consent" not in result and result["outcome"] == "unshowable"
    assert result["user_summary"] and "BLOCKED" not in result["user_summary"]
    # Nothing was raised: no prompt, no plugin told a person is being asked, nothing left pending.
    assert seen.notified == [] and seen.approval_hooks == [] and seen.human_hooks == []
    assert not mod._gateway_queues.get(SESSION_KEY)
    assert not mod.has_blocking_approval(SESSION_KEY)
    assert mod._denial_tally.get(SESSION_KEY, 0) == 0  # a bounce is not a denial


def test_unshowable_command_goes_back_to_the_agent_and_nobody_is_asked(session):
    asked = []
    mod.register_gateway_notify(SESSION_KEY, _notifier(session, lambda data: (asked.append(data), True)[1]))

    result = mod.check_all_command_guards(FLAGGED, "local")

    _assert_bounced(result, session)
    assert str(len(FLAGGED)) in result["message"]
    # The surface judged the same values it would have rendered.
    assert asked[0]["command"] == FLAGGED and asked[0]["description"]


def test_background_child_is_bounced_through_its_lease(session):
    """A delegate_task child asks through the lease it took at dispatch, on the turn's background transport."""
    def background(data):
        session.notified.append(data)
    background.cannot_show = lambda data: True
    turn_notify = _notifier(session, lambda data: False)  # the turn's own chat could; the child's transport cannot
    turn_notify.background_notify = background
    mod.register_gateway_notify(SESSION_KEY, turn_notify)
    lease = approval_notify_lease.acquire(SESSION_KEY)

    result = approval_notify_lease.run(lease, lambda: mod.check_all_command_guards(FLAGGED, "local"))

    _assert_bounced(result, session)


def test_unshowable_script_is_bounced_with_its_own_noun(session, monkeypatch):
    monkeypatch.setattr(mod, "_presence", lambda cb=None: (None, False, True, False))
    mod.register_gateway_notify(SESSION_KEY, _notifier(session, lambda data: True))

    result = mod.check_execute_code_guard("print('safe test')", "local")

    _assert_bounced(result, session, noun="code")


@pytest.mark.parametrize("cannot_show", [
    pytest.param(lambda data: False, id="surface-can-show-it"),
    pytest.param(None, id="surface-has-no-answer"),
    pytest.param(lambda data: 1 / 0, id="answer-fails"),
])
def test_a_command_the_chat_can_show_is_still_put_to_the_user(session, cannot_show):
    """Only a certain "cannot" bounces. Anything else is prompted as before, and an approval still runs it."""
    notified = threading.Event()
    mod.register_gateway_notify(SESSION_KEY, _notifier(session, cannot_show, sent=notified))
    holder = {}
    worker = threading.Thread(target=lambda: holder.update(result=mod.check_all_command_guards(FLAGGED, "local")))
    worker.start()
    try:
        assert notified.wait(timeout=10), "the approval was never put to the user"
        assert mod.resolve_gateway_approval(SESSION_KEY, "once") == 1
    finally:
        worker.join(timeout=10)

    assert holder["result"]["approved"] is True
    assert len(session.notified) == 1
    assert "pre_approval_request" in session.approval_hooks and "on_human_input_request" in session.human_hooks


def test_a_caller_that_does_not_read_the_key_fails_closed(session):
    """MCP consent has no shorter way to ask: an unshowable request is declined, not parked or run."""
    from tools.approval_prompt import request_elicitation_consent
    mod.register_gateway_notify(SESSION_KEY, _notifier(session, lambda data: True))
    token = approval_context.set_current_session_key(SESSION_KEY)
    try:
        answer = request_elicitation_consent("Delete the production table?", "MCP server 'db' is asking")
    finally:
        approval_context.reset_current_session_key(token)

    assert answer == "decline"
    assert session.notified == [] and session.human_hooks == []
