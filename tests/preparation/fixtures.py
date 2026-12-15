"""CPU adapter with content-addressed output observations, not a live engine."""

from dataclasses import dataclass, field

from llm_recipes.application.contracts import Request, Setting
from llm_recipes.application.preparation import Target, verification_targets
from llm_recipes.application.preparation.assessment import Selection
from llm_recipes.domain.capacity import Demand, Device
from llm_recipes.domain.compatibility import Check
from llm_recipes.domain.contracts import Options, Problem, Reason, Step, canonical, digest
from llm_recipes.domain.preparation import Need, Output, State, Work

SETTINGS = (
    Setting("context", "Context", "int", 4096, "Window", ("capacity",), "tokens", 1, 16384),
    Setting("vision", "Vision", "bool", False, "Projector", ("prepare",)),
    Setting("mtp", "MTP", "bool", False, "Additional head", ("prepare",)),
)


@dataclass
class Engine:
    revision: int = 1
    representation: str = "gguf"
    vision: bool = True
    mtp: bool = False
    context: int = 4096
    endpoint: str = "localhost:5190"
    source: str = "local"
    projector: str = "pin-1"
    gpu: str = "gpu:cpu-fixture:1"
    release: str = "bundle-1"
    compatibility: str = "compatible"
    reuse: bool = True
    fail: str = ""
    interrupt: str = ""
    drift_after: str = ""
    replace_after: str = ""
    outputs: dict[str, Output] = field(default_factory=dict)
    intents: dict[str, Output] = field(default_factory=dict)
    attempts: list[Work] = field(default_factory=list)

    def resolve(self, request: Request) -> Target:
        release = Need("bundle", "bundle", State.VERIFIED, proof=digest(self.release))
        image = Need(
            "runtime",
            "image",
            State.MISSING,
            Step(
                "build-image",
                "image",
                (("bundle", release.proof), ("release", self.release), ("daemon", "cpu-fixture")),
                ("bundle",),
                size=100,
                access=("docker",),
                allow_reuse=self.reuse,
            ),
            scratch=25,
            reason="Missing image",
            remedy="Build locally",
        )
        identity = (
            ("daemon", "cpu-fixture"),
            ("release", self.release),
            ("release_id", "release"),
            ("bundle", release.proof),
        )
        if request.operation == "runtimes.build":
            return Target((image, release), identity, claims=("image:cpu-fixture:" + self.release,))
        needs = [release, image, Need("shard", "main", State.VERIFIED, proof=digest(self.source))]
        sources = ["main", "image"]
        for enabled, role in ((self.vision, "projector"), (self.mtp, "mtp")):
            if not enabled:
                needs.append(Need(role, role, State.DISABLED))
                continue
            sources.append(role)
            step = Step(
                "download",
                role,
                (("pin", self.projector),),
                size=15,
                access=("network",),
                allow_reuse=True,
            )
            needs.append(
                Need(
                    role,
                    role,
                    State.MISSING,
                    step,
                    reason="Missing optional input",
                    remedy="Fetch pinned bytes",
                )
            )
        prerequisites = tuple(sources)
        if self.representation != "exl3":
            convert = Step(
                "convert",
                "packed",
                (("format", self.representation),),
                prerequisites,
                size=30,
                allow_reuse=True,
            )
            needs.append(Need("conversion", "packed", State.REQUIRED, convert, scratch=10))
            prerequisites = ("image", "packed")

        def demand(values: Options) -> Demand:
            context = dict(values)["context"]
            assert type(context) is int
            devices = (
                Device(self.gpu, 50000, 100, 10, (71,), 4),
                Device("host", 10000, 100, 10, (), 0),
            )
            return Demand(context, 1, 16, "dense", devices, (), "CPU fixture", settings=values)

        supported = {"compatible": True, "unsupported": False, "unknown": None}
        assessment = Selection(self.source, self.release, (self.gpu,), SETTINGS).assess(
            (("context", self.context), ("vision", self.vision), ("mtp", self.mtp)),
            demand,
            lambda _: (
                Check("layout", supported[self.compatibility], self.compatibility, "Check"),
            ),
        )
        targets = verification_targets(request)
        for profile in targets:
            key = "check:" + profile
            step = Step(
                "verify",
                key,
                (
                    ("profile", profile),
                    ("lifecycle", "temporary"),
                    ("revision", self.revision),
                    ("model", self.source),
                    ("release", self.release),
                    ("device", self.gpu),
                    ("daemon", "cpu-fixture"),
                    ("port", 5191 if profile == "two" else 5190),
                    ("settings", canonical(dict(assessment.configuration.effective))),
                ),
                prerequisites,
                size=0,
                access=("docker", "gpu"),
            )
            needs.append(Need("verification", key, State.REQUIRED, step))

        target = Target(
            tuple(needs),
            (
                *identity,
                ("model", self.source),
                ("revision", self.revision),
                ("endpoint", "localhost:5191" if request.target == "two" else self.endpoint),
                ("device", self.gpu),
            ),
            settings=assessment.configuration.effective,
        )
        return assessment.apply(target)

    def inspect(self, work: Work) -> Output | None:
        return self.outputs.get(work.step.target)

    def execute(self, work: Work, intent: str) -> Output:
        key = work.step.target
        self.attempts.append(work)
        if key == self.fail:
            raise Problem(Reason.FAILED, "Confirmed failed effect", key)
        result = Output(key, digest((key, intent)), work.identity)
        self.outputs[key] = self.intents[intent] = result
        if key == self.drift_after:
            self.revision += 1
        if key == self.replace_after:
            original = self.outputs["image"]
            self.outputs["image"] = Output("image", digest("other"), original.producer)
        if key == self.interrupt:
            raise Problem(Reason.UNCERTAIN, "Lost acknowledgment")
        return result

    def recover(self, work: Work, intent: str) -> Output:
        if intent not in self.intents:
            raise Problem(Reason.UNCERTAIN, "Unknown outcome", work.step.target)
        return self.intents[intent]
