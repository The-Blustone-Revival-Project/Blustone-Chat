"""Owner-only DM controls. PV checks ownership and resolves names again on confirmation."""
import secrets

import discord

from fixture_reset import owns
from pv_commands import PVUnavailable, data_of, encode

PATH = "/players/me/world-supplies"


def safe(text):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(text))


def add_supplies(view, actor, world, title, pv, send):
    entry = discord.ui.Button(label="Send supplies", row=2)

    async def choose(click):
        if not owns(click, actor, view):
            return
        options = discord.ui.View(timeout=90)

        def add(label, audience):
            button = discord.ui.Button(label=label)

            async def open_form(event):
                if owns(event, actor, options):
                    options.stop()
                    await event.response.send_modal(SupplyForm(actor, world, title, audience, pv, send))

            button.callback = open_form
            options.add_item(button)

        add("All players", "all")
        add("One player", "player")
        await send(click, f"Who should receive supplies on **{safe(title)}**?", view=options)

    entry.callback = choose
    view.add_item(entry)


class SupplyForm(discord.ui.Modal, title="Send world supplies"):
    def __init__(self, actor, world, name, audience, pv, send):
        super().__init__(timeout=300)
        self.actor, self.world, self.name = actor, world, name
        self.audience, self.pv, self.send = audience, pv, send
        if audience == "player":
            self.nickname = discord.ui.TextInput(label="Exact player nickname", max_length=64)
            self.add_item(self.nickname)
        self.fuel = discord.ui.TextInput(label="Fuel per player (0–100000)", default="0", max_length=6)
        self.manda = discord.ui.TextInput(label="Free Manda per player (0–100000)", default="0", max_length=6)
        self.add_item(self.fuel)
        self.add_item(self.manda)

    async def on_submit(self, event):
        if not owns(event, self.actor, self):
            return
        amounts = [field.value.strip() for field in (self.fuel, self.manda)]
        if not all(v.isascii() and v.isdigit() and int(v) <= 100000 for v in amounts) or not any(map(int, amounts)):
            return await self.send(event, "Enter whole amounts from 0 to 100,000 with at least one positive amount.")
        fuel, manda = map(int, amounts)
        request = dict(server_id=self.world, audience=self.audience, fuel=fuel, free_manda=manda)
        recipients = "ALL existing player saves"
        if self.audience == "player":
            request["nickname"] = self.nickname.value
            recipients = "one player, " + safe(self.nickname.value)
        await event.response.defer(thinking=True)
        try:
            preview = await self.pv.call("POST", PATH, actor=self.actor, key=secrets.token_urlsafe(32),
                                         body=encode(request))
        except PVUnavailable:
            return await self.send(event, "I couldn’t verify this request. Nothing was submitted.")
        if preview["status"] == 404:
            return await self.send(event, "I couldn’t find that player with a save on this world.")
        data = data_of(preview)
        if preview["status"] != 200 or not isinstance(data, dict) or not data.get("confirm"):
            return await self.send(event, "Check world ownership, the operator agreement and supply availability.")
        request["confirm"] = data["confirm"]
        view = discord.ui.View(timeout=90)
        confirm = discord.ui.Button(label="Confirm distribution", style=discord.ButtonStyle.danger)
        cancel = discord.ui.Button(label="Cancel")
        key = secrets.token_urlsafe(32)

        async def finish(click):
            if not owns(click, self.actor, view):
                return
            view.stop()
            await click.response.edit_message(content="Submitting supplies…", view=None)
            result = "Submission unconfirmed. Check with an administrator before retrying to avoid duplicates."
            try:
                reply = await self.pv.call("POST", PATH, actor=self.actor, key=key, body=encode(request))
                if reply["status"] == 200 and data_of(reply).get("state") == "submitted":
                    result = f"Queued for **{safe(self.name)}**. Distribution reference `{data_of(reply)['job_id']}`."
                elif reply["status"] in (403, 404, 409, 422):
                    result = "Request rejected. Review the world and recipient again."
            except PVUnavailable:
                pass
            await self.send(click, result)

        async def stop(click):
            if owns(click, self.actor, view):
                view.stop()
                await click.response.edit_message(content="Distribution canceled.", view=None)

        confirm.callback, cancel.callback = finish, stop
        view.add_item(confirm)
        view.add_item(cancel)
        await self.send(event, f"**{safe(self.name)}** (#{self.world}) · {recipients}\n"
                        f"Each receives **{fuel:,} Fuel** and **{manda:,} Free Manda**. "
                        "Claim in the Supply Inbox within seven days. You cannot recall a distribution.",
                        view=view)
