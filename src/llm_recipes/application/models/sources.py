"""Explicit, public HTTPS inputs. URLs are not an integrity authority."""

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.domain.json_input import document, fields, positive_integer


@dataclass(frozen=True, slots=True)
class PinnedFile:
    name: str
    url: str
    size: int
    sha256: str

    def __post_init__(self) -> None:
        if (
            not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,239}", self.name)
            or not re.fullmatch("[0-9a-f]{64}", self.sha256)
            or type(self.size) is not int
            or not 0 < self.size < 2**63
            or not re.fullmatch(r"https://[A-Za-z0-9.-]+/[A-Za-z0-9_./~-]{1,2048}", self.url)
            or any(part in (".", "..", "") for part in urlsplit(self.url).path.split("/")[1:])
        ):
            raise Problem(Reason.INVALID, "Invalid pinned HTTPS file")


def read_manifest(raw: bytes) -> tuple[PinnedFile, ...]:
    obj = fields(document(raw), {"schema", "files"}, "model source")
    entries = obj["files"]
    if positive_integer(obj["schema"], "schema") != 1:
        raise Problem(Reason.UNSUPPORTED, "Incompatible model manifest")
    if not isinstance(entries, list) or not 1 <= len(entries) <= 4096:
        raise Problem(Reason.INVALID, "Expected a bounded model file set")
    files = []
    seen: set[str] = set()
    destinations: set[str] = set()
    for index, entry in enumerate(entries):
        row = fields(entry, {"name", "url", "size", "sha256"}, f"files[{index}]")
        name, url, sha = row["name"], row["url"], row["sha256"]
        if (
            not isinstance(name, str)
            or not isinstance(url, str)
            or not isinstance(sha, str)
            or name.casefold() in seen
            or sha in destinations
        ):
            raise Problem(Reason.INVALID, "Missing or ambiguous model file")
        seen.add(name.casefold())
        destinations.add(sha)
        files.append(PinnedFile(name, url, positive_integer(row["size"], "size"), sha))
    return tuple(files)
