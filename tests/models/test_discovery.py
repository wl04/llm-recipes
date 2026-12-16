import hashlib
import json
import struct
from pathlib import Path

import pytest

from llm_recipes.application.models import ModelFile, Variant
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.storage.discovery import discover_local, inspect_local
from tests.models.fixtures import gguf, safetensors, split_gguf


@pytest.mark.parametrize("title", [None, "\x1b[31mNot a display name"])
def test_discover_suggests_original_model_stem_for_unnamed_split_gguf(
    tmp_path: Path, title: str | None
) -> None:
    root = tmp_path / "UD-IQ4_XS"
    root.mkdir()
    metadata = (("general.name", title),) if title is not None else ()
    for index in range(2):
        path = root / f"Summit-Flash-0000{index + 1}-of-00002.gguf"
        path.write_bytes(
            gguf("tiny", shard=index, count=2, tensor=f"weight.{index}", metadata=metadata)
        )

    discovery = discover_local(root)

    assert discovery.scan.blockers == ()
    assert discovery.display_name() == "Summit Flash"
    (description,) = discovery.names
    assert description.variant.name == "UD-IQ4_XS"
    assert description.variant.preparer is None


def test_discover_preserves_version_in_extensionless_gguf_filename(tmp_path: Path) -> None:
    source = tmp_path / "Summit3.8-Flash-Q4"
    source.write_bytes(gguf("tiny"))

    discovery = discover_local(source)

    assert discovery.display_name() == "Summit3.8 Flash"
    assert discovery.names[0].variant.name == "Q4"


def test_scan_exposes_exact_physical_dense_layout_for_native_pack(tmp_path: Path) -> None:
    source = tmp_path / "trunk.gguf"
    source.write_bytes(gguf("qwen4exp", tensor="output_norm.weight", dtype=1))

    (variant,) = inspect_local(source).variants

    assert dict(variant.metadata)["strata.dense.output_norm.weight"] == "1:4"


def test_scan_uses_measured_shard_extents_instead_of_claimed_expert_offsets(tmp_path: Path) -> None:
    name = "blk.3.ffn_gate_exps.weight"
    key = f"strata.expert.{name}"
    raw = gguf("qwen4exp", tensor=name, dtype=1)
    extra = b""
    for field, value in (
        (key, 999),
        ("qwen4exp.expert_count", 2),
        ("qwen4exp.nextn_predict_layers", 1),
    ):
        extra += struct.pack("<Q", len(field)) + field.encode() + struct.pack("<II", 4, value)
    # Align the inserted fields to preserve the source header's data boundary.
    pad = b"pad" + b"x" * (-(len(extra) + 19) % 32)
    extra += struct.pack("<Q", len(pad)) + pad + struct.pack("<II", 4, 0)
    model = raw[:16] + struct.pack("<Q", 8) + extra + raw[24:]
    path = tmp_path / "shard.gguf"
    path.write_bytes(model)

    (variant,) = inspect_local(path).variants

    facts = dict(variant.metadata)
    assert facts[key] == f"0:1:{len(model) - 8}:8:4"
    assert facts["qwen4exp.expert_count"] == 2
    assert facts["qwen4exp.nextn_predict_layers"] == 1


def test_scan_finds_verified_variants_without_inferring_format_from_name(tmp_path: Path) -> None:
    raw = gguf("tiny", tensor="query")
    (tmp_path / "Q8.txt").write_bytes(raw)
    (tmp_path / "copy.gguf").write_bytes(raw)

    scan = inspect_local(tmp_path)

    assert len(scan.variants) == 2
    assert scan.duplicate_bytes == len(raw)
    variant = scan.variants[0]
    assert variant.architecture == "tiny"
    assert variant.quantization == ("F32",)
    assert variant.tensors == ("query",)
    assert variant.format == "gguf"
    assert variant.files[0].size == len(raw)
    assert variant.files[0].ownership == "external"
    assert scan.blockers == ()


@pytest.mark.parametrize(
    ("code", "label", "elements", "width"),
    [
        (18, "IQ3_XXS", 256, 98),
        (20, "IQ4_NL", 32, 18),
        (21, "IQ3_S", 256, 110),
        (22, "IQ2_S", 256, 82),
        (23, "IQ4_XS", 256, 136),
        (42, "Q2_0", 64, 18),
    ],
)
def test_scan_checks_exact_gguf_quantization_block_size(
    tmp_path: Path, code: int, label: str, elements: int, width: int
) -> None:
    source = tmp_path / "model.gguf"
    raw = gguf("tiny", dtype=code, elements=elements, payload=width)
    source.write_bytes(raw)

    scanned = inspect_local(source)

    assert scanned.variants[0].quantization == (label,)

    source.write_bytes(raw[:-1])
    with pytest.raises(Problem) as error:
        inspect_local(source)
    assert error.value.reason == Reason.INVALID


