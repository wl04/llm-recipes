"""Fetch the two pinned GitHub archives at image build time only."""

import hashlib
import json
import shutil
import tarfile
import tempfile
import urllib.request
from pathlib import Path


def main() -> None:
    lock = json.loads(Path("/opt/build/versions.lock.json").read_bytes())
    destination = Path("/opt/src")
    destination.mkdir(parents=True, exist_ok=True)
    for name, source in lock["sources"].items():
        repository = source["repository"].removeprefix("https://github.com/")
        url = f"https://codeload.github.com/{repository}/tar.gz/{source['revision']}"
        with tempfile.TemporaryDirectory(dir=destination) as work:
            archive = Path(work) / "source.tar.gz"
            with urllib.request.urlopen(url, timeout=120) as response, archive.open("xb") as stream:
                shutil.copyfileobj(response, stream)
            with archive.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != source["archive_sha256"]:
                    raise RuntimeError(f"Archive checksum mismatch for {name}")
            output = Path(work) / "unpacked"
            with tarfile.open(archive) as tar:
                tar.extractall(output, filter="data")
            (root,) = output.iterdir()
            if not root.is_dir() or root.is_symlink() or (destination / name).exists():
                raise RuntimeError(f"Unexpected archive layout for {name}")
            root.rename(destination / name)


if __name__ == "__main__":
    main()
