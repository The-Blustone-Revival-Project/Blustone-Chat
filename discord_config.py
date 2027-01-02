"""Read private Discord service configuration and project character data."""
from collections import Counter
from dataclasses import dataclass, field
import json
from pathlib import Path
import re

from content_paths import CATALOG_ROOT, CHARACTER_ROOT
from ai_profiles import AIProfiles, read_profiles
from model_client import read_json
from fan_art import DEFAULT_FAN_ART_LIMIT, DEFAULT_VIEWED_FAN_ART_LIMIT, validate_fan_art_limit
from exchange_examples import STOP
from hunter_variants import identity_cards, lyla_knowledge
from portraits import normalize_portrait_cdn
from scene_service import CUSTOMER_SERVICE, DEFAULT_MAX_HUNTER_BOTS, DEFAULT_MAX_PRIOR_SCENE_SEGMENTS, IDLE_SECONDS, TTL_SECONDS
from scene_logging import scene_log_retention
from service_health import STATUS_PAGE, valid_page_url

FACT_PRIORITY = {"common_knowledge": 1, "role": 2, "goal": 3}
DEFAULT_KNOWLEDGE_LIMITS = {"limit": 20, "max_roles": 3, "max_goals": 2}
DEFAULT_SCENE_TIMEOUT_MINUTES = IDLE_SECONDS // 60
DEFAULT_SCENE_TTL_MINUTES = TTL_SECONDS // 60


def knowledge_limits(value):
    if (not isinstance(value, dict) or not value.keys() <= DEFAULT_KNOWLEDGE_LIMITS.keys()
            or any(type(count) is not int or count < 0 for count in value.values())):
        raise ValueError("character_knowledge_limits accepts nonnegative integers for limit, max_roles, and max_goals.")
    return {**DEFAULT_KNOWLEDGE_LIMITS, **value}


def roster_names():
    # The build manifest contains source paths. Only the compiled catalog is mounted.
    catalog = read_json(CATALOG_ROOT / "common-knowledge.shared.json")
    return {row["id"]: row["name"] for row in catalog["hunters"]}


def load_common_knowledge(shared_path, private_path):
    shared = read_json(shared_path)
    if not isinstance(shared, dict) or set(shared) != {"facts", "hunters"}:
        raise ValueError("Shared common knowledge needs facts and a built hunters list.")
    hunters = shared["hunters"]
    ids = set()
    if not isinstance(hunters, list) or not hunters:
        raise ValueError("Shared common knowledge needs a nonempty hunters list.")
    required = {"id", "name", "title", "portrait", "gender", "element", "combat_class"}
    allowed = required | {"element_status"}
    for hunter in hunters:
        if (not isinstance(hunter, dict) or not required <= hunter.keys() <= allowed
                or not all(isinstance(value, str) and value.strip() for value in hunter.values())
                or not re.fullmatch(r"C[0-9]{3}", hunter["id"]) or hunter["id"] in ids
                or hunter["portrait"] != f"{hunter['id']}.png" or hunter["gender"] not in ("M", "F")
                or hunter["element"] not in ("Fire", "Ice", "Lightning")
                or hunter.get("element_status") not in (None, "episode_only", "estimated")
                or hunter["combat_class"] not in ("Offense", "Defense", "Bomber", "Support")):
            raise ValueError("Invalid hunter entry in shared common knowledge.")
        ids.add(hunter["id"])
    private = read_json(private_path) if private_path.is_file() else {"discord_users": {}}
    if (not isinstance(private, dict) or "discord_users" not in private
            or not set(private) <= {"facts", "discord_users"}
            or not isinstance(private["discord_users"], dict)):
        raise ValueError("Private common knowledge needs a discord_users object.")
    shared_facts, local_facts = shared["facts"], private.get("facts", [])
    for facts in (shared_facts, local_facts):
        if not isinstance(facts, list) or not all(isinstance(fact, str) and fact.strip() for fact in facts):
            raise ValueError("Common knowledge facts must be a list of nonempty strings.")
    users = {}
    for username, fact in private["discord_users"].items():
        if not isinstance(fact, str) or not fact.strip():
            raise ValueError("Each Discord user needs a lore statement.")
        users[username.casefold()] = fact
    return {"facts": tuple(dict.fromkeys(shared_facts + local_facts)),
            "hunters": hunters}, users