@pytest.mark.parametrize(("code", "elements", "width"), [(22, 256, 82), (42, 64, 18)])
def test_scan_rejects_misaligned_rows_for_supported_quantization(
    tmp_path: Path, code: int, elements: int, width: int
) -> None:
    source = tmp_path / "model.gguf"
    source.write_bytes(gguf("tiny", dtype=code, elements=elements + 1, payload=width))

    with pytest.raises(Problem) as error:
        inspect_local(source)

    assert error.value.reason == Reason.INVALID


def test_scan_rejects_unknown_gguf_quantization(tmp_path: Path) -> None:
    source = tmp_path / "model.gguf"
    source.write_bytes(gguf("tiny", dtype=99))

    with pytest.raises(Problem) as error:
        inspect_local(source)

    assert error.value.reason == Reason.UNSUPPORTED


def test_scan_verifies_explicit_tensor_directory_before_adapter_validation(tmp_path: Path) -> None:
    (tmp_path / "mtp-inventory.json").write_bytes(b"{}")
    (tmp_path / "mtp-manifest.json").write_bytes(b"[]")
    tensors = tmp_path / "tensors"
    tensors.mkdir()
    (tensors / "mtp.layer.bin").write_bytes(b"abc")

    def validate(files: tuple[ModelFile, ...], inventory: bytes, manifest: bytes) -> Variant:
        assert inventory == b"{}"
        assert manifest == b"[]"
        assert [f.name for f in files] == [
            "mtp-inventory.json",
            "mtp-manifest.json",
            "mtp.layer.bin",
        ]
        assert files[-1].sha256 == hashlib.sha256(b"abc").hexdigest()
        return Variant("strata-mtp", "qwen4exp", ("BF16",), ("mtp.layer",), files)

    scan = inspect_local(tmp_path, mtp=validate)

    assert scan.variants[0].format == "strata-mtp"
    assert not scan.blockers
    (tmp_path / "mtp.layer.bin").write_bytes(b"abc")
    with pytest.raises(Problem):
        inspect_local(tmp_path, mtp=validate)


@pytest.mark.parametrize(("metadata_only", "padded"), [(False, True), (True, True), (True, False)])
def test_scan_resolves_architecture_from_first_gguf_shard_only(
    tmp_path: Path, metadata_only: bool, padded: bool
) -> None:
    for i in range(2):
        (tmp_path / f"model-{i + 1:05}-of-00002.gguf").write_bytes(
            split_gguf(i, empty_shard=0 if metadata_only else None, padded=padded)
        )

    scan = inspect_local(tmp_path)

    assert not scan.blockers
    (variant,) = scan.variants
    assert variant.architecture == "qwen4exp"
    assert variant.quantization == ("F16",)
    assert len(variant.tensors) == (1 if metadata_only else 2)
    assert dict(variant.metadata)["strata.dense.blk.1.attn_q.weight"] == "1:4"


def test_scan_reports_missing_shards_for_unpadded_metadata_only_first_shard(tmp_path: Path) -> None:
    (tmp_path / "model-00001-of-00002.gguf").write_bytes(split_gguf(0, empty_shard=0, padded=False))

    incomplete = inspect_local(tmp_path)

    assert incomplete.variants == ()
    assert incomplete.blockers == ("Missing GGUF shards: found 1 of 2",)


@pytest.mark.parametrize(
    "fault",
    ["wrong-tensor-total", "extra-first-bytes", "second-empty", "truncated-metadata", "zero-total"],
)
def test_scan_rejects_invalid_split_gguf_extents(tmp_path: Path, fault: str) -> None:
    empty_shard = 1 if fault == "second-empty" else 0
    first = split_gguf(
        0, empty_shard=empty_shard, padded=False, total=0 if fault == "zero-total" else None
    )
    last = split_gguf(
        1, empty_shard=empty_shard, padded=False, total=2 if fault == "wrong-tensor-total" else None
    )
    if fault == "extra-first-bytes":
        first += b"\0"  # Partial padding is neither the header end nor the aligned end.
    elif fault == "truncated-metadata":
        first = first[:-1]
    (tmp_path / "first.gguf").write_bytes(first)
    (tmp_path / "last.gguf").write_bytes(last)

    with pytest.raises(Problem) as error:
        inspect_local(tmp_path)

    assert error.value.reason == Reason.INVALID


def test_scan_identifies_ple_by_shard_metadata_not_sort_order(tmp_path: Path) -> None:
    (tmp_path / "z.gguf").write_bytes(gguf("qwen4exp", shard=0, count=2))
    (tmp_path / "a.gguf").write_bytes(
        gguf("qwen4exp", tensor="per_layer_token_embd.weight", shard=1, count=2)
    )

    (variant,) = inspect_local(tmp_path).variants

    assert dict(variant.metadata)["strata.ple_shard"] == 1
    assert [file.name for file in variant.files] == ["z.gguf", "a.gguf"]


