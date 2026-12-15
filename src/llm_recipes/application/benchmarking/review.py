"""Bind one explicit workload to a borrowed endpoint or a reviewed temporary service."""

from dataclasses import asdict, dataclass

from llm_recipes.application.benchmarking import RUN, Plan, Provider
from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import Connection, Request
from llm_recipes.domain.contracts import (
    Options,
    Problem,
    Reason,
    Review,
    Step,
    canonical,
    validate_options,
)


@dataclass(frozen=True, slots=True)
class Selection:
    provider: Provider
    preset: str
    instance: str

    @classmethod
    def resolve(cls, request: Request, kind: Kind, providers: tuple[Provider, ...]) -> Selection:
        validate_options(request.options)
        options = dict(request.options)
        allowed = {"provider", "preset", "instance", "temporary"}
        if request.operation != RUN or options.keys() - allowed:
            raise Problem(Reason.INVALID, "Unknown benchmark request")
        name, preset = options.get("provider"), options.get("preset")
        found = [p for p in providers if p.describe().name == name]
        if (
            len(found) != 1
            or not isinstance(preset, str)
            or not any(p.name == preset for p in found[0].describe().presets)
        ):
            raise Problem(Reason.UNSUPPORTED, "Select an installed provider and supported preset")
        scope = options.keys() - {"provider", "preset"}
        if kind == Kind.INSTANCE and not scope:
            return cls(found[0], preset, request.target)
        if kind == Kind.PROFILE:
            if scope == {"temporary"} and options["temporary"] is True:
                return cls(found[0], preset, "")
            instance = options.get("instance")
            if scope == {"instance"} and isinstance(instance, str) and instance:
                return cls(found[0], preset, instance)
        raise Problem(Reason.INVALID, "Select an exact instance or an explicit temporary launch")

    def plan(self, service: Connection) -> Plan:
        plan = self.provider.plan(service, self.preset)
        descriptor = self.provider.describe()
        validate_options(plan.requirements)
        if (
            plan.provider != descriptor.name
            or plan.version != descriptor.version
            or plan.preset not in descriptor.presets
            or plan.preset.name != self.preset
            or plan.service != service
            or not plan.argv
            or not plan.tool
        ):
            raise Problem(Reason.CHANGED, "Provider plan differs from the selected workload")
        return plan


def review(
    store: str,
    request: Request,
    plan: Plan,
    instance: str,
    inputs: Options,
    access: tuple[str, ...],
) -> Review:
    fields = dict(inputs)
    claims: tuple[str, ...] = ("benchmark:consumer", "benchmark:" + plan.provider)
    actions: tuple[str, ...]
    if instance:
        claims += ("instance:" + instance, "verify:" + instance)
        actions = ("borrow",)
    else:
        claims += (str(fields["device"]), f"port:{fields['port']}")
        actions = ("temporary-start", "teardown")
    options = canonical(dict(request.options))
    facts: Options = (
        ("request", options),
        ("scope", "borrowed" if instance else "temporary"),
        ("instance", instance),
        ("provider", plan.provider),
        ("version", plan.version),
        ("preset", plan.preset.name),
        ("load", plan.preset.load),
        ("url", plan.service.url),
        ("model", plan.service.served_id),
        ("context", plan.service.context),
        ("tool_sha256", plan.tool),
        ("invocation", canonical(plan.argv)),
        ("requirements", canonical(dict(plan.requirements))),
        ("report", "New private directory; native results, execution log and host-wide telemetry"),
    )
    step = Step(
        RUN,
        request.target,
        (*inputs, *facts, ("workload", canonical(asdict(plan)))),
        access=(*access, *actions, "loopback", "execute", "telemetry", "private-output"),
    )
    return Review(store, RUN, request.target, (step,), facts, claims, request.offline)
