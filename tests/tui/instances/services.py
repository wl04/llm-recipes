"""Local, immutable observations for instance Pilot tests."""

from dataclasses import replace

from llm_recipes.application.contracts import Connection, InstanceKey, Row, Snapshot, Workspace
from llm_recipes.domain.contracts import Problem
from tests.tui.shell.test_shell import Catalog

FIRST = InstanceKey("unix:///engine", "daemon", "a" * 64)
SECOND = InstanceKey(FIRST.endpoint, FIRST.daemon, "b" * 64)


def service(key: InstanceKey, port: int = 8111) -> Row:
    return Row(
        key.key,
        "launch-1",
        "dev [red]",
        "loading",
        f"127.0.0.1:{port}",
        (
            ("endpoint", key.endpoint),
            ("daemon", key.daemon),
            ("container", key.container),
            ("profile", "coding"),
            ("profile_revision", 7),
            ("port", port),
            ("served_id", "model-id"),
            ("started_at", 20.0),
            ("image", "image-digest"),
        ),
        ("logs",),
    )


class Services(Catalog):
    def __init__(self) -> None:
        super().__init__()
        self.rows = (service(FIRST), service(SECOND, 8112))
        self.history: tuple[str, ...] = ("Loading [bold] \x1b[31mweights\u202e",)
        self.readers: list[tuple[InstanceKey, int]] = []
        self.failure: Problem | None = None
        self.fresh = True

    def observe(self, scope: Workspace, subject: str = "") -> Snapshot:
        if scope == Workspace.INSTANCES and self.failure:
            raise self.failure
        return replace(super().observe(scope, subject), observed_at=42, fresh=self.fresh)

    def logs(self, instance: InstanceKey, limit: int) -> tuple[str, ...]:
        self.readers.append((instance, limit))
        return self.history

    def describe_connection(self, instance: InstanceKey) -> Connection:
        raise AssertionError(instance)
