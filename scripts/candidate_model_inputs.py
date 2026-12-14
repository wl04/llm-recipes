"""Exact additional source identities for reviewed candidate tests."""

import re
from dataclasses import dataclass
from pathlib import Path

from prepare_comfyui_models import Checkpoint
from strata_downloads import ChecksumKind, StrataDownload, valid_hub_revision, validate_download_pin
from strata_mtp_pin import STRATA_MTP_REPOSITORY


@dataclass(frozen=True)
class StrataMtpDownload:
    path: Path
    repository: str
    revision: str
    strata_source_sha256: str

    def __post_init__(self) -> None:
        if (
            self.repository != STRATA_MTP_REPOSITORY
            or not valid_hub_revision(self.repository, self.revision)
            or not re.fullmatch(r"[0-9a-f]{64}", self.strata_source_sha256)
        ):
            raise ValueError("Invalid locked MTP source or candidate tool identity")

    @property
    def size_bytes(self) -> None:
        return None

    @property
    def identity(self) -> tuple[str, str, str]:
        return self.repository, self.revision, self.strata_source_sha256


@dataclass(frozen=True)
class Exl3Download:
    path: Path
    repository: str
    revision: str
    filename: str
    size_bytes: int
    checksum_kind: ChecksumKind
    checksum: str

    def __post_init__(self) -> None:
        validate_download_pin(
            self.path,
            self.repository,
            self.revision,
            self.filename,
            self.size_bytes,
            self.checksum,
            self.checksum_kind,
        )

    @property
    def identity(self) -> tuple[str, str, str, int, str, str]:
        return (
            self.repository,
            self.revision,
            self.filename,
            self.size_bytes,
            self.checksum_kind,
            self.checksum,
        )


@dataclass(frozen=True)
class ComfyCheckpointDownload:
    path: Path
    checkpoint: Checkpoint

    @property
    def size_bytes(self) -> int:
        return self.checkpoint.size_bytes

    @property
    def identity(self) -> Checkpoint:
        return self.checkpoint


type CandidateDownload = StrataDownload | StrataMtpDownload | Exl3Download | ComfyCheckpointDownload
