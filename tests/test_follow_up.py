"""A message belongs to the chat before it: what the model is told about that, and what it gets."""

from __future__ import annotations

import asyncio

from pydantic_ai.messages import ModelResponse, TextPart
from test_subagent import scripted_model

from swarm.harness import Harness, base_prompt
from swarm.workspace import Workspace

NEW = "this chat is new"


def turns(tmp_path, *prompts, **how):
    """What the model was sent, turn by turn."""
    infos, seen = [], []
    h = Harness(scripted_model([ModelResponse(parts=[TextPart(f"answer {n}")]) for n, _ in enumerate(prompts)], capture_infos=infos), workspace=Workspace(root=tmp_path))
    real = h.ce.live_block
    h.ce.live_block = lambda line="": seen.append(real(line)) or seen[-1]

    async def run():
        async with h:
            for p in prompts:
                await h.turn(p, **how)
    asyncio.run(run())
    return h, seen


def test_only_the_first_message_of_a_chat_is_called_new(tmp_path):
    h, seen = turns(tmp_path, "continue", "and the other one?")
    assert NEW in seen[0] and "don't guess" in seen[0] and NEW not in seen[-1]
    said = str(h.history)
    assert "continue" in said and "answer 0" in said and "and the other one?" in said       # all of it is still there


def test_after_clear_it_is_new_again(tmp_path):
    h, _ = turns(tmp_path, "hello")
    assert not h.ce.new_chat
    h.clear()
    h.ce.new_chat = not h.history
    assert NEW in h.ce.live_block()


def test_another_agent_or_a_helper_is_not_told_so(tmp_path):
    assert NEW not in turns(tmp_path, "do this", by_person=False)[1][0]


def test_the_rule_is_in_the_prompt_and_older_messages_are_not_called_worthless(tmp_path):
    said = base_prompt(tmp_path)
    assert "## A message belongs to the chat before it" in said and "over older messages" not in said
