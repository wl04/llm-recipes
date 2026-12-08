"""Download verified model files and prepare Strata packs in an external directory."""

import argparse
import ast
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
from typing import Any

from mtp_source import shared_source, tensor_hashes
from recipe_config import recipe_paths, release_key

RUNTIME = Path(__file__).resolve().parents[1]


def verify(path: Path, size: int, digest: str) -> None:
    """Check both the expected size and SHA-256; preserve invalid files for inspection."""
    if path.stat().st_size != size:
        raise ValueError(f"Size mismatch: {path}; expected {size} bytes")
    print(f"Verifying {path.name}…", flush=True)
    with path.open("rb") as source:
        actual = hashlib.file_digest(source, "sha256").hexdigest()
    if actual != digest:
        raise ValueError(f"SHA-256 checksum mismatch: {path}; move the file aside before retrying")


def download(url: str, path: Path, size: int, digest: str, data_root: Path | None = None) -> None:
    """Resume into a .part file, then atomically publish only verified bytes."""
    from model_artifacts import reuse_download

    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        verify(path, size, digest)
        return
    partial = path.with_name(path.name + ".part")
    offset = partial.stat().st_size if partial.exists() else 0
    if offset > size:
        raise ValueError(f"Oversized partial download: {partial}")
    if offset < size:
        if data_root is not None and reuse_download(data_root, path, size, digest):
            partial.unlink(missing_ok=True)
            return
        headers = {"Range": f"bytes={offset}-"} if offset else {}
        request = urllib.request.Request(url, headers=headers)
        print(f"Downloading {path.name}: {offset:,}/{size:,} bytes", flush=True)
        # The lock supplies only the path segment; scheme and host stay literal.
        with urllib.request.urlopen(request, timeout=120) as response:
            if offset and (
                response.status != 206
                or response.headers.get("Content-Range") != f"bytes {offset}-{size - 1}/{size}"
            ):
                raise ValueError(f"Server did not honor the resume range for {path.name}")
            with partial.open("ab" if offset else "wb") as output:
                reported = offset
                while block := response.read(8 * 1024 * 1024):
                    if offset + len(block) > size:
                        raise ValueError(f"Response exceeds locked file size: {path.name}")
                    output.write(block)
                    offset += len(block)
                    if offset - reported >= 1024**3:
                        print(f"{path.name}: {offset:,}/{size:,} bytes", flush=True)
                        reported = offset
    verify(partial, size, digest)
    partial.replace(path)


def pinned_mtp_revision(source: Path) -> str:
    """Read the downloader's literal revision without executing upstream code."""
    for node in ast.parse(source.read_text()).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "PINNED_REVISION"
            for target in node.targets
        ):
            value = ast.literal_eval(node.value)
            if isinstance(value, str):
                return value
    raise ValueError("Pinned MTP revision missing from the image")


def pack_arguments(lock: dict[str, Any], root: Path, output: Path | None = None) -> list[str]:
    """Select the first shard for any split count and the locked conversion options."""
    from model_artifacts import strata_pack_path

    first = [item for item in lock["files"] if re.search(r"-00001-of-\d{5}\.gguf$", item["path"])]
    if len(first) != 1:
        raise ValueError("Model lock must contain exactly one first shard")
    args = [
        "--gguf",
        str(root / "models" / first[0]["path"]),
        "--out",
        str((output or root) / strata_pack_path(lock)),
    ]
    if lock.get("pack", {}).get("compat_bf16", False):
        args.append("--compat-bf16")
    return args


def quantize_projector(source: Path, output: Path) -> None:
    """Build the CPU quantizer from the image's pinned llama.cpp checkout."""
    with tempfile.TemporaryDirectory(prefix="llama-quantize-") as build:
        subprocess.run(
            [
                "cmake",
                "-S",
                "/opt/src/llama_cpp",
                "-B",
                build,
                "-G",
                "Ninja",
                "-DCMAKE_BUILD_TYPE=Release",
                "-DGGML_CUDA=OFF",
                "-DGGML_HIP=OFF",
                "-DLLAMA_BUILD_TOOLS=ON",
                "-DLLAMA_BUILD_TESTS=OFF",
                "-DLLAMA_BUILD_SERVER=OFF",
            ],
            check=True,
        )
        subprocess.run(
            ["cmake", "--build", build, "--target", "llama-quantize", "--parallel", "4"],
            check=True,
        )
        subprocess.run([Path(build) / "bin/llama-quantize", source, output, "Q8_0"], check=True)


