"""Fake only the daemon and native pack executable for the shared-bundle lifecycle test."""

import hashlib
import json
import os
import sys
import urllib.request
from importlib import import_module
from pathlib import Path
from typing import Any
from unittest.mock import patch

IMAGE_ID = "sha256:" + "1" * 64
DAEMON = "fixture-daemon"
SOCKET = "unix:///tmp/shared-bundle-fixture.sock"


def read(path: Path) -> Any:
    return json.loads(path.read_text())


def write(path: Path, value: object) -> None:
    path.write_text(json.dumps(value))


def values(args: list[str], flag: str) -> list[str]:
    return [args[index + 1] for index, arg in enumerate(args[:-1]) if arg == flag]


def container(args: list[str]) -> dict[str, Any]:
    (name,) = values(args, "--name")
    mounts = []
    for entry in values(args, "--mount"):
        fields = {
            key: value for key, _, value in (field.partition("=") for field in entry.split(","))
        }
        assert fields["type"] == "bind"
        mounts.append(
            {
                "Type": "bind",
                "Source": fields["src"],
                "Destination": fields["dst"],
                "RW": "readonly" not in fields,
            }
        )
    return {
        "Id": hashlib.sha256(name.encode()).hexdigest(),
        "Name": name,
        "Config": {"Labels": dict(label.split("=", 1) for label in values(args, "--label"))},
        "State": {"Status": "created"},
        "Mounts": mounts,
        "AutoRemove": "--rm" in args,
    }


def bind(observed: dict[str, Any], path: Path) -> tuple[Path, bool]:
    mount = max(
        (item for item in observed["Mounts"] if path.is_relative_to(item["Destination"])),
        key=lambda item: len(Path(item["Destination"]).parts),
    )
    return Path(mount["Source"]) / path.relative_to(mount["Destination"]), mount["RW"]


def run_preparation(state: Path, args: list[str]) -> None:
    prepare = import_module("prepare_models")
    item = container(args)
    write(state / f"{item['Name']}.command", args)
    write(state / f"{item['Name']}.mounts", item)
    (recipe_arg,) = values(args, "--recipe")
    recipe, read_write = bind(item, Path(recipe_arg))
    assert not read_write
    root, read_write = bind(item, Path("/models/recipes") / recipe.name)
    assert read_write
    lock = read(recipe / "config/models.lock.json")
    shard = Path("/models/models") / lock["model_id"] / lock["files"][0]["path"]
    source, _ = bind(item, shard)
    runtime, _ = bind(item, Path("/runtime"))

    def image_path(name: str) -> Path:
        if name == "/opt/build/versions.lock.json":
            return runtime / "container/versions.lock.json"
        return Path(name)

    def pack(command: list[str], **_kwargs: object) -> None:
        assert Path(command[1]).name == "iq_pack.py"
        assert values(command, "--gguf") == [str(source)]
        assert source.read_bytes() == b"fixture locked GGUF"
        (output,) = values(command, "--out")
        dest = Path(output)
        assert dest.is_relative_to(root)
        dest.mkdir(parents=True)
        (dest / "tokenizer").mkdir()
        for name in (
            "native_experts.txt",
            "index.txt",
            "dense.bin",
            "tokenizer/chat_template.jinja",
            "tokenizer/vocab.json",
            "tokenizer/tokenizer.json",
        ):
            (dest / name).write_text(f"derived {recipe.name}: {name}")

    def reject_fetch(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("Unexpected source download")

    assert "--allow-download" not in args
    with (
        patch.object(prepare, "RUNTIME", runtime),
        patch.object(prepare, "Path", image_path),
        patch.object(prepare.subprocess, "run", pack),
        patch.object(urllib.request, "urlopen", reject_fetch),
    ):
        prepare.prepare(
            recipe, root, use_draft=False, use_vision=False, approved_downloads=frozenset()
        )


def docker(state: Path, args: list[str]) -> None:
    if args[:1] == ["--host"]:
        assert args[1] == SOCKET
        args = args[2:]
    stored = state / "containers.json"
    containers = read(stored)
    image_tag = os.environ["FAKE_IMAGE_TAG"]
    match args:
        case ["context", "inspect", "--format", "{{.Endpoints.docker.Host}}"]:
            print(SOCKET)
        case ["info", "--format", "{{.ID}}"]:
            print(DAEMON)
        case ["version", "--format", "{{.Server.Version}}"]:
            print("28.0.0")
        case ["image", "inspect", "--format", template, image] | [
            "image",
            "inspect",
            image,
            "--format",
            template,
        ] if image in {IMAGE_ID, image_tag}:
            if template == "{{.Id}}":
                print(IMAGE_ID)
            elif template == "{{json .}}":
                print(json.dumps({"Id": IMAGE_ID, "RepoDigests": []}))
            elif template == "{{json .Config.Labels}}":
                print(
                    json.dumps(
                        {
                            "io.llm-recipes.build-inputs": os.environ["FAKE_BUILD_FINGERPRINT"],
                            "io.llm-recipes.build-target": image_tag,
                        }
                    )
                )
            else:
                raise AssertionError(f"Unexpected image inspection template: {template}")
        case ["run", *command]:
            run_preparation(state, command)
        case ["container", "create", *command]:
            assert image_tag in command
            item = container(command)
            containers[item["Id"]] = item
            write(stored, containers)
            print(item["Id"])
        case ["container", "start", identity]:
            containers[identity]["State"]["Status"] = "running"
            write(stored, containers)
        case ["container", "inspect", "--format", "{{.State.Running}} {{.Image}}", identity]:
            assert containers[identity]["State"]["Status"] == "running"
            print(f"true {IMAGE_ID}")
        case ["container", "inspect", "--format", template, identity]:
            (label,) = template.split('"')[1::2]
            print(identity, containers[identity]["Config"]["Labels"][label])
        case ["container", "inspect", *identifiers]:
            result = [
                item
                for item in containers.values()
                if item["Id"] in identifiers or item["Name"] in identifiers
            ]
            if len(result) != len(identifiers):
                print("No such container", file=sys.stderr)
                raise SystemExit(1)
            print(json.dumps(result))
        case ["container", "ls", "--all", "--no-trunc", "--format", template]:
            assert "io.llm-recipes.operation" in template
            for identity, item in containers.items():
                label = item["Config"]["Labels"].get("io.llm-recipes.operation", "")
                print(f"{identity}\t{item['Name']}\t{label}")
        case ["container", "ls", "--all", "--quiet", "--no-trunc"]:
            print("\n".join(containers))
        case ["stop", name] | ["container", "stop", name]:
            (item,) = [item for item in containers.values() if item["Name"] == name]
            if item["AutoRemove"]:
                del containers[item["Id"]]
            else:
                item["State"]["Status"] = "exited"
            write(stored, containers)
        case _:
            raise AssertionError(f"Unexpected Docker operation: {args}")


if __name__ == "__main__":
    docker(Path(os.environ["FAKE_DOCKER_STATE"]), sys.argv[1:])
