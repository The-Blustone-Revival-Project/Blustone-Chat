"""Private, player-confirmed fuel schedule settings."""

from datetime import datetime, timedelta, timezone
from functools import lru_cache
import re
from zoneinfo import ZoneInfo, available_timezones

from babel.core import get_global
import discord


@lru_cache(maxsize=1)
def zones():
    return sorted(z for z in available_timezones() if z == "UTC" or
                  ("/" in z and not z.startswith(("posix/", "right/"))))


def matches(query):
    """An exact IANA zone always wins over a partial match."""
    query = query.strip().casefold().replace("_", " ")
    if not query:
        return []
    choices = [zone for zone in zones() if query in zone.casefold().replace("_", " ")]
    for zone in choices:
        if query == zone.casefold().replace("_", " "):
            return [zone]
    return choices


def parse_offset(query):
    """Return signed minutes for an explicit UTC offset, including zero."""
    value = query.strip().upper().replace("\u2212", "-")
    if value in ("UTC", "Z"):
        return 0
    match = re.fullmatch(r"(?:UTC\s*)?([+-])([0-9]{1,2})(?::?([0-5][0-9]))?", value)
    if not match:
        return None
    sign, hours, minutes = match.groups()
    total = (int(hours) * 60 + int(minutes or 0)) * (-1 if sign == "-" else 1)
    return total if -720 <= total <= 840 else None


def format_offset(minutes):
    hours, rem = divmod(abs(minutes), 60)
    return f"UTC{'-' if minutes < 0 else '+'}{hours:02}:{rem:02}"


def city_offset(data, name):
    # Resolve only inside the picker. Never put a city in the saved command.
    local = datetime.fromtimestamp(data["now_utc"], timezone.utc).astimezone(ZoneInfo(name))
    return int(local.utcoffset().total_seconds() // 60)


def local_preview(data, minutes):
    local = datetime.fromtimestamp(data["now_utc"], timezone(timedelta(minutes=minutes)))
    opening = next((h for h in (8, 12, 16, 20) if h > local.hour), 8)
    day = local.date() + timedelta(days=int(opening <= local.hour))
    return f"Local time {local:%H:%M}. Next scheduled window {day:%b %d} at {opening:02}:00."


def schedule(data):
    minutes = data["offset_minutes"]
    active = format_offset(minutes) if minutes is not None else "UTC (fallback)"
    text = f"**{data['mode'].title()}** · {active}"
    text += "\n" + local_preview(data, minutes or 0)
    changes = []
    if data.get("pending_offset_minutes") is not None:
        changes.append((data["effective_at_utc"], data["pending_offset_minutes"]))
    if data.get("next_offset_minutes") is not None:
        changes.append((data["next_transition_utc"], data["next_offset_minutes"]))
    for at, offset in sorted(changes):
        text += f"\n{format_offset(offset)} starts <t:{at}:F>."
    return text


async def regional_menu(interaction, actor, data, send, save):
    """Search locally. Only a fresh confirmation click can submit a change to PV."""
    title = "Supply time"
    current = data.get("country_code")
    view = discord.ui.View(timeout=120)

    def owned(click):
        return (str(click.user.id) == actor and click.guild_id is None and
                click.channel.type == discord.ChannelType.private and not view.is_finished())

    def button(label, callback, style=discord.ButtonStyle.secondary):
        control = discord.ui.Button(label=label, style=style)
        control.callback = callback
        view.add_item(control)

    async def cancel(click):
        if owned(click):
            view.stop()
            await click.response.edit_message(content="Settings unchanged.", view=None)

    async def preview(click, target):
        if not owned(click):
            return
        payload = {"confirm_pvid": data["pvid"]}
        payload.update(revision=data["revision"], mode="manual" if target is not None else "automatic")
        if target is not None:
            minutes = target if isinstance(target, int) else city_offset(data, target)
            payload["offset_minutes"] = minutes
            text = (f"**Use {format_offset(minutes)} for fuel deliveries?**\n{local_preview(data, minutes)} "
                    "This offset stays fixed year-round. Adjust it yourself when clocks change.")
        else:
            text = ("**Use Automatic for fuel deliveries?**\nThis cancels any pending manual change. "
                    "PV will estimate your UTC offset from your network address at sign-in. "
                    "Your current schedule stays in place until a new estimate takes effect.")
        text += "\nFor active players, schedule changes start at the next midnight in the current zone."
        label = "Confirm supply time"

        async def confirm(press):
            if not owned(press):
                return
            view.stop()
            await press.response.defer()
            result = await save(press, payload)
            if result is None:
                message = "I couldn't verify the save. Reopen the setting in the account panel before retrying."
            elif result["status"] == 409:
                message = "Your account or settings changed. Reopen the account panel to see the latest setting."
            elif result["status"] != 200:
                message = "I couldn't apply that selection. Reopen the account panel and try again."
            else:
                saved = result["body"]["data"]
                message = f"**Supply time saved**\n{schedule(saved)}"
            await press.edit_original_response(content=message, view=None)

        view.clear_items()
        button(label, confirm, discord.ButtonStyle.primary)
        button("Cancel", cancel)
        await click.response.edit_message(content=text, view=view)

    def describe(value):
        return f"{value} ({format_offset(city_offset(data, value))})"

    class Search(discord.ui.Modal, title="Find a setting"):
        query = discord.ui.TextInput(label="UTC offset or city",
                                     placeholder="UTC+05:45, -04:00 or Tokyo", max_length=80)

        async def on_submit(self, click):
            if not owned(click):
                return
            minutes = parse_offset(self.query.value)
            if minutes is not None:
                return await preview(click, minutes)
            results = matches(self.query.value)
            if len(results) == 1:
                return await preview(click, results[0])
            if not results or len(results) > 25:
                return await send(click, "Enter a city or a UTC offset from -12:00 to +14:00, such as UTC+05:45.")
            select = discord.ui.Select(placeholder="Choose to preview", options=[
                discord.SelectOption(label=describe(value)[:100], value=value) for value in results])

            async def select_result(press):
                if owned(press) and select.values[0] in results:
                    await preview(press, select.values[0])

            select.callback = select_result
            view.clear_items()
            view.add_item(select)
            button("Search again", search)
            button("Cancel", cancel)
            await click.response.edit_message(content=f"**{title}** · Select one to preview.", view=view)

    async def search(click):
        if owned(click):
            await click.response.send_modal(Search(timeout=120))

    text = (f"**{title}**\n{schedule(data)}\nFuel windows start at 08:00, 12:00, 16:00 and 20:00. "
            "Automatic uses your network at sign-in. Enter a fixed offset or search for a city to use its current offset.")
    examples = [z for z in get_global("territory_zones").get(current, []) if z in zones()]
    if examples:
        text += "\nSuggestions for your profile flag: " + ", ".join(examples[:4]) + "."
    button("Choose UTC offset", search)
    if data["mode"] == "manual":
        button("Use automatic", lambda click: preview(click, None))
    button("Close", cancel)
    await send(interaction, text, view=view)
