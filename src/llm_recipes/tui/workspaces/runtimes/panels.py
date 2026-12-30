"""Release choices and build requirements for the Runtimes workspace."""

from rich.cells import cell_len
from rich.text import Text

from llm_recipes.application.runtimes.docker_build import PROVISIONING_WARNINGS
from llm_recipes.domain.contracts import Review
from llm_recipes.tui.components.inventory import plain
from llm_recipes.tui.reviews.presentation import DecisionPanels


def release_row(family: str, version: str, state: str) -> Text:
    """Align terminal cells without clipping the release discriminator."""
    family = plain(family)
    version = plain(version)
    family_gap = " " * max(2, 12 - cell_len(family))
    version_gap = " " * max(2, 24 - cell_len(version))
    return Text(f"{family}{family_gap}{version}{version_gap}{plain(state)}")


def _effects(review: Review) -> str:
    if not review.steps:
        return "No work proposed." if review.blockers else "Reuse the verified image."

    kinds = [step.kind for step in review.steps]
    descriptions = {
        "register-packaged-bundle": "register the package",
        "pull-base": "download the bases" if kinds.count("pull-base") > 1 else "download the base",
        "build-image": "build the image locally",
    }
    actions = [descriptions[kind] for kind in dict.fromkeys(kinds)]
    if len(actions) > 1:
        actions[-2:] = [" and ".join(actions[-2:])]
    return ", ".join(actions).capitalize() + "."


def requirements(
    review: Review, panels: DecisionPanels, notices: list[str], muted: str, success: str
) -> Text:
    """Show the reviewed costs and access below the exact release heading."""
    warnings = [f"Warning: {w}" for w in review.warnings if w not in PROVISIONING_WARNINGS]
    # The smallest split pane has 51 content cells, including the 12-cell label.
    transfer = panels.transfer
    if cell_len(transfer) > 39:
        transfer = transfer.replace(" · ", "\n            ", 1)
    disk = panels.disk
    if panels.free:
        disk = f"{disk} peak allowance\n            {panels.free}"
    return Text.assemble(
        "".join(f"{plain(note)}\n" for note in (*notices, *warnings)),
        ("Download    ", muted),
        transfer,
        ("\nDisk space  ", muted),
        disk,
        ("\nDocker      ", muted),
        ("Ready", f"bold {success}") if panels.allowed else panels.docker,
        " · Rechecked at build time" if panels.allowed and review.steps else "",
        "\n" if panels.free else "\n\n",
        _effects(review),
    )
