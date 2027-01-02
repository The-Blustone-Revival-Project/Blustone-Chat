"""World owner supply previews and private mail controls. PV checks ownership and resolves names again on confirmation."""
import json
import re
from difflib import get_close_matches
from io import BytesIO
import secrets
from types import SimpleNamespace

import discord

from prompt_files import prompt
from fixture_reset import owns
from resource_tools import SUPPLIES, SUPPLY_DESCRIPTION, tool
from pv_commands import PVUnavailable, data_of, encode, schedule_fields, server_title
from datetime import datetime, timedelta, timezone

PATH = "/players/me/world-supplies"


def future_second(value):
    schedule_fields("maintenance", value)
    instant = datetime.fromisoformat(value)
    if instant.microsecond or instant <= datetime.now(timezone.utc):
        raise ValueError("Use a future time in whole seconds.")
    return int(instant.timestamp())


def safe(text):
    return discord.utils.escape_markdown(discord.utils.escape_mentions(text))


def add_supplies(view, actor, world, title, pv, send):
    add_distribution(view, actor, world, title, pv, send, SupplyForm, "supplies")
    add_distribution(view, actor, world, title, pv, send, MailForm, "game mail")


def add_distribution(view, actor, world, title, pv, send, form, kind):
    entry = discord.ui.Button(label="Send " + kind, row=2)

    async def choose(click):
        if not owns(click, actor, view):
            return
        options = discord.ui.View(timeout=90)

        def add(label, audience):
            button = discord.ui.Button(label=label)

            async def open_form(event):
                if owns(event, actor, options):
                    options.stop()
                    await event.response.send_modal(form(actor, world, title, audience, pv, send))

            button.callback = open_form
            options.add_item(button)

        add("All players", "all")
        add("One player", "player")
        add("Login event", "login")
        if form is SupplyForm:
            catalog = discord.ui.Button(label="Build an item list", row=1)

            async def list_items(event):
                if not owns(event, actor, options):
                    return
                await event.response.defer(thinking=True)
                names = await supply_catalog(pv, actor, world)
                if not names:
                    return await send(event, "I couldn’t load this world's supply items. Try again later.")
                buttons = discord.ui.View(timeout=180)
                for label, mode in (("All players", "all"), ("One player", "player"), ("Login event", "login")):
                    pick = discord.ui.Button(label=label)

                    async def open_items(interaction, audience=mode):
                        if owns(interaction, actor, buttons):
                            buttons.stop()
                            await interaction.response.send_modal(ItemForm(actor, world, title, audience, pv, send, names))

                    pick.callback = open_items
                    buttons.add_item(pick)
                await send(event, "Choose recipients, then enter one item and quantity per line. "
                           "Use the attached list for exact IDs.", file=catalog_file(names), view=buttons)

            catalog.callback = list_items
            options.add_item(catalog)
        await send(click, f"Who should receive {kind} on **{safe(title)}**?", view=options)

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
        self.manda = discord.ui.TextInput(label="Manda per player (0–100000)", default="0", max_length=6)
        self.add_item(self.fuel)
        self.add_item(self.manda)
        self.note = discord.ui.TextInput(label="Inbox title (optional)", max_length=48, required=False,
                                         placeholder="Thank you for testing!")
        self.add_item(self.note)
        example = "2027-12-25T08:00:00+09:00"
        self.start = discord.ui.TextInput(label="Start (blank for immediate)", placeholder=example,
                                          required=False, max_length=25)
        self.add_item(self.start)
        if audience == "login":
            self.end = discord.ui.TextInput(label="Login deadline (exclusive)", placeholder=example, max_length=25)
            self.add_item(self.end)
        elif audience == "all":
            self.end = discord.ui.TextInput(label="Claim deadline (blank for server default)",
                                            placeholder=example, required=False, max_length=25)
            self.add_item(self.end)

    async def on_submit(self, event):
        if not owns(event, self.actor, self):
            return
        amounts = [field.value.strip() for field in (self.fuel, self.manda)]
        if not all(v.isascii() and v.isdigit() and int(v) <= 100000 for v in amounts) or not any(map(int, amounts)):
            return await self.send(event, "Enter whole amounts from 0 to 100,000 with at least one positive amount.")
        fuel, manda = map(int, amounts)
        request = dict(server_id=self.world, audience=self.audience, fuel=fuel, free_manda=manda)
        note = self.note.value.strip()
        if note:
            if not note.isprintable() or any(ch in note for ch in "<>%"):
                return await self.send(event, "Use a single plain line without angle brackets or percent signs.")
            request["message"] = note
        await preview(self, event, request)


