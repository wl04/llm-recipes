import socket
from collections.abc import Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from time import monotonic

import pytest

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.loopback import Loopback

MODELS = "/v1/models"
CHAT = "/v1/chat/completions"
OK = b"HTTP/1.1 200 OK\r\n"


@contextmanager
def _server(response: bytes, *, trickle: bytes = b"") -> Iterator[tuple[int, Future[bytes]]]:
    stop = Event()

    def serve() -> bytes:
        client, _ = listener.accept()
        with client:
            client.settimeout(2)
            with client.makefile("rb") as incoming:
                headers = bytearray()
                length = 0
                while line := incoming.readline():
                    headers.extend(line)
                    if line == b"\r\n":
                        break
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":")[1])
                request = bytes(headers) + incoming.read(length)
            client.sendall(response)
            for value in trickle:
                if stop.wait(0.025):
                    break
                try:
                    client.sendall(bytes([value]))
                except BrokenPipeError, ConnectionResetError:
                    break
            return request

    with socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as pool:
        listener.bind(("127.0.0.1", 0))
        listener.settimeout(2)
        listener.listen(1)
        request = pool.submit(serve)
        try:
            yield listener.getsockname()[1], request
        finally:
            stop.set()
        request.result(timeout=2)


@pytest.mark.parametrize(("method", "path", "body"), [("GET", MODELS, b""), ("POST", CHAT, b"{}")])
def test_loopback_sends_only_direct_api_requests_when_proxy_is_configured(
    method: str, path: str, body: bytes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("http_proxy", "http://secret@127.0.0.1:0")
    monkeypatch.setenv("no_proxy", "")
    with _server(OK + b"Content-Length: 2\r\n\r\n{}") as (port, request):
        response = Loopback(timeout=2, limit=2)(port, path, body)

        assert response == b"{}"
        headers, sent = request.result(timeout=2).split(b"\r\n\r\n")
        assert sent == body
        assert headers.startswith(f"{method} {path} HTTP/1.1\r\n".encode())
        assert f"Host: 127.0.0.1:{port}".encode() in headers
        assert b"authorization" not in headers.lower()
        assert b"secret" not in headers
        if body:
            assert b"Content-Type: application/json" in headers
            assert b"Content-Length: 2" in headers


def test_loopback_returns_stream_bytes_when_response_is_chunked() -> None:
    stream = b"data: [DONE]\n\n"
    wire = OK + b"Transfer-Encoding: chunked\r\n\r\n6\r\ndata: \r\n8\r\n[DONE]\n\n\r\n0\r\n\r\n"
    with _server(wire) as (port, _):
        response = Loopback(timeout=2, limit=len(stream))(port, CHAT, b"{}")

    assert response == stream


@pytest.mark.parametrize(
    ("path", "body"),
    [
        (MODELS, b"{}"),
        (CHAT, b""),
        (CHAT, b"secret"),
        (CHAT, b"[]"),
        (CHAT, b'{"long":0}'),
        ("http://secret@127.0.0.1/v1/models", b""),
        ("/v1/models\r\nAuthorization: secret", b""),
    ],
)
def test_loopback_rejects_invalid_request_before_connecting(path: str, body: bytes) -> None:
    with socket.socket() as unused:
        unused.bind(("127.0.0.1", 0))

        with pytest.raises(Problem) as error:
            Loopback(timeout=2, limit=8)(unused.getsockname()[1], path, body)

    assert error.value.reason == Reason.INVALID
    assert "secret" not in str(error.value)


@pytest.mark.parametrize("port", [0, -1, 65536, True])
def test_loopback_refuses_port_when_not_in_tcp_range(port: int) -> None:
    with pytest.raises(Problem) as error:
        Loopback(timeout=2)(port, MODELS, b"")

    assert error.value.reason == Reason.INVALID


@pytest.mark.parametrize(("timeout", "limit"), [(0, 1), (float("inf"), 1), (True, 1), (1, 0)])
def test_loopback_refuses_configuration_when_bounds_are_invalid(timeout: float, limit: int) -> None:
    with pytest.raises(Problem) as error:
        Loopback(timeout=timeout, limit=limit)

    assert error.value.reason == Reason.INVALID


@pytest.mark.parametrize(
    ("wire", "reason"),
    [
        (b"", Reason.UNAVAILABLE),
        (b"HTTP/1.1 302 secret\r\nLocation: http://127.0.0.1:0/secret\r\n\r\n", Reason.FAILED),
        (b"HTTP/1.1 503 secret\r\n\r\nsecret", Reason.FAILED),
        (b"secret\r\n\r\n", Reason.INVALID),
        (OK + b"Content-Length: 3\r\n\r\na", Reason.INVALID),
        (OK + b"Content-Length: -1\r\n\r\n{}", Reason.INVALID),
        (OK + b"Content-Length: 2\r\nContent-Length: 4\r\n\r\n{}", Reason.INVALID),
        (OK + b"Content-Length: 6\r\n\r\nsecret", Reason.INVALID),
        (OK + b"\r\nsecret", Reason.INVALID),
        (OK + b"Transfer-Encoding: chunked\r\n\r\n6\r\nsecret\r\n0\r\n\r\n", Reason.INVALID),
        (OK + b"Transfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n", Reason.INVALID),
        (OK + b"Transfer-Encoding: gzip\r\n\r\n{}", Reason.INVALID),
        (
            OK + b"Content-Length: 2\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n",
            Reason.INVALID,
        ),
    ],
)
def test_loopback_returns_safe_problem_when_response_fails(wire: bytes, reason: Reason) -> None:
    with _server(wire) as (port, _), pytest.raises(Problem) as error:
        Loopback(timeout=2, limit=4)(port, MODELS, b"")

    assert error.value.reason == reason
    assert "secret" not in str(error.value)


def test_loopback_rejects_length_when_decimal_exceeds_parser_bounds() -> None:
    wire = OK + b"Content-Length: " + b"9" * 5000 + b"\r\n\r\n{}"
    with _server(wire) as (port, _), pytest.raises(Problem) as error:
        Loopback(timeout=2, limit=4)(port, MODELS, b"")

    assert error.value.reason == Reason.INVALID


@pytest.mark.parametrize("prefix", [b"", OK + b"X-Slow: ", OK + b"Content-Length: 80\r\n\r\n"])
def test_loopback_enforces_total_deadline_when_peer_trickles_bytes(prefix: bytes) -> None:
    with _server(prefix, trickle=b"x" * 80) as (port, _):
        start = monotonic()
        with pytest.raises(Problem) as error:
            Loopback(timeout=0.25)(port, MODELS, b"")
        elapsed = monotonic() - start

    assert error.value.reason == Reason.UNAVAILABLE
    assert elapsed < 1.5