@dataclass(frozen=True)
class Config:
    llm_token: str = field(repr=False)
    tokens: dict = field(repr=False)
    names: dict
    administrators: frozenset = field(default_factory=frozenset)
    portrait_cdn_base_url: str = ""
    fan_art_cdn_base_url: str = ""
    fan_art_max_records: int = DEFAULT_FAN_ART_LIMIT
    fan_art_max_viewed_records: int = DEFAULT_VIEWED_FAN_ART_LIMIT
    scene_log_retention_days: dict = field(default_factory=lambda: scene_log_retention({}))
    max_hunter_bots: int = DEFAULT_MAX_HUNTER_BOTS
    knowledge_limits: dict = field(default_factory=lambda: knowledge_limits({}))
    max_prior_scene_segments: int = DEFAULT_MAX_PRIOR_SCENE_SEGMENTS
    scene_timeout_minutes: int = DEFAULT_SCENE_TIMEOUT_MINUTES
    development_discord_invite_url: str = ""
    developer_discord_ids: tuple[str, ...] = ()
    developers: dict = field(default_factory=dict, repr=False)
    export_message_retention_hours: int = 24
    scene_ttl_minutes: int = DEFAULT_SCENE_TTL_MINUTES
    status_page_url: str = STATUS_PAGE
    supply_reasoning_effort: str = "low"
    ai_profiles: AIProfiles = AIProfiles()


def read_config(path, *, worker_only=False):
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"Invalid service JSON at line {exc.lineno}, column {exc.colno}.") from None
    required = {"discord_tokens"} if worker_only else {"openai_api_key", "discord_tokens"}
    optional = {"administrator_handles", "portrait_cdn_base_url", "fan_art_cdn_base_url",
                "fan_art_max_records", "fan_art_max_viewed_records", "scene_log_retention_days",
                "max_hunter_bots", "character_knowledge_limits", "max_prior_scene_segments", "scene_timeout_minutes",
                "development_discord_invite_url", "developer_discord_ids", "developers",
                "export_message_retention_hours", "scene_ttl_minutes", "status_page_url", "supply_reasoning_effort", "ai_profiles"}
    if worker_only:
        optional.add("openai_api_key")
    if not isinstance(raw, dict) or not required <= set(raw) <= required | optional:
        if worker_only:
            raise ValueError("Worker configuration requires discord_tokens and recognized service settings.")
        raise ValueError("The file needs openai_api_key and discord_tokens. Guilds and channels are discovered from Discord.")
    names = roster_names()
    names[CUSTOMER_SERVICE] = "Natara"
    key, tokens = raw.get("openai_api_key", ""), raw["discord_tokens"]
    if not isinstance(key, str) or (not worker_only and not key.strip()):
        raise ValueError("Set openai_api_key in the service configuration.")
    if not isinstance(tokens, dict) or not tokens or not set(tokens) <= set(names):
        raise ValueError("Discord token keys must be roster IDs or customer-service.")
    if not all(isinstance(token, str) and token.strip() for token in tokens.values()):
        raise ValueError("Each configured Discord account needs a token.")
    tokens = {cid: value.strip() for cid, value in tokens.items()}
    if len(set(tokens.values())) != len(tokens):
        raise ValueError("Each Discord bot must have a separate token.")
    if CUSTOMER_SERVICE not in tokens:
        raise ValueError("Configure the customer-service token for Natara, the Discord message listener.")
    if worker_only:
        # Do not carry character or model credentials into the worker runtime.
        key, tokens = "", {CUSTOMER_SERVICE: tokens[CUSTOMER_SERVICE]}
    elif len(set(tokens) - {CUSTOMER_SERVICE}) < 2:
        raise ValueError("Configure at least two character bots.")
    administrators = raw.get("administrator_handles", [])
    if not isinstance(administrators, list) or not all(
            isinstance(handle, str) and re.fullmatch(r"[a-z0-9_.]{2,32}", handle.casefold())
            for handle in administrators):
        raise ValueError("administrator_handles must contain Discord usernames.")
    max_hunter_bots = raw.get("max_hunter_bots", DEFAULT_MAX_HUNTER_BOTS)
    if type(max_hunter_bots) is not int or max_hunter_bots < 1:
        raise ValueError("max_hunter_bots must be a positive integer.")
    max_prior_scene_segments = raw.get("max_prior_scene_segments", DEFAULT_MAX_PRIOR_SCENE_SEGMENTS)
    if type(max_prior_scene_segments) is not int or max_prior_scene_segments < 0:
        raise ValueError("max_prior_scene_segments must be a nonnegative integer.")
    scene_timeout_minutes = raw.get("scene_timeout_minutes", DEFAULT_SCENE_TIMEOUT_MINUTES)
    if type(scene_timeout_minutes) is not int or scene_timeout_minutes < 1:
        raise ValueError("scene_timeout_minutes must be a positive integer.")
    scene_ttl_minutes = raw.get("scene_ttl_minutes", DEFAULT_SCENE_TTL_MINUTES)
    if type(scene_ttl_minutes) is not int or scene_ttl_minutes < 1:
        raise ValueError("scene_ttl_minutes must be a positive integer.")
    invite = raw.get("development_discord_invite_url", "")
    if not isinstance(invite, str) or (invite and not re.fullmatch(
            r"https://(?:discord\.gg/|discord\.com/invite/)[A-Za-z0-9_-]+", invite)):
        raise ValueError("development_discord_invite_url must be an HTTPS Discord server invite or empty.")
    legacy_developers = raw.get("developer_discord_ids", [])
    developers = raw.get("developers", {})
    if not isinstance(developers, dict) or not isinstance(legacy_developers, list) or not all(
            isinstance(user_id, str) and re.fullmatch(r"[1-9][0-9]{16,19}", user_id)
            and int(user_id) < 2**64 for user_id in (*developers, *legacy_developers)):
        raise ValueError("Developer entries must use Discord user IDs as decimal strings.")
    for developer in developers.values():
        if (not isinstance(developer, dict) or not developer.keys() <= {"administrator", "lore"}
                or type(developer.get("administrator", False)) is not bool
                or ("lore" in developer and (not isinstance(developer["lore"], str) or not developer["lore"].strip()))):
            raise ValueError("Each developer entry may specify an administrator boolean and nonempty lore.")
    export_hours = raw.get("export_message_retention_hours", 24)
    if type(export_hours) is not int or export_hours < 1:
        raise ValueError("export_message_retention_hours must be a positive integer.")
    status_page_url = raw.get("status_page_url", STATUS_PAGE)
    if not valid_page_url(status_page_url):
        raise ValueError("status_page_url must be an HTTP or HTTPS page URL.")
    effort = raw.get("supply_reasoning_effort", "low")
    if effort not in ("low", "medium", "high"):
        raise ValueError("supply_reasoning_effort must be low, medium or high.")
    return Config(key.strip(), tokens, names, frozenset(handle.casefold() for handle in administrators),
                  normalize_portrait_cdn(raw.get("portrait_cdn_base_url", "")),
                  normalize_portrait_cdn(raw.get("fan_art_cdn_base_url", ""), "fan_art_cdn_base_url"),
                  validate_fan_art_limit(raw.get("fan_art_max_records", DEFAULT_FAN_ART_LIMIT)),
                  validate_fan_art_limit(raw.get("fan_art_max_viewed_records", DEFAULT_VIEWED_FAN_ART_LIMIT),
                                         "fan_art_max_viewed_records"),
                  scene_log_retention(raw.get("scene_log_retention_days", {})), max_hunter_bots,
                  knowledge_limits(raw.get("character_knowledge_limits", {})), max_prior_scene_segments,
                  scene_timeout_minutes, invite, tuple(dict.fromkeys((*developers, *legacy_developers))),
                  developers, export_hours, scene_ttl_minutes, status_page_url, effort,
                  read_profiles(raw.get("ai_profiles", {})))


