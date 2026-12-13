"""Verify one canonical recipe against a completed standalone runtime build."""

import argparse
import fcntl
import hashlib
import subprocess
import sys
import tarfile
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import upgrade_runtime
import upgrade_strata as trials
from comfyui_upgrade import DEPENDENCY_FILES
from command_hints import command_hint
from doctor import read_json
from launcher import Recipe, discover_recipes, refresh_sudo_ticket
from lifecycle_locks import file_guard, trial_guard
from preparation_recovery import require_no_interrupted_jobs
from private_records import read_bounded_record
from runtime_build_jobs import (
    BuildJob,
    BuildScope,
    inspect_runtime_build_result,
    read_successful_runtime_build,
)
from runtime_build_plan import RuntimeBuildPlan, bind_trial_installation, validate_runtime_build
from trial_process import retain_trial_guards


def add_runtime_trial_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--source", type=Path, required=True, help="Approved source checkout")
    parser.add_argument("--prefix", type=Path, required=True, help="Installation and build prefix")
    parser.add_argument(
        "--candidate", required=True, help="Approved candidate release from the build"
    )
    parser.add_argument("--job", required=True, help="Successful build job ID")
    parser.add_argument("--recipe", required=True, help="One canonical recipe ID")
    parser.add_argument("--models", type=Path, required=True, help="Exact data root to verify")
    parser.add_argument("trial_action", choices=("attach", "resume", "adopt", "rollback"))


def runtime_trial_command_line(
    plan: RuntimeBuildPlan, job: BuildJob, action: str, *, recipe: str, models: str
) -> list[str]:
    return [
        str(plan.prefix / "bin/llm-recipes"),
        "runtime-trial",
        "--source",
        str(plan.source.checkout),
        "--prefix",
        str(plan.prefix),
        "--candidate",
        plan.release,
        "--job",
        job.identifier,
        "--recipe",
        recipe,
        "--models",
        models,
        action,
    ]


def canonical_trial_config(plan: RuntimeBuildPlan, recipe: Recipe) -> dict[str, str]:
    """Compare the installed config with the job's committed source, not editing state."""
    application = plan.prefix / "app"
    if (
        recipe.directory != application / "recipes" / recipe.name
        or recipe.runtime_directory != application / "runtimes" / recipe.runtime
    ):
        raise ValueError(f"{recipe.name}: redirected canonical recipe or runtime directory")
    relative = trials.manifest_path(recipe.name).parent
    listed = subprocess.check_output(
        [
            "git",
            "-C",
            str(plan.source.checkout),
            "ls-tree",
            "-r",
            "--name-only",
            "-z",
            plan.source.commit,
            "--",
            str(relative),
        ],
        timeout=15,
    )
    config = {}
    for path in listed.decode().strip("\0").split("\0"):
        if not path or not Path(path).is_relative_to(relative):
            raise ValueError(f"{recipe.name}: invalid committed recipe configuration")
        committed = subprocess.check_output(
            ["git", "-C", str(plan.source.checkout), "show", f"{plan.source.commit}:{path}"],
            timeout=15,
        )
        config[str(Path(path).relative_to(relative))] = hashlib.sha256(committed).hexdigest()
    for directory in (recipe.directory / "config", plan.source.checkout / relative):
        if _config_hashes(directory) != config:
            raise ValueError(
                f"{recipe.name}: recipe configuration differs from the approved source"
            )
    return config


def _config_hashes(config: Path) -> dict[str, str]:
    if config.resolve() != config or not config.is_dir():
        raise ValueError(f"Invalid recipe configuration directory: {config}")
    result = {}
    for path in config.rglob("*"):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError(f"Invalid recipe configuration entry: {path}")
        if path.is_file():
            data = read_bounded_record(path)
            result[str(path.relative_to(config))] = hashlib.sha256(data).hexdigest()
    return result


