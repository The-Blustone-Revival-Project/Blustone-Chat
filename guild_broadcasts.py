"""Public Discord broadcasts. Private player notices never enter this path."""
import asyncio
from contextlib import closing, contextmanager
import sqlite3
import time

import aiohttp
import discord
from resource_tools import tool, obj, choices, TEXT, INT

from chat_erasure import QueueError, epoch_ns
from player_notifications import GAME_NOTICES
from queue_notifications import NotificationQueue, TOKEN
from service_metrics import emit
from world_names import WorldNames

TOPICS = {"announcement": "Platform announcements", "maintenance": "World maintenance",
          "events": "Deals and events", "guild_battle": "Guild battles"}
KINDS = {"announcement": "announcement", "maintenance_reminder": "maintenance",
         "maintenance_started": "maintenance", "maintenance_completed": "maintenance",
         "hot_deal": "events", "time_limit_event": "events",
         **{k: "guild_battle" for k in GAME_NOTICES if k.startswith("gvg_")}}
MAINTENANCE = {
    "en": ("Maintenance begins", "Maintenance has started.", "Maintenance has ended."),
    "ko": ("점검 시작 예정", "점검이 시작되었습니다.", "점검이 종료되었습니다."),
    "ja": ("メンテナンス開始予定", "メンテナンスが始まりました。", "メンテナンスが終了しました。"),
    "zh-CN": ("预计维护开始时间", "维护已开始。", "维护已结束。"),
    "zh-TW": ("預計維護開始時間", "維護已開始。", "維護已結束。"),
}
TYPE = "notification.broadcast.v1"
PUBLIC_EVENTS = [k for k in KINDS if KINDS[k] in ("events", "guild_battle")]
PUBLISH = tool("publish_broadcast", "Preview for configured developer only. Supply announcement text OR event and world ID. Expiry minutes 1–1440.",
               obj(dict(announcement=TEXT, event=choices(*PUBLIC_EVENTS), world=INT, minutes=INT)))


async def preview_broadcast(service, i, announcement=None, event=None, world=None, minutes=60):
    if not 1 <= minutes <= 1440:
        raise ValueError("Invalid expiry")
    if announcement and not event and world is None:
        payload = {"type": TYPE, "kind": "announcement", "text": announcement.strip()}
    elif event in PUBLIC_EVENTS and world and not announcement:
        payload = {"type": TYPE, "kind": event, "server_id": str(world)}
    else:
        raise ValueError("Specify announcement or world event")
    await service.preview(i, payload, minutes)


def validate(payload):
    if not isinstance(payload, dict) or not all(isinstance(v, str) for v in payload.values()):
        raise ValueError
    kind = payload.get("kind")
    if payload.get("type") != TYPE or kind not in KINDS:
        raise ValueError
    if kind == "announcement":
        text = payload.get("text", "")
        if set(payload) != {"type", "kind", "text"} or not text.strip() or len(text) > 1000:
            raise ValueError
        return "announcement", 0
    world = payload.get("server_id", "")
    if not world.isascii() or not world.isdecimal() or world.startswith("0") or int(world) >= 2**31:
        raise ValueError
    fields = {"type", "kind", "server_id"}
    if kind == "maintenance_reminder":
        fields.add("maintenance_starts_at")
        epoch_ns(payload.get("maintenance_starts_at"))
    if set(payload) != fields:
        raise ValueError
    return KINDS[kind], int(world)


def render(payload, language="en", name=None):
    topic, world = validate(payload)
    kind = payload["kind"]
    if topic == "announcement":
        return "**Blustone · Platform announcement**\n" + payload["text"]
    if topic == "maintenance":
        labels = MAINTENANCE[language]
        if kind == "maintenance_reminder":
            message = f"{labels[0]} <t:{epoch_ns(payload['maintenance_starts_at']) // 10**9}:F>"
        else:
            message = labels[1 if kind == "maintenance_started" else 2]
    else:
        message = GAME_NOTICES[kind]
    return f"**Blustone · {name or f'World #{world}'}**\n{message}"


