"""Keep the configured non-reasoning agents off Responses-only options."""
import asyncio
import ast
import json
import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from agent_framework import Agent
from agent_framework.openai import OpenAIChatCompletionClient
from openai import AsyncOpenAI

from Agents.architecture_agent import ArchitectureAgent
from Agents.test_case_agent import TestCaseAgent
from service import token_usage


class AgentClientTests(unittest.TestCase):
    def test_request_omits_encrypted_reasoning(self):
        requests = []

        def respond(request):
            requests.append((request.url.path, json.loads(request.content)))
            return httpx.Response(200, json={
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "created": 1,
                "model": "gpt-4.1-mini",
                "choices": [{
                    "finish_reason": "stop", "index": 0,
                    "message": {"content": "ok", "role": "assistant"},
                }],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            })

        async def exercise():
            async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http_client:
                client = OpenAIChatCompletionClient(
                    model="gpt-4.1-mini",
                    async_client=AsyncOpenAI(api_key="test-key", http_client=http_client),
                )
                await Agent(name="SmokeTestAgent", client=client).run("hello")

        asyncio.run(exercise())
        self.assertEqual(len(requests), 1)
        self.assertEqual(requests[0][0], "/v1/chat/completions")
        self.assertNotIn("include", requests[0][1])

    def test_generation_agents_use_chat_completions(self):
        with patch.dict(os.environ, {
            "OPENAI_API_KEY": "test-key",
            "OPENAI_MODEL": "gpt-4o-mini",
            "AI_MODEL": "gpt-4.1-mini",
        }):
            for agent_class in (ArchitectureAgent, TestCaseAgent):
                with self.subTest(agent=agent_class.__name__):
                    self.assertIsInstance(agent_class().client, OpenAIChatCompletionClient)

    def test_chat_completion_cached_tokens_are_logged(self):
        class FakeAgent:
            async def run(self, message):
                return SimpleNamespace(
                    usage_details={
                        "input_token_count": 120,
                        "cache_read_input_token_count": 70,
                        "output_token_count": 35,
                    },
                    model="gpt-4.1-mini",
                    response_id="test-response",
                )

        with self.assertLogs("token_usage", level="INFO") as captured:
            with token_usage.screen_context("SkillDomain"):
                asyncio.run(token_usage.run(FakeAgent(), "test", agent_name="TestCaseAgent"))
        event = ast.literal_eval(captured.records[0].getMessage())
        self.assertEqual(
            (event["screen"], event["agent"], event["input_tokens"],
             event["cached_tokens"], event["output_tokens"]),
            ("SkillDomain", "TestCaseAgent", 120, 70, 35),
        )


if __name__ == "__main__":
    unittest.main()
