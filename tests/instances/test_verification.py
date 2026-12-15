import json
from dataclasses import dataclass, field, replace

import pytest

from llm_recipes.application.contracts import Connection, InstanceKey
from llm_recipes.application.verification import Verifier
from llm_recipes.domain.contracts import Problem, Reason, canonical

KEY = InstanceKey("unix:///run/docker.sock", "daemon", "a" * 64)
SERVICE = Connection(
    KEY,
    "http://127.0.0.1:5353/v1",
    "model-id",
    4096,
    512,
    (("images", "configured"), ("streaming", "configured"), ("tools", "unknown")),
)
CONTENT = b'data: {"model":"model-id","choices":[{"delta":{"content":"ok"}}]}\n\n'
STOP = b'data: {"model":"model-id","choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
USAGE = b'data: {"model":"model-id","choices":[],"usage":{"total_tokens":8}}\n\n'
DONE = b"data: [DONE]\n\n"


@dataclass
class API:
    listing: bytes = b'{"data":[{"id":"model-id"}]}'
    model: str | None = "model-id"
    content: str = "Ready"
    image_answer: str = "red"
    calls: list[object] = field(default_factory=list)
    stream: bytes = CONTENT + STOP + DONE
    requests: list[tuple[int, str, bytes]] = field(default_factory=list)

    def __call__(self, port: int, path: str, body: bytes = b"") -> bytes:
        self.requests.append((port, path, body))
        if path == "/v1/models":
            return self.listing
        assert path == "/v1/chat/completions"
        request = json.loads(body)
        if request.get("stream"):
            return self.stream
        message: dict[str, object] = {"role": "assistant"}
        if "tools" in request:
            message["tool_calls"] = self.calls
        else:
            message["content"] = self.image_answer if b"image_url" in body else self.content
        response: dict[str, object] = {"choices": [{"message": message}]}
        if self.model is not None:
            response["model"] = self.model
        return canonical(response).encode()


def test_readiness_checks_served_identity_without_inference() -> None:
    api = API()

    Verifier(api).ready(SERVICE)

    assert api.requests == [(5353, "/v1/models", b"")]


@pytest.mark.parametrize(
    ("listing", "reason"),
    [
        (b'{"data":[{"id":"other"}]}', Reason.CHANGED),
        (b'{"data":[]}', Reason.CHANGED),
        (b'{"data":[{}]}', Reason.INVALID),
        (b'{"data":null}', Reason.INVALID),
        (b'{"data":[{"id":"model-id"}],"error":"secret"}', Reason.INVALID),
    ],
)
def test_ready_distinguishes_invalid_listing_from_absent_model(
    listing: bytes, reason: Reason
) -> None:
    api = API(listing=listing)

    with pytest.raises(Problem) as error:
        Verifier(api).ready(SERVICE)

    assert error.value.reason == reason
    assert "secret" not in str(error.value)
    assert len(api.requests) == 1


def test_verify_sends_only_requested_checks_and_confirms_actual_response() -> None:
    api = API()

    results = Verifier(api).verify(SERVICE, ("streaming", "images"), lambda: None)

    assert dict(results) == {
        "model": "passed",
        "inference": "passed",
        "streaming": "passed",
        "images": "passed",
    }
    assert len(api.requests) == 4
    assert all(json.loads(body)["model"] == "model-id" for _, _, body in api.requests[1:])
    assert b"data:image/png;base64," in api.requests[-1][2]
    assert all(b"tools" not in body for _, _, body in api.requests)


def test_verify_skips_inference_when_advertised_model_differs() -> None:
    api = API(listing=b'{"data":[{"id":"other"}]}')

    results = Verifier(api).verify(SERVICE, ("streaming",), lambda: None)

    assert results == (("model", "failed"),)
    assert len(api.requests) == 1


@pytest.mark.parametrize(("model", "content"), [(None, "ok"), ("foreign", "ok"), ("model-id", " ")])
def test_verify_skips_capabilities_when_inference_is_unproven(
    model: str | None, content: str
) -> None:
    api = API(model=model, content=content)

    results = Verifier(api).verify(SERVICE, ("streaming",), lambda: None)

    assert results == (("model", "passed"), ("inference", "failed"))
    assert len(api.requests) == 2


