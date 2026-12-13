"""Read-only recipe prerequisites shared by CLI and dashboard operations."""

from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import doctor
from launcher import (
    LaunchOptions,
    Recipe,
    require_selected_root,
    resolve_launch_options,
    serving_script,
    validate_options,
)

Status = Literal["ready", "needs-preparation", "blocked", "unknown", "warning", "skipped"]


@dataclass(frozen=True)
class ReadinessFinding:
    """An observation with explicit blocking relevance and supported next actions."""

    id: str
    status: Status
    detail: str
    scope: str = "recipe"
    required: bool = True
    actions: tuple[str, ...] = ()


@dataclass(frozen=True)
class HostChecks:
    """Host observations reusable within one dashboard refresh, never for starting."""

    docker: doctor.Finding
    devices: doctor.Finding
    observed_at: str


@dataclass(frozen=True)
class ReadinessReport:
    recipe: str
    models: str
    runtime: str
    image: str
    context: int
    draft: str
    vision: str
    observed_at: str
    host_observed_at: str
    findings: tuple[ReadinessFinding, ...]

    @property
    def state(self) -> str:
        """Known blockers take precedence; unobserved prerequisites cannot imply ready."""
        states = {item.status for item in self.findings if item.required}
        for state in ("blocked", "unknown", "needs-preparation"):
            if state in states:
                return state
        return "ready"

    @property
    def ready(self) -> bool:
        return self.state == "ready"

    def as_dict(self) -> dict[str, object]:
        return {"schema_version": 1, **asdict(self), "state": self.state}


class NotReadyError(RuntimeError):
    """A start was refused before creating runtime directories or containers."""

    def __init__(self, report: ReadinessReport) -> None:
        self.report = report
        details = [
            f"{item.id}: {item.detail}"
            for item in report.findings
            if item.required and item.status not in ("ready", "warning", "skipped")
        ]
        actions = sorted({action for item in report.findings for action in item.actions})
        message = f"Recipe {report.recipe} is {report.state}.\n" + "\n".join(details)
        if actions:
            message += "\nSeparate actions: " + ", ".join(actions)
        super().__init__(message)


def inspect_host(*, devices: Path = Path("/dev")) -> HostChecks:
    """Perform bounded noninteractive host checks without running a container."""
    return HostChecks(
        doctor.inspect_command(
            "Docker", ["version", "--format", "{{.Server.Version}}"], "Check Docker access."
        ),
        doctor.check_devices(devices),
        datetime.now(UTC).isoformat(),
    )


def _finding(
    identifier: str,
    finding: doctor.Finding,
    *,
    failure: Status,
    actions: tuple[str, ...],
    scope: str = "recipe",
    required: bool = True,
) -> ReadinessFinding:
    status: Status
    if finding.status == "PASS":
        status = "ready"
    elif not required:
        status = "skipped" if finding.status == "SKIP" else "warning"
    elif finding.code == "unavailable" or finding.status == "SKIP":
        status = "unknown"
    elif finding.status == "WARN":
        status = "warning"
    else:
        status = failure
    if status == "unknown" and identifier in ("configuration", "models"):
        actions = ("check-access", "refresh")
    return ReadinessFinding(
        identifier, status, finding.detail, scope, required, () if status == "ready" else actions
    )


def _runtime(recipe: Recipe) -> ReadinessFinding:
    try:
        doctor.require_file(recipe.runtime_source / "scripts" / serving_script(recipe.adapter))
        doctor.read_json(recipe.runtime_directory / "runtime.json")
        doctor.read_json(recipe.runtime_directory / "container/versions.lock.json")
        recipe.gpu_architecture()
    except (OSError, ValueError) as error:
        status: Status = "unknown" if doctor.failure_code(error) == "unavailable" else "blocked"
        return ReadinessFinding("runtime", status, str(error), actions=("repair-installation",))
    return ReadinessFinding("runtime", "ready", str(recipe.runtime_directory))


def _models(recipe: Recipe, models: Path) -> ReadinessFinding:
    optional = recipe.adapter == "comfyui"
    prepared = doctor.check_prepared(recipe, models)
    invalid = recipe.adapter == "radiance" and prepared.code == "invalid"
    actions = ("prepare-workflow",) if optional else ("prepare",)
    return _finding(
        "models",
        prepared,
        failure="blocked" if invalid else "needs-preparation",
        actions=("review-artifacts",) if invalid else actions,
        required=not optional,
        scope="workflow" if optional else "recipe",
    )


