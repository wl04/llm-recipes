"""Stream explicit HTTPS resources without ambient cookies, redirects or credentials."""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import HTTPException, HTTPSConnection
from typing import Protocol
from urllib.parse import urlsplit

from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.domain.contracts import Problem, Reason


class Reader(Protocol):
    def read(self, size: int, /) -> bytes: ...


@dataclass(frozen=True)
class Response:
    status: int
    content_range: str
    length: int | None
    body: Reader

    def require(self, file: PinnedFile, offset: int) -> None:
        if self.status in (401, 403):
            raise Problem(Reason.DENIED, "Gated model; provide verified local files", file.name)
        span = f"bytes {offset}-{file.size - 1}/{file.size}" if offset else ""
        if (
            self.status != (206 if offset else 200)
            or self.content_range != span
            or self.length not in (None, file.size - offset)
        ):
            raise Problem(Reason.FAILED, "Unexpected download response or range", file.name)


@contextmanager
def https(file: PinnedFile, offset: int) -> Iterator[Response]:
    target = urlsplit(file.url)
    connection = HTTPSConnection(target.netloc, timeout=15)
    try:
        headers = {"Range": f"bytes={offset}-"} if offset else {}
        connection.request("GET", target.path, headers=headers)
        with connection.getresponse() as response:
            if response.getheader("Content-Encoding", "identity") != "identity":
                raise Problem(Reason.FAILED, "Unsupported content encoding", file.name)
            length = response.getheader("Content-Length")
            yield Response(
                response.status,
                response.getheader("Content-Range", ""),
                int(length) if length is not None else None,
                response,
            )
    except (HTTPException, ValueError, OSError) as exc:
        raise Problem(Reason.FAILED, "Transfer interrupted", file.name, "Review retry") from exc
    finally:
        connection.close()
