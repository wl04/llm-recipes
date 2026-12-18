"""Command-line presentation. Import services only after parsing."""

import argparse
import sys
from collections.abc import Callable
from dataclasses import asdict, replace
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Never

from llm_recipes.application import removal
from llm_recipes.cli import profiles
from llm_recipes.cli.presentation import terminal_line
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, canonical

if TYPE_CHECKING:
    from llm_recipes.application.contracts import Admissions
    from llm_recipes.bootstrap import Launcher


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
    init = commands.add_parser("init", allow_abbrev=False, help="Initialize empty managed storage")
    init.add_argument(
        "--data",
        dest="save_data",
        type=Path,
        metavar="PATH",
        help="Save an absolute data directory for this new store",
    )
    releases = commands.add_parser("launcher", help="Manage the offline launcher installation")
    kits = releases.add_subparsers(dest="action", required=True)
    kits.add_parser("status", help="Verify active and previous packages")
    install = kits.add_parser("install", allow_abbrev=False, help="Activate a trusted local kit")
    install.add_argument("source", type=Path, metavar="KIT")
    install.add_argument("--bin", type=Path, required=True, help="Existing user command directory")
    install.add_argument("--digest", required=True, help="Independently trusted manifest SHA-256")
    install.add_argument("--uv", required=True, type=Path, help="Absolute path to trusted uv")
    install.add_argument("--current", default="", help="Active manifest SHA-256 for an upgrade")
    rollback = kits.add_parser("rollback", allow_abbrev=False, help="Activate the previous kit")
    rollback.add_argument("--current", required=True)
    rollback.add_argument("--digest", required=True, help="Previous manifest SHA-256")
    uninstall = kits.add_parser("uninstall", allow_abbrev=False, help="Retire the managed command")
    uninstall.add_argument("--current", required=True)
    commands.add_parser("tui", help="Open the interactive launcher")
    doctor = commands.add_parser("doctor", help="Inspect store, storage, devices and Docker")
    doctor_scope = doctor.add_mutually_exclusive_group()
    doctor_scope.add_argument("--profile", metavar="ID")
    doctor_scope.add_argument(
        "--store", action="store_true", help="Inspect store compatibility only"
    )
    prepare = commands.add_parser("prepare", help="Review missing profile prerequisites")
    prepare.add_argument("id", metavar="PROFILE")
    prepare.add_argument("--verify", metavar="PROFILE", action="append", default=[])
    _approval(prepare)
    profiles.configure(commands.add_parser("profiles", help="Manage local profile references"))
    commands.add_parser("instances").add_subparsers(dest="action", required=True).add_parser("list")
    for action in ("start", "stop", "verify", "connect", "logs", "monitor"):
        parser = commands.add_parser(action, allow_abbrev=False)
        parser.add_argument("id", metavar="PROFILE" if action == "start" else "INSTANCE")
        if action == "logs":
            parser.add_argument("--limit", type=int, default=100)
        elif action not in ("connect", "monitor"):
            _approval(parser)
        if action == "verify":
            for check in ("streaming", "images", "tools"):
                parser.add_argument(f"--{check}", action="store_true")
    benchmark = commands.add_parser("benchmark", help="Review optional performance workloads")
    workloads = benchmark.add_subparsers(dest="action", required=True)
    workloads.add_parser("providers", help="List supported providers and loads")
    setup = workloads.add_parser("install", help="Review offline BetterBench installation")
    setup.add_argument("path", type=Path, metavar="WHEEL_DIRECTORY")
    _approval(setup)
    load = workloads.add_parser("run", help="Review an exact instance or profile workload")
    load.add_argument("id", metavar="INSTANCE_OR_PROFILE")
    load.add_argument("--provider", default="betterbench")
    load.add_argument("--preset", default="quick")
    target = load.add_mutually_exclusive_group()
    target.add_argument("--instance", help="Exact active instance of the selected profile")
    target.add_argument("--temporary", action="store_true", help="Launch and stop this profile")
    _approval(load)
    reports = commands.add_parser("reports").add_subparsers(dest="action", required=True)
    reports.add_parser("list")
    reports.add_parser("show").add_argument("id", metavar="REPORT")
    export = reports.add_parser("export", allow_abbrev=False, help="Copy sensitive native evidence")
    export.add_argument("id", metavar="REPORT")
    export.add_argument("--output", required=True, type=Path, metavar="NEW_DIRECTORY")
    clients = commands.add_parser("clients").add_subparsers(dest="action", required=True)
    pi = clients.add_parser("pi", help="Review a managed Pi provider")
    pi.add_argument("id", metavar="INSTANCE")
    pi.add_argument("--revision")
    _approval(pi)
    endpoints = commands.add_parser("endpoints").add_subparsers(dest="action", required=True)
    endpoints.add_parser("list")
    for action in ("release", "rebind", "reconcile"):
        endpoint = endpoints.add_parser(action)
        endpoint.add_argument("id", metavar="port:PORT")
        endpoint.add_argument("--revision", required=True)
        if action == "rebind":
            endpoint.add_argument("--profile", required=True)
            endpoint.add_argument("--profile-revision", required=True)
        _approval(endpoint)
    for group, actions in (("models", ("acquire",)), ("runtimes", ("install",))):
        resources = commands.add_parser(group).add_subparsers(dest="action", required=True)
        resources.add_parser("list")
        for action in actions:
            operation = resources.add_parser(
                action,
                help={
                    "acquire": "Download files from a pinned manifest",
                    "install": "Register a pinned runtime release",
                }[action],
            )
            operation.add_argument("path", type=Path)
            if group == "runtimes":
                operation.add_argument("--digest", required=True, help="Trusted manifest SHA-256")
            _approval(operation)
        if group == "models":
            local = resources.add_parser("import", help="Review and import local model files")
            local.add_argument("paths", type=Path, metavar="PATH", nargs="+")
            transfer = local.add_mutually_exclusive_group()
            for mode, help_text in (
                ("copy", "Copy files and keep the originals"),
                ("symlink", "Create symbolic links to the source files"),
                ("hard-link", "Create hard links to the source files"),
            ):
                transfer.add_argument(
                    f"--{mode}", dest="mode", action="store_const", const=mode, help=help_text
                )
            local.set_defaults(mode="move")
            local.description = (
                "Import a complete GGUF, SafeTensors, RAD, or Strata MTP set. "
                "Move is the default. Use --copy or --symlink for pinned Hugging Face snapshots."
            )
            local.add_argument("--variant", default="", metavar="FINGERPRINT")
            local.add_argument("--display-name", default="", metavar="NAME")
            _approval(local)
            resources.add_parser(
                "pin-projector", help="Save one public GGUF pin without downloading"
            ).add_argument("path", type=Path, metavar="MANIFEST")
        if group == "runtimes":
            build = resources.add_parser("build", help="Build an exact release without GPU tests")
            build.add_argument("id", metavar="RELEASE")
            _approval(build)
            resources.add_parser("versions").add_argument("id", metavar="FAMILY")
            resources.add_parser("compare").add_argument("id", metavar="RELEASE")
            provision = resources.add_parser(
                "provision", help="Review acquisition and optional tests"
            )
            provision.add_argument("id", metavar="RELEASE")
            provision.add_argument(
                "--strategy", choices=("automatic", "build", "prebuilt"), default="automatic"
            )
            provision.add_argument("--verify", metavar="PROFILE", action="append", default=[])
            _approval(provision)
            verify = resources.add_parser("verify", help="Verify an existing immutable image only")
            verify.add_argument("id", metavar="RELEASE")
            verify.add_argument("--installation", required=True)
            verify.add_argument("--profile", action="append", required=True)
            _approval(verify)
    jobs = commands.add_parser("jobs", help="Inspect or cancel admitted work")
    operations = jobs.add_subparsers(dest="action", required=True)
    operations.add_parser("list", help="List recent operations")
    for action in ("show", "submission", "cancel", "resume", "reconcile", "retry"):
        job = operations.add_parser(action)
        job.add_argument("id")
        if action in ("cancel", "resume", "reconcile", "retry"):
            job.add_argument("--revision", required=action == "cancel", type=int)
        if action == "resume":
            job.add_argument(
                "--foreground", action="store_true", help="Run the queued worker in this terminal"
            )
        if action == "retry":
            _approval(job)
    cleanup = commands.add_parser("cleanup", help="Review managed resources or terminal history")
    management = cleanup.add_subparsers(dest="action", required=True)
    management.add_parser("list").add_argument("category", choices=removal.MODES)
    for mode in removal.MODES:
        remove = management.add_parser(mode, allow_abbrev=False)
        remove.add_argument("keys", metavar="ID", nargs="+")
        _approval(remove)
    return root


