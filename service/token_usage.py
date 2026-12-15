"""Per-call OpenAI token telemetry.

The agent framework passes provider-reported usage through on every
``AgentResponse``.  Keep collection in this small shared module so all agents
report the same fields and no prompt-length approximation is ever used.
"""
from __future__ import annotations

import contextvars
import functools
import inspect
import logging
from contextlib import contextmanager
from typing import Any, Callable


logger = logging.getLogger("token_usage")

# A ContextVar is safe for concurrent WebSocket generations: each asyncio task
# gets its own screen value and child awaits retain it.
_screen: contextvars.ContextVar[str] = contextvars.ContextVar("token_usage_screen", default="unknown")


@contextmanager
def screen_context(screen: str | None):
    """Tag all model calls made in this async task with one screen name."""
    token = _screen.set((screen or "unknown").strip() or "unknown")
    try:
        yield
    finally:
        _screen.reset(token)


def set_screen(screen: str | None):
    """Set the screen for a request that resolves its target mid-function."""
    return _screen.set((screen or "unknown").strip() or "unknown")


def reset_screen(token: contextvars.Token) -> None:
    _screen.reset(token)


def screen_scoped(argument: str):
    """Decorate an async function whose named argument identifies its screen."""
    def decorate(fn: Callable[..., Any]):
        signature = inspect.signature(fn)

        @functools.wraps(fn)
        async def wrapped(*args: Any, **kwargs: Any):
            bound = signature.bind_partial(*args, **kwargs)
            with screen_context(bound.arguments.get(argument)):
                return await fn(*args, **kwargs)

        return wrapped
    return decorate


async def run(agent: Any, message: Any, *, agent_name: str, screen: str | None = None, **kwargs: Any):
    """Run an Agent and log the provider-reported usage for this exact call."""
    response = await agent.run(message, **kwargs)
    usage = getattr(response, "usage_details", None) or {}
    active_screen = (screen or _screen.get() or "unknown").strip() or "unknown"
    # ``input_token_count`` is OpenAI's full input count. ``cached_tokens`` is
    # reported separately so dashboards can calculate billed/non-cached input.
    event = {
        "event": "openai_token_usage",
        "screen": active_screen,
        "agent": agent_name,
        "input_tokens": usage.get("input_token_count"),
        "cached_tokens": usage.get(
            "cache_read_input_token_count",
            usage.get("prompt/cached_tokens", usage.get("openai.cached_input_tokens", 0)),
        ),
        "output_tokens": usage.get("output_token_count"),
        "model": getattr(response, "model", None),
        "response_id": getattr(response, "response_id", None),
    }
    logger.info("%s", event)
    return response