def load_actors(config, *, full_voice=False):
    """Load actors belonging to the configured service accounts."""
    directions = read_json(CATALOG_ROOT / "ensemble-cast.json")
    exchanges = read_json(CATALOG_ROOT / "ensemble-exchanges.json")
    relationships = read_json(CATALOG_ROOT / "relationship-directions.json")
    requested = set(config.tokens) - {CUSTOMER_SERVICE}
    roster = {cid: name for cid, name in config.names.items() if cid != CUSTOMER_SERVICE}
    cast = {}
    speech_file = "full-speech-directions.json" if full_voice else "speech-directions.json"

    def read_knowledge(cid):
        record = read_json(CHARACTER_ROOT / cid / "knowledge.json")
        if record["id"] != cid:
            raise ValueError(f"Profile identity mismatch for {cid}.")
        return record

    for cid in sorted(requested):
        folder = CHARACTER_ROOT / cid
        try:
            profile = read_json(folder / "EN.voice.json")
            speech = read_json(folder / speech_file)["EN"]["direction"]
            knowledge = read_knowledge(cid)
            entries = list(knowledge["entries"])
            for linked in identity_cards(cid):
                if linked != cid:
                    entries.extend(read_knowledge(linked)["entries"])
            if cid == "C097":
                entries.extend(lyla_knowledge(read_knowledge("C047")["entries"]))
        except (OSError, KeyError, ValueError):
            raise ValueError(f"Build the English runtime profiles before enabling {cid} ({speech_file}).") from None
        if profile["roster_id"] != cid or knowledge["id"] != cid:
            raise ValueError(f"Profile identity mismatch for {cid}.")
        unique_entries = {}
        for entry in entries:
            key = " ".join(entry["fact"].casefold().split())
            unique_entries.setdefault(key, entry)
        direction = speech if full_voice else profile.get("character_direction")
        if cid == "C010":
            vincent_direction = (
                "Vincent regards the Captain with contempt. Let that show in his disdain and "
                "cutting remarks when it fits the exchange. When speaking directly to him, "
                "Vincent usually says 'you' and never addresses him as 'Captain'. When speaking "
                "to the crew, Vincent may say 'your captain' or mock the title as 'your little "
                "captain game' when it fits."
            )
            direction = " ".join(filter(None, (direction, vincent_direction)))
        # An alternate card shares its base identity's history. Keep each
        # relationship on the side of the speaker who actually knows it.
        cards = identity_cards(cid)
        partners = {}
        for card in cards:
            for peer, refs in directions.get(card, {}).get("partners", {}).items():
                partners.setdefault(peer, set()).update(refs)
        comedy = directions.get(cid, {}).get("direction") or directions.get(cards[0], {}).get("direction")
        cast[cid] = {"name": config.names[cid], "partners": partners,
                     "cast_names": roster,
                     "exchanges": exchanges.get(cards[0], {}),
                     "relationships": relationships.get(cards[0], {}), "profile": {
            "comedy": comedy,
            "character_direction": direction,
            "locale_direction": [] if full_voice else [speech],
        }, "knowledge": list(unique_entries.values()),
            "identity": knowledge.get("identity", {})}
    return cast


