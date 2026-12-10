"""Fork: thinking in the messaging progress feed takes the platform's reasoning look."""
from types import SimpleNamespace

import pytest

from gateway.config import Platform
from gateway.display_config import resolve_display_setting
from gateway.run_turn_progress import GatewayTurnProgressMixin


@pytest.fixture(autouse=True)
def _discord_plugin_registered():
    """Discord's subtext default is a plugin ``display_overrides``, as in the live gateway."""
    from hermes_cli.plugins import discover_plugins

    discover_plugins()


def _render(platform, text, user_config=None):
    ctx = SimpleNamespace(source=SimpleNamespace(platform=platform), user_config=user_config or {},
                          resolve_display_setting=resolve_display_setting)
    host = SimpleNamespace(_ctx=ctx, _THINKING_QUOTE_PREFIXES=GatewayTurnProgressMixin._THINKING_QUOTE_PREFIXES)
    return GatewayTurnProgressMixin._progress_thinking_line(host, text)


def test_discord_renders_thinking_as_grey_subtext_per_line():
    text = "I'm checking the scheduler logs.\n\nThe lock was held by the 04:00 batch."
    assert _render(Platform.DISCORD, text) == (
        "-# 💭 I'm checking the scheduler logs.\n-# The lock was held by the 04:00 batch.")


def test_code_fences_inside_thinking_cannot_open_a_block_on_discord():
    rendered = _render(Platform.DISCORD, "Plan:\n```\nrm -rf x\n```")
    assert all(line.startswith("-# ") for line in rendered.splitlines())


def test_reasoning_style_override_is_respected():
    cfg = {"display": {"platforms": {"discord": {"reasoning_style": "blockquote"}}}}
    assert _render(Platform.DISCORD, "one\ntwo", cfg) == "> 💭 one\n> two"


def test_platforms_without_a_quote_style_keep_the_plain_prefix():
    assert _render(Platform.TELEGRAM, "one") == "💬 one"
