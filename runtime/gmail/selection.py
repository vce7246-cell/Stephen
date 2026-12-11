"""Resolve model-produced Gmail conditions against the displayed summaries only."""

import json
from datetime import datetime
from unicodedata import normalize


UNSET = "none"
POSITIONS = tuple(map(str, range(1, 11)))
FIELDS = ("selection", "from_minute", "before_minute", "subject_contains", "sender_contains")
GMAIL_SELECTION_SCHEMA = {
    "type": "object", "additionalProperties": False, "required": list(FIELDS),
    "properties": {**dict.fromkeys(FIELDS[1:], {"type": "string"}),
                   "selection": {"type": "string", "enum": [UNSET, "match", "latest", "earliest", *POSITIONS]}},
}


def _minute(text):
    value = datetime.fromisoformat(text)
    if value.tzinfo is not None or value.isoformat(timespec="minutes") != text:
        raise ValueError("invalid local minute")
    return value


def _normalized(text):
    return " ".join(normalize("NFKC", text).casefold().split())


def resolve_selection(output, summaries):
    """Return the unique displayed key, or a fixed reason without mail data."""
    try:
        pairs = json.loads(output, object_pairs_hook=tuple)
        if not isinstance(pairs, tuple) or len(pairs) != len(FIELDS):
            return None, "invalid_conditions"
        fields = dict(pairs)
        if set(fields) != set(FIELDS) or any(not isinstance(v, str) or not v.strip() for v in fields.values()):
            return None, "invalid_conditions"
        selection, start, end, subject, sender = (fields[key] for key in FIELDS)
        start = _minute(start) if start != UNSET else None
        end = _minute(end) if end != UNSET else None
        subject = _normalized(subject) if subject != UNSET else None
        sender = _normalized(sender) if sender != UNSET else None
    except (TypeError, ValueError, RecursionError):
        return None, "invalid_conditions"

    if start is not None and end is not None and start >= end:
        return None, "invalid_conditions"
    if selection == UNSET:
        return None, "model_abstained"
    if (selection not in ("match", "latest", "earliest", *POSITIONS)
            or (selection == "match" and not any((start, end, subject, sender)))):
        return None, "invalid_conditions"

    matches = []
    for item in summaries:
        if selection in POSITIONS and item["key"] != selection:
            continue
        minute = _minute(item["received_at"])
        if ((start is None or minute >= start) and (end is None or minute < end)
                and (subject is None or subject in _normalized(item["subject"]))
                and (sender is None or sender in _normalized(item["sender"]))):
            matches.append((minute, item["key"]))
    if not matches:
        return None, "no_match"
    if selection in ("latest", "earliest"):
        boundary = (max if selection == "latest" else min)(minute for minute, _ in matches)
        matches = [(minute, key) for minute, key in matches if minute == boundary]
    if len(matches) != 1:
        return None, "ambiguous"
    return matches[0][1], None
