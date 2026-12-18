# Discord production setup

The service runs each registered hunter and Natara as separate Discord accounts. Discord server membership and channel permissions determine where the cast can play.

1. Create an application in the [Discord Developer Portal](https://discord.com/developers/applications) for each hunter account and for Natara.
2. Enable **Message Content Intent** for Natara in the Developer Portal. The service listens for Discord messages through Natara alone, including hunter mentions and untagged follow-ups. The hunter applications can leave this intent disabled.
3. Use Guild Install with the `bot` scope. Set **View Channel** and **Send Messages** for the cast in the spaces where you want scenes. Add **Send Messages in Threads** if needed. In channels where scenes should be disabled, deny cast access or leave fewer than two cast members able to view and send. Check permissions inherited from server roles and channel categories.
4. Copy [the example configuration](discord-config.example.json) to `discord-config.json` and fill in the local OpenAI key and each Discord bot token. Keep the real file private. The default file is ignored by Git. For a different location, pass `--config PATH` and keep that file outside the checkout.

A character's token is listed once under `discord_tokens`, even when the character serves multiple guilds. Natara's token uses the `customer-service` key. Natara must be present and able to view each scene channel or thread. Hunters still need channel access and permission to post as themselves.

The service discovers the scene's cast from the configured bot accounts that are actually in the guild and can view and send in the exact channel or thread. Invite or remove bots, or change their channel permissions, to set the local cast. Private threads also require membership or thread-management access. Each scene requires at least two eligible characters. Build the roster knowledge and speech directions locally before starting the service. The service can still use the original environment variables when the default config file is absent.

Let participants know that in-scene dialogue goes to OpenAI to generate replies and is saved in local scene logs. After inactivity, the service releases the scene's working context. The logs remain available for review.

## Run with Docker Compose

Use Docker with Linux containers and Compose. Build the character profiles on the host first. By default Compose mounts `profile-build/characters` read-only. Set `BLUSTONE_PROFILES_DIR` to use a different generated profile directory.

Put `discord-config.json` and, if you use it, `common-knowledge.json` in the ignored `docker-config` directory. You can point `BLUSTONE_CONFIG_DIR` at an existing private directory containing those files. Compose also mounts the media catalogs read-only from the sibling `blustone-chat-assets` checkout. Set `BLUSTONE_CONTENT_DIR` on the host to use a different checkout. Ensure the container user (UID 10001) can read the mounted directories. The container needs outbound access to Discord and OpenAI.

```sh
docker compose build
docker compose run --rm bot --check
docker compose up -d
docker compose logs -f bot
```

Stop the existing host process before running the same bot tokens in Docker. Compose keeps remembered facts and scene logs in the `bot-state` volume across container replacements. A fresh volume starts with empty state. The host SQLite file and scene logs stay in their original locations until you migrate them. Keep the volume when stopping the deployment so the saved facts and transcripts remain available.

## Scene logs

Each scene gets a directory under `scene-logs/production/<UTC date>/` with three streams:

- `user-prompts.jsonl` records accepted player messages, display names, and Discord user IDs. IDs are strings to preserve all digits.
- `model-requests.jsonl` records each attempted OpenAI request body with the exact YAML instructions, scene context, and supplied image references. Authentication headers stay out of the log.
- `agent-replies.jsonl` records replies after Discord accepts them.

Match records by `scene_id` and `turn_id`, then sort by `sequence` to replay the exchange. A stream file is created when its first event occurs. Keep access to the logs restricted because they contain player identifiers and private model context.

Use `--scene-log-dir PATH` to change the log root. The default log directory is ignored by Git.

Set `scene_log_retention_days.production` in the private configuration to control how long transcripts are kept. The default is 30 days. Set a positive number of days or `null` to keep the logs indefinitely. At startup and hourly, the service deletes a scene's transcript files once the newest file reaches the configured age.

Set `portrait_cdn_base_url` in the private config to the HTTPS directory containing the official portraits. When the model requests a portrait by ID, the service adds an inline image and an `[Image]` link at the end of the dialogue. Base portraits use the hunter ID, such as `C001.png`. Alternate outfit portraits use IDs such as `C001A` and are listed with their visual descriptions in `official-portrait-alternates.json`. Grant the character bots **Embed Links** in those channels. An empty URL disables portrait links.

The shared production media host is `resources.vshower.com`. Portraits use
`https://resources.vshower.com/blustone/art/characters/official/portraits/` and
fan art uses `https://resources.vshower.com/blustone/art/characters/fan-made/`.
The publishing helper writes to the `chat-assets` container in `vshowerresources`,
separate from game packs and player profile images. Publishing requires an Azure
identity with write permission on that container.

## Fan art

To try on-demand fan art in development, start the service with `--fan-art-tool`. The model can request one random unseen image for the current player turn. The service includes the image in the Discord reply and remembers it for follow-up discussion after it is posted. Requests without a tool call receive no unseen artwork.

Set `fan_art_cdn_base_url` to the published fan art directory. The gallery starts at a random piece in each scene. The model receives the queued artwork and decides whether to show it. The gallery advances when a bot successfully posts the artwork. Player wording does not directly select or advance the queue.

`fan_art_max_records` caps unseen images per model request and defaults to `1`. `fan_art_max_viewed_records` separately caps the recently viewed images attached from the scene and defaults to `5`. A piece stays classified as viewed for the life of the scene even if it falls out of the recent list. Set the unseen cap to `0` to disable fan art, or the viewed cap to `0` to omit images from scene history.

To add more art, sign into Azure CLI and run this from the project folder:

```powershell
py publish_fan_art.py "D:\Path\To\Blustone\Art"
```

The publisher reads PNG, JPEG, and WebP files directly in that folder. It verifies the published files through the CDN, assigns stable IDs, and adds records to `catalogs/fan-art.json` in the content checkout. Edit new titles and tags in the catalog to make those works easier to find. Restart the Discord service to load the updated catalog.

For new artwork approved for public hosting, install Pillow in the publishing environment and prepare WebP copies before uploading:

```powershell
py -m pip install Pillow
py prepare_fan_art.py "D:\Path\To\ApprovedArt" "D:\Path\To\PreparedArt"
py publish_fan_art.py "D:\Path\To\PreparedArt"
```

Preparation reads only the source folder's top level, preserves the originals, and defaults to a 1,200-pixel long edge and a 160 KiB file limit. Use `--max-edge` or `--max-kib` to tune the copies.

## Run on Windows

```powershell
py -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m unittest -v
.\.venv\Scripts\python.exe discord_service.py --check
.\.venv\Scripts\python.exe discord_service.py
```

Mention a cast member with Discord's mention picker to start a scene. The service asks the model for one coordinated beat using up to `max_hunter_bots` profiles, which defaults to three. Eligible tagged hunters fill the slots in mention order, with the first tag leading. Randomly selected hunters who can participate in that channel fill the remaining slots. A reply to a bot leads with that bot when there are no tags, and on unaddressed follow-ups the lead rotates among eligible characters. After the model replies, the planned speakers begin typing with a slight stagger and post in order from their own accounts. An eligible player follow-up interrupts any remaining lines and stops refreshing their typing indicators. Only posted lines become part of the scene. Use `--reply-mode sequential` to compare with the original separate-request behavior.

Private facts in the ensemble request are labeled with their character IDs. The model is instructed to keep them with their owners until they are said aloud. The service ignores automated messages. A scene expires silently after `scene_timeout_minutes` without a relevant human turn. The setting accepts a positive whole number of minutes and defaults to 10.

A hunter may speak more than once in an ensemble exchange. Each line posts in the model's order, and a returning hunter starts typing again after their earlier line has posted.

`max_prior_scene_segments` defaults to five. A segment contains one player prompt and the bot replies actually posted for it. The current exchange is included separately. Set the value to zero to send only the current exchange. Full scene logs continue to follow the configured retention policy.

Mention Natara, reply to one of her messages, or send her a DM to ask about maintenance and whether character appearances are open. Use `/status` in a Discord server or DM for a status report that works without model access. The hunter bots ignore DMs.

With Platform-V configured, Natara can handle account and administration requests in one-to-one DMs. The `/account`, `/servers`, and `/platform` menus also work without model access. See [Natara’s commands and Platform-V setup](README.md#natara) for roles, confirmation behavior, and readiness settings.

If OpenAI reports that API credits or quota have run out, the character bots appear offline and stop making model requests. Natara stays online and explains the closure in the affected channel. Automatic closure notices are limited to once a minute per channel. Restart the service after API access is restored.

Cast members use each participant's Discord display name and treat them as familiar in the scene. The optional local `common-knowledge.json` supplies a global `facts` list and a `discord_users` map keyed by Discord username. Each entry is a lore statement that applies once the person participates. Use `{display_name}` in the statement to refer to them by their Discord display name. Usernames are matched locally, so update the mapping if a username changes.

## Save lore from Discord

Enter administrator usernames in `administrator_handles` in the private config. The service checks the author's Discord username. Update the list when an administrator changes their handle.

Start the message with a real Discord bot mention, followed by one explicit command:

- `@Lantern !remember character The east gate closes at sundown.` gives that fact to Lantern only.
- `@Lantern !remember common The east gate closes at sundown.` gives the fact to all story characters served by this installation, across all connected servers.

Commands work in guild channels and threads the tagged bot can access and post in. Saved facts take effect on the next reply and persist in the local `remembered-facts.sqlite3` database across restarts and profile rebuilds. Character facts count toward the per-character knowledge limit. Common facts are outside that limit. Back up the database alongside the private configuration to carry the facts to a new installation.

Configure `character_knowledge_limits` in the private settings. The defaults are `limit: 20`, `max_roles: 3`, and `max_goals: 2`. The caps apply per hunter across baseline and scene-relevant facts, including facts saved just for that hunter.
