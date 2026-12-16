"""Fetch the two source archives during image construction, never during conversion."""

import hashlib
import json
import tarfile
import tempfile
from contextlib import closing
from http.client import HTTPSConnection
from pathlib import Path

LOCK_SHA256 = "2e6275768d29e1635b71bb49ae13a12d649d89f81d0a87f45d0b38df0be9fa9e"


def extract_verified(archive: Path, destination: Path, expected: str) -> None:
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
            raise ValueError("Strata build source checksum mismatch")
    with tempfile.TemporaryDirectory(dir=destination.parent) as temporary:
        with tarfile.open(archive) as source:
            source.extractall(temporary, filter="data")
        (root,) = Path(temporary).iterdir()
        if root.is_symlink() or not root.is_dir():
            raise ValueError("Expected a physical source archive root")
        root.rename(destination)


def fetch(repository: str, revision: str, digest: str, destination: Path) -> None:
    with tempfile.TemporaryDirectory() as temporary:
        archive = Path(temporary) / "source.tar.gz"
        with closing(HTTPSConnection("codeload.github.com", timeout=120)) as conn:
            conn.request("GET", f"/{repository}/tar.gz/{revision}")
            with conn.getresponse() as response, archive.open("xb") as output:
                if response.status != 200:
                    raise ValueError("Source archive request failed")
                while block := response.read(1 << 20):
                    if output.tell() + len(block) > 1 << 30:
                        raise ValueError("Source archive exceeds build limit")
                    output.write(block)
        extract_verified(archive, destination, digest)


def main() -> None:
    raw = Path("/opt/build/versions.lock.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != LOCK_SHA256:
        raise ValueError("Unexpected Strata source pins")
    sources = json.loads(raw)["sources"]
    root = Path("/opt/src")
    root.mkdir(exist_ok=True)
    for name, directory in (("strata", "strata-source"), ("llama_cpp", "llama_cpp")):
        spec = sources[name]
        fetch(spec["repository"], spec["revision"], spec["sha256"], root / directory)

    # v0.2.28 passes this literal to fprintf; '% s' consumes a missing argument.
    program = root / "strata-source/engine/src/program/generate.cpp"
    text = program.read_bytes()
    literal = b"Decode about 3% slower with the model mostly cached"
    if text.count(literal) != 1:
        raise ValueError("Unexpected Strata help string")
    program.write_bytes(text.replace(literal, literal.replace(b"%", b"%%")))
    terminal = root / "strata-source/terminal"
    (root / "strata").symlink_to(terminal, target_is_directory=True)
    (terminal / "BUILD_ID").write_text(sources["strata"]["revision"][:9] + "\n")
    for name in (
        "tools/iq_pack.py",
        "tools/mtp_pack.py",
        "tools/mtp_rt.py",
        "tools/mtp_fetch.py",
        "data/draft_vocab.bin",
        "data/expert-profile.bin",
    ):
        if not (terminal / name).is_file():
            raise ValueError(f"Missing Strata build input: {name}")


if __name__ == "__main__":
    main()
