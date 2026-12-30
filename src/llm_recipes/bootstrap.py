"""Compose local providers. Construction must not read the database or probe the host."""

import sys
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from functools import partial
from pathlib import Path

from llm_recipes.adapters import radiance, strata, tabbyapi
from llm_recipes.adapters.radiance import adapter as radiance_adapter
from llm_recipes.adapters.starters import STARTERS
from llm_recipes.adapters.strata import assessment as strata_assessment
from llm_recipes.adapters.strata.assessment import supports_projector
from llm_recipes.adapters.strata.conversion import draft_conversion, pack, projector_conversion
from llm_recipes.application.benchmarking import INSTALL, RUN
from llm_recipes.application.benchmarking.workspace import Performance
from llm_recipes.application.catalog import Kind
from llm_recipes.application.clients.pi import OPERATIONS as CLIENTS
from llm_recipes.application.contracts import (
    DataOrigin,
    Finding,
    Job,
    Receipt,
    Request,
    Row,
    Setting,
    Snapshot,
    StorageHandoff,
    Workspace,
)
from llm_recipes.application.diagnostics import Check, Doctor
from llm_recipes.application.instances import OPERATIONS, Instances
from llm_recipes.application.jobs.operations import Controls
from llm_recipes.application.jobs.recovery import Recovery
from llm_recipes.application.materials import Materials
from llm_recipes.application.models import ModelFile, Variant
from llm_recipes.application.models.importing import TRANSFER, Imports, Stamp
from llm_recipes.application.models.registration import Models
from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.application.models.workspace import completed_import
from llm_recipes.application.preparation import Provider
from llm_recipes.application.preparation.planner import Planner
from llm_recipes.application.profiles import Profiles
from llm_recipes.application.profiles.inventory import inventory as profile_inventory
from llm_recipes.application.profiles.workspace import ProfileWorkspace
from llm_recipes.application.removal import CLEANUP
from llm_recipes.application.runtimes.adapters import Adapter
from llm_recipes.application.runtimes.bundles import Bundle
from llm_recipes.application.runtimes.workspace import RuntimeWorkspace
from llm_recipes.application.verification import Verifier
from llm_recipes.benchmarks.betterbench import BetterBench
from llm_recipes.benchmarks.installation import Tool
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, Step, digest
from llm_recipes.domain.json_input import document
from llm_recipes.infrastructure.benchmarking import Benchmarks, Process
from llm_recipes.infrastructure.clients.managed import Clients
from llm_recipes.infrastructure.clients.pi import PiFile
from llm_recipes.infrastructure.consumer import Consumer
from llm_recipes.infrastructure.database import Store, host_authority
from llm_recipes.infrastructure.database.bindings import Bindings
from llm_recipes.infrastructure.database.catalog import Catalog
from llm_recipes.infrastructure.database.endpoints import Endpoints
from llm_recipes.infrastructure.database.jobs import Jobs
from llm_recipes.infrastructure.database.setup import StorageRecovery, StorageSetup
from llm_recipes.infrastructure.database.submissions import AttemptJournal
from llm_recipes.infrastructure.detached import Detached
from llm_recipes.infrastructure.diagnostics import target_checks
from llm_recipes.infrastructure.docker import Docker
from llm_recipes.infrastructure.downloads import https
from llm_recipes.infrastructure.hardware import LinuxHost
from llm_recipes.infrastructure.images.bundles import LocalBundles
from llm_recipes.infrastructure.images.managed import ManagedImages
from llm_recipes.infrastructure.images.packaged import PackagedBundles
from llm_recipes.infrastructure.loopback import Loopback
from llm_recipes.infrastructure.paths import Roots
from llm_recipes.infrastructure.preparation import Preparation
from llm_recipes.infrastructure.processes import (
    LocalRunner,
    Runner,
    installation_runner,
    require_foreground_terminal,
    require_installation_state,
)
from llm_recipes.infrastructure.profile_files import (
    device_info,
    export_destination,
    read_profile,
    replace_profile,
    welcome,
    write_profile,
)
from llm_recipes.infrastructure.removal import Cleanup
from llm_recipes.infrastructure.removal.physical import Physical
from llm_recipes.infrastructure.reports import Reports
from llm_recipes.infrastructure.serving import Serving
from llm_recipes.infrastructure.storage.blobs import Blobs, Fetch
from llm_recipes.infrastructure.storage.discovery import (
    AssetPins,
    inspect_blobs,
    manifest,
)
from llm_recipes.infrastructure.storage.import_library import ImportLibrary
from llm_recipes.infrastructure.storage.native import Native
from llm_recipes.infrastructure.telemetry import Monitor


