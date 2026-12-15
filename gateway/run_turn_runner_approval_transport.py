"""The approval notifier a gateway turn registers, and the transport its background children keep.

A background ``delegate_task`` child outlives the turn that dispatched it, and that turn's ``finally``
unregisters the session's notifier (#133514). ``tools.approval_notify_lease.acquire`` takes
``background_notify`` at dispatch, so the child's later approval still reaches the chat it came from:
rendered through the adapter that answers that chat when the prompt is raised (the turn's own
resolver), never through the finished turn's stream or typing state, and never projected onto its
canonical execution generation, which has settled by then and would refuse it.

Both notifiers also carry ``cannot_show``: asked before a request is raised
(``tools.approval_gateway_wait``), it says whether the chat is certain to offer Deny alone because it
cannot show the whole command. The agent is then told to shorten the command, instead of the user
being handed a prompt they can only refuse.
"""
from gateway.turn_context import TurnContext


def _viewer_can_approve(owner) -> bool:
    """True while an app viewer that may approve is attached to the turn's session. It shows the whole
    command, so a chat prompt that offers Deny alone can still be answered there."""
    if owner is None:
        return False
    authority, session_id, _generation = owner
    live = authority.sessions.get(session_id)
    if live is None:
        return False
    with live.event_stream.lock:
        return any("session:approve" in member.capabilities for member in live.subscribers.values())


def _cannot_show(ctx, data, owner=None) -> bool:
    """True when the chat's prompt for ``data`` is certain to offer Deny alone because the whole
    command cannot be shown there, and no attached viewer could approve it either. Only what is known
    before anything is sent counts; a send that fails once tried still gets the Deny-only prompt."""
    from gateway.platforms.base import BasePlatformAdapter
    from gateway.platforms.base_exec_approval import card_cannot_show_whole, ea_default_reason_text
    from gateway.run import _redact_approval_command
    from gateway.run_turn_runner import _renders_exec_approval_buttons
    from gateway.run_turn_runner_approval_text import text_prompt
    adapter = ctx._status_adapter
    # Only the shared renderers are read ahead. An adapter with its own prompt flow (the local viewer's,
    # a relay duck type) decides for itself.
    if (not isinstance(adapter, BasePlatformAdapter)
            or type(adapter).send_exec_approval is not BasePlatformAdapter.send_exec_approval):
        return False
    # The same values ``TurnRunner._render_approval_sync`` renders.
    command = _redact_approval_command(data.get("command", ""))
    description = _redact_approval_command(data.get("description")) or ea_default_reason_text()
    flags = {k: data.get(k, d) for k, d in (("allow_permanent", True), ("allow_session", True), ("smart_denied", False))}
    if _renders_exec_approval_buttons(type(adapter)):
        deny_only = card_cannot_show_whole(adapter, ctx._status_chat_id, command, description, flags["smart_denied"])
    else:
        deny_only = text_prompt(adapter, ctx._status_chat_id, command, description,
                                getattr(adapter, "typed_command_prefix", "/"), **flags)[1]
    return deny_only and not _viewer_can_approve(owner)


def approval_transport(turn):
    from gateway.run_turn_progress import local_viewer_turn
    from gateway.session_context import NON_MESSAGING_SESSION_SURFACES
    from gateway.run_turn_runner import TurnRunner
    # The closure below must not keep the finished turn alive: capture what it needs, not the turn.
    ctx, runner = turn._ctx, getattr(turn, "_runner", None)
    origin = TurnContext(
        session_key=ctx.session_key, session_id=ctx.session_id, source=ctx.source,
        _loop_for_step=ctx._loop_for_step, _status_chat_id=ctx._status_chat_id,
        _status_thread_metadata=dict(ctx._status_thread_metadata or {}),
        _status_adapter_pinned=ctx._status_adapter_pinned,
        _status_adapter_resolver=ctx._status_adapter_resolver,
        _run_still_current=lambda: True,
    )
    # No ``TurnRunner.__init__``: it binds the turn's canonical owner (authority + generation), which a
    # background prompt must never use. ``_render_approval_sync`` reads only ``_ctx`` and ``_schedule``,
    # and its timeout notice follows this context, so it fires even after a newer turn has started.
    presenter = TurnRunner.__new__(TurnRunner)
    presenter._runner, presenter._ctx = runner, origin

    def notify(data):
        turn._approval_notify_sync(data)

    def background_notify(data):
        if origin._status_adapter is None:
            raise RuntimeError("Approval notification unavailable: no chat can show this prompt")
        presenter._render_approval_sync(data, background=True)

    # A background prompt is never projected onto the session's viewers, so only the chat is asked.
    notify.cannot_show = lambda data: _cannot_show(turn._ctx, data, turn._approval_owner)
    background_notify.cannot_show = lambda data: origin._status_adapter is not None and _cannot_show(origin, data)

    # Only a chat platform can show a prompt once the turn is gone. API/webhook runs answer through
    # their own run, and a local viewer's prompts ride the turn's canonical stream: publishing no
    # transport there makes a later child request fail closed instead of parking where nobody looks.
    platform = getattr(getattr(ctx.source, "platform", None), "value", "")
    if str(platform or "") not in NON_MESSAGING_SESSION_SURFACES and not local_viewer_turn(turn):
        notify.background_notify = background_notify
    return notify
