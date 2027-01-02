"""Build model prompts and send requests to the Responses API."""
import json
from pathlib import Path
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen


from model_prompt import wire_request
from service_metrics import elapsed_ms, emit, token_counts

ROOT = Path(__file__).resolve().parent
MODEL = "gpt-6.2-sol"
QUOTA_ERRORS = {
    "credit_balance_exhausted", "insufficient_quota", "billing_hard_limit_reached",
    "organization_spend_limit_exceeded", "project_spend_limit_exceeded",
    "api_key_spend_limit_exceeded", "organization_usage_limit_exceeded",
}
CAST = {"C001": "Lantern", "C003": "Nene", "C009": "Captain"}
COMEDY = {
    "C001": {
        "approach": "Take an absurd explanation seriously long enough to identify the precise detail it cannot explain. Deliver dry corrections plainly, then do something useful. Let urgency or embarrassment interrupt your composure.",
        "exchange": ["Teammate: The shortcut can’t be wrong. We got here twice.",
                     "Lantern: Yes. We’re back at the starting line. The chalk mark is still wet."],
    },
    "C003": {
        "approach": "Pounce on a specific detail and push its consequence one step further, often by taking action before everyone has agreed. Enjoy the result, then let a sudden sincere reaction land when someone is actually worried.",
        "exchange": ["Teammate: The bell won’t stop ringing.",
                     "Nene: I put it under a bucket. Now the bucket’s ringing. Hah! Get me a bigger bucket."],
    },
    "C009": {
        "approach": "Take responsibility and try to keep the plan moving. When someone punctures your confidence, try a tactical explanation or a dry retort. A short all-caps outburst fits a genuine comic shock or exasperation; recover into ordinary speech afterward.",
        "exchange": ["Teammate: I moved the spare rope. It’s on the sled.",
                     "Captain: THE SLED IS ALREADY DOWNHILL! …Alright. Lantern, find us something we can tie together."],
    },
}
def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_records(path):
    with path.open(encoding="utf-8") as file:
        for line in file:
            if line.strip():
                yield json.loads(line)


class ModelQuotaExhausted(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(f"OpenAI quota unavailable ({code}).")


class ModelTemporarilyUnavailable(RuntimeError):
    pass


def _send_response(wire, key, on_request):
    req = Request("https://api.openai.com/v1/responses", data=json.dumps(wire).encode("utf-8"),
                  headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    if on_request is not None:
        on_request(wire)
    started = time.monotonic()
    try:
        with urlopen(req, timeout=120) as response:
            result = json.load(response)
    except HTTPError as exc:
        try:
            error = json.load(exc).get("error", {})
        except (AttributeError, ValueError):
            error = {}
        error = error if isinstance(error, dict) else {}
        code = error.get("code") or error.get("type")
        quota = exc.code in (400, 402, 403, 429) and isinstance(code, str) and code in QUOTA_ERRORS
        emit("model_request", outcome="quota" if quota else "http_error", http_status=exc.code,
             duration_ms=elapsed_ms(started))
        if quota:
            raise ModelQuotaExhausted(code) from None
        if exc.code == 429 or 500 <= exc.code <= 599:
            raise ModelTemporarilyUnavailable(f"OpenAI HTTP {exc.code}") from None
        raise RuntimeError(f"OpenAI HTTP {exc.code} ({code})") from None
    except (OSError, ValueError):
        emit("model_request", outcome="transport_error", duration_ms=elapsed_ms(started))
        raise
    if result.get("status") != "completed":
        emit("model_request", outcome="incomplete", duration_ms=elapsed_ms(started),
             **token_counts(result.get("usage")))
        raise RuntimeError(f"Missing complete model reply ({result.get('status')})")
    emit("model_request", outcome="success", duration_ms=elapsed_ms(started), **token_counts(result.get("usage")))
    return result


def respond(data, key, *, on_request=None, functions=()):
    wire = wire_request(data)
    handlers = {definition["name"]: handler for definition, handler in functions}
    if handlers:
        wire.update(tools=[definition for definition, _ in functions],
                    parallel_tool_calls=len(handlers) > 1, include=["reasoning.encrypted_content"])
    result = _send_response(wire, key, on_request)
    calls = [item for item in result.get("output", []) if item["type"] == "function_call"]
    if calls:
        if len(calls) > 4 or any(call["name"] not in handlers for call in calls):
            raise RuntimeError("Unexpected model tool call.")
        results = []
        used = set()
        for call in calls:
            name = call["name"]
            output = ("This tool has already been used in this reply." if name in used
                      else handlers[name](json.loads(call["arguments"])))
            results.append({"type": "function_call_output", "call_id": call["call_id"], "output": output})
            used.add(name)
        next_input = [*wire["input"], *result["output"], *results]
        result = _send_response({**wire, "input": next_input, "tool_choice": "none"}, key, on_request)
    parts = [part["text"] for item in result.get("output", []) if item["type"] == "message"
             for part in item["content"] if part["type"] == "output_text"]
    line = "\n".join(parts).strip()
    if not line:
        raise RuntimeError(f"Missing complete model reply ({result.get('status')})")
    return line, result["usage"]