def _tui_backend(data: Path | None, offline: bool, authority: Path | None) -> Launcher | None:
    from llm_recipes.application.contracts import DataOrigin
    from llm_recipes.bootstrap import launcher, storage_recovery
    from llm_recipes.tui.storage import StorageApp

    recovery = storage_recovery(data, authority)
    blocked: Problem | None = None
    try:
        app = launcher(data, offline, authority=recovery.authority)
    except Problem as error:
        blocked = error
        app = None
    if app is not None:
        try:
            app.store.require_empty()
        except Problem:
            try:
                app.store.identity()
                app.store.require_accessible_roots()
            except Problem as error:
                blocked = error
            else:
                return app
    if blocked is not None or app is None:
        chooser = StorageApp(None, None, None, recovery=recovery, blocked=blocked)
    else:
        setup = app.storage_setup()
        chooser = StorageApp(
            app.store.roots.data, setup.preview, setup.initialize, recovery=recovery
        )

    while True:
        chooser.run()
        handoff = chooser.recovered
        if handoff is None:
            if chooser.selected is None:
                return None
            return launcher(
                chooser.selected if data is not None else None,
                offline,
                authority=recovery.authority,
            )
        try:
            recovery.validate_handoff(handoff)
            backend = launcher(
                handoff.data if handoff.session_only else data,
                offline,
                authority=recovery.authority,
            )
            if (
                backend.store.roots.data != handoff.data
                or backend.store.identity() != handoff.store
            ):
                raise Problem(Reason.CHANGED, "Registered store changed before opening Profiles")
        except Problem as error:
            chooser = StorageApp(None, None, None, recovery=recovery, blocked=error)
        else:
            return (
                replace(backend, data_origin=DataOrigin.SESSION)
                if handoff.session_only
                else backend
            )


