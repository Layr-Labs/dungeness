"""TypeSafe's text-only System One protocol; no chat translation or SDK."""
import json
import math


def pre_generation_rejection(document, status):
    """Recognize TypeSafe's documented rate/admission overload rejections.

    https://docs.typesafe.ai/api/errors defines 429 and 529 as retryable
    admission failures. Accept message envelopes supported by its Python SDK,
    without matching human wording. Never reinterpret a partial result or an
    invalid usage receipt as a zero-cost rejection.
    """
    if status not in (429, 529) or not isinstance(document, dict):
        return None
    if len(document) != 1:
        return None
    key, detail = next(iter(document.items()))
    if key not in ("error", "message", "detail"):
        return None
    if isinstance(detail, dict) and set(detail) == {"message"}:
        detail = detail["message"]
    if not isinstance(detail, str) or not detail.strip():
        return None
    return "provider_rate_limited" if status == 429 else "provider_unavailable"


def _require(condition):
    if not condition:
        raise ValueError("Invalid text-only System One request; use state and Choice, Score or Noul questions.")


def _content(value):
    return isinstance(value, (str, dict, list))


def validate_request(payload):
    _require(isinstance(payload, dict) and set(payload) == {"model", "state", "questions"})
    _require(isinstance(payload["model"], str) and bool(payload["model"]))
    _require(_content(payload["state"]))
    questions = payload["questions"]
    _require(isinstance(questions, dict) and bool(questions))
    for name, question in questions.items():
        _require(isinstance(name, str) and bool(name) and isinstance(question, dict))
        _require(not set(question) - {"type", "instructions", "criteria"})
        if question.get("instructions") is not None:
            _require(_content(question["instructions"]))
        kind, criteria = question.get("type"), question.get("criteria")
        if kind == "noul":
            _require(criteria is None or isinstance(criteria, dict) and not set(criteria) - {"true", "false"})
            values = (criteria or {}).values()
        elif kind == "choice":
            _require(isinstance(criteria, dict) and 1 <= len(criteria) <= 255)
            _require(all(isinstance(key, str) and bool(key) for key in criteria))
            values = criteria.values()
        elif kind == "score":
            _require(isinstance(criteria, list) and 2 <= len(criteria) <= 10)
            values = criteria
        else:
            _require(False)  # Images/Box require an unsupported experimental API.
        _require(all(value is None or _content(value) for value in values))
    # JSON inside state/instructions/criteria is data, never gateway controls.
    stack = [(payload["state"], 0)]
    for question in questions.values():
        stack.extend((question[key], 0) for key in ("instructions", "criteria") if key in question)
    while stack:
        value, depth = stack.pop()
        _require(depth <= 64)
        if isinstance(value, dict):
            _require(all(isinstance(key, str) for key in value))
            stack.extend((child, depth + 1) for child in value.values())
        elif isinstance(value, list):
            stack.extend((child, depth + 1) for child in value)
        elif type(value) in (int, float):
            try:
                _require(math.isfinite(value))
            except OverflowError:
                _require(False)
        else:
            _require(value is None or isinstance(value, (str, bool)))


def extract_usage(body, content_type):
    """A malformed or absent receipt must stop further paid requests."""
    if content_type.partition(";")[0].strip().lower() != "application/json":
        return {}
    try:
        document = json.loads(body)
    except (ValueError, UnicodeError, RecursionError):
        return {}
    raw = document.get("usage") if isinstance(document, dict) else None
    if (not isinstance(raw, dict)
            or any(type(raw.get(key)) is not int or not 0 <= raw[key] <= 2**53 - 1
                   for key in ("input_tokens", "output_tokens"))):
        return {}
    return {
        "input_tokens": raw["input_tokens"], "output_tokens": raw["output_tokens"],
        "cached_input_tokens": 0, "cache_write_input_tokens": 0,
        "reasoning_tokens": 0, "total_tokens": raw["input_tokens"] + raw["output_tokens"],
    }
