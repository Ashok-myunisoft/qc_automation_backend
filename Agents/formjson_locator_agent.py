"""AI fallback for locating a moved formjson file in the source repository.

The agent is deliberately narrow: it may suggest one path, but never supplies
form metadata. ``service.screen_spec`` verifies the path and parses the JSON
before anything from it is used.
"""
from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path

from agent_framework import Agent
from agent_framework.openai import OpenAIChatCompletionClient
from dotenv import load_dotenv
from service import token_usage


load_dotenv()
logger = logging.getLogger(__name__)

_FENCE_RE = re.compile(r"^```(?:json)?[ \t]*\r?\n(?P<body>[\s\S]*?)\r?\n```$", re.I)


def parse_candidate_path(text: str) -> str | None:
    """Parse the agent's tiny JSON contract without trusting its contents."""
    stripped = (text or "").strip()
    match = _FENCE_RE.fullmatch(stripped)
    data = json.loads(match.group("body") if match else stripped)
    path = data.get("path") if isinstance(data, dict) else None
    return path.strip() if isinstance(path, str) and path.strip() else None


class FormJsonLocatorAgent:
    """Suggests a moved formjson path only after deterministic lookup failed."""

    def __init__(self):
        self.client = OpenAIChatCompletionClient(
            model=os.getenv("FORMJSON_LOCATOR_MODEL", os.getenv("ANALYSIS_OPENAI_MODEL", os.getenv("OPENAI_MODEL")))
        )
        self.instructions = Path("prompts/formjson_locator_prompt.txt").read_text(encoding="utf-8")
        self.agent = Agent(
            name="FormJsonLocatorAgent",
            client=self.client,
            instructions=self.instructions,
        )

    async def locate(self, context: dict) -> str | None:
        response = await token_usage.run(
            self.agent, "FormJSON location context:\n" + json.dumps(context, ensure_ascii=False),
            agent_name="FormJsonLocatorAgent", screen=context.get("screen") or context.get("screen_name"),
        )
        logger.info("FormJsonLocatorAgent raw response=%s", response.text)
        try:
            return parse_candidate_path(response.text)
        except (json.JSONDecodeError, TypeError, ValueError):
            logger.warning("FormJsonLocatorAgent returned invalid JSON")
            return None
