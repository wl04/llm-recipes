"""Evaluate native settings, placement and compatibility on the same pinned selection."""

from collections.abc import Callable
from dataclasses import dataclass, replace

from llm_recipes.application.contracts import Allocation, Estimate, Setting
from llm_recipes.domain import capacity, compatibility, recommendations
from llm_recipes.domain.contracts import Options, Problem, Reason, canonical
from llm_recipes.domain.recommendations import Configuration, Preset, Ranking

from . import Target


@dataclass(frozen=True, slots=True)
class Selection:
    model: str
    release: str
    devices: tuple[str, ...]
    descriptors: tuple[Setting, ...]

    @property
    def target(self) -> recommendations.Target:
        return recommendations.Target(self.model, self.release, self.devices)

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
        if (
            devices != self.devices
            or request.model not in ("", self.model)
            or request.runtime not in ("", self.release)
            or (request.settings and canonical(request.settings) != canonical(config.effective))
        ):
            raise Problem(Reason.CHANGED, "Placement does not match selection")
        exact = replace(request, model=self.model, runtime=self.release, settings=config.effective)
        return Assessment(
            self.target,
            config,
            compatibility.assess(checks(config.effective)),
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
            estimate=estimate,
            compatibility=self.compatibility.outcome,
            blockers=target.blockers + self.compatibility.blockers + self.estimate.blockers,
            warnings=target.warnings + self.compatibility.warnings + self.estimate.warnings,
        )
