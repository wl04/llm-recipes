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
    commands.add_parser("init", help="Explicitly initialize empty managed storage")
    commands.add_parser("tui", help="Open the interactive launcher")
    doctor = commands.add_parser("doctor", help="Inspect store, storage, devices and Docker")
    doctor.add_argument("--profile", metavar="ID")
    jobs = commands.add_parser("jobs", help="Inspect or cancel admitted work")
    operations = jobs.add_subparsers(dest="action", required=True)
    operations.add_parser("list", help="List recent operations")
    for action in ("show", "submission", "cancel"):
        job = operations.add_parser(action)
        job.add_argument("id")
        if action == "cancel":
            job.add_argument("--revision", required=True, type=int)
    return root


def dispatch(options: argparse.Namespace, authority: Path | None) -> dict[str, object]:
    from llm_recipes.bootstrap import launcher

    app = launcher(options.data, options.offline, authority=authority)
    if options.command == "tui":
        if options.json:
            raise Problem(Reason.INVALID, "Interactive mode does not produce JSON")
        from llm_recipes.tui.app import LauncherApp

        LauncherApp(app).run()
        return {}
    if options.command == "paths":
        return {key: str(path) for key, path in asdict(app.store.roots).items()}
    if options.command == "init":
        return {"store": app.store.initialize()}
    if options.command == "doctor":
        scope = "profile" if options.profile else "host"
        findings = app.diagnose(scope, options.profile or "")
        return {"findings": [asdict(item) for item in findings]}
    if options.command == "jobs":
        if options.action == "list":
            return {"jobs": [asdict(job) for job in app.jobs.recent()]}
        if options.action == "submission":
            receipt = app.jobs.inspect_submission(options.id)
            if not receipt:
                return {"state": "absent"}
            return {**asdict(receipt), "state": receipt.state}
        if options.action == "cancel":
            return asdict(app.jobs.cancel(options.id, options.revision))
        return asdict(app.jobs.inspect_job(options.id))
    raise Problem(Reason.INVALID, "Unknown command")


def main(argv: list[str] | None = None, *, authority: Path | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    machine = "--json" in args
    if machine and "--" not in args:
        args.remove("--json")
        args.insert(0, "--json")
    try:
        options = parser().parse_args(args)
        result = dispatch(options, authority)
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
