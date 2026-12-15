"""Command-line presentation. Import services only after parsing."""

import argparse
import sys
from dataclasses import asdict
from importlib.metadata import version
from pathlib import Path
from typing import Never

from llm_recipes.domain.contracts import Problem, Reason, canonical


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        # Parser messages can contain arbitrary command-line values.
        del message
        raise Problem(Reason.INVALID, "Invalid arguments", remedy=f"Run {self.prog} --help")


def parser() -> Parser:
    root = Parser(prog="llm-recipes", color=False, allow_abbrev=False)
    root.add_argument("--version", action="version", version=f"%(prog)s {version('llm-recipes')}")
    root.add_argument("--offline", action="store_true", help="Forbid upstream access")
    root.add_argument("--json", action="store_true", help="Write a versioned JSON result")
    root.add_argument("--data", type=Path, help="Absolute managed data path")
    commands = root.add_subparsers(dest="command", required=True)
    commands.add_parser("paths", help="Show configured roots without creating them")
    return root


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    machine = "--json" in args
    if machine and "--" not in args:
        args.remove("--json")
        args.insert(0, "--json")
    try:
        options = parser().parse_args(args)
        from llm_recipes.infrastructure.paths import Roots

        result = {key: str(path) for key, path in asdict(Roots.resolve(options.data)).items()}
    except Problem as exc:
        if machine:
            error = {
                "reason": exc.reason,
                "detail": exc.detail,
                "resource": exc.resource,
                "remedy": exc.remedy,
            }
            print(canonical({"schema": 1, "error": error}))
        else:
            print(f"{exc.reason}: {exc.detail}. {exc.remedy}".rstrip(), file=sys.stderr)
        return {Reason.INVALID: 2, Reason.UNCERTAIN: 4, Reason.FAILED: 5}.get(exc.reason, 3)
    if machine:
        print(canonical({"schema": 1, "result": result}))
    else:
        for name, value in result.items():
            print(f"{name}: {value}")
    return 0