def dispatch(options: argparse.Namespace, authority: Path | None) -> dict[str, object]:
    from llm_recipes.application.contracts import Request, Workspace
    from llm_recipes.bootstrap import inspect_storage, launcher

    save_data = options.save_data if options.command == "init" else None
    if save_data is not None and options.data is not None:
        raise Problem(Reason.INVALID, "Specify --data only once, after init to save the location")
    if options.command == "tui":
        if options.json:
            raise Problem(Reason.INVALID, "Interactive mode does not produce JSON")
        from llm_recipes.tui.app import LauncherApp

        app = _tui_backend(options.data, options.offline, authority)
        if app is None:
            return {}

        try:
            ui = LauncherApp(
                app,
                operations=app.operations(),
                recovery=app.job_recovery(),
                authenticate=app.authenticate,
                run_here=app.run_docker_job_here,
                instances=app.instances(),
                profiles=app.editor(),
                runtimes=app.runtimes(),
                performance=app.performance(),
                cleanup=app.cleanup(),
            )
        except Problem:
            # A conflicting or missing authority must not expose partially initialized commands.
            ui = LauncherApp(app, authenticate=app.authenticate)
        ui.run()
        return {}
    try:
        app = launcher(save_data or options.data, options.offline, authority=authority)
    except Problem:
        if options.command == "doctor":
            return {"findings": [asdict(inspect_storage(options.data, authority))]}
        raise
    if options.command == "paths":
        return {key: str(path) for key, path in asdict(app.store.roots).items()}
    if options.command == "init":
        if save_data is not None:
            return {"store": app.storage_setup().initialize()}
        return {"store": app.store.initialize()}
    if options.command == "launcher":
        from llm_recipes.infrastructure.releases import activation

        if options.action == "status":
            return asdict(activation.status(app.store))
        if options.action == "uninstall":
            activation.uninstall(app.store, options.current)
            return {
                "uninstalled": options.current,
                "retained": "Data, authority, packages, backups",
            }
        if options.action == "rollback":
            return asdict(activation.rollback(app.store, options.current, options.digest))
        return asdict(
            activation.install(
                app.store, options.bin, options.source, options.digest, options.uv, options.current
            )
        )
    if options.command == "doctor":
        scope = "store" if options.store else "profile" if options.profile else "host"
        findings = app.diagnose(scope, options.profile or "")
        return {
            "findings": [
                {
                    key: value
                    for key, value in asdict(item).items()
                    if key != "storage_paths" or value is not None
                }
                for item in findings
            ]
        }
    if options.command == "cleanup":
        if options.action == "list":
            return {"rows": [asdict(row) for row in app.cleanup().list(options.category)]}
        ops = app.operations()
        request = removal.request(options.action, tuple(options.keys))
        return _reviewed(options, ops, lambda: ops.preview(request, app.observe(Workspace.JOBS)))
    if options.command == "profiles":
        return profiles.run(app, options)
    if options.command == "instances":
        return asdict(app.observe(Workspace.INSTANCES))
    if options.command == "endpoints" and options.action == "list":
        return asdict(app.observe(Workspace.INSTANCES, "endpoints"))
    if options.command == "monitor":
        snapshot = app.observe(Workspace.INSTANCES, "monitor:" + options.id)
        if snapshot.problem:
            raise Problem(snapshot.problem, snapshot.blockers[0])
        return asdict(snapshot)
    if options.command in ("logs", "connect"):
        from llm_recipes.application.instances.examples import examples

        service = app.instances()
        instance = service.runtime.active(options.id).connection.instance
        if options.command == "logs":
            return {"instance": instance.key, "lines": service.logs(instance, options.limit)}
        connection = service.describe_connection(instance)
        return {**asdict(connection), **dict(examples(connection))}
    if options.command == "reports":
        from llm_recipes.domain.json_input import document

        reports = app.benchmarks().reports
        if options.action == "list":
            return {"reports": [{"id": item.id, "label": item.label} for item in reports.list()]}
        if options.action == "export":
            output = options.output.absolute()
            reports.export(options.id, output)
            return {"report": options.id, "directory": str(output)}
        return document(reports.show(options.id).payload.encode())
    if options.command == "benchmark":
        if options.action == "providers":
            return {"providers": [asdict(p.describe()) for p in app.benchmarks().providers]}
        if options.action == "install":
            request = Request(
                "benchmark.install", str(options.path.absolute()), offline=options.offline
            )
        else:
            selected: Options = (("provider", options.provider), ("preset", options.preset))
            if options.temporary:
                selected += (("temporary", True),)
            if options.instance is not None:
                selected += (("instance", options.instance),)
            request = Request("benchmark", options.id, selected, options.offline)
        ops = app.operations()
        return _reviewed(options, ops, lambda: ops.preview(request, app.observe(Workspace.JOBS)))
    if options.command in ("start", "stop", "verify", "clients", "endpoints"):
        operation = f"instances.{options.command}"
        fields: Options = ()
        if options.command in ("clients", "endpoints"):
            operation = f"{options.command}.{options.action}"
            if options.revision is not None:
                fields = (("revision", options.revision),)
            if options.action == "rebind":
                fields += (
                    ("profile", options.profile),
                    ("profile_revision", options.profile_revision),
                )
        if options.command == "verify":
            fields = tuple(
                (k, True) for k in ("images", "streaming", "tools") if getattr(options, k)
            )
        request = Request(operation, options.id, fields, options.offline)
        ops = app.operations()
        return _reviewed(options, ops, lambda: ops.preview(request, app.observe(Workspace.JOBS)))
    if options.command == "runtimes" and options.action in (
        "versions",
        "compare",
        "provision",
        "verify",
    ):
        from llm_recipes.application.runtimes.acquisition import Strategy

        workspace = app.runtimes()
        if options.action == "versions":
            return asdict(workspace.family(options.id))
        if options.action == "compare":
            compared = workspace.compare(workspace.release(options.id))
            return {"profiles": [asdict(row) for row in compared]}
        ops = app.operations()

        def provision() -> Review:
            selection = workspace.select(
                options.id,
                Strategy(getattr(options, "strategy", "automatic")),
                tuple(options.profile if options.action == "verify" else options.verify),
                getattr(options, "installation", None),
            )
            return workspace.preview(selection, ops, app.observe(Workspace.RUNTIMES))

        return _reviewed(options, ops, provision)
    if options.command == "models" and options.action == "import":
        from llm_recipes.cli import model_import

        return model_import.run(app, options)
    if options.command == "models" and options.action == "pin-projector":
        models = app.materials(app.store.identity()).models
        return {"id": models.pin_projector(options.path.absolute())}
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
            foreground = options.action == "resume" and options.foreground
            ops = app.session_operations() if foreground else app.operations()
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
            message = f"{exc.reason}: {exc.detail}. {exc.remedy}".rstrip()
            print(terminal_line(message), file=sys.stderr)
        return {Reason.INVALID: 2, Reason.UNCERTAIN: 4, Reason.FAILED: 5}.get(exc.reason, 3)
    if machine:
        print(canonical({"schema": 1, "result": result}))
    else:
        for name, value in result.items():
            print(f"{name}: {value}")
    return 0
