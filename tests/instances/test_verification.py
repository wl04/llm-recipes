import json
from dataclasses import dataclass, field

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


@dataclass
class API:
    model: str = "model-id"
    content: str = "Ready"
    stream: bytes = b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\ndata: [DONE]\n\n'
    requests: list[tuple[int, str, bytes]] = field(default_factory=list)

    def __call__(self, port: int, path: str, body: bytes = b"") -> bytes:
        self.requests.append((port, path, body))
        if path == "/v1/models":
            return canonical({"data": [{"id": self.model}]}).encode()
        assert path == "/v1/chat/completions"
        request = json.loads(body)
        if request.get("stream"):
            return self.stream
        return canonical(
            {
                "model": self.model,
                "choices": [
                    {
                        "message": {
                            "content": "red" if b"image_url" in body else self.content,
                            "role": "assistant",
                        }
                    }
                ],
            }
        ).encode()


def test_readiness_checks_served_identity_without_inference() -> None:

    api = API()

    Verifier(api).ready(SERVICE)

    assert api.requests == [(5353, "/v1/models", b"")]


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


@pytest.mark.parametrize("fault", ["model", "empty", "truncated", "wrong stream", "malformed"])
def test_verify_rejects_unsupported_response_evidence(fault: str) -> None:

    api = API()
    if fault == "model":
        api.model = "other"
    elif fault == "empty":
        api.content = "  "
    else:
        api.stream = {
            "truncated": b'data: {"choices":[{"delta":{"content":"ok"}}]}\n',
            "wrong stream": (
                b'data: {"model":"foreign","choices":[{"delta":{"content":"ok"}}]}\ndata: [DONE]\n'
            ),
            "malformed": b"data: not-json\ndata: [DONE]\n",
        }[fault]

    results = Verifier(api).verify(SERVICE, ("streaming",), lambda: None)

    check = {"model": "model", "empty": "inference"}.get(fault, "streaming")
    assert dict(results)[check] == "failed"
    if fault == "model":
        assert len(api.requests) == 1


def test_verify_disallows_unadvertised_checks_before_contact() -> None:

    api = API()

    with pytest.raises(Problem) as error:
        Verifier(api).verify(SERVICE, ("tools",), lambda: None)

    assert error.value.reason == Reason.UNSUPPORTED
    assert not api.requests


def test_verify_invalidates_results_if_identity_changes_during_inference() -> None:

    api = API()

    def check() -> None:
        if len(api.requests) >= 2:
            raise Problem(Reason.CHANGED, "Service replaced")

    with pytest.raises(Problem) as error:
        Verifier(api).verify(SERVICE, ("images",), check)

    assert error.value.reason == Reason.CHANGED
    assert len(api.requests) == 2