async def supply_catalog(pv, actor, world):
    try:
        response = await pv.call("POST", PATH, actor=actor, key=secrets.token_urlsafe(32),
                                 body=encode({"server_id": world, "audience": "catalog"}))
        names = data_of(response).get("items") if response["status"] == 200 else None
    except (PVUnavailable, AttributeError, KeyError):
        return None
    if not isinstance(names, dict) or not names or not all(
            isinstance(name, str) and name.isprintable() and name for name in names.values()):
        return None
    # This client gives three different tickets the same inventory name.
    tickets = {"GC2": "1-star recruitment ticket", "GC7": "2-star recruitment ticket",
               "GC8": "3-star recruitment ticket"}
    return {ref: tickets[ref] if ref in tickets and name == "Recruitment Request" else name
            for ref, name in names.items()}


def catalog_file(names):
    rows = ["Item ID    Name", "AP1    Fuel", "FMD1    Manda"]
    rows.extend(f"{key}    {names[key]}" for key in sorted(names, key=lambda k: names[k].casefold()))
    return discord.File(BytesIO("\n".join(rows).encode()), filename="supply-items.txt")


def item_alias(label):
    label = " ".join(label.casefold().split())
    label = re.sub(r" (tickets?|coupons?)$", " coupon", label)
    label = re.sub(r" trace$", " traces", label)
    return "letters coupon" if label in ("fight club coupon", "challenge invitation coupon") else label


def item_matches(key, catalog):
    # Aliases never override an exact ID or name. Approximate matches are hints only.
    matches = [ref for ref in catalog if ref.casefold() == key]
    if not matches:
        matches = [ref for ref, name in catalog.items() if name.casefold() == key]
    if not matches:
        alias = item_alias(key)
        matches = [ref for ref, name in catalog.items() if item_alias(name) == alias]
    return matches


def resolve_item(key, catalog):
    matches = item_matches(key, catalog)
    if len(matches) == 1:
        return matches[0]
    choices = matches or get_close_matches(key[:80], [name.casefold() for name in catalog.values()], n=3)
    if not matches:
        choices = [ref for ref, name in catalog.items() if name.casefold() in choices]
    hints = ", ".join(f"{safe(catalog[ref][:50])} (`{safe(ref[:60])}`)" for ref in choices[:3])
    question = f"Did you mean {hints}?" if hints else "Which exact item name or ID should I use?"
    raise ValueError(f"I couldn’t identify “{safe(key[:60])}”. {question} Nothing was submitted.")


def hunter_trace(ref, name):
    # Base roster only. Exclude Captain, awakened variants, trainers and trace tools.
    if ref in ("local_gerard_trace", "local_sylvester_trace"):
        return True
    match = re.fullmatch(r"local_library_trace_([0-9]{3})", ref)
    return bool(match and 1 <= int(match[1]) <= 98 and match[1] != "009"
                and name.casefold().endswith(" traces"))


