"""Structured, payload-free operational events for Alloy and Loki."""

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
    return {name: value for name, value in (
        ("input_tokens", usage.get("input_tokens")),
        ("cached_tokens", cached),
        ("output_tokens", usage.get("output_tokens")),
    ) if type(value) is int and value >= 0}