# Ordinary words in the roster need stronger evidence than a lowercase match.
AMBIGUOUS_NAMES = {"bear", "bright", "hide", "joy", "scar", "sunny", "therapy", "captain", "lantern"}
BOND = re.compile(r"\b(mother|father|daughter|son|sister|brother|parent|sibling|family|"
                  r"rival|enemy|partner|friend|mentor|apprentice|lover|crush)\b", re.I)


def named_connections(actor, topic, peers):
    """Return the speaker's connections in mention order, never adding cast members."""
    present = {identity_cards(cid)[0] for cid in peers}
    known = set(actor.get("partners", {})) | set(actor.get("relationships", {}))
    found = []
    for cid, name in actor.get("cast_names", {}).items():
        base = identity_cards(cid)[0]
        if base not in known or not name:
            continue
        flags = 0 if name.casefold() in AMBIGUOUS_NAMES else re.I
        match = re.search(r"(?<!\w)" + re.escape(name) + r"(?!\w)", topic, flags)
        if match:
            found.append((match.start(), -len(name), base))
    ordered = dict.fromkeys(base for _, _, base in sorted(found))
    return [(base, base in present) for base in ordered][:2]


def relevant_knowledge(actor, transcript, limit=DEFAULT_KNOWLEDGE_LIMITS["limit"], *, remembered=(), peers=(),
                       max_roles=DEFAULT_KNOWLEDGE_LIMITS["max_roles"],
                       max_goals=DEFAULT_KNOWLEDGE_LIMITS["max_goals"]):
    """Select character-local facts without sending the whole archive."""
    entries = list(actor["knowledge"])
    def words(text):
        return set(re.findall(r"\w{4,}", text.casefold()))

    # An actor's name or a bot's own previous line shouldn't resurrect an episode.
    # Resolve brief follow-ups against the previous player topic only.
    players = [row["text"] for row in transcript[-8:] if not row.get("earlier")
               and (row.get("addressed") or "speaker" not in row)]
    topic = players[-1] if players else ""
    if len(players) > 1 and re.fullmatch(
            r"\s*(?:why|how so|what happened next|then what|go on|tell me more|and then)[?!. ]*",
            topic, re.I):
        topic = players[-2]
    recent = words(topic) - STOP - {
        "captain", "hunter", "hunters", "player", "team", "today", "happened",
        "morning", "everyone", "remember", "last", "first", "five", "minutes", "plan",
        "which", "with", "them", "from", "into", "have", "does", "your", "that", "turn",
        "down", "back", "said", "they", "than", "when", "were", "here", "there", "some",
    }
    recent -= words(actor.get("name", ""))
    for peer in peers:
        recent -= words(actor.get("cast_names", {}).get(peer, ""))

    # A name can be enough to recall a bond. Keep the absent hunter out of
    # the speaking cast and never import their private facts or acting cues.
    connections = []
    for peer, present in named_connections(actor, topic, peers):
        name = actor["cast_names"].get(peer, "")
        recent -= words(name)
        refs = actor.get("partners", {}).get(peer, ())
        linked = [i for i, entry in enumerate(entries) if entry["kind"] == "relationship"
                  and entry.get("source") in refs]
        bonds = [i for i in linked if BOND.search(entries[i]["fact"])]
        dynamic = actor.get("relationships", {}).get(peer, {}).get("dynamic")
        if bonds:
            connections.append(min(bonds, key=lambda i: len(entries[i]["fact"])))
        elif not present and dynamic:
            connections.append(len(entries))
            entries.append({"kind": "relationship", "fact": dynamic, "origin": "automated-review"})
        elif not present and linked:
            connections.append(min(linked, key=lambda i: len(entries[i]["fact"])))

    terms = [words(entry["fact"]) & recent for entry in entries]
    frequency = Counter(word for matches in terms for word in matches)
    # One incidental overlap ("fight" in "snowball fight") does not justify
    # importing a story. For short topics allow a single distinctive keyword.
    short_or_recall = len(topic.split()) <= 5 or re.search(
        r"\b(?:remember|recall|about|happened|who is|what is|history|story)\b", topic, re.I)
    best_overlap = max(map(len, terms), default=0)
    for i, matches in enumerate(terms):
        if entries[i].get("origin") not in ("automated-review", "curated-lore"):
            continue
        if len(matches) < best_overlap:
            matches.clear()
        if len(matches) == 1:
            word = next(iter(matches))
            if len(recent) > 1 or not short_or_recall or frequency[word] > max(5, len(entries) // 20):
                matches.clear()

    def relevance(i):
        return (len(terms[i]), sum(1 / frequency[word] for word in terms[i]),
                entries[i].get("origin") == "curated-lore", -rank(i))

    kind_limits = {"role": max_roles, "goal": max_goals}
    selected_counts = Counter()

    def rank(index):
        return FACT_PRIORITY.get(entries[index]["kind"], 4)

    def select(indexes, count):
        chosen = []
        for index in indexes:
            if len(chosen) >= count:
                break
            kind = entries[index]["kind"]
            if kind in kind_limits and selected_counts[kind] >= kind_limits[kind]:
                continue
            if entries[index].get("origin") == "automated-review":
                if selected_counts["episodes"] >= 3:
                    continue
                selected_counts["episodes"] += 1
            chosen.append(index)
            selected_counts[kind] += 1
        return chosen

    background = [i for i, entry in enumerate(entries) if entry["kind"] in FACT_PRIORITY
                  and entry.get("origin") != "automated-review"]
    background.sort(key=lambda i: (rank(i), entries[i].get("origin") != "curated-lore", i))
    selected = select(background, min(6, limit // 2))
    # Explicitly named bonds take priority within the same fact and episode limits.
    selected.extend(select(dict.fromkeys(connections), min(2, limit - len(selected))))
    # Spend spare relationship slots on topical incidents with scene partners.
    for peer in dict.fromkeys(identity_cards(other)[0] for other in peers):
        if len(selected) >= limit or selected_counts["relationship"] >= 2:
            break
        refs = actor.get("partners", {}).get(peer, ())
        candidates = [i for i, entry in enumerate(entries) if entry["kind"] == "relationship"
                      and entry.get("source") in refs and i not in selected]
        # Directional acting notes already cover the ongoing relationship.
        # Require a topic match for specific incidents, even with that peer present.
        candidates = [i for i in candidates if terms[i] or (
            peer not in actor.get("relationships", {}) and not entries[i].get("origin"))]
        if candidates:
            selected.extend(select([max(candidates, key=relevance)], 1))
    baseline = [entries[i] for i in selected]
    seen = {entry["fact"] for entry in baseline}
    remembered = list(dict.fromkeys(fact for fact in remembered if fact not in seen))
    remembered.sort(key=lambda fact: -len(words(fact) & recent))
    saved = [{"kind": "knowledge", "fact": fact} for fact in remembered[:limit - len(baseline)]]
    saved_text = {entry["fact"] for entry in saved}
    baseline_indexes = set(selected)
    related = [i for i, matches in enumerate(terms)
               if matches and i not in baseline_indexes and entries[i]["fact"] not in saved_text]
    related.sort(key=relevance, reverse=True)
    remaining = select(related, limit - len(baseline) - len(saved))
    return {**actor, "knowledge": baseline + saved + [entries[i] for i in remaining]}
