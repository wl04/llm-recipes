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
from collections.abc import Callable
from pathlib import Path
from typing import Any

from mtp_source import shared_source, tensor_hashes
from recipe_config import recipe_paths, release_key

RUNTIME = Path(__file__).resolve().parents[1]


def read_metadata(path: Path, *, expected_sha256: str | None = None) -> dict[str, Any]:
    try:
        if expected_sha256 is None:
            payload = json.loads(path.read_text())
        else:
            contents = path.read_bytes()
            if hashlib.sha256(contents).hexdigest() != expected_sha256:
                raise ValueError(f"Model lock changed after preview: {path}")
            payload = json.loads(contents)
    except (OSError, ValueError) as error:
        raise ValueError(f"Cannot read Strata metadata at {path}: {error}") from error
    if not isinstance(payload, dict):
        raise ValueError(f"Strata metadata is not an object: {path}")
    return payload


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
    from model_artifacts import artifact_path, source_bundle, strata_pack_path

    first = [item for item in lock["files"] if re.search(r"-00001-of-\d{5}\.gguf$", item["path"])]
    if len(first) != 1:
        raise ValueError("Model lock must contain exactly one first shard")
    args = [
        "--gguf",
        str(artifact_path(source_bundle(root.parents[1], lock["model_id"]), first[0]["path"])),
        "--out",
        str((output or root / "prepared/base") / strata_pack_path(lock)),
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


def prepare_projector(projector: dict[str, Any], root: Path) -> None:
    """Publish the recipe's CPU projector from the shared locked BF16 source."""
    from model_artifacts import artifact_path, source_bundle
    from paths import create_managed_directory
    from strata_downloads import verify

    target = artifact_path(root / "prepared", projector["path"])
    bundle = source_bundle(root.parents[1], projector["model_id"])
    source = artifact_path(bundle, projector["source"])
    create_managed_directory(target.parent)
    with target.with_suffix(".lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        if target.exists():
            verify(target, projector["size_bytes"], projector["sha256"])
            return
        with tempfile.TemporaryDirectory(dir=target.parent) as stage:
            partial = Path(stage) / target.name
            quantize_projector(source, partial)
            verify(partial, projector["size_bytes"], projector["sha256"])
            target.hardlink_to(partial)


def prepare_weights(
    root: Path,
    lock: dict[str, Any],
    projector: dict[str, Any] | None,
    *,
    use_vision: bool = True,
    approved_downloads: frozenset[str] | None = None,
) -> None:
    """Verify existing GGUF files and fetch only authorized missing inputs."""
    from model_artifacts import strata_weight_sources
    from paths import create_managed_directory
    from strata_downloads import download

    data_root = root.parents[1]
    for path, item in strata_weight_sources(root, lock, projector, use_vision=use_vision):
        relative = path.relative_to(data_root).as_posix()
        allowed = approved_downloads is None or relative in approved_downloads
        if not allowed and not path.is_file():
            raise ValueError(f"Unapproved download {path}; preview again")
        url = (
            f"https://huggingface.co/{item.get('repository', lock['repository'])}/resolve/"
            f"{item.get('revision', lock['revision'])}/{item['path']}"
        )
        create_managed_directory(path.parent)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            download(url, path, item["size_bytes"], item["sha256"], allow_download=allowed)
        finally:
            os.close(directory)


def fetch_candidate_mtp(
    models: Path,
    lock: dict[str, Any],
    image_versions: dict[str, Any],
    strata_source_sha256: str,
    tool: Path,
) -> None:
    """Fetch locked tensors without executing the source tool from the reviewed image."""
    from strata_mtp_fetch import fetch_mtp_tensors
    from strata_mtp_pin import reviewed_tensor_hashes

    source = lock["mtp"]
    repo, revision = source["repository"], source["revision"]
    if image_versions["sources"]["strata"]["sha256"] != strata_source_sha256:
        raise ValueError("MTP fetch tool source differs from the candidate build")
    hashes = reviewed_tensor_hashes(tool.read_text(), repo, revision)

    def fetch(stage: Path) -> None:
        fetch_mtp_tensors(stage, repo, revision, hashes)

    shared_source(models, repo, revision, hashes, fetch, stage_pin=strata_source_sha256)


def _prepare_mtp(
    mtp: Path,
    root: Path,
    lock: dict[str, Any],
    tools: Path,
    run: Callable[..., None],
    *,
    approved_downloads: frozenset[str] | None,
) -> None:
    from model_artifacts import strata_mtp_cache

    data_root = root.parents[1]
    cache = strata_mtp_cache(data_root, lock["repository"], lock["revision"])

    tool = tools / "mtp_fetch.py"
    repository, revision = lock["repository"], lock["revision"]
    download_approved = (
        approved_downloads is not None
        and cache.relative_to(data_root).as_posix() in approved_downloads
    )
    if download_approved:
        from strata_mtp_pin import reviewed_tensor_hashes

        hashes = reviewed_tensor_hashes(tool.read_text(), repository, revision)
    else:
        hashes = tensor_hashes(tool)

    def fetch(partial: Path) -> None:
        if approved_downloads is None:
            run("mtp_fetch.py", "fetch", "--out", str(partial))
            return
        if not download_approved:
            raise ValueError(f"Unapproved MTP tensor download {cache}; preview again")
        from strata_mtp_fetch import fetch_mtp_tensors

        fetch_mtp_tensors(partial, repository, revision, hashes)

    source = shared_source(data_root, repository, revision, hashes, fetch)
    mtp.mkdir(exist_ok=True)
    intermediate = mtp / "mtp-q2_0.gguf"
    run(
        "mtp_pack.py",
        "--src",
        str(source),
        "--experts",
        lock["expert_quantization"],
        "--out",
        str(intermediate),
    )
    run("mtp_rt.py", "--gguf", str(intermediate), "--out", str(mtp / "rt"))
    shutil.copyfile(tools.parent / "data" / lock["draft_vocabulary"], mtp / "rt/draft_vocab.bin")


def prepare(
    recipe: Path,
    root: Path,
    *,
    runtime_pin: str | None = None,
    donor: str | None = None,
    allow_copy: bool = False,
    verify_local: bool = False,
    use_draft: bool = True,
    use_vision: bool = True,
    approved_downloads: frozenset[str] | None = None,
    model_lock_sha256: str | None = None,
) -> None:
    """Prepare the locked target, CPU projector, tokenizer, and Q2_0 MTP runtime."""
    if donor is not None and not (use_draft and use_vision):
        raise ValueError("Local upgrade preparation requires the full artifact set")
    from model_artifacts import artifact_path, staged_preparation, strata_pack_path

    config, _ = recipe_paths(recipe, runtime_pin)
    lock = read_metadata(config / "models.lock.json", expected_sha256=model_lock_sha256)
    # The projector has its own checksum and is independent of the pack and MTP receipt.
    projector = lock.pop("projector", None)
    key = release_key(config, runtime_pin)
    pins = RUNTIME / "releases" / key if key else RUNTIME
    versions = read_metadata(pins / "container/versions.lock.json")
    if read_metadata(Path("/opt/build/versions.lock.json")) != versions:
        raise ValueError("Image lock differs from the runtime; rebuild the image")
    tools = Path("/opt/src/strata/tools")
    if use_draft and pinned_mtp_revision(tools / "mtp_fetch.py") != lock["mtp"]["revision"]:
        raise ValueError("MTP revision differs from the pinned upstream downloader")
    if root.resolve() != root:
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
        final = artifact_path(root, f"prepared/{key or 'base'}")
        pack = strata_pack_path(lock)
        saved_path = artifact_path(final, "prepared.json")
        if final.exists():
            saved = read_metadata(saved_path)
            if saved.get("models") != lock or saved.get("image") != versions:
                raise ValueError(f"Conflicting preparation at {final}")
            validate_outputs(final, pack, use_draft=False)
            prepare_weights(
                root,
                lock,
                projector,
                use_vision=use_vision,
                approved_downloads=approved_downloads,
            )
            mtp = artifact_path(final, "mtp")
            if use_draft and not mtp.exists():
                owner = {"models": lock, "image": versions, "stage": "mtp"}
                with staged_preparation(mtp, owner) as partial:
                    _prepare_mtp(
                        partial,
                        root,
                        lock["mtp"],
                        tools,
                        run,
                        approved_downloads=approved_downloads,
                    )
                    _validate_files(_mtp_outputs(partial))
            validate_outputs(final, pack, use_draft=use_draft)
            if projector and use_vision:
                prepare_projector(projector, root)
            print(f"Reusing {final}", flush=True)
            return
        inputs = {"models": lock, "image": versions}
        with staged_preparation(final, inputs) as output:
            prepare_weights(
                root,
                lock,
                projector,
                use_vision=use_vision,
                approved_downloads=approved_downloads,
            )
            run("iq_pack.py", *pack_arguments(lock, root, output))
            if use_draft:
                _prepare_mtp(
                    output / "mtp",
                    root,
                    lock["mtp"],
                    tools,
                    run,
                    approved_downloads=approved_downloads,
                )
            validate_outputs(output, pack, use_draft=use_draft)
            if projector and use_vision:
                prepare_projector(projector, root)
            (output / "prepared.json").write_text(json.dumps(inputs, indent=2) + "\n")
        print(
            f"Prepared Strata model, tokenizer, MTP, and CPU vision files under {root}", flush=True
        )


def validate_outputs(root: Path, pack_path: Path, *, use_draft: bool = True) -> None:
    pack = root / pack_path
    required = [
        pack / "native_experts.txt",
        pack / "index.txt",
        pack / "dense.bin",
        pack / "tokenizer/chat_template.jinja",
        pack / "tokenizer/vocab.json",
        pack / "tokenizer/tokenizer.json",
    ]
    if use_draft:
        required.extend(_mtp_outputs(root / "mtp"))
    _validate_files(required)


def _mtp_outputs(directory: Path) -> list[Path]:
    return [
        directory / "rt" / file
        for file in ("experts.bin", "dense.bin", "dense.txt", "draft_vocab.bin")
    ]


def _validate_files(required: list[Path]) -> None:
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
    parser.add_argument("--runtime-pin", help=argparse.SUPPRESS)
    parser.add_argument("--inside-container", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--local-only", action="store_true", help="Prepare without networking")
    parser.add_argument("--donor", default="base", help=argparse.SUPPRESS)
    parser.add_argument("--allow-copy", action="store_true")
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--no-draft", action="store_true", help="Skip MTP preparation")
    parser.add_argument("--no-vision", action="store_true", help="Skip projector preparation")
    parser.add_argument(
        "--allow-download",
        action="append",
        default=[],
        metavar="DATA_ROOT_PATH",
        help="Authorize one missing source; use llm-recipes prepare for a reviewed list",
    )
    parser.add_argument("--model-lock-sha256", help=argparse.SUPPRESS)
    parser.add_argument(
        "--fetch-mtp-source", metavar="STRATA_SOURCE_SHA256", help=argparse.SUPPRESS
    )
    parser.add_argument("--non-interactive", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.local_only and args.allow_download:
        parser.error("--local-only cannot be combined with --allow-download")
    if args.fetch_mtp_source and (
        args.allow_download or args.local_only or args.no_draft or not args.model_lock_sha256
    ):
        parser.error("MTP source repair requires only the reviewed model lock and source pin")
    if args.non_interactive and (
        args.inside_container or not (args.local_only or args.fetch_mtp_source)
    ):
        parser.error("--non-interactive requires host --local-only preparation")
    recipe = args.recipe.expanduser().resolve()
    try:
        config, folder = recipe_paths(recipe, args.runtime_pin)
        if args.inside_container:
            if args.allow_download and not args.model_lock_sha256:
                raise ValueError("Missing approved model lock digest")
            sys.path.append("/repo-scripts")
            if args.fetch_mtp_source:
                fetch_candidate_mtp(
                    Path("/models"),
                    read_metadata(
                        config / "models.lock.json", expected_sha256=args.model_lock_sha256
                    ),
                    read_metadata(Path("/opt/build/versions.lock.json")),
                    args.fetch_mtp_source,
                    Path("/opt/src/strata/tools/mtp_fetch.py"),
                )
                return 0
            prepare(
                recipe,
                Path("/models") / folder,
                runtime_pin=args.runtime_pin,
                donor=args.donor if args.local_only else None,
                allow_copy=args.allow_copy,
                verify_local=args.verify,
                use_draft=not args.no_draft,
                use_vision=not args.no_vision,
                approved_downloads=frozenset(args.allow_download),
                model_lock_sha256=args.model_lock_sha256,
            )
            return 0
        sys.path.insert(0, str(RUNTIME.parents[1] / "scripts"))
        from model_artifacts import artifact_path
        from paths import create_managed_directory
        from preparation_commands import (
            PreparationTarget,
            strata_command,
            strata_mtp_source_command,
        )
        from writer_intents import run_direct_writer

        models = args.models.expanduser().resolve()
        key = release_key(config, args.runtime_pin)
        pins = RUNTIME / "releases" / key if key else RUNTIME
        image = args.runtime_image
        if image is None:
            image = json.loads((pins / "runtime.json").read_text())["image"]
        target = PreparationTarget(
            recipe, RUNTIME, models, RUNTIME.parents[1] / "scripts", image, args.runtime_pin
        )
        lock_sha256 = hashlib.sha256((config / "models.lock.json").read_bytes()).hexdigest()

        def command(operation: str) -> list[str]:
            if args.fetch_mtp_source:
                from model_artifacts import strata_mtp_cache

                lock = read_metadata(
                    config / "models.lock.json", expected_sha256=args.model_lock_sha256
                )
                mtp = lock["mtp"]
                cache_parent = strata_mtp_cache(models, mtp["repository"], mtp["revision"]).parent
                create_managed_directory(cache_parent)
                return strata_mtp_source_command(
                    target,
                    uid=os.getuid(),
                    gid=os.getgid(),
                    cache_parent=cache_parent,
                    model_lock_sha256=args.model_lock_sha256,
                    strata_source_sha256=args.fetch_mtp_source,
                    operation_id=operation,
                    noninteractive=args.non_interactive,
                )
            create_managed_directory(artifact_path(models, ".cache"))
            create_managed_directory(artifact_path(models, folder.as_posix()))
            if any(path.startswith("models/") for path in args.allow_download):
                create_managed_directory(artifact_path(models, "models"))
            return strata_command(
                target,
                uid=os.getuid(),
                gid=os.getgid(),
                local_only=args.local_only,
                donor=args.donor,
                allow_copy=args.allow_copy,
                verify=args.verify,
                use_draft=not args.no_draft,
                use_vision=not args.no_vision,
                approved_downloads=tuple(args.allow_download),
                model_lock_sha256=lock_sha256,
                operation_id=operation,
                noninteractive=args.non_interactive,
            )

        return run_direct_writer(models, recipe.name, command)
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Preparation failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
