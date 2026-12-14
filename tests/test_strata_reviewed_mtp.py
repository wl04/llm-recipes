"""CPU-only tests for reviewed Strata draft prerequisites and requests."""

import hashlib
import json
import urllib.request
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from unittest.mock import Mock

import pytest
from candidate_model_inputs import StrataMtpDownload
from launcher import discover_recipes
from model_artifacts import strata_mtp_cache
from runtime_trial_status import observe_trial_prerequisites
from strata_mtp_pin import STRATA_MTP_REPOSITORY
from test_strata import RUNTIME, load_module
from test_strata_mtp_source import write_source

prepare = load_module("strata_prepare", RUNTIME / "scripts/prepare_models.py")
REPO = STRATA_MTP_REPOSITORY
REV = "de4b8e4d43b917e7706784d8bb445c9af86a3540"
SOURCE_SHA = "b" * 64
VERSIONS = {
    "sources": {
        "strata": {"sha256": SOURCE_SHA, "revision": "d46f5f268f8ed797e83a5c63a69bffbd7a581cf6"}
    }
}
URL = f"https://huggingface.co/{REPO}/resolve/{REV}/"
PAYLOAD = b"abcd"
HASHES = {"mtp.test": hashlib.sha256(PAYLOAD).hexdigest()}
FILENAME = "model-00012-of-00042.safetensors"
RECIPE = "strata-qwen3.8-flash-next-unsloth-ud-iq3-xxs"


def candidate_tool(path: Path, revision: str = REV) -> Path:
    path.write_text(
        f"HELP_CHECKPOINT = {REPO!r}\n"
        f"PINNED_REVISION = {revision!r}\nSHA256 = {HASHES!r}\n"
        "import urllib.request\nurllib.request.urlopen('https://unapproved.invalid/')\n"
    )
    return path


class Response(BytesIO):
    def __init__(self, contents: bytes, byte_range: str = "") -> None:
        super().__init__(contents)
        self.status = 206 if byte_range else 200
        self.headers = {"Content-Range": byte_range}


def test_fetch_candidate_mtp_uses_frozen_checkpoint_requests_when_source_url_is_tampered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = candidate_tool(tmp_path / "mtp_fetch.py")
    run = Mock(side_effect=AssertionError("candidate code must not run"))
    monkeypatch.setattr(prepare.subprocess, "run", run)
    header = json.dumps(
        {"mtp.test": {"dtype": "BF16", "shape": [2], "data_offsets": [0, 4]}}
    ).encode()
    shard = len(header).to_bytes(8, "little") + header + PAYLOAD
    calls: list[tuple[str, str | None]] = []

    def request(_opener: object, req: urllib.request.Request, **_kwargs: object) -> Response:
        byte_range = req.get_header("Range")
        calls.append((req.full_url, byte_range))
        if req.full_url == URL + "model.safetensors.index.json" and byte_range is None:
            return Response(json.dumps({"weight_map": {"mtp.test": FILENAME}}).encode())
        assert req.full_url == URL + FILENAME
        assert byte_range is not None
        start, end = map(int, byte_range.removeprefix("bytes=").split("-"))
        return Response(shard[start : end + 1], f"bytes {start}-{end}/{len(shard)}")

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", request)

    prepare.fetch_candidate_mtp(
        tmp_path, {"mtp": {"repository": REPO, "revision": REV}}, VERSIONS, SOURCE_SHA, tool
    )

    run.assert_not_called()
    assert calls == [
        (URL + "model.safetensors.index.json", None),
        (URL + FILENAME, "bytes=0-7"),
        (URL + FILENAME, f"bytes=8-{7 + len(header)}"),
        (URL + FILENAME, f"bytes={8 + len(header)}-{len(shard) - 1}"),
    ]
    cache = strata_mtp_cache(tmp_path, REPO, REV)
    assert (cache / "tensors/mtp.test.bin").read_bytes() == PAYLOAD


def test_fetch_candidate_mtp_rejects_stale_revision_before_any_requests_or_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = candidate_tool(tmp_path / "mtp_fetch.py", "a" * 40)
    request = Mock(side_effect=AssertionError("unexpected network"))
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", request)

    with pytest.raises(ValueError, match="revision"):
        prepare.fetch_candidate_mtp(
            tmp_path, {"mtp": {"repository": REPO, "revision": REV}}, VERSIONS, SOURCE_SHA, tool
        )

    request.assert_not_called()
    assert not (tmp_path / ".cache").exists()


def test_observe_trial_prerequisites_reviews_missing_tensors_when_donor_draft_was_disabled(
    tmp_path: Path,
) -> None:
    recipe = discover_recipes(Path("recipes").resolve(), local=False, name=RECIPE)[RECIPE]
    donor = tmp_path / recipe.data_subpath / "prepared" / Path(recipe.runtime).name
    donor.mkdir(parents=True)
    models = json.loads((recipe.directory / "config/models.lock.json").read_text())
    models.pop("projector", None)
    (donor / "prepared.json").write_text(json.dumps({"models": models, "image": VERSIONS}))

    observations = observe_trial_prerequisites(
        recipe,
        tmp_path,
        candidate_versions=VERSIONS,
        approve_downloads=True,
        candidate_repairs=True,
    )

    cache = strata_mtp_cache(tmp_path, REPO, REV)
    assert [(item.action, item.path) for item in observations if "MTP" in item.summary] == [
        ("fetch", cache)
    ]