@dataclass(frozen=True)
class AttachedTrial:
    plan: RuntimeBuildPlan
    job: BuildJob
    recipe: Recipe
    models: Path
    config: dict[str, str]

    @property
    def key(self) -> str:
        recipe_hash = hashlib.sha256(self.recipe.name.encode()).hexdigest()[:16]
        return f"v0-build-{self.job.identifier}-{recipe_hash}"

    @property
    def record(self) -> Path:
        return self.plan.source.registry / f"{self.plan.family}-trials" / f"{self.key}.json"

    @property
    def candidate(self) -> Path:
        source = self.plan.source.checkout
        return source.with_name(f"{source.name}-{self.plan.family}-{self.key}")

    @property
    def pins(self) -> Path:
        return Path("runtimes") / self.plan.family / "releases" / self.key

    def scope(self) -> dict[str, object]:
        return {
            "job": self.job.identifier,
            "plan_sha256": self.job.plan_sha256,
            "installation": self.plan.installation_stamp,
            "image_id": self.job.image_id,
            "recipe": self.recipe.name,
            "config": self.config,
        }

    def files(self) -> dict[str, Any]:
        manifest = trials.manifest_path(self.recipe.name)
        launch = read_json(self.recipe.directory / "config/launch.json")
        files = {
            str(manifest): {**launch, "runtime": self.pins.relative_to("runtimes").as_posix()},
            str(self.pins / "runtime.json"): self.plan.descriptor.decode(),
            str(self.pins / "container/versions.lock.json"): self.plan.versions.decode(),
        }
        if self.plan.family == "comfyui":
            for entry in self.plan.inputs:
                if entry.relative in DEPENDENCY_FILES and entry.contents is not None:
                    path = str(self.pins / "container" / entry.relative)
                    files[path] = entry.contents.decode()
        if files.keys() != trials.expected_trial_files(self.pins, [self.recipe.name]):
            raise ValueError("Candidate has missing or unexpected release files")
        return files

    @property
    def donor_release(self) -> str:
        return Path(self.recipe.runtime).name if "/" in self.recipe.runtime else "base"

    def metadata(self) -> dict[str, Any]:
        return {
            "build_attachment": self.scope(),
            "model_locks": {self.recipe.name: upgrade_runtime.validated_model_lock(self.recipe)},
            "donors": {self.recipe.name: self.donor_release},
        }

    def check_state(self, state: dict[str, Any], files: dict[str, Any]) -> None:
        if (
            any(state.get(name) != value for name, value in self.metadata().items())
            or state.get("candidate") != str(self.candidate)
            or state.get("models") != str(self.models)
            or state.get("files") != files
            or state.get("image_id") not in (None, self.job.image_id)
        ):
            raise ValueError(
                "Requested recipe, build, installation or data root differs from the attached trial"
            )

    def check_worktree(self, files: dict[str, Any], *, complete: bool = True) -> bool:
        """Validate generated files, and report whether staging is complete."""
        candidate = self.candidate
        if candidate.resolve() != candidate:
            raise ValueError(f"Redirected candidate checkout: {candidate}")
        excluded = [f":(exclude){name}" for name in files]
        git = ["git", "--no-optional-locks", "-C", str(candidate)]
        changed = subprocess.check_output(
            [
                *git,
                "diff",
                "--no-ext-diff",
                "--no-textconv",
                "--name-only",
                self.plan.source.commit,
                "--",
                ".",
                *excluded,
            ],
            timeout=15,
        )
        untracked = subprocess.check_output([*git, "ls-files", "--others", "-z"], timeout=15)
        if changed.strip() or any(
            name not in files
            and Path(name).suffix != ".pyc"
            and "__pycache__" not in Path(name).parts
            for name in untracked.decode().split("\0")
            if name
        ):
            raise ValueError("Candidate files differ from the approved source checkout")
        config = _config_hashes(candidate / trials.manifest_path(self.recipe.name).parent)
        expected = dict(self.config)
        if files:
            config.pop("launch.json", None)
            expected.pop("launch.json", None)
        fully_staged = True
        for name, value in files.items():
            path = candidate / name
            original = (
                read_bounded_record(self.plan.source.checkout / name)
                if not complete and Path(name) == trials.manifest_path(self.recipe.name)
                else None
            )
            if not trials.check_stage_destination(path, value, original):
                if complete:
                    raise ValueError(f"Candidate file differs from the approved trial: {path}")
                fully_staged = False
        if config != expected:
            raise ValueError("Candidate recipe configuration differs from the approved scope")
        return fully_staged

    def manage(self, action: str, installation: int) -> None:
        if self.record.resolve() != self.record:
            raise ValueError(f"Redirected trial record: {self.record}")
        files = self.files()
        state = read_json(self.record)
        self.check_state(state, files)
        if not self.candidate.is_dir():
            raise ValueError(f"Attached trial checkout is missing: {self.candidate}")
        self.check_out()
        self.check_worktree(files)

        def verify_adoption(current: dict[str, Any], image: str) -> None:
            if self.job.image_id is None:
                raise ValueError("Attached adoption requires an immutable build result")
            self.check_state(current, files)
            self.check_worktree(files)
            upgrade_runtime.check_adoption(
                self.recipe.name,
                self.key,
                current,
                image,
                verified_image=self.job.image_id,
                resume=self.command("resume"),
            )

        with ExitStack() as guards:
            trials.manage_trial(
                self.key,
                action == "rollback",
                guards,
                self.plan.family,
                verify_adoption=verify_adoption,
                recipe_name=self.recipe.name,
                attachment=trials.AttachedTrialScope(
                    self.plan.source.checkout,
                    self.plan.prefix,
                    self.models,
                    self.record,
                    installation,
                ),
            )

    def command(self, action: str) -> list[str]:
        return runtime_trial_command_line(
            self.plan, self.job, action, recipe=self.recipe.name, models=str(self.models)
        )

    def verify(self, action: str) -> None:
        if (image_id := self.job.image_id) is None:
            raise ValueError("Attached verification requires an immutable build image")
        record, candidate = self.record, self.candidate
        if record.resolve() != record:
            raise ValueError(f"Redirected trial record: {record}")
        files = self.files()
        if action == "attach":
            if record.exists():
                raise ValueError("This build is already attached to the recipe; use resume")
            state = {}
        else:
            state = read_json(record)
            self.check_state(state, files)
            if not candidate.is_dir():
                raise ValueError(f"Attached trial checkout is missing: {candidate}")
        self.check_out()
        self.check_worktree(files if state else {}, complete=False)
        try:
            trials.stage_files(
                record,
                state,
                files,
                candidate,
                self.models,
                [self.recipe.name],
                metadata=self.metadata(),
                source=self.plan.source.checkout,
            )
            self.check_worktree(files)
            upgrade_runtime.run_trial(
                self.plan.family,
                self.key,
                self.models,
                argparse.Namespace(image_only=False, verify=True, allow_copy=False),
                record=record,
                prefix=self.plan.prefix,
                immutable_id=image_id,
            )
        except OSError, ValueError, subprocess.SubprocessError:
            retry = "resume" if record.is_file() else "attach"
            print(
                command_hint(
                    "Retry verification with the same scope",
                    self.command(retry),
                    stream=sys.stderr,
                ),
                file=sys.stderr,
            )
            raise
        try:
            self.check_worktree(files)
        except OSError, ValueError, subprocess.SubprocessError:
            state = read_json(record)
            state.pop("model_smoke", None)
            trials.save(record, state)
            raise

    def check_out(self) -> None:
        trials.worktree(
            self.plan.source.checkout,
            self.key,
            (self.recipe.name,),
            self.plan.family,
            update_reference=False,
        )


