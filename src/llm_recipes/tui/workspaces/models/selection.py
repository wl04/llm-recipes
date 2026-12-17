"""Bind every review, including a replacement plan, to the inspected inputs."""

from dataclasses import asdict, dataclass

from llm_recipes.application.contracts import Request
from llm_recipes.application.models import ModelFile, Scan
from llm_recipes.application.models.local import NON_GGUF, observed, select
from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, canonical, digest
from llm_recipes.tui.components.inventory import plain


def inventory(files: tuple[ModelFile | PinnedFile, ...]) -> str:
    lines = []
    for file in files:
        location = file.url if isinstance(file, PinnedFile) else file.path
        lines.append(plain(f"{file.name} / {file.size} B / {location}"))
        lines.append(f"SHA-256: {file.sha256}")
    return "\n".join(lines)


@dataclass(frozen=True)
class Selection:
    request: Request
    files: tuple[ModelFile | PinnedFile, ...]
    proof: str = ""

    @classmethod
    def local(
        cls, scan: Scan, keys: list[str], *, copy: bool, name: str | None = None
    ) -> Selection:
        if not keys:
            raise Problem(Reason.INVALID, "Check at least one variant")
        chosen = select(scan, tuple(keys))
        options: Options = (("variants", canonical(sorted(keys))),)
        if name is not None:
            options += (("display_name", name),)
        request = Request("models.copy" if copy else "models.add", scan.source, options)
        return cls(request, observed(chosen), digest(asdict(chosen)))

    @property
    def subject(self) -> str:
        total = sum(file.size for file in self.files)
        if self.request.operation == "models.add":
            effect = "External, read-only / 0 B copied"
        else:
            effect = (
                f"Managed storage: up to {total} B of payload. Only listed transfers need space.\n"
                "Reuse preserves ownership. No source changes or overwrites."
            )
        name = dict(self.request.options).get("display_name")
        heading = f"Display name: {plain(name)}\n" if name else ""
        return f"{heading}{effect}\n{inventory(self.files)}"

    def guard(self, review: Review) -> None:
        operation = self.request.operation
        external = operation == "models.add"
        expected = "register-external" if external else "register-cache"
        source = self.request.target
        inputs: Options = (("files", canonical([asdict(f) for f in self.files])),)
        if self.proof:
            inputs = ("proof", self.proof), *inputs, *self.request.options, (NON_GGUF, True)
        if (
            review.operation != operation
            or review.target != source
            or not review.steps
            or review.steps[-1].kind != expected
            or review.steps[-1].target != source
            or review.steps[-1].inputs != inputs
            or (
                self.proof
                and dict(review.facts).get("request") != canonical(dict(self.request.options))
            )
        ):
            raise Problem(Reason.CHANGED, "Selection changed. Go back and inspect the source.")
        # Verified cache hits may remove transfers, but cannot introduce a different file.
        allowed = {f.sha256: f for f in self.files}
        for step in review.steps[:-1]:
            file = allowed.pop(step.target, None)
            if (
                external
                or step.kind != ("copy" if self.proof else "download")
                or file is None
                or step.size != file.size
                or step.inputs != (("file", canonical(asdict(file))),)
            ):
                raise Problem(Reason.CHANGED, "Transfer changed. Inspect the source again.")
