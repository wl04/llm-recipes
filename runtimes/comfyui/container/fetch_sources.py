"""Extract the locked ComfyUI source and verify the dependency lock before installation."""

import hashlib
import json
import shutil
import tarfile
import tempfile
from pathlib import Path
from urllib.request import urlopen


def main(destination: Path = Path("/opt/src")) -> None:
    try:
        lock = json.loads(Path("versions.lock.json").read_text())
        source = lock["sources"]["ComfyUI"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise ValueError(f"Invalid ComfyUI build lock: {error}") from error
    if (
        hashlib.sha256(Path("requirements.lock").read_bytes()).hexdigest()
        != lock["requirements_sha256"]
    ):
        raise ValueError("ComfyUI dependency lock SHA-256 mismatch")
    revision = source["revision"]
    repo = source["repository"].removeprefix("https://github.com/")
    url = f"https://codeload.github.com/{repo}/tar.gz/{revision}"
    destination.mkdir(parents=True, exist_ok=True)
    with (
        tempfile.TemporaryFile() as archive,
        urlopen(url, timeout=60) as response,
    ):
        shutil.copyfileobj(response, archive)
        archive.seek(0)
        if hashlib.file_digest(archive, "sha256").hexdigest() != source["archive_sha256"]:
            raise ValueError("ComfyUI source archive SHA-256 mismatch")
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode="r:gz") as tar:
            for member in tar:
                tar.extract(member, destination, filter="data")
    (destination / f"ComfyUI-{revision}").rename(destination / "ComfyUI")


if __name__ == "__main__":
    main()