def _request(port: int, path: str, body: bytes) -> bytes:
    return Loopback(timeout=60 if body else 2)(port, path, body)


def _strata_conversion(
    bundle: Bundle, variant: Variant, role: str, settings: Options
) -> tuple[strata.Conversion, Callable[[Path], None]]:
    strata.build(bundle)
    match role:
        case "pack":
            result = pack(bundle, variant, dict(settings).get("compat_bf16") is True)
        case "projector":
            if not supports_projector(variant):
                raise Problem(Reason.CHANGED, "Expected a verified BF16 projector")
            result = projector_conversion(bundle, variant)
        case "mtp":
            result = draft_conversion(bundle, variant)
        case _:
            raise Problem(Reason.UNSUPPORTED, "Unknown conversion role")
    return result, partial(strata.verify_outputs, result)


def _tabby_conversion(
    bundle: Bundle, variant: Variant, role: str, settings: Options
) -> tuple[tabbyapi.Conversion, Callable[[Path], None]]:
    result = tabbyapi.conversion(bundle, variant, role, settings)
    return result, partial(tabbyapi.verify_outputs, result)


def _registered(asset: Variant | PinnedFile | None) -> Variant | None:
    if isinstance(asset, PinnedFile):
        raise Problem(Reason.UNSUPPORTED, "Select an existing variant for this role")
    return asset


_ADAPTERS = {
    "strata": Adapter(
        strata.SETTINGS,
        strata.build,
        lambda inputs, settings, assets, host, name: strata.resolve(
            inputs,
            settings,
            projector=assets.get("projector"),
            mtp=_registered(assets.get("mtp")),
            host_bytes=host,
            served_id=name,
        ),
        (("projector", "vision"), ("mtp", "mtp")),
        _strata_conversion,
    ),
    "tabbyapi": Adapter(
        tabbyapi.SETTINGS,
        tabbyapi.build,
        lambda inputs, settings, assets, host, name: tabbyapi.resolve(
            inputs,
            settings,
            draft=_registered(assets.get("draft")),
            host_bytes=host,
            served_id=name,
        ),
        (("draft", "draft"),),
        _tabby_conversion,
        ("draft",),
    ),
    "radiance": Adapter(
        radiance.SETTINGS,
        radiance.build,
        lambda inputs, settings, assets, host, name: radiance.resolve(
            inputs,
            settings,
            host_bytes=host,
            served_id=name,
        ),
    ),
}


def _adapter(bundle: Bundle) -> Adapter:
    try:
        return _ADAPTERS[bundle.family]
    except KeyError as exc:
        raise Problem(Reason.UNSUPPORTED, "Runtime family is not installed") from exc


