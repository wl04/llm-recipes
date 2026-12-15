"""Reviewed Pi provider identity and hash-only file changes."""

import re
from dataclasses import dataclass, field

from llm_recipes.domain.contracts import Problem, Reason, digest

OPERATIONS = ("clients.pi", "endpoints.release", "endpoints.rebind", "endpoints.reconcile")


def provider_port(key: str) -> int:
    match = re.fullmatch(r"llm-recipes-([1-9][0-9]{0,4})", key)
    if not match or int(match[1]) > 65535:
        raise Problem(Reason.INVALID, "Invalid managed Pi provider key")
    return int(match[1])


@dataclass(frozen=True, slots=True)
class Entry:
    port: int
    served_id: str = field(repr=False)
    context: int
    output_limit: int | None
    images: bool

    def __post_init__(self) -> None:
        if (
            type(self.port) is not int
            or not 1 <= self.port <= 65535
            or not isinstance(self.served_id, str)
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", self.served_id)
            or type(self.context) is not int
            or self.context < 1
            or (
                self.output_limit is not None
                and (type(self.output_limit) is not int or self.output_limit < 1)
            )
            or type(self.images) is not bool
        ):
            raise Problem(Reason.INVALID, "Invalid Pi model or endpoint")

    def provider(self) -> dict[str, object]:
        model: dict[str, object] = {
            "id": self.served_id,
            "input": ["text", "image"] if self.images else ["text"],
            "contextWindow": self.context,
        }
        if self.output_limit is not None:
            model["maxTokens"] = self.output_limit
        return {
            "baseUrl": f"http://127.0.0.1:{self.port}/v1",
            "api": "openai-completions",
            "apiKey": "local",
            "models": [model],
        }

    @property
    def fingerprint(self) -> str:
        return digest(self.provider())


@dataclass(frozen=True, slots=True)
class Change:
    """An empty provider fingerprint denotes absence; revision binds the source file."""

    key: str
    before: str
    after: str
    revision: str
    changes: str

    def __post_init__(self) -> None:
        provider_port(self.key)
        for value in (self.before, self.after, self.revision, self.changes):
            if not re.fullmatch("[0-9a-f]{64}", value) and value != "":
                raise Problem(Reason.INVALID, "Invalid Pi change fingerprint")
        if not self.revision or not self.changes or not (self.before or self.after):
            raise Problem(Reason.INVALID, "Missing Pi change fingerprint")