def match_catalog(labels, names, key, effort):
    """The second pass sees only item phrases and the owner-authorized catalog. No action tools."""
    from model_client import MODEL, respond

    schema = {"type": "object", "additionalProperties": False, "required": ["matches"],
              "properties": {"matches": {"type": "array", "items": {"type": "string"}}}}
    raw, _ = respond({
        "model": MODEL, "reasoning": {"effort": effort}, "store": False, "max_output_tokens": 2048,
        "text": {"format": {"type": "json_schema", "name": "supply_matches", "strict": True,
                            "schema": schema}},
        "input": [
            {"role": "developer", "content": {"instructions": prompt("skills/catalog-matching")}},
            {"role": "user", "content": {"phrases": labels, "inventory": names}},
        ],
    }, key)
    result = json.loads(raw)
    matches = result.get("matches") if isinstance(result, dict) else None
    if (not isinstance(matches, list) or len(matches) != len(labels)
            or not all(isinstance(ref, str) for ref in matches)):
        raise ValueError("Invalid catalog response.")
    return matches


async def interpret_items(selections, names, matcher):
    if not isinstance(selections, dict) or not 1 <= len(selections) <= 20:
        raise ValueError("Enter up to 20 inventory items.")
    for label, qty in selections.items():
        if not label.strip() or len(label) > 200 or type(qty) is not int or not 1 <= qty <= 100000:
            raise ValueError("Give each item a short name and a whole quantity from 1 to 100,000.")
    try:
        matches = await matcher(list(selections), names)
    except (OSError, RuntimeError, ValueError):
        raise ValueError("I couldn’t check the catalog. Try again or use Build an item list. Nothing was sent.") from None
    resolved = {}
    for (label, qty), ref in zip(selections.items(), matches, strict=True):
        key = label.strip().casefold()
        if key in ("random hunter trace", "random hunter traces"):
            ref = "random hunter trace"
        elif item_matches(key, names) or (ref not in names and ref != "RANDOM_TRACE"):
            # Preserve exact matches and clarify ties or missing items before preview.
            ref = resolve_item(key, names)
        elif ref == "RANDOM_TRACE":
            ref = "random hunter trace"
        if ref in resolved:
            raise ValueError("Combine repeated items into one line each.")
        resolved[ref] = qty
    return resolved


def resolve_items(request, selections, names):
    if not isinstance(selections, dict) or not 1 <= len(selections) <= 22:
        raise ValueError("Enter up to 20 inventory items plus Fuel and Manda.")
    catalog = dict(names, AP1="Fuel", FMD1="Manda")
    random_qty = 0
    items = {}
    for label, amount in selections.items():
        if not isinstance(label, str) or type(amount) is not int or not 1 <= amount <= 100000:
            raise ValueError("Use a whole quantity from 1 to 100,000 per item.")
        key = label.strip().casefold()
        if key in ("random hunter trace", "random hunter traces"):
            if random_qty:
                raise ValueError("Combine random hunter traces into one quantity.")
            random_qty = amount
            continue
        ref = resolve_item(key, catalog)
        wallet = {"AP1": "fuel", "FMD1": "free_manda"}.get(ref)
        if ref in items or (wallet and request[wallet]):
            raise ValueError("Combine repeated items into one line each.")
        if wallet:
            request[wallet] = amount
        else:
            items[ref] = amount
    if random_qty:
        pool = [ref for ref, name in names.items() if ref not in items and hunter_trace(ref, name)]
        if not pool:
            raise ValueError("No eligible random hunter traces remain on this world. Choose a specific item.")
        items[secrets.choice(pool)] = random_qty
    if len(items) > 20:
        raise ValueError("Limit each drop to 20 inventory items plus Fuel and Manda.")
    if items:
        request["items"] = items


class ItemForm(SupplyForm, title="Build a supply drop"):
    def __init__(self, actor, world, name, audience, pv, send, names):
        super().__init__(actor, world, name, audience, pv, send)
        self.names = names
        self.remove_item(self.fuel)
        self.remove_item(self.manda)
        self.lines = discord.ui.TextInput(label="Items and quantities, one per line",
                                          style=discord.TextStyle.paragraph, max_length=1800,
                                          placeholder="Fuel 500\nManda 25\nGC2 3\nHelium Capsule 10")
        self.add_item(self.lines)

    async def on_submit(self, event):
        if not owns(event, self.actor, self):
            return
        selections = {}
        for line in self.lines.value.splitlines():
            if not line.strip():
                continue
            parts = line.rsplit(None, 1)
            if len(parts) != 2 or not parts[1].isascii() or not parts[1].isdigit() or parts[0] in selections:
                return await self.send(event, "Enter each item once, followed by its quantity. Example «GC2 3».")
            selections[parts[0]] = int(parts[1])
        request = dict(server_id=self.world, audience=self.audience, fuel=0, free_manda=0)
        try:
            resolve_items(request, selections, self.names)
        except ValueError as error:
            return await self.send(event, str(error))
        if self.note.value.strip():
            request["message"] = self.note.value.strip()
        await preview(self, event, request)


