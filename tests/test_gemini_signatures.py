import json
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

from src.ai_client import (
    DEFAULT_CHAIN_ORDER,
    DUMMY_THOUGHT_SIGNATURE,
    _build_fallback_chain,
    _is_gemini3,
    _prepare_messages_for_model,
)
from src.config import Config, config
from src.handlers import execute_agentic_request


def _history(first_extra=None):
    """user -> assistant (2 parallel tool calls) -> 2 tool results"""
    first = {"id": "c1", "type": "function", "function": {"name": "create_channel", "arguments": "{}"}}
    if first_extra:
        first["extra_content"] = first_extra
    second = {"id": "c2", "type": "function", "function": {"name": "create_role", "arguments": "{}"}}
    return [
        {"role": "user", "content": "setup"},
        {"role": "assistant", "tool_calls": [first, second]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok"},
        {"role": "tool", "tool_call_id": "c2", "content": "ok"},
    ]


def test_gemini_flash_lite_is_primary_by_default(monkeypatch):
    monkeypatch.delenv("AI_MODEL_GEMINI", raising=False)
    assert Config().ai_model_gemini == "gemini-3.1-flash-lite"
    assert DEFAULT_CHAIN_ORDER[0] == "gemini_flash_lite"
    label, model, _ = _build_fallback_chain()[0]
    assert label == "gemini_flash_lite"
    assert model == config.ai_model_gemini


@pytest.mark.parametrize("model,expected", [
    ("gemini-3.1-flash-lite", True),
    ("models/gemini-3.1-flash-lite", True),
    ("google/gemini-3.1-flash-lite", True),
    ("gemini-3.1-flash-lite-preview", True),
    ("gemma-4-31b-it", False),
    ("gemini-2.5-flash", False),
    ("openai/gpt-oss-120b", False),
])
def test_is_gemini3(model, expected):
    assert _is_gemini3(model) is expected


def test_real_signature_is_preserved_for_gemini3():
    real = {"google": {"thought_signature": "REAL_SIG"}}
    out = _prepare_messages_for_model(_history(real), "gemini-3.1-flash-lite")
    calls = out[1]["tool_calls"]
    assert calls[0]["extra_content"]["google"]["thought_signature"] == "REAL_SIG"
    # parallel calls: only the first one carries a signature
    assert "extra_content" not in calls[1]


def test_missing_signature_gets_dummy_on_first_call_only():
    out = _prepare_messages_for_model(_history(), "gemini-3.1-flash-lite")
    calls = out[1]["tool_calls"]
    assert calls[0]["extra_content"]["google"]["thought_signature"] == DUMMY_THOUGHT_SIGNATURE
    assert "extra_content" not in calls[1]


def test_tool_messages_get_function_name_for_gemini3_only():
    gem = _prepare_messages_for_model(_history(), "gemini-3.1-flash-lite")
    assert gem[2]["name"] == "create_channel"
    assert gem[3]["name"] == "create_role"

    other = _prepare_messages_for_model(_history(), "openai/gpt-oss-120b")
    assert "name" not in other[2]


def test_non_gemini3_providers_get_extra_content_stripped():
    real = {"google": {"thought_signature": "REAL_SIG"}}
    for model in ("gemma-4-31b-it", "@cf/google/gemma-4-26b-a4b-it", "openai/gpt-oss-120b"):
        out = _prepare_messages_for_model(_history(real), model)
        assert all("extra_content" not in tc for tc in out[1]["tool_calls"])


def test_prepare_does_not_mutate_shared_history():
    real = {"google": {"thought_signature": "REAL_SIG"}}
    history = _history(real)
    snapshot = json.dumps(history, sort_keys=True)
    _prepare_messages_for_model(history, "gemma-4-31b-it")        # strips on the copy
    _prepare_messages_for_model(_history(), "gemini-3.1-flash-lite")  # injects on the copy
    assert json.dumps(history, sort_keys=True) == snapshot


@pytest.mark.asyncio
async def test_agentic_loop_keeps_thought_signature_in_history(mock_guild, mock_admin_member):
    bot = MagicMock()
    msg = MagicMock(spec=discord.Message)
    msg.author = mock_admin_member
    msg.guild = mock_guild
    channel = MagicMock(spec=discord.TextChannel)
    channel.typing = MagicMock()
    channel.typing.return_value.__aenter__ = AsyncMock()
    channel.typing.return_value.__aexit__ = AsyncMock()

    async def mock_history(limit=10):
        return
        yield

    channel.history = mock_history
    msg.channel = channel
    msg.reply = AsyncMock()

    tool_call = MagicMock()
    tool_call.id = "call_1"
    tool_call.function.name = "create_channel"
    tool_call.function.arguments = json.dumps({"name": "bot-testing", "channel_type": "text"})
    # what the openai SDK exposes for Gemini 3's extra_content on a tool call
    tool_call.extra_content = {"google": {"thought_signature": "SIG_FROM_GEMINI"}}

    first = MagicMock()
    first.choices = [MagicMock(message=MagicMock(tool_calls=[tool_call]))]
    second = MagicMock()
    second.choices = [MagicMock(message=MagicMock(tool_calls=None, content="done"))]

    created = MagicMock()
    created.name = "bot-testing"
    created.id = 1
    mock_guild.create_text_channel = AsyncMock(return_value=created)

    ai = AsyncMock(side_effect=[first, second])
    with patch("src.handlers.request_ai_decision", ai):
        await execute_agentic_request(bot, msg, "make bot-testing")

    # messages handed to the 2nd model call must still hold the signature
    sent = ai.call_args_list[1].kwargs["messages"]
    assistant = next(m for m in sent if m.get("role") == "assistant")
    assert assistant["tool_calls"][0]["extra_content"]["google"]["thought_signature"] == "SIG_FROM_GEMINI"
    msg.reply.assert_called_with("done")
