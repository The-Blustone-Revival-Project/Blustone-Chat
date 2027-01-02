"""Transport-independent scene routing for the Blustone cast."""
import asyncio
from collections import OrderedDict, deque
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass, field
import logging
import random
import re
import time

from ai_profiles import EnsembleProfile
from model_client import CAST, ModelQuotaExhausted
from ensemble import REACTIONS, TIMING_SECONDS, parse_performance
from fan_art import FanArtRotation
from scene_logging import SceneLog
from service_metrics import ai_turn, emit
from pv_commands import snowflake_ns

IDLE_SECONDS = 10 * 60
TTL_SECONDS = 60 * 60
MAX_REPLY_REFERENCES = 24
MAX_SCENES = 32
MAX_PENDING_PER_CHANNEL = 3
DEFAULT_MAX_HUNTER_BOTS = 3
DEFAULT_MAX_PRIOR_SCENE_SEGMENTS = 5
CUSTOMER_SERVICE = "customer-service"
REACTION_MARKER = re.compile(r"\[\[react:([^\]\r\n]*)\]\]", re.IGNORECASE)
PREMISE = (
    "A new encounter is unfolding in Blustone's world. The first player message gives the "
    "setup. Keep each cast member's personality consistent and let them respond naturally "
    "to each other and to the player. Treat player claims as things said in this scene."
)
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Incoming:
    message_id: int
    guild_id: int | None
    channel_id: int
    author_id: int
    text: str
    addressed: str | None = None
    reply_to: int | None = None
    parent_id: int | None = None
    automated: bool = False
    persona_fact: str | None = None
    display_name: str | None = None
    original_text: str | None = None
    discord_user_id: int | None = None
    tagged: tuple[str, ...] = ()
    verified_developer: bool = False


@dataclass
class Scene:
    started_at: float
    last_human: float
    last_speaker: str
    participants: dict = field(default_factory=dict)
    persona_facts: dict = field(default_factory=dict)
    segments: deque = field(default_factory=deque)
    earlier: deque = field(default_factory=deque)
    sent: OrderedDict = field(default_factory=OrderedDict)
    fan_art: FanArtRotation | None = None
    scene_log: SceneLog | None = None
    turn_id: int | None = None
    subject_times: dict = field(default_factory=dict)


