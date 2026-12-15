import json
from dataclasses import asdict, replace
from pathlib import Path

import pytest

from llm_recipes.application.clients.pi import Change, Entry
from llm_recipes.domain.contracts import Problem, Reason, digest
from llm_recipes.infrastructure.clients.pi import PiFile

KEY = "llm-recipes-8192"
ENTRY = Entry(8192, "local-vision", 8192, 1024, True)
PROVIDER = {
    "baseUrl": "http://127.0.0.1:8192/v1",
    "api": "openai-completions",
    "apiKey": "local",
    "models": [
        {
            "id": "local-vision",
            "contextWindow": 8192,
            "maxTokens": 1024,
            "input": ["text", "image"],
        }
    ],
}


@pytest.fixture
def models(tmp_path: Path) -> Path:
    path = tmp_path / "models.json"
    path.touch(mode=0o600)
    return path


def test_preview_reviews_only_hashes_without_writes_when_file_is_missing(tmp_path: Path) -> None:
    client = PiFile(tmp_path / "models.json")

    change = client.preview(KEY, "", ENTRY)

    assert isinstance(change, Change)
    assert change.key == KEY
    assert change.before == ""
    assert change.after == ENTRY.fingerprint == digest(PROVIDER)
    assert len(bytes.fromhex(change.revision)) == len(bytes.fromhex(change.changes)) == 32
    assert ENTRY.served_id not in repr(change) + repr(ENTRY)
    assert not list(tmp_path.iterdir())


def test_apply_publishes_exact_private_provider_between_reservation_and_confirmation(
    tmp_path: Path,
) -> None:
    path = tmp_path / "models.json"
    client = PiFile(path)
    change = client.preview(KEY, "", ENTRY)
    events: list[tuple[str, bool]] = []

    client.apply(
        change,
        ENTRY,
        lambda: events.append(("reserve", not list(tmp_path.iterdir()))),
        lambda observed: events.append((observed, path.is_file())),
    )

    assert events == [("reserve", True), (ENTRY.fingerprint, True)]
    assert json.loads(path.read_bytes()) == {"providers": {KEY: PROVIDER}}
    assert path.stat().st_mode & 0o777 == 0o600
    assert list(tmp_path.iterdir()) == [path]


def test_apply_preserves_opaque_fields_and_private_backups_across_replacement_and_detach(
    models: Path,
) -> None:
    other = {
        "baseUrl": "https://example.invalid/v1",
        "apiKey": "!unexecuted-canary",
        "headers": {"X-Example": "$UNRESOLVED"},
        "models": [{"id": "local-vision", "thinkingLevelMap": {"high": "custom"}}],
    }
    original = {"$schema": "opaque", "providers": {"other": other}, "extra": [False, 0.5]}
    models.write_text(json.dumps(original, indent=3))
    models.chmod(0o644)
    client = PiFile(models)
    replacement = Entry(8192, "second", 4096, None, False)
    confirmed: list[str] = []
    backups: set[bytes] = set()
    before = ""

    for entry in (ENTRY, replacement, None):
        backups.add(models.read_bytes())
        change = client.preview(KEY, before, entry)
        assert "canary" not in repr(asdict(change))
        client.apply(change, entry, lambda: None, confirmed.append)
        before = change.after
        if entry == replacement:
            assert json.loads(models.read_bytes())["providers"][KEY] == {
                **PROVIDER,
                "models": [{"id": "second", "input": ["text"], "contextWindow": 4096}],
            }

    assert confirmed == [ENTRY.fingerprint, replacement.fingerprint, ""]
    assert json.loads(models.read_bytes()) == original
    assert {p.read_bytes() for p in models.parent.iterdir() if p != models} == backups
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in models.parent.iterdir())


def test_apply_reconfirms_without_writes_when_service_rebind_keeps_the_provider(
    models: Path,
) -> None:
    models.write_text(json.dumps({"providers": {KEY: PROVIDER}}, indent=4))
    client = PiFile(models)
    change = client.preview(KEY, ENTRY.fingerprint, ENTRY)
    initial = models.stat()
    events: list[str] = []

    client.apply(change, ENTRY, lambda: events.append("reserved"), events.append)

    assert events == ["reserved", ENTRY.fingerprint]
    assert models.stat() == initial
    assert list(models.parent.iterdir()) == [models]


@pytest.mark.parametrize(
    "entry",
    [
        (0, "model", 32, None, False),
        (65536, "model", 32, None, False),
        (True, "model", 32, None, False),
        (8192, "!unexecuted-canary", 32, None, False),
        (8192, "model", 0, None, False),
        (8192, "model", 32, False, False),
        (8192, "model", 32, 0, False),
    ],
)
def test_entry_refuses_invalid_endpoint_attributes_before_review(
    entry: tuple[int, str, int, int | None, bool],
) -> None:
    with pytest.raises(Problem) as error:
        Entry(*entry)

    assert error.value.reason == Reason.INVALID
    assert "canary" not in repr(error.value)


@pytest.mark.parametrize("key", ["openai", "llm-recipes-8193", "llm-recipes-08192", ""])
def test_preview_refuses_unbound_provider_when_key_does_not_match_port(
    tmp_path: Path, key: str
) -> None:
    with pytest.raises(Problem):
        PiFile(tmp_path / "models.json").preview(key, "", ENTRY)

    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize(
    "custom",
    [
        {"apiKey": "!unexecuted-canary"},
        {"baseUrl": "https://canary.invalid"},
        {"models": [{"id": "local-vision", "thinkingLevelMap": {"high": "canary"}}]},
    ],
)
def test_preview_refuses_collisions_and_external_edits_for_managed_operations(
    models: Path, custom: dict[str, object]
) -> None:
    original = json.dumps({"providers": {KEY: PROVIDER | custom}})
    models.write_text(original)
    client = PiFile(models)

    for before, entry in (("", ENTRY), (ENTRY.fingerprint, ENTRY), (ENTRY.fingerprint, None)):
        with pytest.raises(Problem) as error:
            client.preview(KEY, before, entry)
        assert "canary" not in repr(error.value)
        assert error.value.reason == (Reason.CHANGED if before else Reason.CONFLICT)

    assert models.read_text() == original
    assert list(models.parent.iterdir()) == [models]


def test_preview_refuses_deletion_when_provider_is_absent(tmp_path: Path) -> None:
    client = PiFile(tmp_path / "models.json")

    for before in ("", ENTRY.fingerprint):
        with pytest.raises(Problem):
            client.preview(KEY, before, None)

    assert not list(tmp_path.iterdir())


def test_apply_refuses_modified_review_or_file_before_reservation(models: Path) -> None:
    models.write_text("{}")
    client = PiFile(models)
    change = client.preview(KEY, "", ENTRY)
    calls: list[str] = []

    for altered, entry in (
        (replace(change, changes="0" * 64), ENTRY),
        (replace(change, after="0" * 64), ENTRY),
        (change, replace(ENTRY, context=4096)),
    ):
        with pytest.raises(Problem):
            client.apply(altered, entry, lambda: calls.append("reserved"), calls.append)
    models.write_text("{}\n")
    with pytest.raises(Problem) as error:
        client.apply(change, ENTRY, lambda: calls.append("reserved"), calls.append)

    assert error.value.reason == Reason.CHANGED
    assert not calls
    assert models.read_text() == "{}\n"
    assert list(models.parent.iterdir()) == [models]
