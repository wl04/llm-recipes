"""Local profile changes and portable document boundaries."""

import argparse
import os
import stat
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING

from llm_recipes.domain.contracts import Options, Problem, Reason
from llm_recipes.domain.json_input import document

if TYPE_CHECKING:
    from llm_recipes.application.profiles import Draft, Profiles
    from llm_recipes.bootstrap import Launcher


def configure(command: argparse.ArgumentParser) -> None:
    actions = command.add_subparsers(dest="action", required=True)
    actions.add_parser("list")
    actions.add_parser("devices", help="Show device claims for local profiles")
    actions.add_parser("show").add_argument("id")
    export = actions.add_parser("export", allow_abbrev=False)
    export.add_argument("id")
    export.add_argument("--output", type=Path, required=True)
    actions.add_parser("import", help="Resolve a draft without saving").add_argument(
        "file", type=Path
    )
    for action in ("create", "edit", "duplicate", "remove"):
        parser = actions.add_parser(action, allow_abbrev=False)
        if action != "create":
            parser.add_argument("id")
            parser.add_argument("--revision", type=int, required=True)
        if action != "remove":
            parser.add_argument("--name", required=action != "edit")
        if action in ("create", "edit"):
            for name in ("model", "release", "device", "served-id"):
                parser.add_argument(f"--{name}", required=action == "create")
            parser.add_argument("--port", required=action == "create", type=int)
            parser.add_argument(
                "--installation", help="Exact installation ID; empty clears the pin"
            )
            parser.add_argument("--settings", help="Replace all overrides with a JSON object")
            parser.add_argument("--assets", help="Replace role to variant ID mapping (JSON)")


def _read(path: Path) -> bytes:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise Problem(Reason.INVALID, "Expected a regular profile file")
            return stream.read((1 << 20) + 1)
    except OSError as exc:
        raise Problem(Reason.UNAVAILABLE, "Cannot read portable profile") from exc


def _write(path: Path, content: bytes) -> None:
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(fd)
    except FileExistsError as exc:
        raise Problem(Reason.CONFLICT, "Choose a new output file") from exc
    except OSError as exc:
        raise Problem(
            Reason.UNAVAILABLE, "Cannot export profile; check for incomplete output"
        ) from exc


def _draft(profiles: Profiles, args: argparse.Namespace) -> Draft:
    from llm_recipes.application.profiles import Draft

    base = profiles.get(args.id).draft if args.action == "edit" else None
    if base:
        for name in ("name", "model", "release", "device", "port", "served_id", "installation"):
            if getattr(args, name) is None:
                setattr(args, name, getattr(base, name))
    settings: Options = base.settings if base else ()
    assets = base.assets if base else ()
    if args.settings is not None:
        settings = ()
        for key, value in sorted(document(os.fsencode(args.settings)).items()):
            if not isinstance(value, str | int | float | None):
                raise Problem(Reason.INVALID, "Expected scalar settings")
            settings += ((key, value),)
    if args.assets is not None:
        assets = ()
        for role, variant in sorted(document(os.fsencode(args.assets)).items()):
            if not isinstance(variant, str):
                raise Problem(Reason.INVALID, "Expected variant IDs")
            assets += ((role, variant),)
    return Draft(
        args.name,
        args.model,
        args.release,
        args.device,
        args.port,
        args.served_id,
        settings,
        assets,
        args.installation or None,
    )


def run(app: Launcher, args: argparse.Namespace) -> dict[str, object]:
    from llm_recipes.application.contracts import Workspace
    from llm_recipes.application.profiles.portable import export_profile, import_profile

    profiles = app.profiles()
    match args.action:
        case "list":
            return asdict(app.observe(Workspace.PROFILES))
        case "devices":
            return {"devices": [{**asdict(g), "claim": g.claim} for g in profiles.devices()]}
        case "show":
            return asdict(profiles.get(args.id))
        case "create":
            return asdict(profiles.create(_draft(profiles, args)))
        case "edit":
            return asdict(profiles.edit(args.id, args.revision, _draft(profiles, args)))
        case "duplicate":
            return asdict(profiles.duplicate(args.id, args.revision, args.name))
        case "remove":
            profiles.remove(args.id, args.revision)
            return {"removed": args.id}
        case "export":
            _write(args.output, export_profile(profiles, args.id))
            return {"exported": args.id}
        case "import":
            return asdict(import_profile(profiles, _read(args.file)))
        case _:
            raise Problem(Reason.INVALID, "Unknown profile command")
