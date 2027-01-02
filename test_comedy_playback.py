import asyncio
from contextlib import asynccontextmanager
import json
import unittest
from unittest.mock import AsyncMock, patch

from discord_service import ensemble_typing, typing_delay
from ensemble import parse_performance
from fan_art import FanArtRotation
from scene_service import Incoming, SceneService


def beat(target=0, speaker="C009", end="landed"):
    return json.dumps({
        "lines": [
            {"speaker": "C001", "text": "**Emergency** rations?", "timing": "normal"},
            {"speaker": "C003", "text": "*shrugs* ||Yesterday.||", "timing": "beat"},
        ],
        "reactions": [{"speaker": speaker, "target_line": target, "reaction": "laugh"}],
        "disposition": end,
    })


class PerformanceTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.generate = AsyncMock(return_value=beat())
        self.send = AsyncMock(side_effect=range(101, 121))
        self.react = AsyncMock(return_value=True)
        self.service = SceneService(1, 2, self.generate, self.send, react=self.react)

    def message(self, n=10):
        return Incoming(n, 1, 2, 3, "Hungry?", addressed="C001")

    async def test_silent_participant_can_react_to_player_and_posted_line(self):
        with patch("scene_service.emit") as metrics:
            await self.service.handle(self.message())
        self.react.assert_awaited_once_with(2, "C009", 10, "😂")
        self.assertEqual([call.args[2] for call in self.send.await_args_list],
                         ["**Emergency** rations?", "*shrugs* ||Yesterday.||"])
        fields = metrics.call_args.kwargs
        self.assertEqual((fields["normal"], fields["beat"], fields["delivered"]), (1, 1, 2))
        self.assertTrue(fields["reacted"])
        self.generate.return_value = beat(target=2, end="retire")
        await self.service.handle(self.message(11))
        self.react.assert_awaited_with(2, "C009", 104, "😂")
        self.assertEqual(self.generate.await_args.args[4][-2]["disposition"], "landed")
        self.assertEqual(self.service.scenes[2].segments[-1][-1]["disposition"], "retire")

    async def test_bad_target_or_unavailable_reactor_cannot_redirect(self):
        for n, (who, target) in enumerate([("C001", 1), ("C009", True), ("C009", 100),
                                          ("C009", -1), ("C999", 0)]):
            self.generate.return_value = beat(target, who)
            await self.service.handle(self.message(30 + n))
        self.react.assert_not_awaited()
        self.assertEqual(self.send.await_count, 10)

    async def test_optional_reaction_failure_keeps_dialogue(self):
        self.react.side_effect = OSError()
        await self.service.handle(self.message())
        self.assertEqual(self.send.await_count, 2)

    async def test_removed_media_line_does_not_redirect_reaction(self):
        self.generate.return_value = beat(2)
        self.service.render_line = lambda text, art: "" if "Yesterday" in text else text
        await self.service.handle(self.message())
        self.react.assert_not_awaited()
        self.assertNotIn("disposition", self.service.scenes[2].segments[-1][-1])

    async def test_interrupt_drops_pending_reaction_and_ending(self):
        @asynccontextmanager
        async def playback(channel, lines, interrupted, elapsed):
            self.assertEqual(lines, [("C001", "normal"), ("C003", "beat")])
            async def wait(index):
                if index == 1:
                    interrupted.set()
            yield wait, None
        self.generate.return_value = beat(2)
        self.service.typing_batch = playback
        await self.service.handle(self.message())
        self.react.assert_not_awaited()
        self.assertEqual(self.send.await_count, 1)
        self.assertNotIn("disposition", self.service.scenes[2].segments[-1][-1])

    async def test_pause_starts_after_previous_post_even_with_overlapping_typing(self):
        class Channel:
            @asynccontextmanager
            async def typing(self):
                yield
        self.assertEqual([typing_delay(k) for k in ("immediate", "normal", "beat", "dramatic")],
                         [0.3, 1.5, 2.5, 3.5])
        async with ensemble_typing(lambda _: Channel(), OSError, [("C001", "normal"), ("C003", "immediate")],
                                   asyncio.Event(), 10, stagger=0) as (wait, finish):
            await asyncio.wait_for(wait(0), 1)
            start = asyncio.get_running_loop().time()
            await finish(0)
            await asyncio.wait_for(wait(1), 2)
            self.assertGreaterEqual(asyncio.get_running_loop().time() - start, 0.28)
            await finish(1)

    def test_duplicate_art_marker_does_not_move_reaction_to_wrong_line(self):
        gallery = FanArtRotation([{"id": "FA001", "filename": "tree.jpg"}], "https://example.test/")
        gallery.offer()[1]()
        for target, expected in [(0, 0), (2, None), (3, 2)]:
            data = json.loads(beat(target))
            data["lines"][0]["text"] += " [[fan-art:FA001]]"
            data["lines"].insert(1, {"speaker": "C003", "text": "[[fan-art:FA001]]", "timing": "beat"})
            output = gallery.ensure_shown(json.dumps(data))
            parsed = parse_performance(output, "C001", ("C001", "C003", "C009"))
            self.assertEqual(len(parsed.lines), 2)
            self.assertEqual(parsed.reaction[1] if parsed.reaction else None, expected)

    def test_model_cannot_supply_arbitrary_delays_or_endings(self):
        for output in (beat(end="other"), beat().replace('"beat"', '600')):
            with self.assertRaises(ValueError):
                parse_performance(output, "C001", ("C001", "C003", "C009"))
