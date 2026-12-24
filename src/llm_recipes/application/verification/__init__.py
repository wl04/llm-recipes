"""Functional checks for a leased, identity-checked OpenAI-compatible service."""

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from typing import ClassVar

from llm_recipes.application.contracts import Connection
from llm_recipes.domain.contracts import Options, Problem, Reason, canonical
from llm_recipes.domain.json_input import document

_MODELS_PATH = "/v1/models"
_RED = (
    "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAIAAAAlC+aJAAAAS0lEQVR42u3PQQkAAAgA"
    "setfWiP4FgYrsKZeS0BAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEDgsqnc8OJg"
    "6Ln3AAAAAElFTkSuQmCC"
)


def _port(connection: Connection) -> int:
    match = re.fullmatch(r"http://127\.0\.0\.1:([1-9][0-9]{0,4})/v1", connection.url)
    if not match or int(match[1]) > 65535 or not connection.served_id:
        raise Problem(Reason.INVALID, "Expected a managed loopback endpoint")
    return int(match[1])


def require_capabilities(service: Connection, checks: tuple[str, ...]) -> None:
    capabilities = dict(service.capabilities)
    for check in checks:
        if check not in ("images", "streaming", "tools") or capabilities.get(check) not in (
            "configured",
            "advertised",
            "verified",
        ):
            raise Problem(Reason.UNSUPPORTED, "Requested check is not supported")


@dataclass(frozen=True, slots=True)
class _InferenceProbe:
    max_tokens: int
    # The loopback transport sends a nonempty chat request as POST.
    method: ClassVar[str] = "POST"
    path: ClassVar[str] = "/v1/chat/completions"
    prompt: ClassVar[str] = "Reply with one word: ready."
    stream: ClassVar[bool] = False

    def body(self, model: str, check: str) -> bytes:
        body: dict[str, object] = {
            "model": model,
            "max_tokens": self.max_tokens,
            "stream": self.stream or check == "streaming",
        }
        prompt: object = self.prompt
        if check == "images":
            prompt = [
                {"type": "text", "text": "Name the image color in one English word."},
                {"type": "image_url", "image_url": {"url": _RED}},
            ]
        elif check == "tools":
            prompt = "Call the ping function with no arguments."
            function = {"name": "ping", "parameters": {"type": "object", "properties": {}}}
            body["tools"] = [{"type": "function", "function": function}]
            body["tool_choice"] = {"type": "function", "function": {"name": "ping"}}
        body["messages"] = [{"role": "user", "content": prompt}]
        return canonical(body).encode()


def _inference_probe(output_limit: int | None) -> _InferenceProbe:
    return _InferenceProbe(min(128, output_limit or 128))


def inference_facts(output_limit: int | None) -> Options:
    """Describe the fixed probe without changing the persisted review."""
    probe = _inference_probe(output_limit)
    return (
        ("identity_check", f"GET {_MODELS_PATH}"),
        ("method", probe.method),
        ("path", probe.path),
        ("prompt", probe.prompt),
        ("stream", probe.stream),
        ("max_tokens", probe.max_tokens),
    )


def _response(raw: bytes, model: str) -> dict[str, object]:
    data = document(raw)
    identity = data.get("model")
    if "error" in data or not isinstance(identity, str) or not identity:
        raise Problem(Reason.INVALID, "Invalid chat response")
    if identity != model:
        raise Problem(Reason.CHANGED, "Unexpected served model")
    return data


def _choice(data: dict[str, object]) -> dict[str, object]:
    choices = data.get("choices")
    if not isinstance(choices, list) or len(choices) != 1 or not isinstance(choices[0], dict):
        raise Problem(Reason.INVALID, "Expected one chat choice")
    return choices[0]


def _events(raw: bytes) -> Iterator[bytes]:
    lines: list[bytes] = []
    for line in raw.splitlines():
        if not line:
            if lines:
                yield b"\n".join(lines)
                lines.clear()
        elif line.startswith(b"data:"):
            lines.append(line[5:].removeprefix(b" "))
        elif not line.startswith(b":"):
            raise Problem(Reason.INVALID, "Unexpected stream field")
    if lines:
        raise Problem(Reason.INVALID, "Unterminated stream event")