@dataclass(frozen=True)
class Launcher:
    store: Store
    jobs: Jobs
    offline: bool
    host: LinuxHost
    docker: Docker
    fetch: Fetch
    preparation: Provider | None = None
    verifier: Verifier = field(default_factory=lambda: Verifier(_request))
    benchmark_process: Process | None = None
    tool_runner: Runner | None = None
    data_origin: DataOrigin = DataOrigin.DEFAULT

    def storage_setup(self) -> StorageSetup:
        return StorageSetup(self.store)

    def with_recovered_storage(
        self, recovery: StorageRecovery, handoff: StorageHandoff
    ) -> Launcher:
        store = recovery.verified_store(handoff, self.store.roots, self.data_origin)
        if not handoff.session_only:
            return self
        return replace(self, store=store, jobs=Jobs(store), data_origin=DataOrigin.SESSION)

    def materials(self, store: str, job_id: str = "") -> Materials:
        blobs = Blobs(self.store.roots.data, self.store.identity, store, self.fetch)

        def publish(file: PinnedFile, intent: str, recover: bool) -> tuple[ModelFile, bool]:
            def cancelled() -> bool:
                return self.jobs.inspect_job(job_id).cancel_requested

            def stage(device: int, inode: int) -> None:
                self.jobs.record_staging(intent, file.sha256, device, inode)

            if not recover:
                blobs.acquire(file, offline=self.offline, cancelled=cancelled, staging=stage)
            expected = self.jobs.staging(intent, file.sha256)
            verified = blobs.inspect(file, expected, reconcile=recover)
            return verified, expected == (verified.device, verified.inode)

        def authorize() -> None:
            if self.store.identity() != store:
                raise Problem(Reason.CHANGED, "Registered data root changed")

        catalog = Catalog(self.store, store)

        def registered(path: Path, identity: Stamp) -> bool:
            for artifact in catalog.list(Kind.ARTIFACT):
                payload = document(artifact.payload.encode())
                if (
                    payload.get("path") == str(path)
                    or (payload.get("device"), payload.get("inode")) == identity[:2]
                ):
                    return True
            return False

        current_job = partial(self.jobs.inspect_job, job_id)
        library = ImportLibrary(
            self.store.roots.data / "models",
            authorize,
            self.jobs.import_job,
            self.jobs.record_import_stage,
            self.jobs.record_import_capture,
            self.jobs.record_import_publication,
            self.jobs.import_evidence,
            self.jobs.report_import,
            registered,
            AssetPins(radiance_adapter.MODEL_PIN, strata_assessment.PROJECTOR_SOURCE),
            strata.mtp_variant,
        )
        models = Models(
            store,
            catalog,
            manifest,
            blobs.available,
            lambda path, files: inspect_blobs(path, blobs.directory, files, mtp=strata.mtp_variant),
            publish,
            self.jobs.record_registration,
            self.jobs.registration,
            partial_size=blobs.partial_size,
            discover_import=library.discover,
            read_import=library.observed,
        )

        imports = Imports(
            store,
            library.root,
            library,
            current_job,
            models.register_import,
            models.recover_registration,
            models.validate_import_registration,
            self.jobs.successful_import,
            lambda job: completed_import(models, job, verify_files=True).model.label,
        )

        bundles = LocalBundles(
            self.store.roots.data / "bundles", "linux/amd64", authorize=authorize, store=store
        )
        return Materials(models, bundles, STARTERS, PackagedBundles(bundles), imports)

    def profiles(self) -> Profiles:
        store = self.store.identity()
        materials = self.materials(store)

        def settings(release: str) -> tuple[Setting, ...]:
            bundle = materials.release(release)
            provider = _adapter(bundle)
            provider.build(bundle)
            return provider.settings

        return Profiles(Catalog(self.store, store), settings, self.host.gpus)

    def editor(self) -> ProfileWorkspace:
        identity = self.store.identity()
        catalog = Catalog(self.store, identity)
        return ProfileWorkspace(
            self.profiles(),
            self.materials(identity),
            _adapter,
            self.host.memory,
            partial(welcome, catalog, self.host),
            read_profile,
            partial(write_profile, self.store),
            device_info=partial(device_info, catalog, self.host),
            inspect_file=partial(export_destination, self.store),
            replace_file=partial(replace_profile, self.store),
        )

    def runtime(self, materials: Materials) -> Preparation:
        images = ManagedImages(
            materials, self.docker, lambda bundle: _adapter(bundle).build(bundle)
        )
        native = Native(images, self.jobs, _adapter)
        return Preparation(self.profiles(), self.host, native, _adapter, self.verifier)

    def runtimes(self, store: str | None = None) -> RuntimeWorkspace:
        materials = self.materials(self.store.identity() if store is None else store)
        runtime = self.runtime(materials)
        images = runtime.native.images
        return RuntimeWorkspace(
            materials,
            runtime.profiles,
            runtime.project,
            lambda key: images.installation(key, images.docker.access())[1],
            images.observe_build,
        )

    def _worker_command(self) -> tuple[str, ...]:
        if self.store.authority != host_authority():
            raise OSError("Injected stores require an isolated process entry point")
        return (sys.executable, "-I", "-B", "-m", "llm_recipes.worker")

    def instances(self) -> Instances:
        identity = self.store.identity()
        runtime = self.runtime(self.materials(identity))
        return Instances(
            identity,
            runtime.profiles.catalog,
            Serving(runtime, Endpoints(self.store)),
            self.verifier,
            self.jobs.require_verification,
        )

    def tool(self, job_id: str = "") -> Tool:
        def cancelled() -> bool:
            return bool(job_id) and self.jobs.inspect_job(job_id).cancel_requested

        runner = self.tool_runner
        if runner is None:
            runner = LocalRunner(cancelled=cancelled, timeout=300)
        return Tool(self.store.roots.data, self.store.identity(), runner, self.jobs, cancelled)

    def benchmarks(self, job_id: str = "") -> Benchmarks:

        store = self.store.identity()
        runtime = self.runtime(self.materials(store))
        data = self.store.roots.data
        return Benchmarks(
            store,
            Serving(runtime, Endpoints(self.store)),
            (BetterBench(self.tool().inspect),),
            self.benchmark_process if self.benchmark_process is not None else Consumer(data),
            Monitor(self.host),
            Reports(data, store, runtime.profiles.catalog),
            lambda: self.jobs.inspect_job(job_id).cancel_requested,
        )

    def performance(self) -> Performance:
        service = self.benchmarks()
        return Performance(
            service.store,
            tuple(provider.describe() for provider in service.providers),
            self,
            service.reports,
            installable="betterbench",
        )

    def clients(self) -> Clients:
        path = self.store.authority.parent / ".pi/agent/models.json"
        return Clients(
            self.instances(),
            Bindings(self.jobs),
            PiFile(path),
            lambda key, revision: self.operations().reconcile(key, revision),
        )

    def cleanup(self) -> Cleanup:
        identity = self.store.identity()
        catalog = Catalog(self.store, identity)
        data = self.store.roots.data
        physical = Physical(
            catalog,
            self.runtime(self.materials(identity)).native,
            Blobs(data, self.store.identity, identity, self.fetch),
            Reports(data, identity, catalog),
        )
        return Cleanup(catalog, self.jobs, physical)

    def job_recovery(self) -> Recovery:
        return Recovery(AttemptJournal(self.store), self.jobs)

    def operations(
        self, *, spawn: Callable[[str, int], None] | None = None, job_id: str = ""
    ) -> Controls:
        identity = self.store.identity()
        materials = self.materials(identity, job_id)

        def launch(key: str, revision: int) -> None:
            command = (*self._worker_command(), identity, str(int(self.offline)))
            Detached(command, self.store.roots)(key, revision)

        instances = self.instances()

        def plan(request: Request) -> Review:
            if request.operation == CLEANUP:
                return self.cleanup().plan(request)
            if request.operation == INSTALL:
                require_installation_state(self.store.roots.state)
                return self.tool().plan(request)
            if request.operation == RUN:
                return self.benchmarks(job_id).plan(request)
            if request.operation in CLIENTS:
                return self.clients().plan(request)
            if request.operation in OPERATIONS:
                return instances.plan(request)
            return materials.plan(request)

        def perform(step: Step, intent: str, *, recover: bool) -> Options:
            if step.kind == CLEANUP:
                return self.cleanup().perform(step, intent, recover=recover)
            if step.kind == INSTALL:
                tool = self.tool(job_id)
                with installation_runner(self.store.roots.state, tool.run) as bound:
                    if self.store.identity() != identity or tool.store != identity:
                        raise Problem(Reason.UNCERTAIN, "Installer authority changed")
                    return replace(tool, run=bound).perform(step, intent, recover=recover)
            if step.kind == RUN:
                return self.benchmarks(job_id).perform(step, intent, recover=recover)
            if step.kind in CLIENTS:
                return self.clients().perform(step, intent, recover=recover)
            if step.kind in ("start", "stop", "verify-live"):
                return instances.perform(step, intent, recover=recover)
            if recover:
                return materials.recover(step, intent)
            return materials.execute(step=step, intent=intent)

        return Controls(
            identity,
            self.offline,
            self.jobs,
            plan,
            spawn or launch,
            partial(perform, recover=False),
            partial(perform, recover=True),
            Planner(identity, self.preparation or self.runtime(materials)),
            verify_import=(
                materials.imports.library.verify_remaining if materials.imports else None
            ),
        )

    def authenticate(self) -> None:
        self.docker.authenticate()

    def admit_session_build(self, review: Review, submission_id: str) -> Receipt | Review:
        """Journal the build before the terminal dispatches its worker."""
        return self.operations(spawn=lambda *_: None).approve(review, submission_id)

    def session_operations(self) -> Controls:
        def run_here(job_id: str, revision: int) -> None:
            self.operations(job_id=job_id).run(job_id, revision)

        return self.operations(spawn=run_here)

    def check_docker_job_access(self, expected: Job) -> Job:
        return self.operations().check_docker_job_access(expected)

    def run_docker_job_here(self, expected: Job) -> Job:
        """Resume the unchanged Docker Job without leaving the active terminal session."""
        require_foreground_terminal()
        return self.session_operations().resume_docker_job(expected)

    def run_worker(self, job_id: str, revision: int) -> Job:
        return self.operations(job_id=job_id).run(
            job_id, revision, record_access_refusal=self.jobs.record_worker_access_refusal
        )

    @staticmethod
    def _check_release(materials: Materials, key: str) -> str:
        return materials.release(key).sha256

    def _host_checks(self) -> tuple[Check, ...]:
        return (
            *self.host.checks(self.store.roots.data, optional_tools=("pi", "betterbench")),
            self.docker.check(),
        )

    def _checks(self, scope: str, target: str) -> tuple[Check, ...]:
        if scope == "job" and target:
            return (Check("job", lambda: self.jobs.inspect_job(target).state),)
        if scope in ("model", "runtime", "profile", "instance") and target:
            host = self._host_checks() if scope == "profile" else ()
            try:
                materials = self.materials(self.store.identity())
                if scope in ("profile", "instance"):
                    runtime = self.runtime(materials)
                    return (*host, *target_checks(runtime, self.clients(), scope, target))
                if scope == "model":
                    expected, scan = materials.models.inspect_model(target)
                    return (Check("model", lambda: digest(asdict(scan)), expected),)
                releases = materials.family(target)
                return tuple(
                    Check(f"bundle:{r.label}", partial(self._check_release, materials, r.id))
                    for r in releases
                )
            except Problem as exc:

                def failure(error: Problem = exc) -> str:
                    raise error

                return (*host, Check(scope, failure))
        return self._host_checks()

    def diagnose(self, scope: str, target: str = "") -> tuple[Finding, ...]:
        if scope == "store":
            return (self.store.compatibility(self.data_origin),)
        store = (
            (self.store.compatibility(self.data_origin),) if scope in ("host", "profile") else ()
        )
        return (*store, *Doctor(self._checks).diagnose(scope, target))

    def observe(self, scope: Workspace, subject: str = "") -> Snapshot:
        store = ""
        try:
            store = self.store.identity()
            if scope == Workspace.INSTANCES and subject == "endpoints":
                rows = self.clients().rows()
            elif scope == Workspace.INSTANCES and subject.startswith("monitor:"):
                rows = (self._monitor(store, subject.removeprefix("monitor:")),)
            else:
                rows = self._rows(scope, store)
                if subject:
                    rows = tuple(row for row in rows if row.key == subject)
        except Problem as exc:
            return Snapshot(
                scope,
                store,
                "",
                time.time(),
                problem=exc.reason,
                blockers=(exc.detail,),
                fresh=False,
                offline=self.offline,
            )
        revision = digest([asdict(row) for row in rows])
        return Snapshot(scope, store, revision, time.time(), rows, offline=self.offline)

    def _monitor(self, store: str, key: str) -> Row:
        serving = Serving(self.runtime(self.materials(store)), Endpoints(self.store))
        active = serving.active(key)
        creation = serving.creation(key)
        gpu = creation.launch.gpu
        if active.state != "running" or not gpu or active.connection.instance != creation.instance:
            raise Problem(Reason.CHANGED, "Select a running instance to monitor")
        reading = Monitor(self.host).sample(gpu)
        if serving.active(key) != active:
            raise Problem(Reason.CHANGED, "Instance changed during observation")
        cpu, memory, device = reading.cpu, reading.memory, reading.gpu
        details: Options = (
            ("device", gpu.claim),
            ("cpu_busy_ticks", cpu.busy_ticks if cpu else None),
            ("cpu_total_ticks", cpu.total_ticks if cpu else None),
            ("memory_available_bytes", memory.available_bytes if memory else None),
            ("memory_total_bytes", memory.total_bytes if memory else None),
            ("gpu_busy_percent", device.busy_percent if device else None),
            ("vram_used_bytes", device.vram_used_bytes if device else None),
            ("vram_total_bytes", device.vram_total_bytes if device else None),
            ("unavailable", ", ".join(reading.failures) or None),
        )
        return Row(
            key,
            str(reading.monotonic_ns),
            "Host-wide resources",
            "Incomplete" if reading.failures else "Observed",
            details=details,
        )

    @staticmethod
    def _job_row(job: Job) -> Row:
        details: Options = (
            ("steps", len(job.progress)),
            ("attempt", job.attempt),
            ("completed", sum(step.state == "succeeded" for step in job.progress)),
            ("started_at", job.started_at),
            ("ended_at", job.ended_at),
        )
        for step, progress in zip(job.review.steps, job.progress, strict=False):
            if step.kind == TRANSFER and progress.state == "running" and progress.total:
                details += (
                    ("transferred_bytes", progress.completed),
                    ("transfer_total_bytes", progress.total),
                )
                break
        return Row(
            job.id,
            str(job.revision),
            job.review.operation,
            job.state,
            job.review.target,
            details,
            job.actions,
        )

    def _rows(self, scope: Workspace, store: str) -> tuple[Row, ...]:
        if scope == Workspace.JOBS:
            return tuple(self._job_row(job) for job in self.jobs.recent())
        if scope == Workspace.MODELS:
            return self.materials(store).model_inventory()
        if scope == Workspace.RUNTIMES:
            return self.runtimes(store).inventory()
        if scope == Workspace.INSTANCES:
            return self.instances().rows()
        if self.preparation is None:
            return profile_inventory(Catalog(self.store, store), self.jobs.recent())
        return tuple(
            Row(
                item.id,
                str(item.revision),
                item.label,
                "Registered",
                actions=("prepare",),
            )
            for item in Catalog(self.store, store).list(Kind(scope.value.removesuffix("s")))
        )


def storage_recovery(data: Path | None, authority: Path | None = None) -> StorageRecovery:
    return StorageRecovery(data, authority if authority is not None else host_authority())


def inspect_storage(data: Path | None, authority: Path | None = None) -> Finding:
    """Inspect storage even when configuration prevents opening a launcher."""
    selection = Roots.inspect(data)
    store = Store(selection.roots, authority if authority is not None else host_authority())
    return store.compatibility(selection.origin, resolution_problem=selection.problem)


def launcher(
    data: Path | None,
    offline: bool,
    *,
    authority: Path | None = None,
    host: LinuxHost | None = None,
    run: Runner | None = None,
    fetch: Fetch = https,
    preparation: Provider | None = None,
) -> Launcher:
    selection = Roots.inspect(data)
    if selection.problem is not None:
        raise selection.problem
    roots = selection.roots
    store = Store(roots, authority if authority is not None else host_authority())
    host = host if host is not None else LinuxHost()
    docker = Docker(
        run if run is not None else LocalRunner(),
        gpus=host.gpus,
        long_run=run if run is not None else LocalRunner(timeout=6 * 3600),
    )
    return Launcher(
        store, Jobs(store), offline, host, docker, fetch, preparation, data_origin=selection.origin
    )
