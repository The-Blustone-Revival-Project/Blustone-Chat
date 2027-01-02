# Discord production setup

The service runs each registered hunter and Natara as separate Discord accounts. Discord server membership and channel permissions determine where the cast can play.

1. Create an application in the [Discord Developer Portal](https://discord.com/developers/applications) for each hunter account and for Natara.
2. Enable **Message Content Intent** for Natara in the Developer Portal. The service listens for Discord messages through Natara alone, including hunter mentions and untagged follow-ups. The hunter applications can leave this intent disabled.
3. Use Guild Install with the `bot` scope. Set **View Channel** and **Send Messages** for the cast in the spaces where you want scenes. Add **Send Messages in Threads** if needed. In channels where scenes should be disabled, deny cast access or leave fewer than two cast members able to view and send. Check permissions inherited from server roles and channel categories.
4. Copy [the example configuration](discord-config.example.json) to `discord-config.json` and fill in the local OpenAI key and each Discord bot token. Keep the real file private. The default file is ignored by Git. For a different location, pass `--config PATH` and keep that file outside the checkout.

A character's token is listed once under `discord_tokens`, even when the character serves multiple guilds. Natara's token uses the `customer-service` key. Natara must be present and able to view each scene channel or thread. Hunters still need channel access and permission to post as themselves.

The service discovers the scene's cast from the configured bot accounts that are actually in the guild and can view and send in the exact channel or thread. Invite or remove bots, or change their channel permissions, to set the local cast. Private threads also require membership or thread-management access. Each scene requires at least two eligible characters. Restore the roster knowledge and speech directions from the private assets checkout before starting the service. The service can still use the original environment variables when the default config file is absent.

Let participants know that in-scene dialogue goes to OpenAI to generate replies and is saved in local scene logs. After inactivity, the service releases the scene's working context. The logs remain available for review.

## Run with Docker Compose

Use Docker with Linux containers and Compose. Restore the private assets checkout first. By default Compose mounts its `profile-build/characters` directory read-only. Set `BLUSTONE_PROFILES_DIR` to use a different generated profile directory.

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

Set `scene_log_retention_days.production` in the private configuration to control how long transcripts are kept. The default is 30 days. Set a positive number of days or `null` to keep the logs indefinitely. At startup and hourly, the service deletes a scene's transcript files once the newest file reaches the configured age, subject to evidence holds.

For a harassment or safety investigation, the existing account evidence hold also
pauses scheduled transcript expiry for scenes attributed to that user, including
shared conversations and generated context. This is an account-level hold, so
review its scope regularly and release it when no longer needed. A hold on one
participant does not override another participant's separate erasure process.
During a hold, damaged or unattributable scenes are skipped for review. If the
hold registry cannot be read, expiry pauses. The next successful hourly cleanup
after release uses the original file ages. No additional 30-day period begins.

Set `portrait_cdn_base_url` in the private config to the HTTPS directory containing the official portraits. When the model requests a portrait by ID, the service adds an inline image and an `[Image]` link at the end of the dialogue. Base portraits use the hunter ID, such as `C001.png`. Alternate outfit portraits use IDs such as `C001A` and are listed with their visual descriptions in `official-portrait-alternates.json`. Grant the character bots **Embed Links** in those channels. An empty URL disables portrait links.

The shared production media host is `resources.vshower.com`. Portraits use
`https://resources.vshower.com/blustone/art/characters/official/portraits/` and
fan art uses `https://resources.vshower.com/blustone/art/characters/fan-made/`.
The publishing helper writes to the `chat-assets` container in `vshowerresources`,
separate from game packs and player profile images. Publishing requires an Azure
identity with write permission on that container.

## Fan art

Set `fan_art_cdn_base_url` to the published fan art directory. The model can request one random unseen image per player turn with `show_random_fan_art`. Only a successful Discord post marks it seen for the scene. No unseen images are attached in advance. The old `--fan-art-tool` flag is accepted for existing deployments and has no effect.

Set `fan_art_max_records` to zero to disable the tool. Any positive supported value enables one draw per turn. `fan_art_max_viewed_records` controls the number of recent images attached for follow-up discussion (default five, zero disables attachments).

To add more art, sign into Azure CLI and run this from the project folder.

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

Mention a cast member with Discord's mention picker to start a scene. The service asks the model for one coordinated beat using up to `max_hunter_bots` profiles, which defaults to three. Eligible tagged hunters fill the slots in mention order, with the first tag leading. Randomly selected hunters who can participate in that channel fill the remaining slots. A reply to a bot leads with that bot when there are no tags, and on unaddressed follow-ups the lead rotates among eligible characters. After the model replies, the planned speakers begin typing with a slight stagger and post in order from their own accounts. An eligible player follow-up interrupts any remaining lines and stops refreshing their typing indicators. Only posted lines become part of the scene.

Private facts in the ensemble request are labeled with their character IDs. The model is instructed to keep them with their owners until they are said aloud. The service ignores automated messages. Scenes and Natara conversations expire silently after `scene_timeout_minutes` of inactivity (default 10) or `scene_ttl_minutes` from the start (default 60), whichever comes first. Both settings accept positive whole minutes. An in-progress reply can finish. Transcript retention is configured separately.

Each ensemble exchange has at least one spoken line. A silent cast member can react to the current player or another hunter's posted line. The limit is one reaction per exchange. Keep Add Reactions and Read Message History available for the bots. Missing reaction permissions do not prevent dialogue.

The model chooses a pause before each line. Immediate is 0.3 seconds, normal 1.5 seconds, beat 2.5 seconds and dramatic 3.5 seconds. Generation time counts toward the first pause. Later pauses start when the previous line posts. Completed exchanges carry a short-lived ending hint (continue, handoff, landed or retire) with their final line, subject to the same history and callback limits. Interrupting a scene drops any unposted ending.

A hunter may speak more than once in an ensemble exchange. Each line posts in the model's order, and a returning hunter starts typing again after their earlier line has posted.

`max_prior_scene_segments` defaults to five. A segment contains one player prompt and the bot replies actually posted for it. The current exchange is included separately. Set the value to zero to send only the current exchange. Full scene logs continue to follow the configured retention policy.

### Conversation profiles

All three live profiles default to GPT-6.3 Astra (`gpt-6.3-astra`). Offline profile and relationship builders retain GPT-6.2 Sol for checkpoint compatibility. The optional `ai_profiles` section of `discord-config.json` lets each profile override its model, reasoning effort and output budget independently. See `discord-config.example.json` for defaults. Omitted settings inherit the defaults. Restart the bot after editing the file.

| Profile | Used for | Reasoning | Output token limit per model call |
| --- | --- | --- | --- |
| ensemble | Coordinated hunter scenes, including those with developers | medium | 800 × the larger of three or the cast size |
| customer_service | Natara in guilds and ordinary player DMs | medium | 4,096 |
| developer | A one-to-one DM to Natara from a configured developer | high | 8,192 |

Tool execution is bounded per model conversation. The ensemble permits one round and four calls, customer service three rounds and eight calls, and developer DMs six rounds and sixteen calls. Each round allows at most four calls. Distinct read-only queries can follow earlier results. Duplicate calls and repeated action tools are suppressed. Tool results have a combined 32,000-character allowance. Investigation shares one output budget, with a final answer available when a limit is reached. Auxiliary tasks such as matching supply items have separate budgets.

### Editing world configuration in a DM

In a DM, ask “What can I do?” to discover Platform-V permissions and visible worlds. “Rename my world to Snowfall” resolves a single owned world, even for a platform owner who administers others. With several owned worlds, specify the ID. If current names differ between languages, specify the intended languages. A shared name defaults to all locales. Review the before and after names and confirm with the button. Natara reads the saved settings back from Platform-V and reports whether they match. A failed verification never triggers another edit.

Ask Natara to read a world by its exact localized name or numeric ID. For example, “On Test, enable save resets and change the English description to ‘Welcome aboard!’” The model uses `list_my_resources`, `read_world_settings` and `write_world_settings`. Each edit requires a fresh read in the same message. The authenticated registry limits which worlds can be read. Only allowlisted settings enter the model context. URLs containing a query, fragment or user information are redacted.

Review the proposed changes before pressing Confirm. The server applies one revision-checked PATCH. Localizations merge by language and property. Web and chat link keys merge individually. Null removes a locale or link. Language lists are complete replacements. PV still enforces ownership, endpoint approvals and field validation. If the registry changed, request a fresh edit. Changes to ownership, maintenance, availability, crowded/new flags and platform-wide settings retain their existing dedicated actions. Public guild conversations have no world configuration tools.

### Resource discovery and verification

Roll out Platform-V before Chat. In a DM, “What can I do?” uses authenticated GET `/internal/natara/v1/resources`. Account self represents the personal account route. Linkage is checked on use. Platform registrar permits registration. Platform owner has cross-world administrative access. Each visible world identifies its owner or administrator relationship to the caller. World mail, supplies and operator agreements require ownership. Developer broadcast permissions are checked separately by Discord identity.

Discovery lasts one message. PV authorizes actual requests again. Chat merges sparse platform changes into the private snapshot for the revision-checked settings PUT. After a confirmed world or platform settings edit, Chat reads back the settings even on an uncertain response. If verification fails, the original DM receives a factual result followed by one optional model explanation using only operation, HTTP status and verification outcome. That turn has no tools. Other operations use their own response or queue acknowledgement. An accepted queue job does not establish delivery.

On listener startup Natara synchronizes an empty global command list. Test DMs, rejection after a stale preview, and guild manager confirmation on DEV before rollout. Chat requests require model availability to open new panels.

### Supply and game mail drafts

In a DM, “Mail everyone on Test that maintenance ends at noon”, “Make it more apologetic” and “Schedule it for 09:00 JST tomorrow” revise the same letter. Game mail and supplies have separate drafts. Each uses its own confirmation. Omitting a start time on a new letter defaults to immediate delivery. Login mail needs a deadline or duration. A revised letter retains its schedule unless explicitly changed.

Within the same conversation, “Send 200 Fuel on Test”, “To me” and “Make that 500” can build one preview. The draft belongs to one Discord author in one channel, follows the configured conversation timeouts and disappears on restart. Keep conversation history enabled for follow-ups. Use a new request for a separate drop. Revised drafts invalidate older buttons. Cancel or submit clears the draft even if delivery is uncertain. Only the latest preview button can authorize delivery.

Omitted start time means now. Ordinary drops use the world claim period and default title unless specified. Login events need a deadline or duration. In DMs Natara can suggest the only owned world. Check the displayed world and recipients before confirming.

### Conversation budgets

The ensemble uses one shared budget for the whole scene beat. Set `tokens_per_line` for the ensemble and `max_output_tokens` for Natara. Use positive integers and choose `low`, `medium` or `high` for `reasoning_effort`. Natara still aims to fit a reply into 1,900 characters. Supply catalog matching and nickname checks retain their separate settings.

Natara and the cast recognize developers by Discord author ID from `developers` or legacy `developer_discord_ids`. In guilds, Natara keeps familiar banter and public feedback protections. A name, mention or message cannot activate private developer mode. Profiles never grant permissions. Tools still enforce their own authorization and confirmation requirements.

For hunter scenes, `ai_profiles.ensemble.callback_segments` keeps up to eight additional exchanges in memory by default (0–32). At most one older exchange can accompany the recent transcript when the player brings up a detail missing from recent dialogue. Only exchanges with posted replies and at most 1,200 characters are eligible. They expire with the scene. Set this value to zero to disable callbacks, or set `max_prior_scene_segments` to zero to disable both history windows. Natara conversations keep their existing window.

The image contains no generated roster tables. Before switching to this release, stage the private `catalogs/` directory including `common-knowledge.shared.json`, `ensemble-cast.json`, `relationship-directions.json` and `ensemble-exchanges.json` at the existing `/content/catalogs` mount. The character mount stays at `/app/profile-build/characters`. Stage both directories from the same private revision. Run `--check` with the intended mounts before restarting. Keep the previous files available for rollback. For future data-only updates, restart the bot after refreshing these files. See the README for build and restore instructions.

### Editing conversation instructions

The image includes the UTF-8 Markdown files in `prompts/`. Edit these defaults in Git for permanent changes. Python assembles the files as plain text. Markdown headings and examples reach the model verbatim. There is no template evaluation. Python still controls routing, tool availability, authorization, structured service facts and player context.

For a live experiment, copy only the file you want to change into the same relative location under the trusted config directory. For example, copy `prompts/developer/direction.md` to `docker-config/prompts/developer/direction.md` when using the default Compose paths. The container reads `/config/prompts` through its existing read-only mount. Outside Docker set `BLUSTONE_PROMPT_DIR` to the override directory before starting the service.

- Edit `customer-service/direction.md` for ordinary support and guild replies, or `developer/direction.md` for private developer conversations.
- Edit `ensemble/direction.md` for the coordinated scene. Natara uses `shared/developer-recognition.md`. Hunters use `ensemble/developer-comedy.md` only on a verified developer’s own turn. The Discord account ID controls this, even in mixed scenes.
- Files under `skills/` include instructions for tools and separate tasks such as catalog matching. General guidance can be present even when a tool is unavailable. Guild supply instructions require a public proposal handler, and announcement guidance requires broadcasts to be enabled.

Save edits by replacing the file atomically. Each new request reads the applicable overrides. Remove the override to restore the packaged version. Empty, unreadable or invalid UTF-8 files produce a warning and use the packaged version. A valid override continues to shadow the bundled file across deployments. Keep these files operator-controlled and free of secrets.

### Talking to Natara

Mention Natara, reply to one of her messages, or send her a DM to ask about maintenance and whether character appearances are open. Ask about service status in Discord or a DM. The hunter bots ignore DMs.

World owners can ask Natara in a one-to-one DM to prepare a supply drop.
For example, “Give everyone on Test 500 fuel for 48 hours” sets a shared
claim deadline. “Give players who log in to Test during the next 48 hours
500 fuel” sets an enrollment deadline. “Give Scout on Test 25 Manda”
uses the world's default collection period. Specify the time zone for
scheduled drops. Immediate durations run from preview time. Review the
world, audience, amounts and dates before pressing **Confirm distribution**.
A reply in chat cannot confirm a distribution.

For a mixed drop, use **Send supplies → Build an item list** and download
the world's current catalog. Select an audience, then enter one line per
item using the exact name or ID followed by the quantity.

~~~
Fuel 500
Manda 25
GC2 3
Helium Capsule 10
~~~

Alternatively ask Natara to give everyone on Test 500 Fuel, 25 Manda,
3 GC2 tickets and 10 Helium Capsules. Verify the individual item IDs and
amounts in the private preview. Up to 20 item references plus Fuel and
Manda are allowed, with at most 100,000 of each. Manda goes to the world
balance. The tool cannot grant paid currency.

For conversational inventory requests, Natara extracts item phrases and
amounts first. After checking ownership, she sends just the requested
phrases and the world's item names and IDs to a separate model call.
It has no tools and cannot set amounts or recipients. Configure
`supply_reasoning_effort` in discord-config.json (default `low`, also
`medium` or `high`). This affects only catalog matching. Fuel and Manda
alone skip this call. The manual form works without AI.

For example, “Give Scout on Test 1 random hunter trace and 1 rupee ticket”
selects one available base hunter at preview. The same hunter applies to
the entire quantity and all recipients, including on confirmation. Explicitly
named traces are excluded from the draw. On Test the Rupee coupon sells
for 100 rupees. Check the preview before confirming. Ticket and coupon
aliases are accepted when unique. Unclear names prompt a short question.
Use **Build an item list** for the full catalog.

In an enabled Discord server channel, mention Natara or reply to her with
the same request. **Review supply drop** opens a private preview for the
requesting world owner in that channel. After confirmation and successful
queue submission, Natara announces the drop there without pinging members.
For individual gifts she omits the recipient and amounts. The original
request is public, so use a DM for confidential requests. Discord server
permissions alone do not grant authority over a game world.

With Platform-V configured, Natara can handle account and administration requests in one-to-one DMs. Ask her to open the account, worlds or platform panel. See [Natara’s tools and Platform-V setup](README.md#natara) for roles, confirmation behavior, and readiness settings.

If OpenAI reports that API credits or quota have run out, the character bots appear offline and stop making model requests. Natara stays online and explains the closure in the affected channel. Automatic closure notices are limited to once a minute per channel. Restart the service after API access is restored.

Cast members use each participant's Discord display name and treat them as familiar in the scene. The optional local `common-knowledge.json` supplies a global `facts` list and a `discord_users` map keyed by Discord username. Each entry is a lore statement that applies once the person participates. Use `{display_name}` in the statement to refer to them by their Discord display name. Usernames are matched locally, so update the mapping if a username changes.

## Review player feedback

Configured developers can ask Natara to review an open feedback item. In a
server channel, Natara shares a broad, anonymous summary and may describe how
the player seemed to feel. For the stored
display name, original wording or other details, ask Natara in a one-to-one DM.
Developers can ask Natara to close the item under review in either setting.
Closing the item deletes its record from the feedback database.

## Execution modes

The Docker image and local Python entrypoint use the same commands. One
container runs the full service by default. Append the command to
`python discord_service.py` or set the Compose bot service's `command` list.

| Command | Discord Gateway and conversations | Broker consumers |
|---|---|---|
| omitted or `serve --with-workers` | on | as enabled below |
| `serve` | on | off even if enabled in the environment |
| `worker` | off | as enabled below |

Use combined mode for normal operation. The state lock is exclusive. Stop the
listener before switching to worker-only with the same state directory.
Erasure must cover the authoritative files, pending feedback and active
conversation memory. Never run an erasure worker on a copy of the live state.

In listener mode, in-memory feedback processing, scene expiry and privacy
cleanup continue. All modes retain transcript cleanup and, with PV configured,
export-message expiry. Leaving the queue consumers disabled can delay deletion
requests and allow outstanding notifications to expire.

Worker-only is useful during a listener outage. It requires the private PV
bridge and a JSON configuration. It logs in to Discord REST as Natara only,
without Gateway connections, command cleanup, model requests, character
profiles or media catalogs. It opens no Chat readiness listener. Disable
listener probes while using this mode. The Compose example still mounts
its normal content directories. Set the command as follows.

    command: ["worker"]

The minimum worker credential configuration is

    {"discord_tokens":{"customer-service":"REPLACE_WITH_BOT_TOKEN"}}

For real erasure work, preserve the authoritative developer settings, private
knowledge, retention settings, transcript path and SQLite state. A full bot
configuration works too. Protect these files as secrets. To validate offline,
run `docker compose run --rm bot worker --check`. This checks configuration
and knowledge files only. It does not authenticate or exercise the bridge.

## Platform-V background queues

Both workers are off by default. Configure the existing private Natara bridge
and mTLS connection first. Build the bridge from a Platform-V revision that
accepts `/internal/services/v1/messages/`. Use the configured private origin.

- Set `NATARA_NOTIFICATIONS_ENABLED=1` to consume the independent notification
  queue. PV must grant the certificate URI SAN the `notifications` scope.
  PV enforces consent and supplies the expiry for each notice. Natara sends
  only DMs. A permanent refusal never falls back to a server channel.
- Set `NATARA_ERASURE_ENABLED=1` for independent
  delivery. Use the same `NATARA_QUEUE_ORIGIN`, `NATARA_QUEUE_CA`,
  `NATARA_QUEUE_CERT` and `NATARA_QUEUE_KEY` as notifications. Grant the Chat
  identity consume access to `account-delete-chat`. Keep PV configured for account
  operations. Stop old consumers before switching. An evidence hold or
  incomplete cleanup retries until dead-lettered. Review the hold before redrive.
  The original event time protects later Discord activity even across republishing.
In combined mode, `/readyz` and the service heartbeat report each enabled worker's state separately.
Queue failures do not change overall Chat readiness. Each worker claims one
delivery at a time. Run one authoritative Chat process per state directory and
use that process for erasure. The runtime state lock prevents simultaneous Chat
processes from serving the same state directory. Stop older releases before
replacing them.

### Independent notification queue

Keep the PV bridge configured for recipient checks. Enable the worker in
combined or worker mode. Supply these container environment
variables and mount the Chat identity read-only.

```text
NATARA_NOTIFICATIONS_ENABLED=1
NATARA_QUEUE_ORIGIN=https://queue:9443
NATARA_QUEUE_CA=/config/queue/ca.crt
NATARA_QUEUE_CERT=/config/queue/client.crt
NATARA_QUEUE_KEY=/config/queue/client.key
```

Use a TLS 1.3 endpoint whose certificate covers the configured hostname.
Grant Chat consume access to `notification` and grant the PV bridge the
`notifications` scope for `POST /notifications/authorize`. The broker
certificate is independent of the PV bridge credentials. Chat never switches
sources on failure. Stop old consumers before enabling the new ones. PV republishes outstanding work after previous leases expire.

Only trusted PV producers should submit `notification.dm.v1`. Supply
`notice_id`, `recipient_discord_id` and one of these fixed DM templates.

| kind | Additional fields |
| --- | --- |
| temple_detect, hot_deal, time_limit_event, friend_request, msg_receive | Decimal string server_id |
| gvg_register, gvg_defense, gvg_offense, gvg_result | Decimal string server_id |
| account_suspended | Optional UTC resume_at |
| maintenance_entry_denied | Decimal string server_id |
| maintenance_reminder | Decimal string server_id and UTC maintenance_starts_at |

PV checks consent when creating and leasing the notice. The independent
worker also asks PV to authorize the exact payload before sending. Do Not
Disturb silences gameplay and both maintenance categories. Suspension DMs
require account consent independently. Chat checks PV creation time against
its erasure journal. Legacy broker jobs without a PV notice ID cannot be
authorized. Drain them before switching or reconcile them as dead letters.

Chat long-polls for 15 seconds, leases one job for 120 seconds and bounds
Discord operations by lease, message expiry and any template end time.
Refused DMs and withdrawn consent are terminal. Temporary failures and
unknown templates use broker retry and dead-letter limits. Acknowledgement
means processing finished and does not prove Discord delivery.
SQLite records only job ID, outcome and retention deadline before ack.
Confirmed receipts expire after a day. Unconfirmed receipts survive through
job expiry plus a day, indefinitely for jobs without expiry. A crash after
Discord accepts a DM and before SQLite commits can duplicate a DM.

For an isolated integration test, run a disposable Queue workflow stack on
loopback port 19443. Set `CHAT_TEST_QUEUE_DIR` to its generated
`<queue-repository>/.local/<test-directory>` and run
`python -m unittest test_queue_notifications`. The test submits a synthetic
job and substitutes local doubles for PV preferences and Discord. Never use
a shared queue for this test.

### Preferred world

A linked player can ask Natara for the account panel and select **Preferred world**, or
ask her to change their preferred world. The private menu shows available
worlds by stable ID and localized name. Only the requesting player can save
a choice. **Automatic** clears the preference and lets PV use the most recent
world or, without history, the language default.

The next automatic login uses the choice. Explicit in-game choices override
it for one login. If the preferred world goes offline, reopen this menu and
choose another world. Natara uses the existing PV bridge, catalog access and
`manage` scope for GET and PUT on `/players/me/preferred-world`.

### Profile country and local fuel times

Guests and linked players manage profile flags in the game under
**My Info → Account Information**. The first selection from the neutral flag
does not count as a change. Players can then change country once per account across all worlds.
Selecting the same country does not use the change. Natara can explain the
steps. The flag can suggest cities without setting a time zone.

For fuel times open **Account → Supply time** in a one-to-one DM.
Guests get automatic scheduling at native sign-in without a Discord
link. After linking, players can enter a fixed UTC offset (for example,
`UTC+05:45` or `-03:30`) or search for a city. The picker converts a city to
its current offset locally. The saved command sends signed `offset_minutes`
from -720 to 840, or omits the field entirely for Automatic.

A fixed offset stays the same year-round. Automatic mode applies the next
known clock change and refreshes the prediction at sign-in. A player's
new schedule starts after the current supply day ends. The menu previews
delivery times independently of eligibility and past claims.

The existing mTLS bridge needs `manage` access to GET and PUT
`/players/me/time-zone`. Deploy PV first.
Conversation can open the same private menu. Only a click from the
requesting player within the active view can save a change.

### Optional world save resets

Use the **Save reset** switch in a world’s details only after its worker and PV queue grants are ready.
In a DM, open the worlds panel → **Details** → **Reset my save**. Owners choose **List worlds** first.
Players can also ask Natara or choose **Reset world save** in the account panel.
PV lists eligible visited worlds. Natara asks for confirmation for one named world within 90 seconds.
Close the game everywhere first and wait five minutes after submission. Submission does not guarantee completion.
Only PV publishes reset jobs. Chat needs no direct reset grant or world ID.

### Discord server subscriptions

World broadcasts use the registered name in the channel's selected
language. Private notices use the English PV catalog, which falls back
to the world's first supported language. IDs continue to select subscriptions.
Names refresh after a minute. During a catalog outage, delivery uses a
previously known name or a numbered label if no name was available.

Guild broadcasts use a separate `broadcast` queue. They default to off.
Use the updated Queue workflow configuration, the existing PV bridge and
`NATARA_QUEUE_ORIGIN`, `NATARA_QUEUE_CA`, `NATARA_QUEUE_CERT` and
`NATARA_QUEUE_KEY` from above. Grant Chat publish and consume rights on
`broadcast`. Set `NATARA_BROADCASTS_ENABLED=1` and start combined mode for
chat requests and delivery. This switch works independently of personal DMs.
The service reports `guild_broadcast_queue` separately. Listener-only mode
handles conversations without polling. Worker-only mode only delivers.

Discord members with **Manage Server** can ask Natara in the
destination text channel. Natara needs View Channel and Send Messages there.

| Example request | Result |
| --- | --- |
| Subscribe this channel to platform announcements | Receive developer announcements across the platform |
| Subscribe here to platform maintenance in Japanese | Receive platform maintenance notices separately from platform news |
| Subscribe here to world 4 announcements | Receive announcements for world 4 |
| Subscribe here to world 4 maintenance in Japanese | Receive Japanese maintenance notices for world 4 |
| Unsubscribe from platform announcements | Remove the chosen topic with the same optional world filter |
| List our subscriptions | Privately list this guild's subscriptions with optional page number |
| Test channel subscriptions | Post a labeled local test in a subscribed channel without using Queue |
| Clear subscriptions here | Remove all subscriptions in this channel only |

Omit world for all-world announcements, maintenance, deals and events, or guild battles.
World-specific subscriptions take precedence over overlapping all-world
subscriptions. Maintenance templates support en, ko, ja, zh-CN and zh-TW.
Fixed event templates are English. Developer text stays in its original
language. Guild subscriptions are independent of player preferences.

Mention Natara in a channel to ask what it receives. A manager can also ask
her to subscribe or unsubscribe there. Natara previews the exact change.
Only the requester can confirm it within two minutes, with a fresh permission
check. The model cannot select a different channel or publish an announcement.

#### Platform maintenance

Roll out Platform-V with its catalog flag, then Service Health. Verify a fresh `catalog.platform_maintenance` boolean in the public report. Load the updated Queue broadcast contract before starting the Chat listener and worker. Existing subscriptions remain unchanged.

The listener reuses its health report poll. Fresh unavailability of either PV or Transport, or the explicit planned maintenance flag, opens a single incident. A stale or missing signal cannot establish recovery. Require five minutes of fresh operational reports from both services with the flag off. A gap over 150 seconds restarts the recovery timer. A repeated report cannot advance it. Chat retains incident state and a pending publication key in its operations database. Automatic posts expire after five minutes in Queue. World maintenance remains a separate PV workflow.

#### Publishing announcements

In a one-to-one DM ask Natara to preview “Welcome to Blustone!” for publication with a 60-minute expiry.
For world news specify one world ID. For platform maintenance ask for a platform maintenance notice without a world. Publishing a notice leaves service state unchanged.
For a world event ask for the guild registration announcement on world 4 with a 30-minute expiry.
The public choices cover hot deals, time-limited events and the four guild
battle phases. These require explicit publication. No player's DM triggers
a public post. Ask for the platform panel to manage settings.

A world owner can DM Natara “Publish a world announcement on Test saying the event is open.” World announcements reach subscribers to that world and subscribers to all worlds. Platform owners and configured developers may announce across the platform or for any world. Manual platform maintenance notices and fixed event posts remain developer-only. Natara checks the requester’s access before previewing and again on confirmation. Only the requester can confirm.
Review the text carefully. It is public and must never contain private data.
Mentions and link previews are suppressed. Confirm within three minutes or
let the preview expire. Expiry starts at enqueue, defaults to 60 minutes and
can be set to 1–1440 minutes. If confirmation is uncertain, retry the same
button to preserve the idempotency key. Creating a new preview creates a new
submission. Expiry stops future delivery and does not remove Discord posts.

Subscriptions and per-channel job receipts live in the operations SQLite
database. Only subscriptions existing when a job became eligible are targeted.
Unsubscribing before delivery prevents pending sends. Discord refusals skip
the channel. Temporary errors retry, skipping channels with receipts.
A crash between Discord accepting a message and SQLite recording it can
duplicate a post. The broadcasts worker does not store message bodies locally.

### Erasure coverage and review

Natara removes attributed player prompts, generated transcript rows whose
context included that player, feedback records, operation receipts, and tracked
bot-authored account exports through the request cutoff. Affected live scene
and review contexts are invalidated. Unrelated player prompts and independently
attributed post-cutoff data stay in place. The worker can delete a tracked export
message it authored. It never sends an erasure notice to Discord.

Future feedback records store the Discord ID privately for deletion and use the
source message's time. The ID is excluded from review prompts and replies.
Legacy display-name-only feedback, unattributed logs or export trackers,
ambiguous newer legacy derivatives, free-form remembered facts, and potentially
relevant operator-managed personal configuration can block completion for
private manual review. Review them under authorized access and resume only after
resolving the scope. The consumer never matches records by display name.

For authorized evidence preservation, pause the worker and have an operator add
the subject key to the `evidence_holds` table in the private state database
`chat-erasure.sqlite3`. Use the `chat_erasure.subject_key` function to compute
the key locally. Do not share the identity or evidence in logs or Discord.
The worker leaves held data in place and reports `blocked / retained_evidence`.
Remove a hold only after an authorized review, then resume the PV delivery.

The private journal keeps opaque delivery IDs, pseudonymous subject keys,
cutoffs, outcomes, and timestamps. It does not store raw Discord IDs, lease
tokens, or feedback. Completed receipts and their cutoff barriers are eligible
for cleanup after 366 days. Unresolved receipts remain until work is resolved.
Notification receipts keep opaque delivery IDs and outcomes briefly to avoid
resending after an uncertain acknowledgement.

Existing backups, Discord-held copies, provider-held copies, and external
operational logs are outside this local deletion. Restore reconciliation and an
off-VM deletion journal are separate work. Keep the runtime state and queue
receipts together during a migration. The queue does not establish that erased
records will stay erased after a restore of older state.

## Save lore from Discord

Enter administrator usernames in `administrator_handles` in the private config. The service checks the author's Discord username. Update the list when an administrator changes their handle.

Start the message with a real Discord bot mention, followed by one explicit command:

- `@Lantern !remember character The east gate closes at sundown.` gives that fact to Lantern only.
- `@Lantern !remember common The east gate closes at sundown.` gives the fact to all story characters served by this installation, across all connected servers.

Commands work in guild channels and threads the tagged bot can access and post in. Saved facts take effect on the next reply and persist in the local `remembered-facts.sqlite3` database across restarts and profile rebuilds. Character facts count toward the per-character knowledge limit. Common facts are outside that limit. Back up the database alongside the private configuration to carry the facts to a new installation.

Configure `character_knowledge_limits` in the private settings. The defaults are `limit: 20`, `max_roles: 3`, and `max_goals: 2`. The caps apply per hunter across baseline and scene-relevant facts, including facts saved just for that hunter.

## Combined account export

Enable NATARA_EXPORT_ENABLED=1 in worker or combined mode. Use the Chat
queue certificate with export-chat consumption and the updated natara-client
bridge with a PV service-message subscription for Chat and exports enabled.
The worker returns only attributed feedback text and the player's own saved
prompts. Other speakers, model context, internal classifications and
unattributed records are excluded. Signed downloads go to the requesting
player through the existing private workflow. Check the signed completeness
flag for omissions. Polling allows for a ten-minute PV collection window.
If Chat restarts during delivery, the player may need to request a new copy.

## Declare world account capabilities

In a private conversation, open the worlds panel, choose List worlds and open a
world's details. Account export and Account deletion are independent
toggles for that world's owner and PV owners. They declare installed worker
support for new requests. Configure PV subscriptions, certificates and queue
permissions separately before switching them on. The underlying register
and edit actions accept supports_export and supports_deletion booleans.
Ownership transfers preserve both settings. The new owner must accept
the operator agreement.