def _stream_passed(raw: bytes, model: str, *, require_usage: bool = False) -> bool:
    content = stopped = usage = done = False
    for event in _events(raw):
        if done:
            return False
        if event == b"[DONE]":
            done = True
            continue
        chunk = _response(event, model)
        if stopped:
            counts = chunk.get("usage")
            if usage or chunk.get("choices") != [] or not isinstance(counts, dict):
                return False
            if require_usage:
                prompt = counts.get("prompt_tokens")
                completion = counts.get("completion_tokens")
                total = counts.get("total_tokens")
                if (
                    type(prompt) is not int
                    or prompt <= 0
                    or type(completion) is not int
                    or completion <= 0
                    or type(total) is not int
                    or total != prompt + completion
                ):
                    return False
            usage = True
            continue
        choice = _choice(chunk)
        delta = choice.get("delta")
        if not isinstance(delta, dict) or delta.get("role", "assistant") != "assistant":
            return False
        token = delta.get("content")
        if token is not None:
            if not isinstance(token, str):
                return False
            content |= bool(token.strip())
        finish = choice.get("finish_reason")
        if finish is not None:
            if finish != "stop":
                return False
            stopped = True
    return content and stopped and done and (usage or not require_usage)


def _passed(raw: bytes, model: str, check: str) -> bool:
    if check == "streaming":
        return _stream_passed(raw, model)
    message = _choice(_response(raw, model)).get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
        return False
    if check == "tools":
        calls = message.get("tool_calls")
        if not isinstance(calls, list) or len(calls) != 1 or not isinstance(calls[0], dict):
            return False
        if calls[0].get("type") != "function":
            return False
        tool = calls[0].get("function")
        if not isinstance(tool, dict) or tool.get("name") != "ping":
            return False
        arguments = tool.get("arguments")
        return isinstance(arguments, str) and not document(arguments.encode())
    text = message.get("content")
    if not isinstance(text, str) or not text.strip():
        return False
    return check != "images" or bool(re.fullmatch(r"red[.!]?", text.strip(), re.I))


@dataclass(frozen=True, slots=True)
class Verifier:
    request: Callable[[int, str, bytes], bytes]

    def ready(self, service: Connection) -> None:
        raw = self.request(_port(service), _MODELS_PATH, b"")
        listing = document(raw)
        models = listing.get("data")
        if "error" in listing or not isinstance(models, list):
            raise Problem(Reason.INVALID, "Invalid model listing")
        for row in models:
            if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
                raise Problem(Reason.INVALID, "Invalid advertised model")
        if not any(row["id"] == service.served_id for row in models):
            raise Problem(Reason.CHANGED, "Expected served model not advertised")

    def probe_stream(self, service: Connection, sampling: Options) -> None:
        """Require measured token counts and acceptance of the requested sampling options."""
        require_capabilities(service, ("streaming",))
        if dict(sampling).keys() - {"temperature", "top_p", "top_k", "seed"}:
            raise Problem(Reason.INVALID, "Unexpected sampling parameters")
        probe = _inference_probe(service.output_limit)
        body = document(probe.body(service.served_id, "streaming"))
        body.update(sampling)
        body["stream_options"] = {"include_usage": True}
        raw = self.request(_port(service), probe.path, canonical(body).encode())
        if not _stream_passed(raw, service.served_id, require_usage=True):
            raise Problem(Reason.UNSUPPORTED, "Streaming with measured usage is required")

    def verify(
        self, service: Connection, checks: tuple[str, ...], require_identity: Callable[[], None]
    ) -> Options:
        require_capabilities(service, checks)
        probe = _inference_probe(service.output_limit)
        results = []
        for check in ("model", "inference", *checks):
            require_identity()
            try:
                if check == "model":
                    self.ready(service)
                    ok = True
                else:
                    raw = self.request(
                        _port(service), probe.path, probe.body(service.served_id, check)
                    )
                    ok = _passed(raw, service.served_id, check)
            except Problem as error:
                if error.reason not in (Reason.INVALID, Reason.FAILED, Reason.CHANGED):
                    raise
                ok = False
            require_identity()
            results.append((check, "passed" if ok else "failed"))
            if not ok and check in ("model", "inference"):
                break
        return tuple(results)
