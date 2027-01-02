"""Build and validate a single model response for an ensemble turn."""
import json

from prompt_files import prompt
from ai_profiles import EnsembleProfile
from hunter_variants import VARIANTS
from model_prompt import SCENE_CACHE_OPTIONS, scene_messages

MAX_LINE_LENGTH = 1900
DEFAULT_LINE_LIMIT = 3


def ensemble_payload(cast, addressed, premise, spoken, common_knowledge, *, player_facts=(), profile=EnsembleProfile()):
    characters = {}
    for cid, actor in cast.items():
        voice_profile = actor["profile"]
        character = {
            "name": actor["name"],
            "voice": {key: voice_profile[key] for key in ("character_direction", "locale_direction")},
            "private_knowledge": [{"kind": entry["kind"], "fact": entry["fact"]}
                                  for entry in actor["knowledge"]],
        }
        if voice_profile.get("comedy"):
            character["voice"]["comedy"] = voice_profile["comedy"]
        # Bind only the active cards. References and the rest of the cast's
        # relationship graph stay out of the model and the shared cache prefix.
        relationships = {}
        for other in cast:
            note = actor.get("relationships", {}).get(VARIANTS.get(other, other))
            if other != cid and note:
                relationships[other] = {key: note[key] for key in ("dynamic", "play")}
        if relationships:
            character["relationships"] = relationships
        identity = {key: value for key, value in actor.get("identity", {}).items()
                    if key in ("species", "gender", "tribe", "affiliation", "upbringing")}
        if identity:
            character["identity"] = identity
        characters[cid] = character
    line_limit = max(DEFAULT_LINE_LIMIT, len(cast))
    schema = {
        "type": "object", "required": ["lines"], "additionalProperties": False,
        "properties": {"lines": {"type": "array", "minItems": 1, "items": {
            "type": "object", "required": ["speaker", "text"], "additionalProperties": False,
            "properties": {"speaker": {"type": "string", "pattern": "^C[0-9]{3}$"},
                           "text": {"type": "string"}},
        }}},
    }
    context = {"addressed_character": addressed, "characters_by_id": characters,
               "max_lines": line_limit}
    return {
        "model": profile.model, "reasoning": {"effort": profile.reasoning_effort}, "store": False,
        "prompt_cache_options": SCENE_CACHE_OPTIONS,
        "max_output_tokens": profile.tokens_per_line * line_limit,
        "text": {"format": {"type": "json_schema", "name": "ensemble_turn", "strict": True, "schema": schema}},
        "input": scene_messages(prompt("ensemble/direction"), common_knowledge, context,
                                {"premise": premise, "spoken": spoken}, player_facts=player_facts),
    }


def parse_ensemble(output, addressed, eligible):
    """Validate the entire turn before any line can be posted."""
    data = json.loads(output)
    lines = data.get("lines") if isinstance(data, dict) and set(data) == {"lines"} else None
    if not isinstance(lines, list) or not 1 <= len(lines) <= max(DEFAULT_LINE_LIMIT, len(eligible)):
        raise ValueError("Invalid ensemble line count.")
    result = []
    for row in lines:
        if not isinstance(row, dict) or set(row) != {"speaker", "text"}:
            raise ValueError("Invalid ensemble line.")
        cid, text = row["speaker"], row["text"]
        if not isinstance(cid, str) or cid not in eligible or (not result and cid != addressed):
            raise ValueError("Invalid ensemble speaker.")
        if not isinstance(text, str) or not 1 <= len(text.strip()) <= MAX_LINE_LENGTH:
            raise ValueError("Invalid ensemble dialogue.")
        text = text.strip()
        if text.rstrip(".").upper() == "PASS":
            raise ValueError("Ensemble turns must omit unused lines.")
        result.append((cid, text))
    return result