def test_scan_combines_split_tensors_and_reports_missing_shard(tmp_path: Path) -> None:
    (tmp_path / "one").write_bytes(gguf("tiny", shard=0, count=2))

    incomplete = inspect_local(tmp_path)

    assert incomplete.blockers
    assert "shard" in incomplete.blockers[0].lower()
    (tmp_path / "another").write_bytes(gguf("tiny", shard=1, count=2, tensor="v", dtype=1))
    complete = inspect_local(tmp_path)
    assert complete.blockers == ()
    assert complete.variants[0].quantization == ("F16", "F32")
    assert len(complete.variants[0].files) == 2


@pytest.mark.parametrize("fault", ["duplicate", "contradiction", "tensor", "count", "truncated"])
def test_scan_rejects_inconsistent_binary_metadata(tmp_path: Path, fault: str) -> None:
    first = gguf("tiny", shard=0, count=2)
    (tmp_path / "one").write_bytes(first)
    (tmp_path / "two").write_bytes(
        {
            "duplicate": first,
            "contradiction": gguf("other", shard=1, count=2, tensor="q"),
            "tensor": gguf("tiny", shard=1, count=2),
            "count": first[:8] + struct.pack("<Q", 2**50) + first[16:],
            "truncated": first[:-1],
        }[fault]
    )

    with pytest.raises(Problem) as error:
        inspect_local(tmp_path)
    assert error.value.reason == Reason.INVALID


def test_scan_revalidates_hub_blob_without_adopting_shared_cache(tmp_path: Path) -> None:
    snapshot = tmp_path / "snapshots" / ("a" * 40)
    snapshot.mkdir(parents=True)
    blobs = tmp_path / "blobs"
    blobs.mkdir()
    blob = blobs / "b"
    blob.write_bytes(gguf("tiny"))
    (snapshot / "a").symlink_to(blob)
    original = inspect_local(snapshot)

    blob.write_bytes(gguf("tiny", tensor="k"))

    assert original != inspect_local(snapshot)
    assert (snapshot / "a").is_symlink()
    assert original.variants[0].files[0].path == str(blob)


def test_scan_refuses_snapshot_pivot_before_parent_traversal(tmp_path: Path) -> None:
    snapshot = tmp_path / "snapshots" / ("c" * 40)
    snapshot.mkdir(parents=True)
    blobs = tmp_path / "blobs"
    blobs.mkdir()
    (blobs / "weights").write_bytes(gguf("approved"))
    outside = tmp_path / "outside"
    (outside / "nested").mkdir(parents=True)
    (outside / "weights").write_bytes(gguf("foreign"))
    (blobs / "pivot").symlink_to(outside / "nested")
    link = snapshot / "model"
    link.symlink_to("../../blobs/pivot/../weights")
    assert link.samefile(outside / "weights")

    with pytest.raises(Problem) as rejected:
        inspect_local(snapshot)

    assert rejected.value.reason == Reason.INVALID


@pytest.mark.parametrize("target", ["escape", "cycle", "directory"])
def test_scan_refuses_unsafe_snapshot_link(tmp_path: Path, target: str) -> None:
    snapshot = tmp_path / "snapshots" / ("a" * 40)
    snapshot.mkdir(parents=True)
    (tmp_path / "blobs").mkdir()
    outside = tmp_path / "unapproved"
    outside.write_bytes(gguf("tiny"))
    path = snapshot / "file"
    path.symlink_to({"escape": outside, "cycle": path, "directory": snapshot}[target])

    with pytest.raises(Problem):
        inspect_local(snapshot)


def test_scan_validates_safetensors_index_and_optional_metadata(tmp_path: Path) -> None:
    (tmp_path / "a.safetensors").write_bytes(safetensors("a"))
    index = {"weight_map": {"a": "a.safetensors", "b": "b.safetensors"}}
    (tmp_path / "model.safetensors.index.json").write_text(json.dumps(index))
    assert inspect_local(tmp_path).blockers
    (tmp_path / "b.safetensors").write_bytes(safetensors("b"))
    (tmp_path / "config.json").write_text('{"model_type":"tiny","num_hidden_layers":2}')

    scan = inspect_local(tmp_path)

    assert not scan.blockers
    variant = scan.variants[0]
    assert variant.format == "safetensors"
    assert variant.architecture == "tiny"
    assert variant.tensors == ("a", "b")
    assert len(variant.files) == 4


def test_scan_distinguishes_unknown_metadata_from_corrupt_input(tmp_path: Path) -> None:
    path = tmp_path / "model.safetensors"
    path.write_bytes(safetensors("test"))
    assert inspect_local(path).variants[0].architecture is None

    path.write_bytes(safetensors("test")[:-1])
    with pytest.raises(Problem) as error:
        inspect_local(path)
    assert error.value.reason == Reason.INVALID
