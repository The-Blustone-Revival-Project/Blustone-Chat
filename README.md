# Blustone Chat

Blustone Chat runs English-language ensemble scenes in Discord. Natara listens for players, and each hunter posts through their own Discord account. See the [Discord production setup](discord-setup.md) for configuration, startup, and logging. [Execution modes](discord-setup.md#execution-modes) cover the default combined process, listener-only operation and standalone Natara workers.

The Blustone deployment requires access to the private `blustone-chat-assets` repository and generated character profiles. The private checkout holds the exact generated profiles, build checkpoints, runtime catalogs, artwork and recovered sources. Check it out alongside this repository or set `BLUSTONE_CONTENT_DIR` to its location. The dialogue corpus uses Git LFS. In that checkout, `source-material` holds the dialogue exports, five dialogue JET packs, lore, and the `INGAME_TALK.db` and `CHAR_STR.db` exports. Build inputs live in the private `definitions/` directory. Paths in `definitions/characters.json` are relative to the content checkout. At runtime the bot reads the compiled roster from the mounted shared catalog.

Model-facing text uses YAML. Images travel as image inputs, and ensemble replies use the Responses API's structured response format.

## License

Copyright © 2026 Nick Stinger.

Blustone Chat software is licensed under the [GNU General Public License, version 3 only](LICENSE) (`GPL-3.0-only`). This license applies to the software in this repository. The separate private assets and source material are outside its scope.

Blustone Chat is an independent fan project. It references character names, titles, and lore from Blustone. Rights in the original game material remain with their respective holders.

## Verify a public checkout

With Python 3.13 and Docker Compose, run the unit tests and the Docker smoke test:

```sh
python -m pip install -r requirements.txt
python -m unittest
python tests/smoke_docker.py
```

The smoke test creates synthetic fixtures, builds the Linux image, and checks configuration and state persistence in containers with networking disabled. It needs no private checkout or API credentials. Docker needs network access during the image build to fetch the base image and dependencies.

## Restore an existing build

1. Check out matching revisions of Chat and the private assets repository. The default layout is sibling directories named `blustone-chat` and `blustone-chat-assets`. For a different location, set `BLUSTONE_CONTENT_DIR` to the assets checkout. Use Git LFS in the assets repository to fetch the corpus for offline verification or rebuilding.
2. Restore the private operator configuration separately. Keep credentials, player data and Discord logs out of both checkouts. Install the dependencies from `requirements.txt` in the Chat environment.
3. Run `py build_relationships.py --verify` and `py build_exchange_index.py --verify` with the recovered corpus. With configuration in place, run `py discord_service.py --check` and repeat with `--full-voice` if enabled. These checks do not call the model. For Compose, use `docker compose run --rm bot --check` after building the image.
4. Use the restored profiles directly. The two read-only mounts contain `profile-build/characters/` and `catalogs/` from the private repository. Only those subdirectories are needed at runtime. The rest of the build tree stays off the service host.

## Build the full roster profiles

[View the ensemble build and live Discord scene diagram](docs/ensemble-build.svg)

```powershell
py build_profiles.py
py build_speech_directions.py
py build_comedy_directions.py
py build_ensemble_cast.py
py build_relationships.py --generate
py build_relationships.py --verify
py build_exchange_index.py
py build_exchange_index.py --verify
```

Run these commands only for an intentional rebuild. Use a separate assets worktree for experiments. The optional `build_profiles.py --local-only` indexes speech and scenes but replaces semantic profiles with an incomplete build. The full profile build uses GPT-6.2 Sol with `NARRATIVE_API_KEY` to propose source-linked facts, roles, goals, relationships, and beliefs. It reviews English scene data with localized rows filling missing entries. Scene links travel with the input so alternate paths can be distinguished.

All generated paths below are relative to the **private assets checkout**. Profiles and checkpoints live in `profile-build/`. The shared hunter catalog, ensemble cast and relationship directions live in `catalogs/`. Review the private Git diff before committing a new build. Each character gets a `knowledge.json` with their scene index and proposed facts, along with their language-specific `*.voice.json` files. The report lists any failed batch and characters without story scenes. Repeat the same command to reuse completed checkpoints and retry failures. Generated knowledge is mechanically checked for valid citations and direct character involvement. The Discord service uses these profiles for live validation, selecting baseline context and scene-relevant facts from the current speaker's knowledge.

Reviewed gender, species, tribe, and upbringing are tracked in `definitions/character-identities.json`. Evidence references point to English dialogue by resource, scene, and entry ID. Run `py build_profiles.py --identity-only` to update existing profiles without API calls. The live prompt receives the current speaker's identity fields. Source references stay in the local profiles.

The full catalog’s gender and species labels were imported from the edited hunter catalog CSV.

Game cards for the same hunter share their knowledge at runtime. Each card keeps its own voice profile, title, and official portrait. The model can use a base portrait directly. For alternate outfits and joint portraits, `find_portraits` returns markers and descriptions for up to four requested hunters and their linked cards. The model can supply outfit keywords to rank results. The full outfit catalog stays out of the scene prompt. When it chooses a portrait, the service can supply the CDN image before posting so the hunters can comment on visible details.

### Natara

Set `status_page_url` in the Discord configuration to change the page linked in Natara's status report. The default is `https://status.vshower.com/`. The public health feed is configured separately in the service.

**How to link Discord** explains how to link a guest save through My Info in the game. Natara fetches the **Privacy Policy** and **Terms of Service** links from Platform-V when you select them in the DM-only `/account` menu. You can also ask for either policy in chat, in servers or DMs.

Natara is an out-of-game customer service bot. Ask her about service health or which hunters are making appearances. The `/status` command works in Discord servers and DMs, including when the model is unavailable.

With a configured Platform-V connection, Natara registers these commands for one-to-one DMs:

- `/account` for the caller's own account, account-site link, nickname, photo, sign-out, export, deletion and notification preferences.
- `/servers` for listing, registering and updating game worlds, including maintenance, ownership and promotions.
- Current world owners can review and accept the operator agreement from their world details under `/servers`, or ask Natara to open the same confirmation in a DM. The owner confirms the edition for that world using **Accept operator agreement**.
- `/platform` for roles, settings and player freezes.

Each command opens a button menu. Actions that need a target or values open a form. Advanced settings accept a JSON object matching the Platform-V API. Sign-out, export, deletion and sensitive administrative changes require confirmation. Platform-V checks permissions using the caller’s Discord user ID.

Open `/account` in a DM, then **Notifications → Game worlds and global mute**. Changes save immediately. Choose defaults or a visited world. World mute covers gameplay and maintenance. Global mute silences all personal notifications, including account notices. Public guild posts are independent. Discord error 50007 (DM unavailable, including privacy restrictions) triggers global mute on the linked PV account. Once DMs work again, turn off global mute here to resume. Deploy the matching PV notification API before enabling this Chat revision. After a player confirms an export request, Natara delivers the verifiable export directly when it completes. A nickname change from the account menu applies immediately after validation.

In a one-to-one DM, players can also ask Natara to perform one account, world or platform action per message. Try “Show my profile” or “Turn on entry notices.” Natara sends results and confirmation buttons directly to Discord. Each change requested through chat requires the requester to confirm it. A chat nickname rejected by the word filter can receive a model review before confirmation. Reserved, invalid and taken names remain subject to Platform-V validation.

Players can open `/servers` in a DM and choose **Details** → **Reset my save** on worlds offering resets. Natara checks eligibility and requests confirmation for that world. Server administration and `/platform` require a Server Owner or PV Owner role. Server Owners can register worlds and manage the worlds they own. Listing administrators, changing roles, managing platform settings, freezing players, transferring worlds and changing the Crowded or New flags require a PV Owner. Natara rechecks administrative permissions before submitting chat changes.

PV signs and packages exports. Natara decodes the bridge's base64 envelope once and sends the unchanged ZIP in a DM. The current interaction's file limit determines whether it fits. For larger files or Discord upload size rejections, use the private request code in My Info on the matching linked account within 24 hours of requesting the export. Deploy the updated PV bridge with the bot. The contribution worker continues sending JSON.

Natara deletes Discord messages containing Blustone account exports or retrieval codes after 24 hours by default. Set `export_message_retention_hours` to a positive whole number in the private Discord config and restart the service to change the duration for new attachments. Each message keeps the expiration shown when it was sent. The deletion schedule survives restarts.

Set `NATARA_PV_BRIDGE`, `NATARA_PV_ORIGIN`, `NATARA_PV_CA`, `NATARA_PV_CERT` and `NATARA_PV_KEY` in the service environment. These are the Go bridge executable, the private HTTPS origin, and the CA, certificate and key file paths. The workstation deployment uses the loopback SSH tunnel with an origin of `https://localhost:28091`. Discord and Platform-V connectivity both gate readiness when this integration is configured.

Enable the Chat readiness listener with `--readyz-port 8765`. It binds to loopback by default. `GET /readyz` returns HTTP 200 once startup is complete, Natara is connected to Discord and the configured Platform-V connection is healthy. It returns HTTP 503 if any required check fails. With no Platform-V integration configured, that check reports `not_configured`. The advisory `ai` field reports `available`, `unavailable`, or `unknown` based on recent model traffic or a known quota outage. Model observations expire after five minutes. AI availability never changes the HTTP status.

The optional [Chat observability overlay](analytics/README.md) forwards structured service metrics through Alloy to an existing Loki instance. The included Grafana dashboard uses the external Loki data source.

The profile build extracts English character titles from the `001|TITLE` through `499|TITLE` records in the local `CHAR_STR.db/live.jsonl` export and refreshes the `hunters` list in the private `catalogs/common-knowledge.shared.json`. Each hunter has an ID, name, title, official portrait filename, gender from `definitions/character-identities.json`, and element from `definitions/hunter-elements.json`. Edit the `facts` list to maintain shared game lore. Run `py build_profiles.py --runtime-data-only` to refresh the catalog without rebuilding character profiles or making API calls.

The element assignments are based on the [Blustone DataDump revival catalog](https://github.com/The-Blustone-Revival-Project/Blustone-DataDump/blob/97a3865c8c522064cbc87ac91d9d454ce0b6952c/findings/balance/hunter-catalogue.json) and reviewed historical evidence. Game screenshots confirm Fire for C085 and Ice for C087 and C095. A [2021 community roster](https://discord.com/channels/316891824587407360/316891824587407360/831007215950364723) lists C088 Florist Harley as Lightning and base Harley as Ice.

The build reads combat classes from `definitions/hunter-combat-classes.json`. All 98 classes were checked against original game data. The Blustone-Server recovery exports under `resources/reference/recovered-data/leveldb-tables/` contain `skill-tag.tsv` and `tag-ref.tsv`. Join the hunter number to `skill_id` and the card's `JOB_*` tag to `tag` to find the shipped class in `TITLE`. This verifies 97 hunters, including C085, whose `JOB_SUP` tag gives Support. C051 Beckhen has no job tag, but the shipped `051|SUMMARY` record in `CHAR_STR.db/live.jsonl` identifies him as Offense. All 63 roster entries in the archived 2019 Japanese publisher profiles also agree, including C051.

The Discord service reads shared lore and titles from the built file. This material sits outside the per-character knowledge cap. Keep Discord usernames and player-specific lore in the optional, Git-ignored `common-knowledge.json` under `discord_users`. That lore applies only when the corresponding player is in the scene.

Configure Natara's development team under `developers` in the private Discord config, keyed by Discord user ID. Each entry can include `administrator: true` to allow `!remember` and a `lore` string for hunter scenes involving that developer. Natara resolves display names from Discord. The legacy `developer_discord_ids` list still works for display and tone, and `administrator_handles` can still authorize other accounts.

The speech-direction build selects up to 24 speech examples per character and language, sampling different sources, emotions, and deliveries. It writes individualized guidance to `speech-directions.json` in each character folder and reports coverage in `speech-report.json`. The underlying language profile and full speech export remain available as evidence.

For the experimental English voices, run `py build_speech_directions.py --full-dialogue` to analyze each hunter's complete attributed English speech and write `full-speech-directions.json`. Repeat `--character C001` with whichever hunter IDs you want to build in a smaller run. Start the service with `--full-voice` to use the resulting guidance during live chat.

`definitions/curated-character-knowledge.json` holds reviewed dialogue and lore facts with citations. The profile build validates their references. Keep reviewed facts from lore outside the dialogue corpus when reviewing overlaps.

For characters with no attributed story dialogue, `definitions/profile-seeds.json` records the small amount of knowledge supported directly by battle and victory lines. Revisit these seeds when new attributed scenes become available.

The comedy build drafts English guidance for characters outside the live trio using linked dialogue exchanges. It keeps alternate branches visible, checks citations against the character's own sampled exchanges, and flags thin evidence. Drafts and the confidence report are written to `profile-build/comedy` for review before enabling them in Discord.

### Rebuilding ensemble relationships

Run `py build_ensemble_cast.py` after generating character knowledge with `build_profiles.py`. The compiler reads the recovered English dialogue corpus, roster and per-character knowledge. It runs offline. It also uses local `build_comedy_directions.py` outputs when available. Check the coverage summary and review `catalogs/ensemble-cast.json` before committing it. Missing drafts omit their guidance on rebuild.

A relationship needs a note naming a hunter and a cited line by the owner directly linked to that hunter's speech. The compiler ignores connector links. Indexing is directional, so Lantern's memory of Nene tells us nothing about what Nene knows. This verifies attribution and proximity. The interpretations in the notes still need editorial judgment. Rebuild from semantic knowledge profiles, since a local-only speech index lacks those extracted notes.

The runtime keeps curated background and saved memories available. It selects up to three automatically extracted facts per speaker within the configured knowledge limit. It uses the latest player topic, ignoring cast names, earlier callbacks and bot dialogue. Brief follow-ups such as “tell me more” can use the preceding player topic. A player naming a hunter can also bring up an established bond, even when that hunter is offstage. Up to two named connections get priority within the existing limits. Each speaker draws on their own linked facts or directional relationship summary. Mentions never add a speaker. Other incidents still require a topic match. Alternate cards can use their base identity's notes. The original trio uses hand-written comic direction. Other cards can use drafts marked supported with attributed speech in at least two scenes. Selected facts omit evidence IDs. Short historical exchanges are selected separately as described below.

### Synthesizing acting notes for pairs

`build_relationships.py` works directly from the recovered English story corpus. It groups linked speech by base character pair, retaining outgoing links so forks stay distinct. Each pair needs exchanges in at least two scenes. It does not require the earlier knowledge build. The two systems complement each other. A hunter can remember a particular incident through the knowledge index and have a continuing way of responding to their partner through these acting notes.

Run from the repository root with the source checkout available.

```powershell
py build_relationships.py
py build_relationships.py --verify
py build_relationships.py --pair C001 C003 --generate
```

The relationship builder weighs consequential actions and explicit intent alongside everyday conversation. During review, compare the two speakers independently. Check that a tactical alliance hasn't become affection, a repeated threat hasn't become friendly teasing, and a single argument hasn't become a permanent feud. Try both light and serious scenes. The live ensemble receives the current cast's short directions. The model never receives source references.

The first command reports coverage offline. The second checks the references in `catalogs/relationship-directions.json`. Verification checks speaker attribution, pair membership and distinct scenes. Review the actual interpretation and tone yourself before publishing. The generator supplies the reviewed catalog names and pronouns alongside the dialogue. The model can omit either perspective when the dialogue is ambiguous. An empty result for both hunters leaves that pair out of the table.

Only `--generate` sends dialogue to the model using `NARRATIVE_API_KEY`. Repeat `--pair` to restrict the build. Without a pair filter, generation replaces the complete table, including hand-edited notes. Each uncached pair uses a single request for both perspectives, with up to two additional attempts for invalid responses or transient service errors. Change `--workers` to limit concurrency. Validated checkpoints under `profile-build/relationship-checkpoints` let a failed build resume without paying again for completed requests. Review the Git diff for replaced or removed directions. Generation leaves the published file intact on failure.

The bot loads the packaged table at startup. Each active hunter gets only the relevant private acting notes, keyed by the other hunter's active card ID. Unsupported directions are omitted. No source dialogue or references enter the scene prompt, and no relationship-generation request occurs in Discord.

### Account deletion and recovery

Use **Delete account** in a private `/account` menu. PV freezes access immediately and returns the absolute deadline. **Cancel deletion** requires a separate confirmation by the linked Discord user. PV owns the grace period and checks it again when processing cancellation. The safety DM respects global mute and uses the queue’s existing `resume_at` field as the deadline. Guests use their private My Info cancellation code on the support page. Never ask for a code in Discord.

## PV support

PV assigns the independent `pv_support` duty with `PV_SUPPORT_DISCORD_IDS`. Natara delivers a private reference-only DM after PV authorization. The alert confirms queueing only. Chat has no access to the submitted email address or message.

### Original dialogue examples

After changing the corpus, roster or relationship coverage, run `py build_exchange_index.py` followed by `py build_exchange_index.py --verify`. This offline step needs no API key. Keep `catalogs/ensemble-exchanges.json` in the private assets repository. It contains original English dialogue. Stage it together with the corresponding relationship directions.

The ensemble looks for English topic words in the latest player message. A match requires both speakers in the current cast and relationship notes in both directions. Direct links preserve reply order. Alternative branches from one scene cannot appear together. Ambiguous variants, common terms and lines already cited by selected knowledge are skipped. Up to two exchanges (500 characters of dialogue combined) appear as historical examples outside the shared prefix. Only the original pair's timing and delivery should influence the performance. Character knowledge and player memories keep their existing selection rules. There is no extra model call. Matching is lexical and cannot reliably detect spoilers or retrieve translated paraphrases.