class MailForm(discord.ui.Modal, title="Send game mail"):
    def __init__(self, actor, world, name, audience, pv, send):
        super().__init__(timeout=300)
        self.actor, self.world, self.name = actor, world, name
        self.audience, self.pv, self.send = audience, pv, send
        if audience == "player":
            self.nickname = discord.ui.TextInput(label="Exact player nickname", max_length=64)
            self.add_item(self.nickname)
        self.message = discord.ui.TextInput(label="Message from the world owner", max_length=1950,
                                            style=discord.TextStyle.paragraph)
        self.add_item(self.message)
        self.start = discord.ui.TextInput(label="Start (blank for immediate)", required=False,
                                          placeholder="2027-12-25T08:00:00+09:00", max_length=25)
        self.add_item(self.start)
        if audience == "login":
            self.end = discord.ui.TextInput(label="Login deadline (exclusive)", max_length=25)
            self.add_item(self.end)

    async def on_submit(self, event):
        if not owns(event, self.actor, self):
            return
        content = self.message.value.replace("\r\n", "\n").strip()
        if (not content or len(content.encode("utf-16-le")) > 3900
                or any(c in "<>" or (c != "\n" and not c.isprintable()) for c in content)):
            return await self.send(event, "Use plain text without angle brackets, up to 1,950 characters. Emoji may count twice.")
        await preview(self, event, dict(server_id=self.world, audience=self.audience, content=content))


# The guild tool has no account operations, recipient IDs or confirmation token.
GUILD_SUPPLY_TOOL = tool("propose_world_supplies", SUPPLY_DESCRIPTION + " Review privately before confirming.", SUPPLIES)


def guild_supply_review(actor, guild, channel, proposal, pv, *, matcher=None, version=None):
    """Guild messages can only offer the author a private preview in the original channel."""
    view = discord.ui.View(timeout=120)
    button = discord.ui.Button(label="Review supply drop", style=discord.ButtonStyle.primary)

    async def private(event, text, **kwargs):
        await event.followup.send(text, ephemeral=True, allowed_mentions=discord.AllowedMentions.none(), **kwargs)

    async def review(event):
        if (event.user.id != actor or event.guild_id != guild or event.channel_id != channel
                or view.is_finished()):
            return await event.response.send_message("Only the original requester can review this drop.", ephemeral=True)
        view.stop()
        await event.response.defer(ephemeral=True, thinking=True)
        if version and version[0].fields is not version[1]:
            return await private(event, "That draft is out of date. Use the latest preview.")
        try:
            role = await pv.call("GET", "/me", actor=str(actor))
            if role["status"] != 200 or data_of(role).get("role") not in ("server_owner", "pv_owner"):
                return await private(event, "Only the registered game world owner can prepare this drop.")
            await preview_chat_supply(event, proposal["world"], {k: v for k, v in proposal.items() if k != "world"}, pv, private,
                                      origin=(guild, channel), matcher=matcher, version=version)
        except (PVUnavailable, ValueError, TypeError, KeyError, AttributeError):
            await private(event, "I couldn’t prepare this drop. Check the world, recipients and amounts. Nothing was sent.")

    button.callback = review
    view.add_item(button)
    return "📦 Supply drop requested! Review the details privately before confirming. Nothing has been sent yet.", view


