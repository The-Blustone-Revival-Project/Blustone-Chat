"""Serialize model-facing documents as YAML before sending the API request."""
import yaml

from prompt_files import prompt


SCENE_CACHE_OPTIONS = {"mode": "explicit"}


class PromptDumper(yaml.SafeDumper):
    def ignore_aliases(self, data):
        return True


def represent_text(dumper, value):
    return dumper.represent_scalar("tag:yaml.org,2002:str", value, style="|" if "\n" in value else None)


PromptDumper.add_representer(str, represent_text)


def yaml_prompt(document):
    if not isinstance(document, dict):
        raise TypeError("Model prompt text must be a YAML mapping.")
    return yaml.dump(document, Dumper=PromptDumper, sort_keys=False, allow_unicode=True,
                     default_flow_style=False, width=4096)


def scene_messages(instructions, common_knowledge, turn, user, *, player_facts=()):
    """Keep the reusable YAML prefix ahead of all turn-specific data."""
    prefix = {
        "instructions": " ".join((instructions, prompt("ensemble/hunter-catalog"),
                                  prompt("ensemble/discord-style"), prompt("skills/portraits"),
                                  "For players identified as verified developers in present_player_facts:",
                                  prompt("shared/developer-recognition"))),
        "fan_art_instructions": prompt("skills/fan-art"),
        "attack_video_instructions": prompt("skills/attack-videos"),
        "common_knowledge": common_knowledge or {},
    }
    return [
        {"role": "developer", "content": [{
            "type": "input_text",
            "prompt_cache_breakpoint": {"mode": "explicit"},
            "text": prefix,
        }]},
        {"role": "developer", "content": {**turn, "present_player_facts": list(player_facts)}},
        {"role": "user", "content": user},
    ]


def wire_request(request):
    messages = []
    for message in request["input"]:
        content = message["content"]
        if isinstance(content, list):
            content = [{**part, "text": yaml_prompt(part["text"])} if part["type"] == "input_text" else part
                       for part in content]
        else:
            content = yaml_prompt(content)
        messages.append({**message, "content": content})
    return {**request, "input": messages}
