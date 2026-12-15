"""Evaluate native settings, placement and compatibility on the same pinned selection."""

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace

from llm_recipes.application.contracts import GPU, Allocation, Estimate, Setting
from llm_recipes.application.models import Variant
from llm_recipes.application.runtimes.bundles import Bundle
from llm_recipes.domain import capacity, compatibility, recommendations
from llm_recipes.domain.contracts import Options, Problem, Reason, canonical, digest
from llm_recipes.domain.recommendations import Configuration, Preset, Ranking

from . import Target


@dataclass(frozen=True, slots=True)
class Inputs:
    variant: Variant
    bundle: Bundle
    devices: tuple[GPU, ...]

    def selection(self, descriptors: tuple[Setting, ...]) -> Selection:
        claims = tuple(device.claim for device in self.devices)
        if not claims or len(set(claims)) != len(claims):
            raise Problem(Reason.INVALID, "Expected distinct selected devices")
        return Selection(
            digest(asdict(self.variant)), self.bundle.sha256, claims, descriptors, self
        )


@dataclass(frozen=True, slots=True)
class Selection:
    model: str
    release: str
    devices: tuple[str, ...]
    descriptors: tuple[Setting, ...]
    inputs: Inputs | None = None

    def __post_init__(self) -> None:
        if self.inputs and (
            self.release != self.inputs.bundle.sha256
            or self.model != digest(asdict(self.inputs.variant))
            or self.devices != tuple(device.claim for device in self.inputs.devices)
        ):
            raise Problem(Reason.CHANGED, "Selection does not match verified inputs")

    @property
    def target(self) -> recommendations.Target:
        hardware = digest([asdict(d) for d in self.inputs.devices]) if self.inputs else ""
        return recommendations.Target(self.model, self.release, self.devices, hardware)

    def assess(
        self,
        overrides: Options,
        demand: Callable[[Options], capacity.Demand],
        checks: Callable[[Options], tuple[compatibility.Check, ...]],
        *,
        supported: tuple[Preset, ...] = (),
        selected: Preset | None = None,
    ) -> Assessment:
        config = recommendations.configure(
            self.descriptors, overrides, self.target, supported=supported, selected=selected
        )
        request = demand(config.effective)
        devices = tuple(d.name for d in request.devices if d.name != "host")
        workload = {
            "context": request.context,
            "slots": request.slots,
            "concurrency": request.slots,
            "cache_bits": request.cache_bits,
        }
        if (
            devices != self.devices
            or request.model not in ("", self.model)
            or request.runtime not in ("", self.release)
            or request.hardware not in ("", self.target.hardware)
            or canonical(request.settings) != canonical(config.effective)
            or any(
                key in workload and canonical(value) != canonical(workload[key])
                for key, value in config.effective
            )
        ):
            raise Problem(Reason.CHANGED, "Placement does not match selection")
        constraints = checks(config.effective)
        if self.inputs:
            gpus = {gpu.claim: gpu for gpu in self.inputs.devices}
            for pool in request.devices:
                if pool.name == "host":
                    continue
                gpu = gpus[pool.name]
                if pool.capacity_bytes is not None and pool.capacity_bytes > gpu.vram_bytes:
                    raise Problem(Reason.CHANGED, "Placement exceeds observed VRAM", pool.name)
                if constraints:
                    constraints += (
                        compatibility.Check(
                            pool.name,
                            gpu.gfx == self.inputs.bundle.architecture,
                            f"Device {gpu.gfx}, runtime {self.inputs.bundle.architecture}",
                            "Choose a matching runtime or device",
                        ),
                    )
        exact = replace(
            request,
            model=self.model,
            runtime=self.release,
            settings=config.effective,
            hardware=self.target.hardware,
        )
        return Assessment(
            self.target,
            config,
            compatibility.assess(constraints),
            capacity.estimate(exact),
            selected,
        )


@dataclass(frozen=True, slots=True)
class Assessment:
    selection: recommendations.Target
    configuration: Configuration
    compatibility: compatibility.Compatibility
    estimate: capacity.Estimate
    preset: Preset | None

    def rank(self, *others: Assessment) -> Ranking:
        choices = (self, *others)
        return recommendations.rank(
            tuple(
                recommendations.Candidate(
                    item.selection,
                    item.compatibility,
                    item.estimate,
                    "; ".join(item.estimate.assumptions),
                    item.preset,
                )
                for item in choices
            ),
            tuple(item.preset for item in choices if item.preset),
        )

    def apply(self, target: Target) -> Target:
        identity = dict(target.identity)
        devices = self.selection.devices
        expected = devices[0] if len(devices) == 1 else canonical(devices)
        if (
            identity.get("model") != self.selection.model
            or identity.get("release") != self.selection.runtime
            or identity.get("device") != expected
            or canonical(dict(target.settings)) != canonical(dict(self.configuration.effective))
        ):
            raise Problem(Reason.CHANGED, "Assessment does not match preparation")
        if self.selection.hardware:
            if identity.get("hardware", self.selection.hardware) != self.selection.hardware:
                raise Problem(Reason.CHANGED, "Selected hardware changed")
            identity["hardware"] = self.selection.hardware
        estimate = Estimate(
            tuple(
                Allocation(
                    a.device,
                    a.component,
                    a.bytes,
                    a.confidence,
                    a.source,
                    a.upper_bytes,
                    a.fresh,
                    a.shared_id,
                    a.calibration,
                )
                for a in self.estimate.allocations
            ),
            self.estimate.peak_disk,
            self.estimate.fit,
            self.estimate.assumptions,
        )
        return replace(
            target,
            identity=tuple(identity.items()),
            estimate=estimate,
            compatibility=self.compatibility.outcome,
            blockers=target.blockers + self.compatibility.blockers + self.estimate.blockers,
            warnings=target.warnings + self.compatibility.warnings + self.estimate.warnings,
        )