async def preview_chat_supply(event, target, value, pv, send, *, origin=None, matcher=None, mail=False, version=None):
    """Only prepare a preview. World identity and authorization come from PV."""
    actor = str(event.user.id)
    fields = value if isinstance(value, dict) else json.loads(value)
    allowed = {"audience", "nickname", "fuel", "free_manda", "message", "starts_at", "ends_at", "duration_seconds", "items"}
    if mail:
        allowed = {"audience", "nickname", "starts_at", "ends_at", "duration_seconds", "content"}
        content = fields["content"].strip()
        if (not content or len(content.encode("utf-16-le")) > 3900
                or any(c in "<>" or (c != "\n" and not c.isprintable()) for c in content)
                or (fields.get("ends_at") or "duration_seconds" in fields) and fields.get("audience") != "login"):
            return await send(event, "Use plain text up to 1,950 characters without angle brackets. Only login mail takes a deadline.")
    if not isinstance(fields, dict) or fields.keys() - allowed or not target.strip():
        raise ValueError("Specify a world, recipients and supplies.")
    audience = fields.get("audience")
    nickname = fields.get("nickname", "")
    to_self = audience == "self"
    if (audience not in ("all", "player", "login", "self") or not isinstance(nickname, str)
            or (audience == "player") != bool(nickname.strip()) or len(nickname) > 64):
        return await send(event, "Choose all players, one exact player name, or a login event.")
    fuel, manda = fields.get("fuel", 0), fields.get("free_manda", 0)
    if not all(type(n) is int and 0 <= n <= 100000 for n in (fuel, manda)) or not (mail or fuel or manda or fields.get("items")):
        return await send(event, "Specify whole amounts up to 100,000 Fuel or Manda per player.")
    note = fields.get("message", "")
    if not isinstance(note, str) or len(note) > 48 or not note.isprintable() or any(c in note for c in "<>%"):
        return await send(event, "Use a plain inbox title of up to 48 characters without angle brackets or percent signs.")
    start, end = fields.get("starts_at", ""), fields.get("ends_at", "")
    if not isinstance(start, str) or not isinstance(end, str):
        raise ValueError("Expected timestamps")
    if "duration_seconds" in fields:
        duration = fields["duration_seconds"]
        if end or type(duration) is not int or not 0 < duration <= 2147483647:
            return await send(event, "Give one deadline or a positive duration.")
        try:
            anchor = future_second(start) if start else int(datetime.now(timezone.utc).timestamp())
            end = datetime.fromtimestamp(anchor + duration, timezone.utc).isoformat()
        except (ValueError, OverflowError, OSError):
            return await send(event, "Check the start time, time zone and duration.")
    if audience in ("player", "self") and end:
        return await send(event, "One-player supplies use the world's standard claim period.")
    if audience == "login" and not end:
        return await send(event, "When should the login event close? Include the time zone or give a duration.")

    response = await pv.call("GET", "/servers", actor=actor)
    worlds = data_of(response)
    if response["status"] != 200 or not isinstance(worlds, list):
        return await send(event, "I couldn’t check your worlds. Nothing was submitted.")
    key = target.strip().casefold()
    matches = []
    for entry in worlds:
        server = entry.get("server", entry)
        if str(server.get("owner_discord_id")) != actor or server.get("disabled") or server.get("erased"):
            continue
        names = [v.get("name", "").casefold() for v in (server.get("localizations") or {}).values()]
        if (str(server["id"]) == key if key.isdecimal() else key in names):
            matches.append(server)
    if len(matches) != 1:
        return await send(event, "Specify the ID of one enabled world you own. Ask me to list your worlds for the ID.")
    world = matches[0]
    if to_self:
        profile = await pv.call("GET", "/players/me", actor=actor)
        account = data_of(profile) if profile["status"] == 200 else None
        nickname = account.get("display_name") if isinstance(account, dict) else None
        if not isinstance(nickname, str) or not nickname.strip():
            return await send(event, "I couldn’t verify your linked player name. Nothing was submitted.")
        audience = "player"
    draft = SimpleNamespace(actor=actor, world=world["id"], name=server_title(world),
                            audience=audience, pv=pv, send=send, origin=origin,
                            version=version or getattr(event, "delivery_version", None))
    if mail:
        request = dict(server_id=draft.world, audience=audience, content=content)
        return await distribution_preview(draft, event, request, nickname, start, end)
    request = dict(server_id=draft.world, audience=audience, fuel=fuel, free_manda=manda)
    if "items" in fields:
        draft.names = await supply_catalog(pv, actor, draft.world)
        if not draft.names:
            return await send(event, "I couldn’t load this world's inventory. Nothing was submitted.")
        try:
            selections = fields["items"]
            if matcher is not None:
                selections = await interpret_items(selections, draft.names, matcher)
            resolve_items(request, selections, draft.names)
        except ValueError as error:
            return await send(event, str(error))
    if note.strip():
        request["message"] = note.strip()
    await distribution_preview(draft, event, request, nickname, start, end)


