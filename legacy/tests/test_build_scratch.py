"""Approved cleanup only targets receipted standalone Docker build contexts."""

from pathlib import Path

import pytest
from build_runtime import FrozenBuildInput, write_build_context
from build_scratch import inspect_context, verify_context


def test_verify_context_rejects_an_unreviewed_hard_link(tmp_path: Path) -> None:
    context = tmp_path / "container"
    write_build_context((FrozenBuildInput("Dockerfile", 0o644, b"FROM scratch\n"),), context)
    receipt = inspect_context(context)
    (tmp_path / "outside").hardlink_to(context / "Dockerfile")

    with pytest.raises(ValueError, match="shared"):
        verify_context(context, receipt)


def test_verify_context_rejects_changed_files_during_recovery(tmp_path: Path) -> None:
    context = tmp_path / "container"
    write_build_context(
        (
            FrozenBuildInput("Dockerfile", 0o644, b"FROM scratch\n"),
            FrozenBuildInput("payload", 0o644, b"original payload"),
        ),
        context,
    )
    receipt = inspect_context(context)
    quarantine = tmp_path / "detached"
    context.rename(quarantine)
    (quarantine / "Dockerfile").unlink()
    (quarantine / "payload").write_bytes(b"unexpected data")

    with pytest.raises(ValueError, match="Build context changed"):
        verify_context(quarantine, receipt, partially_removed=True)


def test_verify_context_accepts_a_partial_removal_without_new_entries(tmp_path: Path) -> None:
    context = tmp_path / "container"
    write_build_context((FrozenBuildInput("Dockerfile", 0o644, b"FROM scratch\n"),), context)
    receipt = inspect_context(context)
    quarantine = tmp_path / "detached"
    context.rename(quarantine)
    (quarantine / "Dockerfile").unlink()

    verify_context(quarantine, receipt, partially_removed=True)


def test_context_receipt_round_trips_when_a_filename_sorts_before_the_root(tmp_path: Path) -> None:
    from build_scratch import read_context_receipt, record_build_context

    context = tmp_path / "container"
    inputs = (
        FrozenBuildInput(".", 0o755, None),
        FrozenBuildInput("-notes", 0o644, b"notes"),
    )
    write_build_context(inputs, context)
    record_build_context(tmp_path, inputs)

    receipt = read_context_receipt(tmp_path)
    quarantine = tmp_path / "detached"
    context.rename(quarantine)
    (quarantine / "-notes").unlink()

    verify_context(quarantine, receipt, partially_removed=True)