class Broadcasts:
    def __init__(self, db, client, developers, broker=None, *, pv=None):
        self.worlds = WorldNames(pv)
        self.path, self.client, self.developers = db, client, developers
        self.broker = broker or NotificationQueue("broadcast")
        self.health = "starting"
        with self.connect() as con:
            con.executescript("""
                CREATE TABLE IF NOT EXISTS guild_topics(
                    guild TEXT, channel TEXT, topic TEXT, world INTEGER, language TEXT,
                    since INTEGER, PRIMARY KEY(guild,channel,topic,world));
                CREATE TABLE IF NOT EXISTS broadcast_receipts(
                    job TEXT, channel TEXT, expires INTEGER, PRIMARY KEY(job,channel));
            """)

    @contextmanager
    def connect(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            yield db

    def change(self, guild, channel, topic, world, language=None):
        if (topic not in TOPICS or not 0 <= world < 2**31 or (topic == "announcement" and world)
                or language is not None and language not in MAINTENANCE):
            raise ValueError
        key = (str(guild), str(channel), topic, world)
        with self.connect() as db:
            if language is None:
                db.execute("DELETE FROM guild_topics WHERE guild=? AND channel=? AND topic=? AND world=?", key)
            else:
                db.execute("""INSERT INTO guild_topics VALUES (?,?,?,?,?,?)
                              ON CONFLICT(guild,channel,topic,world) DO UPDATE SET language=excluded.language""",
                           (*key, language, time.time_ns() // 10**6))

    def remove(self, guild, channel=None):
        with self.connect() as db:
            db.execute("DELETE FROM guild_topics WHERE guild=? AND (? IS NULL OR channel=?)",
                       (str(guild), channel, str(channel)))

    def listing(self, guild, channel=None):
        with self.connect() as db:
            rows = db.execute("""SELECT channel,topic,world,language FROM guild_topics
                                 WHERE guild=? AND (? IS NULL OR channel=?) ORDER BY channel,topic,world""",
                              (str(guild), channel, str(channel))).fetchall()
        return [f"<#{c}> · {TOPICS[t]} · {('world #'+str(w)) if w else ('platform' if t=='announcement' else 'all worlds')}"
                + (f" · {lang}" if t == "maintenance" else "") for c,t,w,lang in rows]

    async def publish(self, payload, key, minutes):
        validate(payload)
        if not 1 <= minutes <= 1440:
            raise ValueError
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
            receipt = await self.broker.post("submit", {"payload": payload, "ttl_seconds": minutes*60},
                                             key=key, session=session)
        if not isinstance(receipt, dict) or not receipt.get("id"):
            raise QueueError("protocol_error")

    def targets(self, job, topic, world, channel=None):
        with self.connect() as db:
            rows = db.execute("""SELECT guild,channel,language FROM guild_topics t
                WHERE topic=? AND world IN (0,?) AND since<=? AND (? IS NULL OR channel=?)
                AND NOT EXISTS (SELECT 1 FROM broadcast_receipts r WHERE r.job=? AND r.channel=t.channel)
                ORDER BY world""", (topic, world, job["scheduled_ms"], channel, channel, job["id"])).fetchall()
        # A specific subscription overrides the all-world locale in the same channel.
        return {(g,c): lang for g,c,lang in rows}

    async def once(self):
        job = await self.broker.post("claim", {"wait_seconds": 15, "lease_seconds": 300})
        if job is None:
            return
        if (any(not isinstance(job.get(k), str) or not TOKEN.fullmatch(job[k]) for k in ("id","lease"))
                or any(type(job.get(k)) is not int for k in ("scheduled_ms","until_ms","expires_ms"))):
            raise QueueError("protocol_error")
        path, lease = "jobs/"+job["id"]+"/", {"lease":job["lease"]}
        try:
            payload = job.get("payload")
            topic, world = validate(payload)
            deadline = min(job["until_ms"], job["expires_ms"])
            if payload["kind"] == "maintenance_reminder":
                deadline = min(deadline, epoch_ns(payload["maintenance_starts_at"])//10**6)
        except (ValueError, OverflowError, OSError):
            await self.broker.post(path+"retry", lease)
            raise QueueError("protocol_error") from None
        retry = False
        for guild, channel in self.targets(job, topic, world):
            if time.time()*1000 >= deadline:
                break
            try:
                async with asyncio.timeout((deadline-time.time()*1000)/1000):
                    dest = self.client.get_channel(int(channel)) or await self.client.fetch_channel(int(channel))
                    if dest.type not in (discord.ChannelType.text, discord.ChannelType.news) or str(dest.guild.id) != guild:
                        continue
                    language = self.targets(job, topic, world, channel).get((guild,channel))
                    if language is None or time.time()*1000 >= deadline:
                        continue
                    name = await self.worlds.lookup(world, language) if world else None
                    if self.targets(job, topic, world, channel).get((guild,channel)) != language:
                        continue
                    await dest.send(render(payload, language, name), allowed_mentions=discord.AllowedMentions.none(),
                                    suppress_embeds=True)
            except discord.NotFound:
                self.remove(guild, channel)
                continue
            except discord.Forbidden:
                emit("guild_broadcast", outcome="undeliverable")
                continue
            except (discord.HTTPException, TimeoutError, OSError, aiohttp.ClientError):
                retry = True
                continue
            with self.connect() as db:
                db.execute("INSERT OR IGNORE INTO broadcast_receipts VALUES (?,?,?)",
                           (job["id"], channel, job["expires_ms"]))
            emit("guild_broadcast", outcome="delivered")
        if time.time()*1000 >= min(job["until_ms"], job["expires_ms"]):
            raise QueueError("expired")
        await self.broker.post(path+("retry" if retry else "ack"), lease)

    async def run(self, armed):
        await armed.wait()
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25)) as session:
            self.broker.session = session
            while True:
                try:
                    with self.connect() as db:
                        db.execute("DELETE FROM broadcast_receipts WHERE expires<?", (time.time()*1000,))
                    await self.once()
                    self.health = "connected"
                except (QueueError, sqlite3.Error) as error:
                    self.health = getattr(error,"state","unavailable")
                    emit("guild_broadcast_queue", status=self.health)
                    await asyncio.sleep(10)

    def confirmation(self, actor, guild, channel, choice):
        """Natural-language proposals can only change the requesting channel after a manager click."""
        action, topic, world, language = choice
        scope = "platform" if topic == "announcement" else (f"world #{world}" if world else "all worlds")
        if action in ("clear", "test", "list"):
            summary = {"clear": "Remove all subscriptions here", "test": "Post one test here",
                       "list": f"Show guild subscriptions privately · page {world}"}[action]
        else:
            summary = f"{action.capitalize()} here · {TOPICS[topic]} · {scope}"
        if topic == "maintenance" and action == "subscribe":
            summary += f" · {language}"
        view = discord.ui.View(timeout=120)
        button = discord.ui.Button(label="Confirm subscription change", style=discord.ButtonStyle.primary)

        async def confirm(i):
            if (i.user.id != actor or i.guild_id != guild or i.channel_id != channel
                    or not i.permissions.manage_guild or not isinstance(i.channel, discord.TextChannel)
                    or not i.app_permissions.send_messages or view.is_finished()):
                await i.response.send_message("This change requires the original server manager.", ephemeral=True)
                return
            view.stop()
            if action == "list":
                rows = self.listing(guild)
                chunk = rows[(world-1)*15:world*15]
                return await i.response.send_message(
                    f"**Subscriptions · {world}/{max(1,(len(rows)+14)//15)}**\n" +
                    ("\n".join(chunk) or "No subscriptions on this page."), ephemeral=True,
                    allowed_mentions=discord.AllowedMentions.none())
            if action == "test":
                if not self.listing(guild, channel):
                    return await i.response.send_message("Subscribe this channel first.", ephemeral=True)
                return await i.response.edit_message(content="**Blustone · Test broadcast**\nNatara can post here.", view=None)
            if action == "clear":
                self.remove(guild, channel)
            else:
                self.change(guild, channel, topic, world, language if action=="subscribe" else None)
            await i.response.edit_message(content="Saved · "+summary, view=None)

        button.callback = confirm
        view.add_item(button)
        return "Proposed change · "+summary, view

    def can_publish(self, interaction):
        return (interaction.guild_id is None and interaction.channel.type == discord.ChannelType.private
                and str(interaction.user.id) in self.developers)

    async def preview(self, interaction, payload, minutes):
        if not self.can_publish(interaction):
            await interaction.response.send_message("Only configured developers can publish in a DM.", ephemeral=True)
            return
        _, world = validate(payload)
        if world:
            await interaction.response.defer()
        text = render(payload, name=await self.worlds.lookup(world) if world else None)
        key = "discord-" + str(interaction.id)
        view = discord.ui.View(timeout=180)
        button = discord.ui.Button(label="Publish to subscribed channels", style=discord.ButtonStyle.danger)
        lock = asyncio.Lock()

        async def confirm(click):
            if click.user.id != interaction.user.id or not self.can_publish(click):
                await click.response.send_message("This preview belongs to another developer.", ephemeral=True)
                return
            await click.response.defer()
            async with lock:
                if view.is_finished():
                    return
                try:
                    await self.publish(payload, key, minutes)
                except (QueueError, ValueError):
                    await click.followup.send("Publication unconfirmed. Retry with this same button.", ephemeral=True)
                    return
                view.stop()
                await click.edit_original_response(content="Queued for subscribed channels.", view=None)

        button.callback = confirm
        view.add_item(button)
        send = interaction.followup.send if world else interaction.response.send_message
        await send(
            f"**Preview · {TOPICS[KINDS[payload['kind']]]} · expires {minutes} min after enqueue**\n{text}",
            view=view, suppress_embeds=True, allowed_mentions=discord.AllowedMentions.none())


PROPOSE_TOOL = {
    "type": "function", "name": "propose_channel_subscription", "strict": True,
    "description": "Prepare a confirmation for this channel only on an explicit manager request. World 0 means all.",
    "parameters": {"type": "object", "additionalProperties": False,
                   "required": ["action", "topic", "world", "language"],
                   "properties": {"action": {"type":"string","enum":["subscribe","unsubscribe"]},
                                  "topic": {"type":"string","enum":list(TOPICS)},
                                  "world":{"type":"integer"},
                                  "language":{"type":"string","enum":list(MAINTENANCE)}}},
}


def proposal(args):
    if args.get("action") in ("list", "clear", "test"):
        page = args.get("page", 1)
        if type(page) is int and 1 <= page <= 9999:
            return args["action"], None, page, None
        return None
    action, topic, world, language = (args.get(k) for k in ("action","topic","world","language"))
    if (action not in ("subscribe","unsubscribe") or not isinstance(topic,str) or topic not in TOPICS
            or type(world) is not int or not 0 <= world < 2**31 or (topic=="announcement" and world)
            or not isinstance(language,str) or language not in MAINTENANCE):
        return None
    return action,topic,world,language


CHANNEL_TOOLS = [
    tool("list_guild_subscriptions", "Open a private manager listing. Page defaults to 1.", obj(dict(page=INT))),
    tool("clear_channel_subscriptions", "Confirm removal of all subscriptions here."),
    tool("test_channel_subscriptions", "Confirm a test post here."),
]