def prepare_projector(projector: dict[str, Any], data_root: Path) -> None:
    """Publish one verified CPU projector shared by recipes using the same conversion."""
    target = data_root / projector["path"]
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.with_suffix(".lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if target.exists():
            verify(target, projector["size_bytes"], projector["sha256"])
            return
        with tempfile.TemporaryDirectory(dir=target.parent) as stage:
            partial = Path(stage) / target.name
            quantize_projector(target.with_name(projector["source"]), partial)
            verify(partial, projector["size_bytes"], projector["sha256"])
            partial.replace(target)


def prepare_weights(root: Path, lock: dict[str, Any], projector: dict[str, Any] | None) -> None:
    """Prepare published GGUF files, verifying any existing files before reuse."""
    for item in lock["files"]:
        path = root / "models" / item["path"]
        url = (
            f"https://huggingface.co/{item.get('repository', lock['repository'])}/resolve/"
            f"{item.get('revision', lock['revision'])}/{item['path']}"
        )
        if projector and item["path"] == projector["source"]:
            if (root.parents[1] / projector["path"]).is_file():
                continue
            path = (root.parents[1] / projector["path"]).with_name(path.name)
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.with_suffix(".lock").open("a") as guard:
                fcntl.flock(guard, fcntl.LOCK_EX)
                download(url, path, item["size_bytes"], item["sha256"], root.parents[1])
        else:
            download(url, path, item["size_bytes"], item["sha256"], root.parents[1])


def prepare(
    recipe: Path,
    root: Path,
    *,
    donor: str | None = None,
    allow_copy: bool = False,
    verify_local: bool = False,
) -> None:
    """Prepare the locked target, CPU projector, tokenizer, and Q2_0 MTP runtime."""
    from model_artifacts import strata_pack_path

    config, _ = recipe_paths(recipe)
    lock = json.loads((config / "models.lock.json").read_text())
    # The projector has its own checksum and is independent of the pack and MTP receipt.
    projector = lock.pop("projector", None)
    key = release_key(config)
    pins = RUNTIME / "releases" / key if key else RUNTIME
    versions = json.loads((pins / "container/versions.lock.json").read_text())
    if json.loads(Path("/opt/build/versions.lock.json").read_text()) != versions:
        raise ValueError("Image lock differs from the runtime; rebuild the image")
    tools = Path("/opt/src/strata/tools")
    if pinned_mtp_revision(tools / "mtp_fetch.py") != lock["mtp"]["revision"]:
        raise ValueError("MTP revision differs from the pinned upstream downloader")
    if donor is not None and root.resolve() != root:
        raise ValueError(f"Redirected recipe model directory: {root}")
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".prepare.lock").open("w") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        environment = dict(
            os.environ,
            STRATA_GGUF_PY="/opt/src/llama_cpp/gguf-py",
            STRATA_MTP_REVISION=lock["mtp"]["revision"],
            STRATA_ALLOW_UNPINNED="0",
            STRATA_SOURCE="huggingface",
            HF_ENDPOINT="https://huggingface.co",
        )

        def run(script: str, *args: str) -> None:
            subprocess.run(
                [sys.executable, str(tools / script), *args], env=environment, check=True
            )

        if donor is not None:
            from reuse_artifacts import LocalPreparation

            if not key:
                raise ValueError("Local upgrade preparation requires a versioned candidate")
            local = LocalPreparation(
                root,
                key,
                donor,
                lock,
                projector,
                versions,
                tools,
                tensor_hashes(tools / "mtp_fetch.py"),
                allow_copy=allow_copy,
                verify=verify_local,
            )
            local.prepare(run, lambda output: pack_arguments(lock, root, output), prepare_projector)
            return
        final = root / "prepared" / key if key else root
        if key and final.exists():
            validate_outputs(final, strata_pack_path(lock))
            saved = json.loads((final / "prepared.json").read_text())
            if saved.get("models") != lock or saved.get("image") != versions:
                raise ValueError(f"Conflicting preparation at {final}")
            prepare_weights(root, lock, projector)
            if projector:
                prepare_projector(projector, root.parents[1])
            print(f"Reusing {final}", flush=True)
            return
        output = final.with_name("." + key + ".partial") if key else root
        if key and (output.resolve() != output or final.resolve() != final):
            raise ValueError(
                "Versioned preparation directory must be inside the recipe data directory"
            )
        if key:
            marker = output / "preparing.json"
            inputs = {"models": lock, "image": versions}
            if output.exists():
                previous = json.loads(marker.read_text()) if marker.exists() else {}
                if previous == {**inputs, "mode": "local"}:
                    shutil.rmtree(output)
                elif previous != inputs and any(output.iterdir()):
                    raise ValueError(f"Different preparation already in progress at {output}")
            output.mkdir(parents=True, exist_ok=True)
            marker.write_text(json.dumps(inputs) + "\n")
        receipt = output / "prepared.json"
        prepare_weights(root, lock, projector)
        receipt.unlink(missing_ok=True)
        if not key:
            # Converters must never open a hard-linked donor payload for writing.
            outputs = [output / strata_pack_path(lock), output / "mtp/rt"]
            if any(path.resolve() != path for path in outputs):
                raise ValueError(f"Redirected preparation output under {output}")
            for path in outputs:
                if path.exists():
                    shutil.rmtree(path)
            (output / "mtp/mtp-q2_0.gguf").unlink(missing_ok=True)
        run("iq_pack.py", *pack_arguments(lock, root, output))
        mtp = output / "mtp"
        source = shared_source(
            root.parents[1],
            lock["mtp"]["repository"],
            lock["mtp"]["revision"],
            tensor_hashes(tools / "mtp_fetch.py"),
            lambda partial: run("mtp_fetch.py", "fetch", "--out", str(partial)),
        )
        mtp.mkdir(exist_ok=True)
        intermediate = mtp / "mtp-q2_0.gguf"
        run(
            "mtp_pack.py",
            "--src",
            str(source),
            "--experts",
            lock["mtp"]["expert_quantization"],
            "--out",
            str(intermediate),
        )
        run("mtp_rt.py", "--gguf", str(intermediate), "--out", str(mtp / "rt"))
        shutil.copyfile(
            tools.parent / "data" / lock["mtp"]["draft_vocabulary"], mtp / "rt/draft_vocab.bin"
        )
        validate_outputs(output, strata_pack_path(lock))
        if projector:
            prepare_projector(projector, root.parents[1])
        temporary = receipt.with_suffix(".tmp")
        temporary.write_text(json.dumps({"models": lock, "image": versions}, indent=2) + "\n")
        temporary.replace(receipt)
        if key:
            output.rename(final)
            (final / "preparing.json").unlink(missing_ok=True)
        print(
            f"Prepared Strata model, tokenizer, MTP, and CPU vision files under {root}", flush=True
        )