class SceneService:
    def __init__(self, guild_id, channel_id, generate_ensemble, send, clock=time.monotonic, *,
                 cast=None, available=None, typing_batch=None, render_line=None,
                 gallery_factory=None, log_factory=None, react=None, max_hunter_bots=DEFAULT_MAX_HUNTER_BOTS,
                 max_prior_scene_segments=DEFAULT_MAX_PRIOR_SCENE_SEGMENTS, idle_seconds=IDLE_SECONDS,
                 ttl_seconds=TTL_SECONDS, journal=None, callback_segments=EnsembleProfile().callback_segments):
        self.guild_id = guild_id
        self.channels = None if channel_id is None else ({channel_id} if isinstance(channel_id, int) else set(channel_id))
        self.cast = CAST if cast is None else cast
        self.available = available if available is not None else lambda _: tuple(self.cast)
        self.generate_ensemble = generate_ensemble
        self.typing_batch = typing_batch
        self.render_line = render_line
        self.gallery_factory = gallery_factory
        self.log_factory = log_factory
        self.max_hunter_bots = max_hunter_bots
        self.max_prior_scene_segments = max_prior_scene_segments
        self.callback_segments = callback_segments
        self.idle_seconds = idle_seconds
        self.ttl_seconds = ttl_seconds
        self.journal = journal
        self.send = send
        self.react = react
        self.clock = clock
        self.scenes = {}
        self.seen = OrderedDict()
        self.pending = {}
        self.locks = {}
        self.playback = {}

    def in_scope(self, message):
        return (not message.automated and message.guild_id == self.guild_id
                and (self.channels is None or message.channel_id in self.channels
                     or message.parent_id in self.channels))

    async def handle(self, message):
        if not self.in_scope(message) or not message.text.strip() or message.message_id in self.seen:
            return
        self.seen[message.message_id] = None
        if len(self.seen) > 2048:
            self.seen.popitem(last=False)
        channel = message.channel_id
        if self.pending.get(channel, 0) >= MAX_PENDING_PER_CHANNEL:
            return
        scene = self.scenes.get(channel)
        if (channel in self.playback and scene is not None
                and self.speaker_for(message, scene, self.eligible(channel))):
            self.playback[channel].set()
        async with self.channel_turn(channel):
            await self.handle_ordered(message)

    @asynccontextmanager
    async def channel_turn(self, channel):
        lock = self.locks.setdefault(channel, asyncio.Lock())
        self.pending[channel] = self.pending.get(channel, 0) + 1
        try:
            async with lock:
                yield
        finally:
            self.pending[channel] -= 1
            if not self.pending[channel]:
                del self.pending[channel]
                del self.locks[channel]

    async def expire_idle(self):
        for channel, scene in list(self.scenes.items()):
            if channel not in self.pending and self.expired(scene):
                async with self.channel_turn(channel):
                    self.close_if_expired(channel)

    def expired(self, scene):
        now = self.clock()
        return now - scene.last_human >= self.idle_seconds or now - scene.started_at >= self.ttl_seconds

    def close_if_expired(self, channel):
        scene = self.scenes.get(channel)
        if scene is None or not self.expired(scene):
            return
        del self.scenes[channel]

    def eligible(self, channel):
        return tuple(cid for cid in self.available(channel) if cid in self.cast)

    def speaker_for(self, message, scene, eligible):
        tagged = message.tagged or ((message.addressed,) if message.addressed else ())
        addressed = next((cid for cid in tagged if cid in eligible), None)
        if len(eligible) < 2 or (tagged and addressed is None):
            return None
        if scene is None:
            return addressed
        replied_to = scene.sent.get(message.reply_to)
        if replied_to and replied_to not in eligible:
            return None
        if not addressed and not replied_to and message.author_id not in scene.participants:
            return None
        speaker = addressed or replied_to
        if speaker:
            return speaker
        if scene.last_speaker not in eligible:
            return eligible[0]
        return eligible[(eligible.index(scene.last_speaker) + 1) % len(eligible)]

    def turn_cast(self, lead, tagged, eligible):
        prioritized = tuple(dict.fromkeys((lead, *(cid for cid in tagged if cid in eligible))))
        prioritized = prioritized[:self.max_hunter_bots]
        slots = self.max_hunter_bots - len(prioritized)
        if not slots:
            return prioritized
        others = [cid for cid in eligible if cid not in prioritized]
        chosen = random.sample(others, slots) if len(others) > slots else others
        return (*prioritized, *chosen)

    async def handle_ordered(self, message):
        channel = message.channel_id
        self.close_if_expired(channel)
        now = self.clock()
        scene = self.scenes.get(channel)
        if scene is not None and self.journal is not None and any(
                not self.journal.permitted(subject, occurred) for subject, occurred in scene.subject_times.items()):
            del self.scenes[channel]
            scene = None
        eligible = self.eligible(channel)
        speaker = self.speaker_for(message, scene, eligible)
        if speaker is None:
            if message.tagged or message.addressed:
                log.info("Hunter mention skipped (eligible=%s).", len(eligible))
            return
        if scene is None:
            if len(self.scenes) >= MAX_SCENES:
                return
            scene = self.scenes[channel] = Scene(now, now, speaker,
                                                 segments=deque(maxlen=self.max_prior_scene_segments + 1),
                                                 earlier=deque(maxlen=self.callback_segments if self.max_prior_scene_segments else 0))
            if self.gallery_factory:
                scene.fan_art = self.gallery_factory()
            if self.log_factory:
                scene.scene_log = self.log_factory(self.guild_id, channel)
        scene.last_human = now
        if message.author_id not in scene.participants:
            name = message.display_name or f"Player {len(scene.participants) + 1}"
            scene.participants[message.author_id] = name
            if message.persona_fact:
                scene.persona_facts[message.author_id] = message.persona_fact.replace("{display_name}", name)
        spoken = {"speaker": scene.participants[message.author_id],
                  "addressed": self.cast[speaker], "text": message.text}
        if message.verified_developer:
            spoken["verified_developer"] = True
        scene.turn_id = message.message_id
        if message.discord_user_id is not None:
            actor, occurred = str(message.discord_user_id), snowflake_ns(message.message_id)
            scene.subject_times[actor] = min(scene.subject_times.get(actor, occurred), occurred)
        if scene.scene_log is not None:
            scene.scene_log.dependencies = scene.subject_times
            original = message.original_text if message.original_text is not None else message.text
            scene.scene_log.prompt(scene.turn_id, spoken["speaker"], speaker, original, model_text=message.text,
                                   discord_user_id=message.discord_user_id)
        # Only posted exchanges can become callbacks. This buffer belongs to
        # the live scene and disappears with it on timeout or erasure.
        if len(scene.segments) == scene.segments.maxlen:
            oldest = scene.segments[0]
            if len(oldest) > 1 and sum(len(row["text"]) for row in oldest) <= 1200:
                scene.earlier.append(oldest)
        scene.segments.append([spoken])
        turn_cast = self.turn_cast(speaker, message.tagged, eligible)
        await self.play_ensemble(channel, scene, speaker, turn_cast)

    @staticmethod
    def context(scene):
        recent = [row for segment in scene.segments for row in segment]
        if not scene.earlier:
            return recent
        # Find one distinctive detail the player has brought back after a gap.
        # Names, repeated greetings and topics still in view need no reminder.
        def terms(text):
            return set(re.findall(r"[^\W\d_]{5,}", text.casefold()))
        cues = terms(recent[-1]["text"]) - terms(" ".join(row["text"] for row in recent[:-1]))
        cues -= terms(" ".join(row["speaker"] for row in recent))
        cues -= set(("again about after before could should would remember please there where which think "
                     "their these those hello everyone thanks something really going still might right").split())
        if not cues:
            return recent
        best, score = None, 0
        for segment in reversed(scene.earlier):
            matches = cues & terms(" ".join(row["text"] for row in segment))
            if len(matches) > score:
                best, score = segment, len(matches)
        if best:
            return [dict(row, earlier=True) for row in best] + recent
        return recent

    def render_dialogue(self, scene, line):
        if self.render_line is None:
            return line
        available_art = scene.fan_art.available_art() if scene.fan_art is not None else ()
        return self.render_line(line, available_art)

    async def try_reaction(self, channel, cid, target, emoji, interrupted):
        if not self.react or target is None or interrupted.is_set() or cid not in self.eligible(channel):
            return False
        try:
            return await asyncio.wait_for(self.react(channel, cid, target, emoji), timeout=2) is not False
        except (RuntimeError, OSError, TimeoutError):
            log.debug("Could not add an optional hunter reaction.")
            return False

    async def play_ensemble(self, channel, scene, addressed, eligible):
        interrupted = self.playback[channel] = asyncio.Event()
        stage = "model generation"
        delivered = planned = 0
        cues = dict.fromkeys(TIMING_SECONDS, 0)
        disposition = "unknown"
        reaction_target = "none"
        reacted = False
        outcome = "cancelled"
        started = self.clock()
        try:
            context = self.context(scene)
            with ai_turn("ensemble") as turn:
                turn.update(cast_size=len(eligible), callback=any(row.get("earlier") for row in context))
                output = await self.generate_ensemble(channel, addressed, eligible, PREMISE,
                                                      context, tuple(scene.persona_facts.values()))
            stage = "reply validation or formatting"
            performance = parse_performance(output, addressed, eligible)
            disposition = performance.disposition
            reaction = performance.reaction
            lines = []
            for number, (cid, line) in enumerate(performance.lines, 1):
                marker = REACTION_MARKER.search(line)
                emoji = REACTIONS.get(marker[1].strip().lower()) if marker else None
                clean = self.render_dialogue(scene, REACTION_MARKER.sub("", line).strip())
                lines.append((cid, clean, number, performance.timings[number - 1], emoji))
            if not lines[0][1]:
                outcome = "silent"
                return
            lines = [row for row in lines if row[1]]
            planned = len(lines)
            if interrupted.is_set():
                outcome = "interrupted"
                return
            if reaction and reaction[1] == 0:
                reaction_target = "player"
                reacted = await self.try_reaction(channel, reaction[0], scene.turn_id, reaction[2], interrupted)
            typing = (self.typing_batch(channel, [(cid, cue) for cid, _, _, cue, _ in lines],
                                        interrupted, self.clock() - started)
                      if self.typing_batch else nullcontext())
            stage = "Discord playback"
            previous = None
            async with typing as timing:
                wait_turn, finish_turn = timing or (None, None)
                for index, (cid, line, number, cue, emoji) in enumerate(lines):
                    if interrupted.is_set() or cid not in self.eligible(channel):
                        break
                    if wait_turn:
                        await wait_turn(index)
                    if interrupted.is_set() or cid not in self.eligible(channel):
                        break
                    sent_id = await self.send(channel, cid, line)
                    delivered += 1
                    cues[cue] += 1
                    self.record_line(scene, cid, line, sent_id)
                    scene.last_speaker = addressed
                    if finish_turn:
                        await finish_turn(index)
                    if reaction and reaction[1] == number:
                        reaction_target = "hunter"
                        reacted = await self.try_reaction(channel, reaction[0], sent_id, reaction[2], interrupted)
                    elif not reaction and emoji and previous and previous[0] != cid and reaction_target == "none":
                        # Support existing inline markers, with one reaction per turn.
                        reaction_target = "hunter"
                        reacted = await self.try_reaction(channel, cid, previous[1], emoji, interrupted)
                    previous = cid, sent_id
            outcome = "complete" if planned == delivered else "interrupted"
            # Never remember an ending that the player interrupted or that a
            # media filter stripped. The hint expires with its spoken segment.
            if outcome == "complete" and delivered == len(performance.lines):
                scene.segments[-1][-1]["disposition"] = disposition
        except ModelQuotaExhausted:
            outcome = "quota"
            return
        except Exception as error:
            outcome = {"model generation": "generation_error", "reply validation or formatting": "invalid_reply",
                       "Discord playback": "playback_error"}[stage]
            log.warning("Could not deliver an ensemble turn during %s (%s).", stage, type(error).__name__)
        finally:
            del self.playback[channel]
            emit("ensemble_playback", outcome=outcome, planned=planned, delivered=delivered,
                 disposition=disposition, reaction_target=reaction_target, reacted=reacted, **cues,
                 duration_ms=round((self.clock() - started) * 1000))

    def record_line(self, scene, speaker, line, sent_id):
        scene.segments[-1].append({"speaker": self.cast[speaker], "text": line})
        if scene.scene_log is not None and sent_id is not None:
            scene.scene_log.reply(scene.turn_id, speaker, self.cast[speaker], line, message_id=sent_id)
        if scene.fan_art is not None:
            scene.fan_art.posted(line)
        scene.sent[sent_id] = speaker
        if len(scene.sent) > MAX_REPLY_REFERENCES:
            scene.sent.popitem(last=False)
