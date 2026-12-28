"""Let a player confirm one eligible save reset. Only PV submits the job."""
import secrets

import discord

from pv_commands import PVUnavailable, data_of, encode


def owns(click, actor, view):
    return (str(click.user.id) == actor and click.guild_id is None
            and click.channel.type == discord.ChannelType.private and not view.is_finished())


async def reset_prompt(interaction, pv, send, *, server_id=None):
    actor = str(interaction.user.id)
    response = await pv.call("GET", "/players/me/reset-worlds", actor=actor)
    if response["status"] == 404:
        return await send(interaction, "Link your account in My Info before resetting your save.")
    data = data_of(response)
    if response["status"] != 200 or not isinstance(data, dict) or type(data.get("pvid")) is not int:
        raise PVUnavailable()
    pvid = data["pvid"]
    worlds = data.get("worlds")
    if not isinstance(worlds, list):
        raise PVUnavailable()
    if server_id is not None:
        # A stale details card must never fall back to another eligible save.
        for world in worlds:
            if world["server_id"] == server_id:
                return await confirm(interaction, pv, send, actor, pvid, world)
        return await send(interaction, "You don’t have an eligible save to reset on this world.")
    if not worlds:
        return await send(interaction, "None of your available worlds currently offer a save reset.")
    if len(worlds) == 1:
        return await confirm(interaction, pv, send, actor, pvid, worlds[0])

    # Discord limits each select to 25 options. Page through the private list.
    async def page(offset):
        view = discord.ui.View(timeout=90)
        choices = worlds[offset:offset + 25]
        menu = discord.ui.Select(options=[
            discord.SelectOption(label=w["name"][:90], description=f"World {w['server_id']}", value=str(i))
            for i, w in enumerate(choices)])

        async def choose(click):
            if not owns(click, actor, view):
                return
            view.stop()
            await click.response.edit_message(content="World selected. Review the confirmation below.", view=None)
            await confirm(click, pv, send, actor, pvid, choices[int(menu.values[0])])

        menu.callback = choose
        view.add_item(menu)
        if len(worlds) > 25:
            more = discord.ui.Button(label="More worlds")

            async def advance(click):
                if owns(click, actor, view):
                    view.stop()
                    await click.response.edit_message(view=await page(offset+25 if offset+25 < len(worlds) else 0))

            more.callback = advance
            view.add_item(more)
        return view

    await send(interaction, "Which world would you like to start over on?", view=await page(0))


async def confirm(interaction, pv, send, actor, pvid, option):
    world = option["server_id"]
    title = discord.utils.escape_markdown(discord.utils.escape_mentions(option["name"]))
    view = discord.ui.View(timeout=90)
    reset = discord.ui.Button(label="Erase my save", style=discord.ButtonStyle.danger)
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
            response = await pv.call("POST", "/players/me/world-reset", actor=actor,
                                     body=encode({"server_id": world, "confirm_pvid": pvid}),
                                     key=secrets.token_urlsafe(32))
            if response["status"] in (404, 409, 422):
                return await send(click, "Your account or world is no longer eligible. No reset was requested.")
            if response["status"] == 200:
                return await send(click, f"Your reset for **{title}** was submitted. Keep the game closed "
                                  "for five minutes, then check your save. Unclaimed requests expire.")
        except PVUnavailable:
            pass
        await send(click, "I couldn’t confirm submission. Keep the game closed for five minutes, "
                          "then check your save before trying again.")

    reset.callback = lambda click: finish(click, approved=True)
    cancel.callback = lambda click: finish(click, approved=False)
    view.add_item(reset)
    view.add_item(cancel)
    await send(interaction, f"**Start over on {title} (world {world})?**\n"
               "Close the game on every device first. This permanently deletes your hunters, inventory, "
               "battle progress and other save data on this world. You’ll restart the tutorial. "
               "Your lifetime statistics, Blustone account, Discord link and other worlds stay intact.",
               view=view, suppress_embeds=True)