def test_observe_trial_prerequisites_omits_mtp_when_draft_is_disabled_without_gpu_or_network(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = discover_recipes(Path("recipes").resolve(), local=False, name=RECIPE)[RECIPE]
    monkeypatch.setattr(
        prepare.subprocess, "run", Mock(side_effect=AssertionError("unexpected subprocess"))
    )
    monkeypatch.setattr(
        urllib.request.OpenerDirector,
        "open",
        Mock(side_effect=AssertionError("unexpected network")),
    )

    observations = observe_trial_prerequisites(
        replace(recipe, draft="off"),
        tmp_path,
        candidate_versions=VERSIONS,
        approve_downloads=True,
        candidate_repairs=True,
    )

    assert not any("MTP" in item.summary for item in observations)


def test_observe_trial_prerequisites_reports_local_mtp_for_verified_cached_tensors(
    tmp_path: Path,
) -> None:
    from runtime_trial_status import StrataMtpPins, verify_candidate_mtp

    recipe = discover_recipes(Path("recipes").resolve(), local=False, name=RECIPE)[RECIPE]
    cache = strata_mtp_cache(tmp_path, REPO, REV)
    write_source(cache, repository=REPO, revision=REV)

    observations = observe_trial_prerequisites(
        recipe,
        tmp_path,
        candidate_versions=VERSIONS,
        approve_downloads=True,
        candidate_repairs=True,
    )

    item = next(item for item in observations if "MTP" in item.summary)
    assert item.action == "local"
    assert item.path == cache
    assert isinstance(item.download, StrataMtpDownload)
    pins = StrataMtpPins(HASHES, {})
    assert not verify_candidate_mtp(recipe, tmp_path, "v0.0.0", VERSIONS, item, pins)
    (cache / "tensors/mtp.test.bin").write_bytes(b"evil")
    with pytest.raises(ValueError, match="checksum mismatch"):
        verify_candidate_mtp(recipe, tmp_path, "v0.0.0", VERSIONS, item, pins)


def test_observe_trial_prerequisites_reuses_a_compatible_legacy_draft(tmp_path: Path) -> None:
    from runtime_trial_status import StrataMtpPins, verify_candidate_mtp
    from strata_mtp_pin import Q2_EXPERT_BYTES

    recipe = discover_recipes(Path("recipes").resolve(), local=False, name=RECIPE)[RECIPE]
    donor = tmp_path / recipe.data_subpath / "prepared" / Path(recipe.runtime).name
    draft = donor / "mtp/rt"
    draft.mkdir(parents=True)
    models = json.loads((recipe.directory / "config/models.lock.json").read_text())
    models.pop("projector", None)
    (donor / "prepared.json").write_text(json.dumps({"models": models, "image": VERSIONS}))
    (draft / "dense.txt").write_text("tensor bf16 1 1 0 2\n")
    (draft / "dense.bin").write_bytes(b"ok")
    (draft / "draft_vocab.bin").write_bytes(b"vocab")
    with (draft / "experts.bin").open("wb") as stream:
        stream.truncate(Q2_EXPERT_BYTES)

    observations = observe_trial_prerequisites(
        recipe,
        tmp_path,
        candidate_versions=VERSIONS,
        approve_downloads=True,
        candidate_repairs=True,
    )

    item = next(item for item in observations if "MTP" in item.summary)
    assert item.action == "local"
    assert item.path == donor
    assert isinstance(item.download, StrataMtpDownload)
    pins = StrataMtpPins(HASHES, {})
    assert not verify_candidate_mtp(recipe, tmp_path, "v0.0.0", VERSIONS, item, pins)
    (draft / "dense.bin").unlink()
    with pytest.raises(ValueError, match=r"dense.bin"):
        verify_candidate_mtp(recipe, tmp_path, "v0.0.0", VERSIONS, item, pins)
    assert any(
        "Conflicting MTP" in item.summary
        for item in observe_trial_prerequisites(
            recipe,
            tmp_path,
            candidate_versions=VERSIONS,
            approve_downloads=True,
            candidate_repairs=True,
        )
    )


def test_fetch_candidate_mtp_refuses_unlocked_shard_names_from_checkpoint_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tool = candidate_tool(tmp_path / "mtp_fetch.py")
    request = Mock(
        return_value=Response(b'{"weight_map":{"mtp.test":"https://unapproved.invalid/"}}')
    )
    monkeypatch.setattr(urllib.request.OpenerDirector, "open", request)

    with pytest.raises(ValueError, match="Invalid shard name"):
        prepare.fetch_candidate_mtp(
            tmp_path, {"mtp": {"repository": REPO, "revision": REV}}, VERSIONS, SOURCE_SHA, tool
        )

    request.assert_called_once()
    assert not strata_mtp_cache(tmp_path, REPO, REV).exists()
