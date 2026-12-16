"""Display registered identities and read-only preparation projections."""

from llm_recipes.application.contracts import Row
from llm_recipes.application.runtimes.acquisition import Strategy
from llm_recipes.application.runtimes.updates import Availability
from llm_recipes.application.runtimes.workspace import (
    Comparison,
    Consumer,
    Family,
    Installation,
    Release,
    Selection,
)
from llm_recipes.tui.components.inventory import plain

STRATEGIES = {
    Strategy.AUTO: "Automatic / reuse verified image or build locally",
    Strategy.PREBUILT: "Prebuilt / no trusted published image available",
    Strategy.BUILD: "Build locally / use pinned bundle inputs",
}


def row(release: Release) -> Row:
    runtime = release.runtime
    return Row(
        release.id,
        runtime.bundle,
        runtime.release,
        release.state,
        f"Images recorded: {len(release.installations)} / Profiles: {len(release.profiles)}",
    )


def overview(family: Family) -> str:
    if family.availability == Availability.PINNED_ONLY:
        return (
            "Pinned only / no latest resolver.\n"
            "Radiance: local Qwen4-35B-A3B IQ4R v4 RAD, text only, no draft."
        )
    return "Packaged and registered releases only. No latest resolver."


def identity(release: Release) -> str:
    runtime = release.runtime
    label = plain(
        f"{runtime.family} / {runtime.release} / {runtime.platform} / {runtime.architecture}"
    )
    return f"{label} / {release.state}\nBundle SHA-256:\n{runtime.bundle}"


def consumer(profile: Consumer) -> str:
    return plain(f"{profile.name} / revision {profile.revision} / {profile.id}")


def image_label(image: Installation) -> str:
    digest = image.image.removeprefix("sha256:")
    return plain(f"{image.daemon} / image {digest[:16]}…{digest[-12:]}")


def subject(selection: Selection) -> str:
    lines = [identity(selection.release)]
    if image := selection.installation:
        lines.append(plain(f"Existing image SHA-256 on {image.daemon} / no build"))
        lines.append(image.image.removeprefix("sha256:"))
    else:
        lines.append(STRATEGIES[selection.strategy])
    if selection.profiles:
        lines.append("Sequential GPU checks on one image / profile pins unchanged")
        lines.extend(consumer(profile) for profile in selection.profiles)
    else:
        lines.append("No model or GPU test / profile pins unchanged")
    return "\n".join(lines)


def comparison_text(comparisons: tuple[Comparison, ...]) -> str:
    lines = ["If switched to this bundle / no profile changes"]
    if not comparisons:
        lines.append("No profiles in this family.")
    for comparison in comparisons:
        lines.append(consumer(comparison.profile))
        lines.append(plain(f"Current release: {comparison.release_id}"))
        if impact := comparison.impact:
            relaunch = "yes" if impact.restart else "no"
            verification = "yes" if impact.verification else "no"
            lines.append(f"Relaunch: {relaunch} / Verification: {verification}")
            lines.append(plain(f"Reuse: {', '.join(impact.reused) or 'none'}"))
            lines.append(plain(f"Conversion: {', '.join(impact.conversions) or 'none'}"))
        else:
            reason = plain(comparison.reason).removeprefix("Cannot compare: ")
            lines.append(f"Cannot compare: {reason}")
    return "\n".join(lines)
