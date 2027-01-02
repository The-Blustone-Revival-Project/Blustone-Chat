"""Structured, payload-free operational events for Alloy and Loki."""

from contextlib import contextmanager
from contextvars import ContextVar
import json
import logging
import sys
import time


log = logging.getLogger("blustone.metrics")


def configure():
    if not log.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
        log.addHandler(handler)
    log.setLevel(logging.INFO)
    log.propagate = False


def emit(event, **fields):
    log.info(json.dumps({"schema": "blustone_chat.v1", "event": event, **fields},
                        separators=(",", ":"), allow_nan=False))


def elapsed_ms(started):
    return round((time.monotonic() - started) * 1000)


def token_counts(usage):
    usage = usage if isinstance(usage, dict) else {}
    details = usage.get("input_tokens_details")
    cached = details.get("cached_tokens") if isinstance(details, dict) else None
    # An absent usage field is unknown. Treat zero as a valid reported count.
    output = usage.get("output_tokens_details")
    reasoning = output.get("reasoning_tokens") if isinstance(output, dict) else None
    counts = {name: value for name, value in (
        ("input_tokens", usage.get("input_tokens")),
        ("cached_tokens", cached),
        ("output_tokens", usage.get("output_tokens")),
        ("reasoning_tokens", reasoning),
    ) if type(value) is int and value >= 0}

    for total, subset, remainder in (("input_tokens", "cached_tokens", "uncached_tokens"),
                                     ("output_tokens", "reasoning_tokens", "nonreasoning_tokens")):
        if total in counts and subset in counts and counts[subset] <= counts[total]:
            counts[remainder] = counts[total] - counts[subset]
    return counts


# asyncio.to_thread copies the current context. Each turn owns its counters,
# including its sequential retries, tool continuations and portrait review.
_current = ContextVar("chat_turn", default=None)
_phase = ContextVar("chat_phase", default="initial")
_AUXILIARY = {"nickname_review", "public_feedback_topic", "player_feedback", "supply_matches"}
_TOOLS = {"find_portraits", "show_random_fan_art", "find_attack_video", "get_policy_links",
          "current_channel_broadcasts", "propose_channel_subscription", "review_player_feedback",
          "close_player_feedback", "write_world_settings", "register_world", "write_platform_settings",
          "read_account", "read_notifications", "write_notifications", "open_panel", "read_world_details",
          "review_operator_agreement", "transfer_world", "set_world_disabled", "set_world_maintenance",
          "set_world_crowded", "set_world_new", "write_administrator", "set_player_freeze",
          "send_game_mail", "send_supplies", "sync_account_photo", "set_supply_time", "set_preferred_world",
          "reset_world_save", "sign_out_devices", "request_account_export", "request_account_deletion",
          "cancel_account_deletion", "read_catalog", "read_administrators",
          "list_my_resources", "read_platform_settings", "publish_broadcast",
          "list_guild_subscriptions", "clear_channel_subscriptions", "test_channel_subscriptions", "read_world_settings", "check_requested_nickname", "propose_world_supplies"}


@contextmanager
def ai_turn(profile):
    started = time.monotonic()
    turn = dict(profile=profile, requests=0, retries=0, tool_calls=0, outcome="error")
    token = _current.set(turn)
    try:
        yield turn
        turn["outcome"] = "success"
    finally:
        _current.reset(token)
        emit("ai_turn", **turn, duration_ms=elapsed_ms(started))


@contextmanager
def model_phase(phase):
    turn = _current.get()
    if turn is not None and phase == "retry":
        turn["retries"] += 1
    token = _phase.set(phase)
    try:
        yield
    finally:
        _phase.reset(token)


def model_request(wire, started, outcome, *, result=None, http_status=None):
    turn = _current.get()
    result = result or {}
    text = wire.get("text")
    fmt = text.get("format") if isinstance(text, dict) else None
    name = fmt.get("name") if isinstance(fmt, dict) else None
    phase = "tool_followup" if any(
        isinstance(item, dict) and item.get("type") == "function_call_output" for item in wire.get("input", ())
    ) or wire.get("tool_choice") == "none" else _phase.get()
    if isinstance(name, str) and name in _AUXILIARY:
        phase = name
    counts = token_counts(result.get("usage"))
    fields = dict(profile=turn["profile"] if turn else "other", phase=phase,
                  duration_ms=elapsed_ms(started), outcome=outcome)
    if http_status is not None:
        fields["http_status"] = http_status
    reasoning = wire.get("reasoning")
    effort = reasoning.get("effort") if isinstance(reasoning, dict) else None
    if effort in ("low", "medium", "high"):
        fields["effort"] = effort
    budget = wire.get("max_output_tokens")
    if type(budget) is int and budget > 0:
        fields["budget"] = budget
        if "output_tokens" in counts:
            fields["budget_pct"] = round(100 * counts["output_tokens"] / budget, 2)
    if outcome == "incomplete":
        details = result.get("incomplete_details")
        reason = details.get("reason") if isinstance(details, dict) else None
        fields["reason"] = reason if reason in ("max_output_tokens", "content_filter") else "other"
    if turn is not None:
        turn["requests"] += 1
        # Missing usage on one round must not look like a cheap complete turn.
        if turn["requests"] == 1:
            turn.update(counts)
        else:
            for key in list(turn):
                if key.endswith("_tokens"):
                    if key in counts:
                        turn[key] += counts[key]
                    else:
                        del turn[key]
    emit("model_request", **fields, **counts)


@contextmanager
def tool_call(name):
    turn = _current.get()
    if turn is not None:
        turn["tool_calls"] += 1
    started = time.monotonic()
    outcome = "error"
    try:
        yield
        outcome = "returned"
    finally:
        emit("model_tool", profile=turn["profile"] if turn else "other",
             tool=name if name in _TOOLS else "other", outcome=outcome, duration_ms=elapsed_ms(started))
