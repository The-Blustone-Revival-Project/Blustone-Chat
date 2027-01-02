"""Model budgets for coordinated scenes and Natara conversations."""
from dataclasses import dataclass, fields, replace

from model_client import MODEL


@dataclass(frozen=True)
class ReplyProfile:
    model: str = MODEL
    reasoning_effort: str = "medium"
    max_output_tokens: int = 4096


@dataclass(frozen=True)
class EnsembleProfile:
    model: str = MODEL
    reasoning_effort: str = "medium"
    tokens_per_line: int = 800
    callback_segments: int = 8


@dataclass(frozen=True)
class AIProfiles:
    ensemble: EnsembleProfile = EnsembleProfile()
    customer_service: ReplyProfile = ReplyProfile()
    developer: ReplyProfile = ReplyProfile(reasoning_effort="high", max_output_tokens=8192)


def read_profiles(raw):
    defaults = AIProfiles()
    if not isinstance(raw, dict) or raw.keys() - {f.name for f in fields(defaults)}:
        raise ValueError("ai_profiles accepts only ensemble, customer_service and developer.")
    profiles = {}
    for name, options in raw.items():
        default = getattr(defaults, name)
        if not isinstance(options, dict) or options.keys() - {f.name for f in fields(default)}:
            raise ValueError(f"Invalid settings for ai_profiles.{name}.")
        profile = replace(default, **options)
        if not isinstance(profile.model, str) or not profile.model.strip():
            raise ValueError(f"ai_profiles.{name}.model must be a nonempty string.")
        if profile.reasoning_effort not in ("low", "medium", "high"):
            raise ValueError(f"ai_profiles.{name}.reasoning_effort must be low, medium or high.")
        budget = profile.tokens_per_line if name == "ensemble" else profile.max_output_tokens
        if type(budget) is not int or budget <= 0:
            raise ValueError(f"ai_profiles.{name} requires a positive whole token budget.")
        if name == "ensemble" and (type(profile.callback_segments) is not int or not 0 <= profile.callback_segments <= 32):
            raise ValueError("ai_profiles.ensemble.callback_segments must be an integer from 0 to 32.")
        profiles[name] = profile
    return replace(defaults, **profiles)
