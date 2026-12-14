"""Full compaction invariants at the real compressor/auxiliary transport boundary."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import patch
import time

import pytest

from agent.auxiliary_client import AuxiliaryExplicitCancellation
from agent.context_compressor import ContextCompressor, SUMMARY_PREFIX
from agent.prompt_builder import STEER_MARKER_OPEN, STEER_MARKER_CLOSE
from persistence.conversation.messages import NewMessage
from persistence_assembly import open_persistence, profile_scope
from tests.fixtures.storage_read import conversation
from tests.fixtures.storage_seed import seed_messages, seed_session


BODY = "body-start " + "unshortened text " * 12_000 + " BODY-MIDDLE " + "body-end " * 2_000
ARGS = '{"payload":"' + "full argument " * 4_000 + ' ARGUMENT-MIDDLE"}'
OLD = "old result " * 3_000 + " OUTCOME-OLD"
RECENT = "recent result " * 600 + " OUTCOME-RECENT"
CORRECTION = "Use the new plan; the earlier proposal is superseded."
STEERING = f"{STEER_MARKER_OPEN}\nDo not rerun the earlier action.\n{STEER_MARKER_CLOSE}"
RAW_SUMMARY = "## Current state\nOUTCOME-OLD; OUTCOME-RECENT. New plan supersedes the proposal.\nHANDOFF-GENERATION"


def _response(text=RAW_SUMMARY, finish="stop"):
    return SimpleNamespace(choices=[SimpleNamespace(
        finish_reason=finish, message=SimpleNamespace(content=text, reasoning_content=None),
    )])


def _prompt(call):
    """v0.23: the summarizer request is ``[system, user]``; the transcript rides the user slot."""
    return "\n".join(str(m.get("content", "")) for m in call.kwargs["messages"])


def _engine(mode):
    engine = ContextCompressor(
        model="main-test", summary_model_override="summary-test", quiet_mode=True,
        config_context_length=1_000_000, protect_first_n=1, protect_last_n=4,
        tail_mode=mode, proactive_prune_tokens=1,
        proactive_prune_min_reclaim_tokens=1, abort_on_summary_failure=False,
    )
    engine.tail_token_budget = 12_000
    return engine


def _round(index, content="round complete", arguments='{"action":"inspect"}'):
    call_id = f"round-{index}"
    return [
        {"role": "assistant", "content": "historical action", "tool_calls": [{
            "id": call_id, "type": "function", "function": {"name": "terminal", "arguments": arguments},
        }]},
        {"role": "tool", "tool_call_id": call_id, "content": content},
    ]


def _history():
    messages = [
        {"role": "system", "content": "STANDING-SYSTEM-MUST-NOT-BE-RESUMMARIZED"},
        {"role": "user", "content": f"{SUMMARY_PREFIX}\nPRIOR-HANDOFF-ONCE"},
        {"role": "assistant", "content": "Earlier proposal."},
        {"role": "user", "content": "Inspect the earlier result."},
    ]
    messages += _round(0, OLD + "\n" + STEERING, ARGS)
    messages.append({"role": "user", "content": BODY})
    for i in range(1, 24):
        messages += _round(i, RECENT if i == 15 else "round complete")
    messages += [{"role": "assistant", "content": "Latest progress."}, {"role": "user", "content": CORRECTION}]
    return messages


@pytest.mark.parametrize("mode", ["lean", "legacy"])
@pytest.mark.parametrize("proactive_first", [False, True])
def test_full_source_proactive_and_iterative_handoff_one_no_tools_call(tmp_path, monkeypatch, mode, proactive_first):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    db = open_persistence(profile_scope(home=tmp_path))
    seed_session(db, "full-input", "cli")
    from tools.tool_result_storage import ARCHIVE_LIST_HEADING

    source = _history()
    legacy_path = "~/example/cache/pruned/old_inventory_only.txt"
    source[1]["content"] += f"\n\n{ARCHIVE_LIST_HEADING}\n- {legacy_path}"
    seed_messages(db, "full-input", *source)
    engine = _engine(mode)
    engine.bind_session_state(db, "full-input", persistence=db)
    before = deepcopy(source)
    proactive = source
    if proactive_first:
        # Cold-cache prune (allowed, manifest §10b): the live row becomes an archive-pointer stub with
        # its steering kept last; the full summary input reads the archived original back.
        proactive, count = engine.prune_tool_results_only(source, cold_cache=True)
        assert proactive is not source and count > 0
        stub = next(row for row in proactive if row.get("tool_call_id") == "round-0")["content"]
        assert OLD not in stub and "cache/pruned/" in stub and stub.endswith(STEERING)
    durable_before = conversation(db, "full-input")

    with patch("agent.context_compressor.call_llm", return_value=_response()) as transport:
        result = engine.compress(proactive, force=True)
    assert transport.call_count == 1
    kwargs = transport.call_args.kwargs
    assert not kwargs.get("tools") and "tool_choice" not in kwargs
    assert kwargs["task"] == "compression" and kwargs["model"] == "summary-test"
    prompt = _prompt(transport.call_args)
    assert BODY in prompt and ARGS in prompt and OLD in prompt and RECENT in prompt
    assert STEERING in prompt and CORRECTION in prompt
    assert prompt.count("PRIOR-HANDOFF-ONCE") == 1
    assert legacy_path not in prompt and ARCHIVE_LIST_HEADING not in prompt
    assert "STANDING-SYSTEM-MUST-NOT-BE-RESUMMARIZED" not in prompt
    assert "REPLACED REGION" in prompt and "RETAINED RECENT TAIL" in prompt
    replaced = prompt.split("BEGIN REPLACED REGION", 1)[1].split("END REPLACED REGION", 1)[0]
    retained = prompt.split("BEGIN RETAINED RECENT TAIL", 1)[1].split("END RETAINED RECENT TAIL", 1)[0]
    assert OLD in replaced and RECENT in retained
    assert not any(row.get("tool_call_id") == "round-0" for row in result)
    assert any(row.get("tool_call_id") == "round-15" for row in result)
    assert source == before and result is not source and len(result) < len(source)
    assert result[-1]["content"] == CORRECTION
    summary = engine._previous_summary
    assert CORRECTION in summary, "task grounding must use full context, not stale cut-region chronology"
    if mode == "lean":
        # The latest correction remains a real user row, not an extra verbatim delivery.
        appendix = summary.partition("## User Messages (verbatim, newest first)")[2]
        assert CORRECTION not in appendix
    assert engine._full_summary_input is None
    assert conversation(db, "full-input") == durable_before

    # Real persistence/restart seam, then the existing handoff must enter once.
    db.messages.compact("full-input", [NewMessage.from_live(m) for m in result])
    reloaded = conversation(db, "full-input")
    resumed = _engine(mode)
    resumed.bind_session_state(db, "full-input", persistence=db)
    reloaded += [{"role": "assistant", "content": "continued"}, {"role": "user", "content": "next task " * 8_000}]
    for i in range(24, 42):
        reloaded += _round(i)
    newest_steering = f"{STEER_MARKER_OPEN}\nNEWEST-STEERING-CORRECTION, do not repeat completed work.\n{STEER_MARKER_CLOSE}"
    reloaded += _round(99, "newest result\n" + newest_steering)
    with patch("agent.context_compressor.call_llm", return_value=_response("## State\nSECOND-GENERATION")) as transport:
        updated = resumed.compress(reloaded, force=True)
    assert transport.call_count == 1
    assert _prompt(transport.call_args).count("HANDOFF-GENERATION") == 1
    assert "SECOND-GENERATION" in str(updated)
    assert "NEWEST-STEERING-CORRECTION" in resumed._previous_summary
    assert "Latest user steering" in resumed._previous_summary
    assert updated[-1]["tool_call_id"] == "round-99"
    if mode == "lean":
        appendix = resumed._previous_summary.partition("## User Messages (verbatim, newest first)")[2]
        assert "NEWEST-STEERING-CORRECTION" not in appendix
    assert resumed._full_summary_input is None
    db.close()


@pytest.mark.parametrize("outcome", ["error", "empty", "truncated", "cancel", "feasibility", "structural", "cooldown"])
def test_unvalidated_compaction_is_immutable_and_staging_never_leaks(tmp_path, monkeypatch, outcome):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    db = open_persistence(profile_scope(home=tmp_path))
    seed_session(db, "failure", "cli")
    source = _history()
    seed_messages(db, "failure", *source)
    engine = _engine("lean")
    engine.bind_session_state(db, "failure", persistence=db)
    engine._previous_summary = "PRE-ATTEMPT-STATE"
    engine._summary_has_user_turn = False
    before = deepcopy(source)
    durable_before = conversation(db, "failure")
    calls = []

    def transport(**kwargs):
        calls.append(kwargs)
        if outcome == "cancel":
            raise AuxiliaryExplicitCancellation()
        if outcome == "error":
            raise RuntimeError("auxiliary transport rejected input")
        return _response("" if outcome == "empty" else RAW_SUMMARY, "length" if outcome == "truncated" else "stop")

    with patch("agent.context_compressor.call_llm", side_effect=transport):
        if outcome == "feasibility":
            with patch.object(engine, "_feasibility_skip", return_value=True):
                result = engine.compress(source)
        elif outcome == "structural":
            with patch.object(engine, "_compress_window", return_value=(len(source), len(source))):
                result = engine.compress(source, force=True)
        elif outcome == "cooldown":
            engine._summary_failure_cooldown_until = time.monotonic() + 3600
            result = engine.compress(source)
        elif outcome == "cancel":
            with pytest.raises(AuxiliaryExplicitCancellation):
                engine.compress(source, force=True)
            result = source
        else:
            result = engine.compress(source, force=True)
    assert result is source and source == before
    assert engine._previous_summary == "PRE-ATTEMPT-STATE"
    assert engine._summary_has_user_turn is False
    assert getattr(engine, "_full_summary_input", None) is None
    assert not engine._last_summary_fallback_used
    assert len(calls) == (0 if outcome in {"feasibility", "structural", "cooldown"} else 1)
    assert conversation(db, "failure") == durable_before
    # Subsequent direct/micro scope may not see any earlier full-input snapshot.
    engine._previous_summary = None
    with patch("agent.context_compressor.call_llm", return_value=_response("direct summary")) as direct:
        engine._generate_summary([{"role": "user", "content": "DIRECT-SCOPE-ONLY"}], bypass_cooldown=True)
    direct_prompt = _prompt(direct.call_args)
    assert "DIRECT-SCOPE-ONLY" in direct_prompt and "BODY-MIDDLE" not in direct_prompt
    db.close()


def test_clarify_answers_reach_full_input_whole_and_runtime_notices_never_do():
    """Raw tool bodies are the full-input rule; clarify is the one filtered shape. Headless runs
    persisted a runtime notice in the answer slot, which must not reach the summarizer as a user
    decision, while a real answer must arrive whole (prune stubs cap it far shorter)."""
    import json

    answer = "Deploy to production after 18:00 UTC. " + "Keep the canary at five percent. " * 40 + "ANSWER-END"
    notice = "[oneshot mode: no user available. Make the most reasonable assumption you can and continue.]"
    engine = _engine("lean")
    messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "Ship it."}]
    for index, response in enumerate((answer, notice)):
        call_id = f"clarify-{index}"
        messages += [
            {"role": "assistant", "content": "", "tool_calls": [{
                "id": call_id, "type": "function", "function": {"name": "clarify", "arguments": "{}"},
            }]},
            {"role": "tool", "tool_call_id": call_id, "content": json.dumps(
                {"question": "Where?", "choices_offered": ["staging", "production"], "user_response": response},
            )},
        ]
    for index in range(1, 24):
        messages += _round(index, RECENT)
    messages.append({"role": "user", "content": "Continue."})

    with patch("agent.context_compressor.call_llm", return_value=_response()) as transport:
        engine.compress(messages, force=True)

    prompt = _prompt(transport.call_args)
    assert "[clarify] user responded: " + json.dumps(answer) in prompt
    assert "[clarify] asked user a question" in prompt
    assert "most reasonable assumption" not in prompt


def test_summary_input_rehydrates_cold_pruned_originals_fail_soft(tmp_path, monkeypatch):
    """A cold-cache prune stub renders its archived original in the full summary input (steering
    kept last); the live rows keep the stub, and a missing archive leaves the stub text."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    db = open_persistence(profile_scope(home=tmp_path))
    seed_session(db, "rehydrate", "cli")
    source = _history()
    seed_messages(db, "rehydrate", *source)
    engine = _engine("lean")
    engine.bind_session_state(db, "rehydrate", persistence=db)
    pruned, count = engine.prune_tool_results_only(source, cold_cache=True)
    assert count > 0
    stub = next(row for row in pruned if row.get("tool_call_id") == "round-0")["content"]
    assert OLD not in stub
    live = deepcopy(pruned)

    with patch("agent.context_compressor.call_llm", return_value=_response()) as transport:
        engine.compress(pruned, force=True)
    replaced = _prompt(transport.call_args).split("BEGIN REPLACED REGION", 1)[1].split("END REPLACED REGION", 1)[0]
    record = replaced.split("[TOOL RESULT round-0]: ", 1)[1].split("\n\n[", 1)[0]
    assert OLD in record, "summary input must carry the archived original, not the stub"
    assert record.rstrip().endswith(STEERING.strip()) and record.count(STEER_MARKER_OPEN) == 1
    assert "cache/pruned/" in record
    assert pruned == live

    # Fail-soft: an unreadable archive keeps the stub text in the summary input.
    for path in (tmp_path / "cache" / "pruned").iterdir():
        path.unlink()
    engine2 = _engine("lean")
    engine2.bind_session_state(db, "rehydrate", persistence=db)
    with patch("agent.context_compressor.call_llm", return_value=_response()) as transport:
        engine2.compress(deepcopy(live), force=True)
    prompt = _prompt(transport.call_args)
    assert OLD not in prompt and stub.split(" — full result: ", 1)[0] in prompt
    db.close()
