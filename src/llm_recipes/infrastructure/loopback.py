"""Bounded, direct HTTP requests to the managed IPv4 loopback API."""

import socket
from collections.abc import Buffer
from dataclasses import dataclass
from http.client import HTTPException, HTTPResponse
from threading import TIMEOUT_MAX
from time import monotonic

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.domain.json_input import document

_HOST = "127.0.0.1"


class _DeadlineSocket(socket.socket):
    """Apply one deadline even to the buffered reads inside HTTPResponse."""

    def __init__(self, deadline: float, limit: int) -> None:
        super().__init__(socket.AF_INET, socket.SOCK_STREAM)
        self.deadline = deadline
        # Allow headers and one-byte chunk framing without unbounded wire overhead.
        self.wire_remaining = 65536 + 6 * limit

    def apply_deadline(self) -> None:
        remaining = self.deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        self.settimeout(remaining)

    def recv_into(self, buffer: Buffer, nbytes: int = 0, flags: int = 0) -> int:
        self.apply_deadline()
        count = super().recv_into(buffer, nbytes, flags)
        self.wire_remaining -= count
        if self.wire_remaining < 0:
            raise Problem(Reason.INVALID, "Excessive API response framing")
        return count


def _request(port: int, path: str, body: bytes, limit: int) -> bytes:
    if type(port) is not int or not 1 <= port <= 65535 or type(body) is not bytes:
        raise Problem(Reason.INVALID, "Invalid loopback API request")
    if path == "/v1/models" and not body:
        headers = "GET /v1/models HTTP/1.1\r\n"
    elif path == "/v1/chat/completions" and body:
        document(body, limit=limit)
        headers = (
            "POST /v1/chat/completions HTTP/1.1\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n"
        )
    else:
        raise Problem(Reason.INVALID, "Unexpected loopback API operation")
    headers += f"Host: {_HOST}:{port}\r\nConnection: close\r\n\r\n"
    return headers.encode("ascii") + body


def _read(response: HTTPResponse, limit: int) -> bytes:
    response.begin()
    if response.status != 200:
        raise Problem(Reason.FAILED, "API request unsuccessful")
    length = response.getheader("Content-Length")
    encoding = response.getheader("Transfer-Encoding")
    if response.headers.defects or (encoding is not None and encoding.lower() != "chunked"):
        raise Problem(Reason.INVALID, "Invalid API response framing")
    if length is not None and (
        encoding is not None
        or not length.isdecimal()
        or response.length is None
        or response.length > limit
    ):
        raise Problem(Reason.INVALID, "Invalid API response length")
    payload = response.read(limit + 1)
    if not payload or len(payload) > limit or response.length:
        raise Problem(Reason.INVALID, "Invalid API response size")
    return payload


@dataclass(frozen=True, slots=True)
class Loopback:
    """Limit each request and response body in bytes and each exchange in seconds."""

    timeout: float = 60.0
    limit: int = 1048576

    def __post_init__(self) -> None:
        if type(self.timeout) not in (int, float) or not 0 < self.timeout <= TIMEOUT_MAX:
            raise Problem(Reason.INVALID, "Invalid loopback request timeout")
        if type(self.limit) is not int or self.limit <= 0:
            raise Problem(Reason.INVALID, "Invalid loopback body limit")

    def __call__(self, port: int, path: str, body: bytes) -> bytes:
        deadline = monotonic() + self.timeout
        request = _request(port, path, body, self.limit)
        try:
            with _DeadlineSocket(deadline, self.limit) as client:
                client.apply_deadline()
                client.connect((_HOST, port))
                client.apply_deadline()
                client.sendall(request)
                with HTTPResponse(client) as response:
                    payload = _read(response, self.limit)
                client.apply_deadline()
        except OSError as error:
            raise Problem(Reason.UNAVAILABLE, "Loopback API unavailable or interrupted") from error
        except (HTTPException, ValueError, OverflowError) as error:
            raise Problem(Reason.INVALID, "Malformed loopback API response") from error
        return payload
