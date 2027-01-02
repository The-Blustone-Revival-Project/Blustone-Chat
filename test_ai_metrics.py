import asyncio
from io import BytesIO
import json
import time
import unittest
from unittest.mock import AsyncMock, patch

from discord_service import natara_profile, retry_nataras_model
from model_client import ModelTemporarilyUnavailable, respond
from scene_service import Incoming, SceneService
from service_metrics import ai_turn, model_request, token_counts, tool_call


def response(output):
    return BytesIO(json.dumps({
        "status": "completed", "output": [output],
        "usage": {"input_tokens": 400, "input_tokens_details": {"cached_tokens": 300},
                  "output_tokens": 80, "output_tokens_details": {"reasoning_tokens": 50}},
    }).encode())


class MetricsTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.events = []
        self.enterContext(patch("service_metrics.log.info",
                                side_effect=lambda line: self.events.append(json.loads(line))))

    def events_for(self, event):
        return [row for row in self.events if row["event"] == event]

    def test_tool_round_counts_once_without_content(self):
        wire = {"input": [{"role": "user", "content": {"text": "SECRET"}}],
                "max_output_tokens": 100, "reasoning": {"effort": "medium"}}
        first = response({"type": "function_call", "name": "find_portraits", "call_id": "SECRET",
                          "arguments": json.dumps({"outfit": "SECRET"})})
        second = response({"type": "message", "content": [{"type": "output_text", "text": "SECRET"}]})
        with patch("model_client.urlopen", side_effect=[first, second]), ai_turn("ensemble"):
            respond(wire, "SECRET", functions=[({"name": "find_portraits"}, lambda _: "SECRET")])
        initial, follow = self.events_for("model_request")
        self.assertEqual((initial["phase"], follow["phase"]), ("initial", "tool_followup"))
        self.assertEqual(initial["budget_pct"], 80)
        turn, = self.events_for("ai_turn")
        self.assertEqual((turn["requests"], turn["tool_calls"]), (2, 1))
        self.assertEqual((turn["uncached_tokens"], turn["cached_tokens"]), (200, 600))
        self.assertEqual((turn["reasoning_tokens"], turn["nonreasoning_tokens"]), (100, 60))
        self.assertEqual(self.events_for("model_tool")[0]["tool"], "find_portraits")
        self.assertNotIn("SECRET", str(self.events))

    async def test_profiles_are_isolated_across_threads_and_retries(self):
        async def run(dm, count):
            attempts = 0
            def attempt():
                nonlocal attempts
                attempts += 1
                if dm and attempts == 1:
                    model_request({}, time.monotonic(), "http_error", http_status=429)
                    raise ModelTemporarilyUnavailable()
                model_request({}, time.monotonic(), "success", result={"usage": {"input_tokens": count}})
            with ai_turn(natara_profile(dm, True)):
                await retry_nataras_model(attempt)

        with patch("discord_service.asyncio.sleep", new=AsyncMock()):
            await asyncio.gather(run(True, 20), run(False, 50))
        turns = {row["profile"]: row for row in self.events_for("ai_turn")}
        self.assertEqual(turns["customer_service"]["input_tokens"], 50)
        self.assertEqual(turns["developer"]["retries"], 1)
        self.assertEqual(turns["developer"]["requests"], 2)
        self.assertNotIn("input_tokens", turns["developer"])
        self.assertEqual(natara_profile(True, False), "customer_service")

    def test_missing_zero_and_incomplete(self):
        self.assertEqual(token_counts({"input_tokens": False}), {})
        self.assertEqual(token_counts({"input_tokens": 1, "input_tokens_details": {"cached_tokens": 0}})["uncached_tokens"], 1)
        model_request({}, time.monotonic(), "incomplete", result={"incomplete_details": {"reason": "max_output_tokens"}})
        self.assertEqual(self.events[-1]["reason"], "max_output_tokens")
        with self.assertRaises(ValueError), ai_turn("ensemble"), tool_call("SECRET"):
            raise ValueError("SECRET")
        self.assertNotIn("SECRET", str(self.events))
        self.assertEqual(self.events[-1]["outcome"], "error")

    async def test_invalid_playback_is_distinct_from_model_failure(self):
        send = AsyncMock()
        service = SceneService(1, 2, AsyncMock(return_value="invalid"), send)
        with self.assertLogs("scene_service", level="WARNING"):
            await service.handle(Incoming(1, 1, 2, 3, "Hello", addressed="C001"))
        self.assertEqual(self.events_for("ai_turn")[0]["outcome"], "success")
        self.assertEqual(self.events_for("ensemble_playback")[0]["outcome"], "invalid_reply")
        send.assert_not_awaited()
