"""Fit what we send to the model into its context window.

Models only "see" a fixed number of tokens (OLLAMA_CONTEXT_LENGTH for Ollama).
If a request is bigger, the runtime silently drops the oldest text, so the
model can lose the system prompt or the document excerpts. Instead we decide
what to leave out:

  always kept:  system prompt, the new question, room for the reply
  then:         document excerpts (least relevant dropped first)
  then:         as much recent chat history as fits (oldest dropped first)

Token counts are estimated (about 3.5 characters per token, slightly
pessimistic for English) because exact counting needs each model's tokenizer.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

CHARS_PER_TOKEN = 3.5
PER_MESSAGE_OVERHEAD = 4  # role markers etc.


def estimate_tokens(text: str) -> int:
    return int(len(text) / CHARS_PER_TOKEN) + PER_MESSAGE_OVERHEAD


def reply_reserve(context_tokens: int) -> int:
    """Room left for the answer. Reasoning models think before answering, so be generous."""
    return min(max(512, context_tokens // 4), 8192)


@dataclass
class Fitted:
    messages: list[dict]
    sources: list[dict]
    history_dropped: int  # earlier chat messages left out
    sources_dropped: int  # document excerpts left out


def fit(
    *,
    system_prompt: str,
    history: list[dict],
    question: str,
    sources: list[dict],
    build_sources_prompt: Callable[[list[dict]], str] | None,
    context_tokens: int,
) -> Fitted:
    """Build the message list for one request within `context_tokens`.

    `sources` are document excerpts ordered most relevant first;
    `build_sources_prompt` turns the kept ones into a system message (None:
    no document mode)."""
    budget = context_tokens - reply_reserve(context_tokens)
    fixed = estimate_tokens(system_prompt) + estimate_tokens(question)

    # 1. Document excerpts: keep the most relevant ones that fit. They are worth
    #    more than old chat turns for answering this question.
    kept_sources = list(sources)
    sources_msg = None
    if build_sources_prompt is not None:
        while True:
            sources_msg = build_sources_prompt(kept_sources)
            if fixed + estimate_tokens(sources_msg) <= budget or not kept_sources:
                break
            kept_sources.pop()  # least relevant
        fixed += estimate_tokens(sources_msg)

    # 2. History: newest first, as much as fits.
    room = budget - fixed
    kept: list[dict] = []
    for msg in reversed(history):
        cost = estimate_tokens(msg["content"])
        if cost > room:
            break
        kept.append(msg)
        room -= cost
    kept.reverse()
    # Don't start mid-exchange with an answer whose question was dropped.
    while kept and kept[0]["role"] == "assistant":
        kept.pop(0)

    messages = [{"role": "system", "content": system_prompt}, *kept]
    if sources_msg is not None:
        messages.append({"role": "system", "content": sources_msg})
    messages.append({"role": "user", "content": question})
    return Fitted(messages, kept_sources, len(history) - len(kept), len(sources) - len(kept_sources))