def validate_outputs(root: Path, pack_path: Path) -> None:
    pack = root / pack_path
    mtp = root / "mtp"
    required = [
        pack / "native_experts.txt",
        pack / "index.txt",
        pack / "dense.bin",
        pack / "tokenizer/chat_template.jinja",
        pack / "tokenizer/vocab.json",
        pack / "tokenizer/tokenizer.json",
        mtp / "rt/experts.bin",
        mtp / "rt/dense.bin",
        mtp / "rt/dense.txt",
        mtp / "rt/draft_vocab.bin",
    ]
    for path in required:
        if not path.is_file() or path.stat().st_size == 0:
            raise ValueError(f"Missing preparation output: {path}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--runtime-image", help="Local image with the selected runtime lock")
    parser.add_argument(
        "--models",
        type=Path,
        default=Path(os.environ.get("LLM_RECIPES_HOME", "").strip() or Path.home() / "llm-recipes"),
    )
    parser.add_argument("--recipe", type=Path, required=True, help="recipe directory")
    parser.add_argument("--inside-container", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--local-only", action="store_true", help="Prepare without networking")
    parser.add_argument("--donor", default="base", help=argparse.SUPPRESS)
    parser.add_argument("--allow-copy", action="store_true")
    parser.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    recipe = args.recipe.expanduser().resolve()
    try:
        config, folder = recipe_paths(recipe)
        if args.inside_container:
            sys.path.append("/repo-scripts")
            prepare(
                recipe,
                Path("/models") / folder,
                donor=args.donor if args.local_only else None,
                allow_copy=args.allow_copy,
                verify_local=args.verify,
            )
            return 0
        models = args.models.expanduser().resolve()
        if any(char in str(models) + str(recipe) + str(RUNTIME) for char in (",", "\n")):
            raise ValueError("Mount paths must not contain commas or newlines")
        models.mkdir(parents=True, exist_ok=True)
        (models / ".cache").mkdir(exist_ok=True)
        key = release_key(config)
        pins = RUNTIME / "releases" / key if key else RUNTIME
        manifest = json.loads((pins / "runtime.json").read_text())
        image = manifest["image"] if args.runtime_image is None else args.runtime_image
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./:@-]*", image):
            raise ValueError("invalid image reference")
        command = [
            "sudo",
            "docker",
            "run",
            "--rm",
            *(["--network=none", "--pull=never"] if args.local_only else []),
            "--init",
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            "--env",
            "HOME=/tmp",
            "--env",
            "XDG_CACHE_HOME=/cache",
            "--mount",
            f"type=bind,src={recipe},dst=/recipes/{recipe.name},readonly",
            "--mount",
            f"type=bind,src={RUNTIME},dst=/runtime,readonly",
            "--mount",
            f"type=bind,src={models},dst=/models",
            "--mount",
            f"type=bind,src={models / '.cache'},dst=/cache",
            "--mount",
            f"type=bind,src={RUNTIME.parents[1] / 'scripts'},dst=/repo-scripts,readonly",
            image,
            "python3",
            "/runtime/scripts/prepare_models.py",
            "--recipe",
            f"/recipes/{recipe.name}",
            "--inside-container",
            *(["--local-only", "--donor", args.donor] if args.local_only else []),
            *(["--allow-copy"] if args.allow_copy else []),
            *(["--verify"] if args.verify else []),
        ]
        return subprocess.run(command, check=False).returncode
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Preparation failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