def runtime_trial_cli(args: argparse.Namespace, *, application: Path) -> int:
    try:
        scope = BuildScope(
            args.source.expanduser().resolve(strict=True), args.prefix.expanduser().resolve()
        )
        if application != scope.prefix / "app" or not (application / "VERSION").is_file():
            raise ValueError("Run the llm-recipes installed at the specified prefix")
        models = args.models.expanduser().resolve(strict=True)
        if not models.is_dir():
            raise ValueError("--models must name the selected data directory")
        action = args.trial_action
        managing = action in ("adopt", "rollback")
        with trial_guard(scope.prefix, exclusive=False) as trial_guard_fd:
            plan, job = read_successful_runtime_build(scope, args.job)
            if args.candidate != plan.release:
                raise ValueError("Candidate does not match the approved build release")
            with (plan.source.registry / f"{plan.family}-upgrade.lock").open("a") as guard:
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                with (
                    file_guard(scope.prefix / ".install.lock", exclusive=managing) as installation,
                    retain_trial_guards(trial_guard_fd, guard.fileno(), installation),
                ):
                    _run_scoped_trial(args, application, scope, plan, job, models, installation)
    except (
        KeyError,
        TypeError,
        ValueError,
        OSError,
        subprocess.SubprocessError,
        tarfile.TarError,
    ) as error:
        print(f"runtime-trial: {error}", file=sys.stderr)
        return 1
    else:
        return 0


def _run_scoped_trial(
    args: argparse.Namespace,
    application: Path,
    scope: BuildScope,
    plan: RuntimeBuildPlan,
    job: BuildJob,
    models: Path,
    installation: int,
) -> None:
    action = args.trial_action
    if action == "rollback":
        # Pruning the candidate image must not force a build just to restore the predecessor.
        plan = bind_trial_installation(plan)
        validate_runtime_build(plan)
    else:
        refresh_sudo_ticket()
        plan, job = inspect_runtime_build_result(scope, job.identifier, for_trial=True)
    catalog = discover_recipes(application / "recipes", name=args.recipe, local=False)
    if (recipe := catalog.get(args.recipe)) is None or recipe.runtime_source.name != plan.family:
        raise ValueError(f"Choose a canonical recipe for {plan.family}")
    attached = AttachedTrial(plan, job, recipe, models, canonical_trial_config(plan, recipe))
    if action in ("adopt", "rollback"):
        attached.manage(action, installation)
        if action == "adopt":
            print(
                command_hint(
                    "Restore the prior selection", attached.command("rollback"), stream=sys.stdout
                )
            )
    else:
        require_no_interrupted_jobs(scope.prefix, models)
        attached.verify(action)
        print(
            command_hint(
                "Adopt the verified recipe locally", attached.command("adopt"), stream=sys.stdout
            )
        )
