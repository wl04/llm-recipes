"""Explicit cleanup scopes. Forgetting a record never grants file removal."""

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.domain.contracts import Problem, Reason

CLEANUP = "cleanup"
RESERVATION = "maintenance:cleanup"
HISTORY = "history"
FORGET = "forget"
STORAGE = "storage"
INSTALLATION = "installation"
MODES = (HISTORY, FORGET, STORAGE, INSTALLATION)
MAX_ITEMS = 32


def category(record: Resource) -> str:
    if record.kind == Kind.INSTALLATION:
        return INSTALLATION
    if record.kind in (Kind.CONVERSION, Kind.REPORT, Kind.RELEASE):
        return STORAGE
    if record.kind == Kind.ARTIFACT and record.ownership is not None:
        return STORAGE
    if record.kind == Kind.PROFILE:
        raise Problem(Reason.BLOCKED, "Remove profiles separately in Profiles", record.id)
    return FORGET
