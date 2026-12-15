"""CPU-only smoke driver for the isolated wheel, without a development import path."""

import hashlib
import json
import struct
import sys
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from llm_recipes import cli, worker
from llm_recipes.application.catalog import Kind
from llm_recipes.bootstrap import launcher
from llm_recipes.infrastructure.database.catalog import Catalog


def stage_bundle(root: Path) -> str:
    root.mkdir()
    files: list[dict[str, object]] = []
    for name, role, raw in (
        ("Dockerfile", "build", b"FROM scratch"),
        ("start", "helper", b"not executable"),
    ):
        path = root / name
        path.write_bytes(raw)
        path.chmod(0o644)
        files.append(
            {
                "path": name,
                "role": role,
                "size": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "mode": 0o644,
            }
        )
    manifest = {
        "schema": 1,
        "interface": 1,
        "family": "fixture",
        "release": "1.0",
        "platform": "linux/amd64",
        "architecture": "test",
        "features": [],
        "compatibility": "cpu-fixture",
        "bases": [],
        "files": files,
    }
    raw = json.dumps(manifest).encode()
    path = root / "manifest.json"
    path.write_bytes(raw)
    path.chmod(0o644)
    return hashlib.sha256(raw).hexdigest()


def exercise(home: Path) -> None:
    authority = home / "test-authority"
    app = launcher(None, True, authority=authority)
    store = app.store.identity()
    catalog = Catalog(app.store, store)

    def invoke(*args: str) -> dict[str, object]:
        out = StringIO()
        with redirect_stdout(out):
            status = cli.main(["--offline", "--json", *args], authority=authority)
        assert status == 0, out.getvalue()
        value: dict[str, object] = json.loads(out.getvalue())["result"]
        return value

    def approve(key: str, *args: str) -> None:
        review = invoke(*args, "--dry-run")
        assert not review["blockers"]
        assert app.jobs.inspect_submission(key) is None
        receipt = invoke(*args, "--approve", str(review["digest"]), "--submission-id", key)
        assert invoke("jobs", "submission", key) == receipt
        job_id = str(receipt["job_id"])
        # Injected authorities cannot auto-launch the production process.
        assert invoke("jobs", "show", job_id)["state"] == "queued"
        assert worker.main([store, "1", job_id, "1"], authority=authority) == 0
        assert invoke("jobs", "show", job_id)["state"] == "succeeded"

    model = home / "tiny.safetensors"
    header = b'{"w":{"dtype":"F32","shape":[1],"data_offsets":[0,4]}}'
    model.write_bytes(struct.pack("<Q", len(header)) + header + bytes(4))
    approve("reference", "models", "add", str(model))
    (variant,) = catalog.list(Kind.VARIANT)
    assert app.materials(store).variant(variant.id).format == "safetensors"
    assert not catalog.list(Kind.ARTIFACT)[0].ownership

    staged = home / "staged"
    sha = stage_bundle(staged)
    approve("materialize", "runtimes", "install", str(staged), "--digest", sha)
    staged.rename(home / "unavailable")
    (release,) = catalog.list(Kind.RELEASE)
    bundle = app.materials(store).release(release.id)
    assert bundle.source == app.store.roots.data / "bundles" / sha
    assert (bundle.source / "start").read_bytes() == b"not executable"
    assert catalog.list(Kind.INSTALLATION) == ()


if __name__ == "__main__":
    if not __debug__ or not sys.flags.isolated:
        raise SystemExit("Run through scripts/check_distribution.py with assertions enabled")
    assert Path(cli.__file__).is_relative_to(sys.prefix)
    assert Path(sys.argv[1]) == Path.home() == Path.cwd()
    assert Path.home().parent == Path(sys.prefix).parent
    exercise(Path.home())
