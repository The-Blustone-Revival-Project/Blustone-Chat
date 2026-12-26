"""Private, player-confirmed profile flag and fuel schedule settings."""

from datetime import datetime, timedelta, timezone
from functools import lru_cache
from zoneinfo import ZoneInfo, available_timezones

from babel import Locale, UnknownLocaleError
from babel.core import get_global
import discord


def labels(locale):
    try:
        return Locale.parse(str(locale).replace("_", "-"), sep="-").territories
    except (UnknownLocaleError, ValueError):
        return Locale("en").territories


def country_label(code, names):
    if not code:
        return "Unset"
    flag = "".join(chr(0x1F1E6 + ord(c) - ord("A")) for c in code)
    return f"{flag} {names.get(code, code)} ({code})"


@lru_cache(maxsize=1)
def zones():
    return sorted(z for z in available_timezones() if z == "UTC" or
                  ("/" in z and not z.startswith(("posix/", "right/"))))


def matches(query, countries, names):
    """An exact two-letter code or IANA zone always wins over a partial match."""
    query = query.strip().casefold().replace("_", " ")
    if not query:
        return []
    if countries is not None:
        if query.upper() in countries:
            return [query.upper()]
        english = labels("en")
        return sorted((code for code in countries if
                       any(query in catalog.get(code, "").casefold() for catalog in (names, english))),
                      key=lambda code: names.get(code, code))
    choices = [zone for zone in zones() if query in zone.casefold().replace("_", " ")]
    for zone in choices:
        if query == zone.casefold().replace("_", " "):
            return [zone]
    return choices


def local_preview(data, zone):
    local = datetime.fromtimestamp(data["now_utc"], timezone.utc).astimezone(ZoneInfo(zone or "UTC"))
    opening = next((h for h in (8, 12, 16, 20) if h > local.hour), 8)
    day = local.date() + timedelta(days=int(opening <= local.hour))
    return f"Local time {local:%H:%M %Z}. Next scheduled window {day:%b %d} at {opening:02}:00."


def schedule(data):
    active = data["time_zone"] or "UTC (fallback)"
    text = f"**{data['mode'].title()}** · {active}"
    text += "\n" + local_preview(data, data["time_zone"])
    if data.get("pending_time_zone"):
        text += f"\n{data['pending_time_zone']} starts <t:{data['effective_at_utc']}:F>."
    return text


async def regional_menu(interaction, actor, action, data, send, save):
    """Search locally. Only a fresh confirmation click can submit a change to PV."""
    names = labels(getattr(interaction, "locale", "en"))
    country = action == "country"
    choices = data["supported_country_codes"] if country else None
    title = "Profile country" if country else "Supply time"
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
        if country:
            if target == current:
                return await send(click, "That is already your profile country.")
            payload.update(expected_country_code=current, country_code=target)
            text = (f"**Change your profile country?**\n{country_label(current, names)} → "
                    f"{country_label(target, names)}\nOther players can see this flag in every world. ")
            text += ("This uses your only change. You cannot switch back." if current else
                     "You will still have one change left.")
            label = "Use my one change" if current else "Set country"
        else:
            payload.update(revision=data["revision"], mode="manual" if target else "automatic")
            if target:
                payload["time_zone"] = target
                text = (f"**Use {target} for fuel deliveries?**\n{local_preview(data, target)} "
                        "This previews the schedule in that zone. Automatic estimates will stop.")
            else:
                text = ("**Use Automatic for fuel deliveries?**\nThis cancels any pending manual change. "
                        "PV will estimate your time zone from your network address at sign-in. "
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
                message = "I couldn't verify the save. Reopen the setting in `/account` before retrying."
            elif result["status"] == 409:
                message = "Your account or settings changed. Reopen `/account` to see the latest setting."
            elif result["status"] != 200:
                message = "I couldn't apply that selection. Reopen `/account` and try again."
            else:
                saved = result["body"]["data"]
                if country:
                    left = "One change left" if saved["changes_remaining"] else "No changes left"
                    message = f"{country_label(saved['country_code'], names)} · {left}. Sign in again to refresh the flag."
                else:
                    message = f"**Supply time saved**\n{schedule(saved)}"
            await press.edit_original_response(content=message, view=None)

        view.clear_items()
        button(label, confirm, discord.ButtonStyle.primary)
        button("Cancel", cancel)
        await click.response.edit_message(content=text, view=view)

    def describe(value):
        return country_label(value, names) if country else value

    class Search(discord.ui.Modal, title="Find a setting"):
        query = discord.ui.TextInput(label="Country name or code" if country else "City or IANA time zone",
                                     placeholder="Japan or JP" if country else "Tokyo or Asia/Tokyo", max_length=80)

        async def on_submit(self, click):
            if not owned(click):
                return
            results = matches(self.query.value, choices, names)
            if len(results) == 1:
                return await preview(click, results[0])
            if not results or len(results) > 25:
                return await send(click, "Try the search button again with a more specific name or exact code.")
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

    if country:
        text = f"**{title}**\n{describe(current)}\nOther players see your flag. Your supply times stay the same."
        if data["changes_remaining"]:
            text += "\nOne change left." if current else "\nYour first selection is free."
            button("Choose country" if current else "Choose your first country", search)
        else:
            text += "\nNo changes left."
    else:
        text = (f"**{title}**\n{schedule(data)}\nFuel windows start at 08:00, 12:00, 16:00 and 20:00. "
                "Automatic uses your network at sign-in. Choose a city for a fixed time zone.")
        examples = [z for z in get_global("territory_zones").get(current, []) if z in zones()]
        if examples:
            text += "\nSuggestions for your profile flag: " + ", ".join(examples[:4]) + "."
        button("Choose time zone", search)
        if data["mode"] == "manual":
            button("Use automatic", lambda click: preview(click, None))
    button("Close", cancel)
    await send(interaction, text, view=view)
