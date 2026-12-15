from pathlib import Path

import pytest
from removal_mounts import require_safe_removal_mounts


def test_require_safe_removal_mounts_rejects_a_bind_alias_of_the_runtime_root() -> None:
    mounts = (
        b"10 1 8:1 / / rw - ext4 /dev/root rw\n"
        b"11 10 8:1 /data/recipes/alpha/runtime /local-runtime rw - ext4 /dev/root rw\n"
    )

    with pytest.raises(ValueError, match="aliases the model root"):
        require_safe_removal_mounts(
            Path("/local-runtime"), Path("/data"), (Path("/data/recipes/alpha"),), mountinfo=mounts
        )


def test_require_safe_removal_mounts_rejects_nested_mount_under_candidate() -> None:
    mounts = (
        b"10 1 8:1 / / rw - ext4 /dev/root rw\n"
        b"11 10 8:2 / /data/recipes/alpha/user\\040files rw - ext4 /dev/other rw\n"
    )

    with pytest.raises(ValueError, match="user files"):
        require_safe_removal_mounts(
            Path("/runtime"), Path("/data"), (Path("/data/recipes/alpha"),), mountinfo=mounts
        )


@pytest.mark.parametrize(
    "previous_parent", [b"", b"13 10 8:3 / /carrier rw - ext4 /dev/carrier rw\n"]
)
def test_require_safe_removal_mounts_rejects_overmounted_ancestor_of_hidden_child(
    previous_parent: bytes,
) -> None:
    parent_id = b"13" if previous_parent else b"10"
    mounts = (
        b"10 1 8:1 / / rw - ext4 /dev/root rw\n"
        + previous_parent
        + b"11 "
        + parent_id
        + b" 8:2 / /carrier/data rw - ext4 /dev/other rw\n"
        + b"12 "
        + parent_id
        + b" 8:1 /safe /carrier rw - ext4 /dev/root rw\n"
    )

    with pytest.raises(ValueError, match="Ambiguous mount ancestry"):
        require_safe_removal_mounts(
            Path("/safe/data/recipes/alpha/runtime"),
            Path("/carrier/data"),
            (Path("/carrier/data/recipes/alpha"),),
            mountinfo=mounts,
        )


def test_require_safe_removal_mounts_accepts_independent_root_filesystems() -> None:
    mounts = (
        b"10 1 8:1 / / rw - ext4 /dev/root rw\n"
        b"11 10 8:2 / /data rw - ext4 /dev/models rw\n"
        b"12 10 0:4 mnt:[12345] /run/ns-test rw - nsfs nsfs rw\n"
    )

    require_safe_removal_mounts(
        Path("/runtime"), Path("/data"), (Path("/data/recipes/alpha"),), mountinfo=mounts
    )