def test_verify_accepts_stream_with_comments_role_and_final_usage() -> None:
    role = b'data: {"model":"model-id","choices":[{"delta":{"role":"assistant"}}]}\n\n'
    stream = b": keep-alive\n\n" + role + CONTENT + STOP + USAGE + DONE
    api = API(stream=stream.replace(b"\n", b"\r\n"))

    results = Verifier(api).verify(SERVICE, ("streaming",), lambda: None)

    assert dict(results)["streaming"] == "passed"


@pytest.mark.parametrize(
    "stream",
    [
        CONTENT + STOP,
        CONTENT + DONE,
        STOP + DONE,
        CONTENT + STOP + CONTENT + DONE,
        CONTENT + STOP + STOP + DONE,
        CONTENT + STOP + DONE + DONE,
        CONTENT + STOP + DONE + b"data: extra\n\n",
        CONTENT[:-1] + STOP + DONE,
        CONTENT + STOP + DONE[:-1],
        CONTENT + STOP.replace(b'"model":"model-id",', b"") + DONE,
        CONTENT.replace(b"model-id", b"foreign") + STOP + DONE,
        CONTENT + STOP.replace(b'"stop"', b'"length"') + DONE,
        CONTENT + CONTENT.replace(b'"ok"', b"42") + STOP + DONE,
        CONTENT + USAGE + STOP + DONE,
        CONTENT + STOP + USAGE.replace(b"model-id", b"foreign") + DONE,
        b"data: not-json\n\n" + CONTENT + STOP + DONE,
    ],
)
def test_verify_rejects_stream_when_sequence_is_invalid(stream: bytes) -> None:
    api = API(stream=stream)

    results = Verifier(api).verify(SERVICE, ("streaming",), lambda: None)

    assert dict(results)["streaming"] == "failed"


def test_verify_fails_image_check_when_color_is_wrong() -> None:
    api = API(image_answer="blue")

    results = Verifier(api).verify(SERVICE, ("images",), lambda: None)

    assert dict(results)["images"] == "failed"


@pytest.mark.parametrize(
    ("kind", "name", "arguments", "expected"),
    [
        ("function", "ping", "{}", "passed"),
        ("function", "pong", "{}", "failed"),
        ("function", "ping", '{"extra":1}', "failed"),
        ("function", "ping", "invalid", "failed"),
        ("custom", "ping", "{}", "failed"),
    ],
)
def test_verify_checks_tool_call_when_requested(
    kind: str, name: str, arguments: str, expected: str
) -> None:
    service = replace(SERVICE, capabilities=(("tools", "advertised"),))
    api = API(calls=[{"type": kind, "function": {"name": name, "arguments": arguments}}])

    results = Verifier(api).verify(service, ("tools",), lambda: None)

    assert dict(results)["tools"] == expected
    assert json.loads(api.requests[-1][2])["tool_choice"]["function"]["name"] == "ping"


@pytest.mark.parametrize("check", ["tools", "unsupported"])
def test_verify_disallows_unadvertised_checks_before_contact(check: str) -> None:
    api = API()

    with pytest.raises(Problem) as error:
        Verifier(api).verify(SERVICE, (check,), lambda: None)

    assert error.value.reason == Reason.UNSUPPORTED
    assert not api.requests


def test_verify_propagates_unavailable_when_request_is_interrupted() -> None:
    def interrupted(port: int, path: str, body: bytes) -> bytes:
        if body:
            raise Problem(Reason.UNAVAILABLE, "Request interrupted")
        return API()(port, path, body)

    with pytest.raises(Problem) as error:
        Verifier(interrupted).verify(SERVICE, (), lambda: None)

    assert error.value.reason == Reason.UNAVAILABLE


def test_verify_invalidates_results_if_identity_changes_during_inference() -> None:
    api = API()

    def check() -> None:
        if len(api.requests) >= 2:
            raise Problem(Reason.CHANGED, "Service replaced")

    with pytest.raises(Problem) as error:
        Verifier(api).verify(SERVICE, ("images",), check)

    assert error.value.reason == Reason.CHANGED
    assert len(api.requests) == 2
