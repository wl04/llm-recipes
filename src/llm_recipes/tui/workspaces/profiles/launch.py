"""Read launch evidence without carrying an approval from Details to Start."""

from textual.widgets import Static

from llm_recipes.application.contracts import Request, Row, Snapshot
from llm_recipes.application.instances import START
from llm_recipes.application.profiles import Profile
from llm_recipes.application.profiles.inventory import preparation_revision
from llm_recipes.application.profiles.workspace import ProfileWorkspace
from llm_recipes.domain.contracts import Problem, Reason, Review
from llm_recipes.tui.components.inventory import Target, details, plain
from llm_recipes.tui.navigation.controls import ControlsOrigin
from llm_recipes.tui.navigation.registry import Action
from llm_recipes.tui.observations.inspection import Inspection, bindings
from llm_recipes.tui.observations.reads import Reads
from llm_recipes.tui.reviews.view import ReviewScreen, StartPreview
from llm_recipes.tui.workspaces.jobs.commands import JobCommands
from llm_recipes.tui.workspaces.profiles.presentation import capacity_notice, estimate, vram


def guard_preparation(target: Target, review: Review) -> None:
    if (
        review.store != target.store
        or review.target != target.key
        or str(preparation_revision(review)) != target.revision
    ):
        raise Problem(Reason.CHANGED, "Profile revision changed. Return and refresh profiles.")


def _guard(snapshot: Snapshot, row: Row, review: Review) -> None:
    fields = dict(review.facts)
    revision = fields.get("profile_revision")
    if (
        review.operation != START
        or review.store != snapshot.store
        or review.target != row.key
        or row not in snapshot.rows
        or type(revision) is not int
        or str(revision) != row.revision
        or len(review.steps) != 1
        or review.steps[0].kind != "start"
        or review.steps[0].target != row.key
        or dict(review.steps[0].inputs).get("profile_revision") != revision
    ):
        raise Problem(Reason.CHANGED, "Profile revision changed. Return and refresh profiles.")


def assess_start(
    profiles: ProfileWorkspace, review: Review, profile: Profile, row: Row | None = None
) -> StartPreview:
    if (
        profiles.materials.models.store != review.store
        or profile.id != review.target
        or profile.revision != dict(review.facts).get("profile_revision")
    ):
        raise Problem(Reason.CHANGED, "Profile revision changed. Return and refresh profiles.")
    projection = profiles.inspect(profile.draft, profile, expected_hardware=profile.hardware)
    capacity = projection.plan.assessment.estimate
    if capacity.blockers or capacity.fit not in ("fits", "warning"):
        raise Problem(Reason.BLOCKED, "Resolve profile capacity before launch")
    return StartPreview(
        review, row, capacity_notice(projection), estimate(projection), vram(projection)
    )


def start(
    reads: Reads, commands: JobCommands, snapshot: Snapshot, row: Row, profiles: ProfileWorkspace
) -> ReviewScreen:
    def inspect() -> StartPreview:
        profile = profiles.profiles.get(row.key)
        if (
            str(profile.revision) != row.revision
            or profiles.materials.models.store != snapshot.store
        ):
            raise Problem(Reason.CHANGED, "Profile revision changed. Return and refresh profiles.")
        try:
            review = preview_start(commands, snapshot, row)
        except Problem as error:
            pin = profile.draft.installation
            target = f"127.0.0.1:{profile.draft.port} · {profile.draft.served_id}"
            if pin:
                target += f"\nSaved installation: {pin}"
            raise Problem(error.reason, f"{error.detail}\n{target}", remedy=error.remedy) from error
        return assess_start(profiles, review, profile, row)

    return ReviewScreen(
        reads,
        commands,
        Target(snapshot.store, row.key, row.revision),
        snapshot.offline,
        inspect,
        operation=START,
        subject=plain(f"{row.label} / saved revision {row.revision}"),
        guard=lambda review: _guard(snapshot, row, review),
    )


def preview_start(commands: JobCommands, snapshot: Snapshot, row: Row) -> Review:
    review = commands.operations.preview(Request(START, row.key), snapshot)
    _guard(snapshot, row, review)
    return review


class ProfileDetails(Inspection[Review]):
    BINDINGS = bindings("details")

    @property
    def controls_origin(self) -> ControlsOrigin:
        return ControlsOrigin(self.row.label, self.row.state, "Profile tasks")

    def __init__(self, reads: Reads, commands: JobCommands, snapshot: Snapshot, row: Row) -> None:
        super().__init__(
            "details",
            reads,
            snapshot.offline,
            lambda: preview_start(commands, snapshot, row),
            self.show_preview,
        )
        self.body = Static(id="profile-facts")
        self.row = row
        self.evidence_text = ""
        self.requested = False

    def reload(self, *, manual: bool = False) -> None:
        if self.requested:
            self.present("Checking the saved launch specification…", "Preview only")
            super().reload(manual=manual)
        else:
            self.present(
                details(self.row) + "\n" + self.evidence_text,
                "Read only / V: preview launch",
                actions=("preview",),
            )

    def show_preview(self, review: Review) -> None:
        facts = dict(review.facts)
        self.present(
            "Preview only / Docker arguments / operation label assigned at execution\n"
            + plain(facts["argv"])
            + "\nAccess: "
            + plain(", ".join(review.steps[0].access))
            + "\n"
            + details(self.row),
            "No work submitted / Back to Profiles",
        )

    def dispatch(self, item: Action) -> None:
        if item.id == "details.preview" and self.active and item.availability(self.context):
            self.requested = True
            self.reload()
        else:
            super().dispatch(item)
