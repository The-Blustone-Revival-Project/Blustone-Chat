"""Build model prompts and send requests to the Responses API."""
import json
from pathlib import Path
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen


from model_prompt import wire_request
from service_metrics import model_request, tool_call

ROOT = Path(__file__).resolve().parent
MODEL = "gpt-6.3-astra"
# Keep offline generation and its checkpoints independent of live chat upgrades.
BUILD_MODEL = "gpt-6.2-sol"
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
        model_request(wire, started, "quota" if quota else "http_error", http_status=exc.code)
        if quota:
            raise ModelQuotaExhausted(code) from None
        if exc.code == 429 or 500 <= exc.code <= 599:
            raise ModelTemporarilyUnavailable(f"OpenAI HTTP {exc.code}") from None
        raise RuntimeError(f"OpenAI HTTP {exc.code} ({code})") from None
    except (OSError, ValueError):
        model_request(wire, started, "transport_error")
        raise
    if result.get("status") != "completed":
        model_request(wire, started, "incomplete", result=result)
        raise RuntimeError(f"Missing complete model reply ({result.get('status')})")
    model_request(wire, started, "success", result=result)
    return result


# Everything except these read-only tools is single-use per reply. In particular
# a second round cannot issue a second account operation or feedback mutation.
REPEATABLE_READS = {"list_my_resources", "read_platform_settings", "read_world_settings", "get_policy_links", "current_channel_broadcasts"}


def respond(data, key, *, on_request=None, functions=(), tool_limits=(1, 4)):
    wire = wire_request(data)
    handlers = {definition["name"]: handler for definition, handler in functions}
    if handlers:
        wire.update(tools=[definition for definition, _ in functions],
                    parallel_tool_calls=len(handlers) > 1, include=["reasoning.encrypted_content"])
    rounds, remaining = tool_limits
    used = set()
    seen = set()
    # Limit accumulated tool context and generation. Reserve a final answer
    # even when the model spends the first output allowance on investigation.
    context_left = 32000
    generation_left = wire.get("max_output_tokens", 4096)
    while True:
        try:
            result = _send_response(wire, key, on_request)
        except ModelTemporarilyUnavailable as error:
            # A whole-turn retry could send another Discord confirmation or
            # close a different feedback item after the first action succeeded.
            if used - REPEATABLE_READS:
                raise RuntimeError("Model unavailable after tool execution") from error
            raise
        calls = [item for item in result.get("output", []) if item["type"] == "function_call"]
        if not calls:
            break
        if (rounds <= 0 or wire.get("tool_choice") == "none" or len(calls) > 4
                or any(call["name"] not in handlers for call in calls)):
            raise RuntimeError("Unexpected model tool call.")
        results = []
        progressed = False
        rounds -= 1
        generation_left -= result.get("usage", {}).get("output_tokens", 0)
        for call in calls:
            name = call["name"]
            arguments = json.loads(call["arguments"])
            signature = (name, json.dumps(arguments, sort_keys=True))
            if remaining <= 0 or context_left <= 0:
                output = "Tool budget reached. No action taken for this call."
            elif signature in seen or (name in used and name not in REPEATABLE_READS):
                output = "Already requested. Use the previous result."
            else:
                with tool_call(name):
                    output = handlers[name](arguments)
                used.add(name)
                seen.add(signature)
                progressed = True
                if len(output) > context_left:
                    output = "Result too large. Do not retry actions. Ask for a narrower request."
                    context_left = 0
                context_left -= len(output)
            remaining -= 1
            results.append({"type": "function_call_output", "call_id": call["call_id"], "output": output})
        wire = {**wire, "input": [*wire["input"], *result["output"], *results]}
        if not progressed or rounds == 0 or remaining <= 0 or context_left <= 0 or generation_left < 256:
            wire["tool_choice"] = "none"
            if "max_output_tokens" in data:
                wire["max_output_tokens"] = data["max_output_tokens"]
        elif "max_output_tokens" in data:
            wire["max_output_tokens"] = generation_left
    parts = [part["text"] for item in result.get("output", []) if item["type"] == "message"
             for part in item["content"] if part["type"] == "output_text"]
    line = "\n".join(parts).strip()
    if not line:
        raise RuntimeError(f"Missing complete model reply ({result.get('status')})")
    return line, result["usage"]
