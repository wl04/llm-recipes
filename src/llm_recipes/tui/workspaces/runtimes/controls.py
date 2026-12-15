"""Keep verification opt-ins bound to the displayed snapshots across catalog refreshes."""

from rich.text import Text
from textual.app import ComposeResult
from textual.containers import Vertical
from textual.widgets import OptionList, Select, SelectionList, Static

from llm_recipes.application.runtimes.acquisition import Strategy
from llm_recipes.application.runtimes.workspace import Consumer, Installation, Release, Selection
from llm_recipes.tui.components.inventory import plain

from .presentation import STRATEGIES, consumer, image_label


class RuntimeChoices(Vertical):
    DEFAULT_CSS = """
    RuntimeChoices { height: auto; }
    RuntimeChoices SelectionList:focus { background: $boost; }
    """

    def __init__(self) -> None:
        super().__init__()
        self.display = False
        self.release: Release | None = None
        self.strategy = Select[Strategy](
            [(label, key) for key, label in STRATEGIES.items()],
            id="install-strategy",
            allow_blank=False,
            compact=True,
            value=Strategy.AUTO,
        )
        self.profiles = SelectionList[Consumer](id="verify-profiles", compact=True)
        self.image = Select[Installation](
            [], id="verify-image", prompt="Choose recorded image to verify", compact=True
        )
        self.usage = Static()
        self.images = Static()

    def compose(self) -> ComposeResult:
        yield Static("Install strategy / Build only always uses local inputs")
        yield self.strategy
        yield self.usage
        yield self.profiles
        yield self.image
        yield self.images
        yield Static("Additional checks need a new review. Retry failed targets in Jobs.")

    def on_mount(self) -> None:
        # The shared dialog gives full-page lists 1fr, but dropdowns need their content height.
        for control in (self.strategy, self.image):
            control.query_one(OptionList).styles.height = "auto"

    def populate(self, release: Release) -> None:
        self.display = True
        previous = self.release
        if release == previous:
            return
        if not previous or previous.id != release.id or previous.runtime != release.runtime:
            self.strategy.value = Strategy.AUTO
            previous = None
        if not previous or previous.profiles != release.profiles:
            self.show_profiles(release.profiles, self.profiles.selected if previous else [])
        if not previous or previous.installations != release.installations:
            image = self.image.value
            selected = image if previous and isinstance(image, Installation) else None
            self.show_images(release.installations, selected)
        self.release = release

    def show_profiles(self, profiles: tuple[Consumer, ...], selected: list[Consumer]) -> None:
        stale = [p for p in selected if p not in profiles]
        self.profiles.clear_options()
        self.profiles.add_options((Text(f"Unavailable / uncheck: {consumer(p)}"), p) for p in stale)
        self.profiles.add_options((Text(consumer(p)), p) for p in profiles)
        # Selection order determines the primary approval target, not catalog order.
        for profile in selected:
            self.profiles.select(profile)
        count = len(stale) + len(profiles)
        self.profiles.display = bool(count)
        self.profiles.styles.height = min(5, count)
        self.usage.update(
            "Verify profiles pinned here / Space or click to select snapshots"
            if count
            else "No profiles pinned here. Build only needs no model or test."
        )

    def show_images(self, images: tuple[Installation, ...], selected: Installation | None) -> None:
        options = [(Text(image_label(i)), i) for i in images]
        if selected and selected not in images:
            options.insert(0, (Text(f"Unavailable: {image_label(selected)}"), selected))
        self.image.set_options(options)
        self.image.value = selected or Select.NULL
        self.image.display = bool(options)
        lines = [
            plain(f"Recorded: {i.daemon} / installation {i.id}")
            + "\nImage SHA-256:\n"
            + i.image.removeprefix("sha256:")
            for i in images
        ]
        self.images.update(Text("\n".join(lines) or "No recorded images."))

    def selections(self) -> dict[str, Selection]:
        release = self.release
        if not release or not self.display:
            return {}
        choices = {"build": Selection(release, Strategy.BUILD)}
        if isinstance(self.strategy.value, Strategy):
            choices["install"] = Selection(release, self.strategy.value)
        targets = tuple(self.profiles.selected)
        if targets and all(p in release.profiles for p in targets):
            choices["build_verify"] = Selection(release, Strategy.BUILD, targets)
            image = self.image.value
            if isinstance(image, Installation) and image in release.installations:
                choices["verify"] = Selection(release, profiles=targets, installation=image)
        return choices

    def status(self) -> str:
        selected = self.profiles.selected
        if selected and "build_verify" not in self.selections():
            return "Profile unavailable / uncheck the stale snapshot to continue"
        if isinstance(self.image.value, Installation):
            if not self.release or self.image.value not in self.release.installations:
                return "Image unavailable / choose another recorded image"
            if selected:
                return f"Selected: {len(selected)} / Y: Verify image / G: Build and verify"
        if selected:
            return f"Selected: {len(selected)} / G: Build and verify / pins unchanged"
        return "Selected: 0 / Install and Build only skip tests. Pins unchanged."
