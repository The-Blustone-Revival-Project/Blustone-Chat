"""Private, confirmed save resets for the one configured Fixture World."""
import asyncio
import os
import re
import secrets

import aiohttp
import discord

from chat_erasure import QueueError
from pv_commands import PVUnavailable, data_of
from queue_notifications import NotificationQueue, TOKEN
from world_names import WorldNames


def configured_world():
    value = os.getenv("NATARA_FIXTURE_WORLD_ID", "")
    if not value:
        return None
    if not re.fullmatch("[1-9][0-9]{0,9}", value) or int(value) >= 2**31:
        raise ValueError("Invalid NATARA_FIXTURE_WORLD_ID")
    return int(value)


async def linked_player(pv, actor):
    response = await pv.call("GET", "/players/me", actor=actor)
    if response["status"] == 404:
        return None
    profile = data_of(response)
    if response["status"] != 200 or not isinstance(profile, dict):
        raise PVUnavailable()
    pvid = profile.get("pvid")
    if (profile.get("discord_user_id") != actor or type(pvid) is not int or not 0 < pvid < 2**32):
        raise PVUnavailable()
    return pvid


async def enqueue(world, pvid):
    """Never interpolate user-supplied targets into the queue name or payload."""
    queue = NotificationQueue(f"fixture-reset-world-{world}")
    request = {"payload": {"type": "fixture.reset.v1", "server_id": str(world),
                           "pvid": str(pvid)}, "ttl_seconds": 300}
    key = secrets.token_urlsafe(32)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=6),
                                     cookie_jar=aiohttp.DummyCookieJar()) as session:
        # A timeout can mean that submission already committed. Reuse this
        # confirmation's opaque key and the exact same request on retry.
        for attempt in range(2):
            try:
                receipt = await queue.post("submit", request, key=key, session=session)
                break
            except QueueError as exc:
                if attempt or exc.state != "unavailable":
                    raise
        job = receipt.get("id") if isinstance(receipt, dict) else None
        if not isinstance(job, str) or not TOKEN.fullmatch(job):
            raise QueueError("protocol_error")

        # Only the worker acknowledgement means it is safe to start again.
        # Leave a slow job on the broker, never issue another reset to poll it.
        try:
            async with asyncio.timeout(10):
                for _ in range(6):
                    await asyncio.sleep(1)
                    async with session.get(queue.base + "receipts/" + job, ssl=queue.tls,
                                           allow_redirects=False) as response:
                        if response.status != 200:
                            break
                        status = await response.json()
                    if not isinstance(status, dict) or status.get("id") != job:
                        break
                    if status.get("state") == "done":
                        return True
                    if status.get("state") not in ("waiting", "leased"):
                        break
        except (aiohttp.ClientError, TimeoutError, OSError, ValueError):
            pass
    return False


async def reset_prompt(interaction, pv, send):
    actor = str(interaction.user.id)
    world = configured_world()
    if world is None:
        return await send(interaction, "Fixture World resets are disabled.")
    pvid = await linked_player(pv, actor)
    if pvid is None:
        return await send(interaction, "Link your account to Discord in My Info before resetting your save.")
    title = await WorldNames(pv).lookup(world, getattr(interaction, "locale", "en"))
    if not title:
        return await send(interaction, "I couldn’t verify the test world. No reset was requested.")

    view = discord.ui.View(timeout=90)
    reset = discord.ui.Button(label="Erase my Fixture World save", style=discord.ButtonStyle.danger)
    cancel = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary)

    async def finish(click, *, approved):
        if (str(click.user.id) != actor or click.guild_id is not None
                or click.channel.type != discord.ChannelType.private or view.is_finished()):
            return await send(click, "This confirmation is unavailable or belongs to another player.", ephemeral=True)
        # Stop before the first await. Only one of two concurrent clicks can win.
        view.stop()
        if not approved:
            return await click.response.edit_message(content="Reset cancelled. Your save is unchanged.", view=None)
        await click.response.defer(thinking=True)
        try:
            if configured_world() != world or await linked_player(pv, actor) != pvid:
                return await send(click, "Your linked account or world changed. No reset was requested.")
        except (PVUnavailable, ValueError):
            return await send(click, "I couldn’t recheck your account. No reset was requested.")
        try:
            done = await enqueue(world, pvid)
        except (QueueError, OSError, ValueError, KeyError):
            return await send(click, "I couldn’t confirm submission. Keep the game closed for five minutes, "
                                     "then check your save before trying again.")
        if done:
            return await send(click, f"**{title}** confirmed your reset. Reopen Blustone to start over.")
        await send(click, f"Your reset for **{title}** was queued. Completion is unconfirmed. "
                          "Keep the game closed for five minutes, then check your save. Unclaimed requests expire.")

    reset.callback = lambda click: finish(click, approved=True)
    cancel.callback = lambda click: finish(click, approved=False)
    view.add_item(reset)
    view.add_item(cancel)
    await send(interaction, f"**Start over on {title} (Fixture World)?**\n"
               "Close the game on every device first. This permanently deletes your hunters, inventory, "
               "battle progress and other save data on this test world. You’ll restart the tutorial. "
               "Your Blustone account, Discord link and other worlds stay intact.",
               view=view, suppress_embeds=True)
