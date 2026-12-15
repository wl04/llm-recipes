"""A synthetic local file for process-isolated Radiance tests, not a RAD parser fixture."""

from pathlib import Path


def create_model(path: Path) -> Path:
    """Write the test payload to the given .rad file."""
    path.write_bytes(b"Radiance CPU fixture: no weights\n")
    return path
