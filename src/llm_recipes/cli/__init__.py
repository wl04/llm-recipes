"""Command-line presentation. Import services only after parsing."""

import argparse
import sys
from collections.abc import Callable
from dataclasses import asdict
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Never

from llm_recipes.domain.contracts import Problem, Reason, Review, canonical

if TYPE_CHECKING:
    from llm_recipes.application.contracts import Admissions


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        # Parser messages can contain arbitrary command-line values.
        del message
        raise Problem(Reason.INVALID, "Invalid arguments", remedy=f"Run {self.prog} --help")


def _approval(command: argparse.ArgumentParser) -> None:
    command.allow_abbrev = False
    mode = command.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--approve", metavar="DIGEST")
    command.add_argument("--submission-id")


def _reviewed(
    options: argparse.Namespace, ops: Admissions, preview: Callable[[], Review]
) -> dict[str, object]:
    if (options.approve is None) != (options.submission_id is None):
        raise Problem(Reason.INVALID, "Supply both approval digest and submission ID")
    if options.submission_id is not None:
        previous = ops.inspect_submission(options.submission_id)
        if previous:
            if previous.digest != options.approve:
                raise Problem(Reason.CONFLICT, "Submission key already used")
            return {**asdict(previous), "state": previous.state}
    review = preview()
    if options.submission_id is None:
        return {**asdict(review), "digest": review.digest}
    review.require(review.store, options.approve)
    result = ops.approve(review, options.submission_id)
    if isinstance(result, Review):
        raise Problem(Reason.CHANGED, "Inputs changed", remedy="Review again")
    return {**asdict(result), "state": result.state}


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
    prepare = commands.add_parser("prepare", help="Review missing profile prerequisites")
    prepare.add_argument("id", metavar="PROFILE")
    prepare.add_argument("--verify", metavar="PROFILE", action="append", default=[])
    _approval(prepare)
    for group, actions in (("models", ("add", "acquire")), ("runtimes", ("install",))):
        resources = commands.add_parser(group).add_subparsers(dest="action", required=True)
        resources.add_parser("list")
        for action in actions:
            operation = resources.add_parser(action)
            operation.add_argument("path", type=Path)
            if group == "runtimes":
                operation.add_argument("--digest", required=True, help="Trusted manifest SHA-256")
            _approval(operation)
        if group == "runtimes":
            build = resources.add_parser("build", help="Build an exact release without GPU tests")
            build.add_argument("id", metavar="RELEASE")
            _approval(build)
    jobs = commands.add_parser("jobs", help="Inspect or cancel admitted work")
    operations = jobs.add_subparsers(dest="action", required=True)
    operations.add_parser("list", help="List recent operations")
    for action in ("show", "submission", "cancel", "resume", "reconcile", "retry"):
        job = operations.add_parser(action)
        job.add_argument("id")
        if action in ("cancel", "resume", "reconcile", "retry"):
            job.add_argument("--revision", required=action == "cancel", type=int)
        if action == "retry":
            _approval(job)
    return root


def dispatch(options: argparse.Namespace, authority: Path | None) -> dict[str, object]:
    from llm_recipes.application.contracts import Request, Workspace
    from llm_recipes.bootstrap import launcher

    app = launcher(options.data, options.offline, authority=authority)
    if options.command == "tui":
        if options.json:
            raise Problem(Reason.INVALID, "Interactive mode does not produce JSON")
        from llm_recipes.tui.app import LauncherApp

        try:
            operations = app.operations()
        except Problem:
            # Keep Doctor and read-only inventory available when authority is unavailable.
            operations = None
        LauncherApp(app, operations=operations, authenticate=app.authenticate).run()
        return {}
    if options.command == "paths":
        return {key: str(path) for key, path in asdict(app.store.roots).items()}
    if options.command == "init":
        return {"store": app.store.initialize()}
    if options.command == "doctor":
        scope = "profile" if options.profile else "host"
        findings = app.diagnose(scope, options.profile or "")
        return {"findings": [asdict(item) for item in findings]}
    if options.command in ("models", "runtimes", "prepare"):
        if options.command == "prepare":
            scope = Workspace.PROFILES
            targets = tuple((f"verify:{key}", True) for key in sorted(options.verify))
            request = Request("prepare", options.id, targets, options.offline)
        else:
            scope = Workspace(options.command)
            if options.action == "list":
                return asdict(app.observe(scope))
            if options.action == "build":
                request = Request("runtimes.build", options.id, offline=options.offline)
            else:
                request = Request(
                    f"{scope}.{options.action}",
                    str(options.path.absolute()),
                    (("digest", options.digest),) if scope == Workspace.RUNTIMES else (),
                    options.offline,
                )
        ops = app.operations()
        return _reviewed(options, ops, lambda: ops.preview(request, app.observe(scope)))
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
        if options.action == "retry":
            ops = app.operations()

            def retry() -> Review:
                job = ops.inspect_job(options.id)
                revision = job.revision if options.revision is None else options.revision
                return ops.retry_failed(job.id, revision)

            return _reviewed(options, ops, retry)
        if options.action in ("resume", "reconcile"):
            ops = app.operations()
            job = ops.inspect_job(options.id)
            revision = job.revision if options.revision is None else options.revision
            if options.action == "resume":
                return asdict(ops.resume(job.id, revision))
            return asdict(ops.reconcile(job.id, revision))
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