async def preview(self, event, request):
    await distribution_preview(self, event, request,
                               self.nickname.value if self.audience == "player" else "",
                               self.start.value.strip(), self.end.value.strip() if hasattr(self, "end") else "")


async def distribution_preview(self, event, request, nickname, start, end):
    mail = "content" in request
    path = "/players/me/world-mail" if mail else PATH
    recipients = "ALL player saves existing at the start"
    if mail:
        recipients = "ALL players who visited this world by the start"
    if self.audience == "player":
        request["nickname"] = nickname
        recipients = "one player, " + safe(nickname)
    timing = "Starts as soon as processed."
    try:
        if start:
            request["starts_at"] = future_second(start)
            timing = f"Starts <t:{request['starts_at']}:F>."
        if self.audience == "login" or (not mail and self.audience == "all" and end):
            request["ends_at"] = future_second(end)
            if request["ends_at"] <= request.get("starts_at", 0):
                raise ValueError("End must follow start.")
        if self.audience == "login":
            recipients = "players entering the world during this event"
            timing += f" Log in before <t:{request['ends_at']}:F>."
    except (ValueError, OverflowError, OSError):
        return await self.send(event, "Enter future times with an offset, e.g. 2027-12-25T08:00:00+09:00. "
                               "The deadline must be after the start.")
    origin = getattr(self, "origin", None)
    if origin is None:
        await event.response.defer(thinking=True)
    try:
        response = await self.pv.call("POST", path, actor=self.actor, key=secrets.token_urlsafe(32),
                                     body=encode(request))
    except PVUnavailable:
        return await self.send(event, "I couldn’t verify this request. Nothing was submitted.")
    if response["status"] == 404:
        return await self.send(event, "I couldn’t find that player on this world.")
    if mail and response["status"] == 403:
        return await self.send(event, "You must own this world and have an active, linked player account with a confirmed nickname.")
    data = data_of(response)
    if response["status"] != 200 or not isinstance(data, dict) or not data.get("confirm"):
        return await self.send(event, "Check world ownership, the operator agreement and request details.")
    kwargs = {}
    if mail:
        if not isinstance(data.get("content"), str) or not data.get("sender"):
            return await self.send(event, "Mail preview unavailable. Nothing was submitted.")
        kwargs["embed"] = discord.Embed(title="From " + safe(data["sender"]), description=safe(data["content"]))
        detail = f"{timing} Text only. You cannot recall this letter."
    else:
        seconds = data.get("claim_seconds")
        if type(seconds) is not int or seconds < 60:
            return await self.send(event, "I couldn’t verify the collection period. Nothing was submitted.")
        lifetime = str(timedelta(seconds=seconds)).removesuffix(", 0:00:00")
        anchor = "first qualifying login" if self.audience == "login" else "distribution start"
        claim = f"within {lifetime} of {anchor}"
        if self.audience == "all" and "ends_at" in request:
            claim = f"before <t:{request['ends_at']}:F>"
        rewards = [f"**{request[k]:,} {unit}**" for k, unit in
                   (("fuel", "Fuel"), ("free_manda", "Manda")) if request[k]]
        public_rewards = rewards.copy()
        for ref, qty in request.get("items", {}).items():
            item = f"**{qty:,}** {safe(self.names[ref])}"
            public_rewards.append(item)
            rewards.append(f"{item} (`{ref}`)")
        contents = ", ".join(rewards)
        detail = (f"Inbox title · {safe(request.get('message', 'World supplies'))}\n"
                  f"Each receives {contents}. "
                  f"{timing} Claim in the Supply Inbox {claim}. "
                  "You cannot recall a distribution.")
        if "local_rupee_coupon" in request.get("items", {}):
            detail += " The Rupee coupon sells for 100 rupees at the Tool Shop. It gives no random payout."
    if origin:
        detail += (" I’ll announce the gift here without naming the recipient or amounts." if self.audience == "player"
                   else " I’ll announce the world, amounts and timing in this channel.")
    if len(detail) + len(safe(self.name)) + len(recipients) > 1850:
        return await self.send(event, "This list is too long to show in full. Split it into smaller drops.")
    request["confirm"] = data["confirm"]
    view = discord.ui.View(timeout=90)
    confirm = discord.ui.Button(label="Confirm mail" if mail else "Confirm distribution", style=discord.ButtonStyle.danger)
    cancel = discord.ui.Button(label="Cancel")
    key = secrets.token_urlsafe(32)

    def can_act(click):
        if origin is None:
            return owns(click, self.actor, view)
        return (str(click.user.id) == self.actor and (click.guild_id, click.channel_id) == origin
                and not view.is_finished())

    async def claim_preview(click):
        if not can_act(click):
            return False
        view.stop()
        version = getattr(self, "version", None)
        if version and not version[0].consume(version[1]):
            await click.response.edit_message(content="Outdated draft. Use the latest preview.", embed=None, view=None)
            return False
        return True

    async def finish(click):
        if not await claim_preview(click):
            return
        await click.response.edit_message(content="Submitting…", embed=None, view=None)
        reply_ok = False
        status = None
        result = "Submission unconfirmed. Check with an administrator before retrying to avoid duplicates."
        try:
            reply = await self.pv.call("POST", path, actor=self.actor, key=key, body=encode(request))
            status = reply["status"]
            if reply["status"] == 200 and data_of(reply).get("state") == "submitted":
                reply_ok = True
                result = f"Queued for **{safe(self.name)}**. Distribution reference `{data_of(reply)['job_id']}`."
            elif reply["status"] in (403, 404, 409, 422):
                result = "Request rejected. Review the world and recipient again."
        except PVUnavailable:
            pass
        await self.send(click, result)
        if not reply_ok and not origin and getattr(event, "reason_about_failure", None):
            await event.reason_about_failure({"operation": "send_game_mail" if mail else "send_supplies",
                                              "http_status": status, "readback": "queue_submission_unconfirmed"})
        if origin and reply_ok:
            world = safe(self.name)
            if self.audience == "player":
                announcement = f"🎁 A surprise gift is queued for one player on **{world}**!"
            else:
                items = ", ".join(public_rewards)
                who = "all players with a save at opening" if self.audience == "all" else "players who log in during the event"
                announcement = (f"🎉 **Supply drop queued for {world}!** 📦\n"
                                f"{items} each for {who}. {timing} Claim in the Supply Inbox {claim}.")
            try:
                await click.channel.send(announcement, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                await self.send(click, "The drop was queued, but I couldn't announce it here. Please don't resubmit.")

    async def stop(click):
        if await claim_preview(click):
            await click.response.edit_message(content="Mail canceled." if mail else "Distribution canceled.", embed=None, view=None)

    confirm.callback, cancel.callback = finish, stop
    view.add_item(confirm)
    view.add_item(cancel)
    await self.send(event, f"**{safe(self.name)}** (#{self.world}) · {recipients}\n{detail}", view=view, **kwargs)
