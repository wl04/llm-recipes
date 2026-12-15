"""Edit Pi's JSON with line comments and trailing commas, retaining user annotations."""

import json
import re
from typing import Any

_STRING = r'"(?:\\.|[^"\\])*"'
_TRIVIA = re.compile(_STRING + r"|//[^\r\n]*")
_COMMA = re.compile(_STRING + r"|,(?=\s*[}\]])")


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate keys in Pi configuration")
    return obj


def _mask(match: re.Match[str]) -> str:
    token = match.group()
    return token if token.startswith('"') else " " * len(token)


class PiDocument:
    def __init__(self, text: str) -> None:
        self.text = text
        # Keep offsets aligned so edits can be applied to the original, annotated text.
        self.json = _COMMA.sub(_mask, _TRIVIA.sub(_mask, text))
        self.data: Any = json.loads(self.json, object_pairs_hook=_unique_keys)

    def render(self, updated: dict[str, Any]) -> str:
        edits: list[tuple[int, int, str]] = []
        decoder = json.JSONDecoder()

        def value_at(offset: int) -> int:
            while offset < len(self.json) and self.json[offset] in " \r\n\t":
                offset += 1
            return offset

        def visit(start: int, new: Any) -> int:  # noqa: ANN401 - recursive JSON value
            old, end = decoder.raw_decode(self.json, start)
            if old == new:
                return end
            mapping = isinstance(old, dict) and isinstance(new, dict)
            extending = isinstance(old, list) and isinstance(new, list) and len(new) >= len(old)
            if not (mapping or extending):
                edits.append((start, end, json.dumps(new, ensure_ascii=False)))
                return end

            pos = start + 1
            kept = 0
            for index in range(len(old)):
                comma = value_at(pos) if index else None
                if comma is not None:
                    pos = comma + 1
                if mapping:
                    key_start = value_at(pos)
                    key, key_end = decoder.raw_decode(self.json, key_start)
                    value_start = value_at(value_at(key_end) + 1)
                    if comma is not None and (not kept or key not in new):
                        edits.append((comma, comma + 1, ""))
                    if key not in new:
                        _, pos = decoder.raw_decode(self.json, value_start)
                        edits.append((key_start, pos, ""))
                        continue
                    pos = visit(value_start, new[key])
                else:
                    pos = visit(value_at(pos), new[index])
                kept += 1

            if mapping:
                additions = [
                    json.dumps(key) + ": " + json.dumps(value, ensure_ascii=False)
                    for key, value in new.items()
                    if key not in old
                ]
            else:
                additions = [json.dumps(value, ensure_ascii=False) for value in new[len(old) :]]
            if additions:
                edits.append((pos, pos, (", " if kept else "") + ", ".join(additions)))
            elif mapping and old and not new:
                tail = _TRIVIA.sub(_mask, self.text[pos : end - 1])
                if "," in tail:
                    comma = pos + tail.index(",")
                    edits.append((comma, comma + 1, ""))
            return end

        visit(value_at(0), updated)
        text = self.text
        for start, end, value in reversed(edits):
            text = text[:start] + value + text[end:]
        return text