def inspect_recipe(
    recipe: Recipe,
    models: Path,
    *,
    context: int | None = None,
    draft: str | None = None,
    vision: str | None = None,
    host: HostChecks | None = None,
) -> ReadinessReport:
    """Inspect effective prerequisites; no downloads, repairs, or artifact mutations."""
    models = models.expanduser().resolve()
    options = resolve_launch_options(
        recipe,
        name=recipe.name,
        models=models,
        logs=models / "logs" / recipe.name,
        context=context,
        draft=draft,
        vision=vision,
    )
    validate_options(options, recipe.adapter)
    effective = replace(
        recipe,
        draft=options.draft,
        vision=options.vision,
        context=options.context if recipe.adapter == "radiance" else recipe.context,
    )
    try:
        require_selected_root(recipe, models)
    except ValueError as error:
        return ReadinessReport(
            recipe.name,
            str(models),
            recipe.runtime,
            recipe.image,
            options.context,
            options.draft,
            options.vision,
            datetime.now(UTC).isoformat(),
            "",
            (ReadinessFinding("selection", "blocked", str(error)),),
        )
    host = host or inspect_host()
    findings = [
        _finding(
            "docker",
            host.docker,
            failure="unknown",
            actions=("authenticate", "check-host"),
            scope="host",
        ),
        _finding(
            "devices",
            doctor.check_radiance_device() if recipe.adapter == "radiance" else host.devices,
            failure="blocked",
            actions=("check-host",),
            scope="host",
        ),
        _runtime(effective),
    ]
    if host.docker.status == "PASS":
        image = (
            doctor.check_radiance_image(recipe)
            if recipe.adapter == "radiance"
            else doctor.inspect_command(
                "Image",
                ["image", "inspect", recipe.image, "--format", "{{.Id}}"],
                "Use explicit preparation if the selected image is missing.",
            )
        )
        if image.status == "PASS" and (
            not image.detail or (recipe.selection is not None and image.detail != recipe.image)
        ):
            image = doctor.Finding(
                "Image",
                "FAIL",
                "Docker did not confirm the selected image identity.",
                code="unavailable",
            )
        pinned_missing = recipe.selection is not None and image.code == "missing"
        findings.append(
            _finding(
                "image",
                image,
                failure="blocked"
                if pinned_missing or image.code == "invalid"
                else ("needs-preparation" if image.code == "missing" else "unknown"),
                actions=("refresh",)
                if pinned_missing
                else (("prepare",) if image.code == "missing" else ("refresh", "authenticate")),
            )
        )
    else:
        findings.append(
            ReadinessFinding(
                "image",
                "unknown",
                "Image availability could not be observed without Docker access.",
                actions=("authenticate", "refresh"),
            )
        )
    optional = recipe.adapter == "comfyui"
    findings.extend(
        (
            _finding(
                "configuration",
                doctor.check_configuration(effective),
                failure="blocked",
                actions=("review-configuration",),
                required=not optional,
                scope="workflow" if optional else "recipe",
            ),
            _models(effective, models),
            ReadinessFinding(
                "verification",
                "skipped",
                "GPU execution and weight rehashing were not performed."
                if recipe.adapter == "radiance"
                else "GPU execution, image build-lock verification, "
                "and weight rehashing were not performed.",
                required=False,
            ),
        )
    )
    return ReadinessReport(
        recipe.name,
        str(models),
        recipe.runtime,
        recipe.image,
        options.context,
        options.draft,
        options.vision,
        datetime.now(UTC).isoformat(),
        host.observed_at,
        tuple(findings),
    )


def require_ready(recipe: Recipe, options: LaunchOptions) -> None:
    """Reinspect effective requirements immediately before a non-dry-run start."""
    validate_options(options, recipe.adapter)
    report = inspect_recipe(
        recipe,
        options.models,
        context=options.context if recipe.adapter != "comfyui" else None,
        draft=options.draft if recipe.adapter != "comfyui" else None,
        vision=options.vision if recipe.adapter != "comfyui" else None,
    )
    if not report.ready:
        raise NotReadyError(report)
