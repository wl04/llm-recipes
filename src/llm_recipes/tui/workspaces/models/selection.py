"""Bind download reviews to the inspected manifest."""

from dataclasses import asdict, dataclass

from llm_recipes.application.contracts import Request
from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.domain.contracts import Problem, Reason, Review, canonical
from llm_recipes.tui.components.inventory import plain


def inventory(files: tuple[PinnedFile, ...]) -> str:
    return "\n".join(
        f"{plain(f'{file.name} / {file.size} B / {file.url}')}\nSHA-256: {file.sha256}"
        for file in files
    )


@dataclass(frozen=True)
class Selection:
    request: Request
    files: tuple[PinnedFile, ...]

    @property
    def subject(self) -> str:
        total = sum(file.size for file in self.files)
        return (
            f"Managed storage: up to {total} B of payload. Only listed transfers need space.\n"
            f"Reuse preserves ownership. No source changes or overwrites.\n{inventory(self.files)}"
        )

    def guard(self, review: Review) -> None:
        source = self.request.target
        inputs = (("files", canonical([asdict(file) for file in self.files])),)
        if (
            review.operation != self.request.operation
            or review.target != source
            or not review.steps
            or review.steps[-1].kind != "register-cache"
            or review.steps[-1].target != source
            or review.steps[-1].inputs != inputs
        ):
            raise Problem(Reason.CHANGED, "Selection changed. Go back and inspect the source.")
        allowed = {file.sha256: file for file in self.files}
        for step in review.steps[:-1]:
            file = allowed.pop(step.target, None)
            if (
                step.kind != "download"
                or file is None
                or step.size != file.size
                or step.inputs != (("file", canonical(asdict(file))),)
            ):
                raise Problem(Reason.CHANGED, "Transfer changed. Inspect the source again.")
