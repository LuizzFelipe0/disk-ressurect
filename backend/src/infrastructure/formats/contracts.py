"""Small contracts shared by format-specific contiguous candidate readers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable
import time


ReadAt = Callable[[int, int], bytes]
ReadBounded = Callable[[int, int, int, int], bytes | None]
CandidateReadResult = tuple[bytes | None, int, str | None]


@dataclass(frozen=True)
class CandidateReadContext:
    """Read-only access and per-candidate limits supplied by the scan coordinator."""

    read_at: ReadAt
    read_bounded: ReadBounded
    chunk_size: int
    max_file_bytes: int
    max_decoded_png_bytes: int
    monotonic: Callable[[], float] = time.monotonic
    max_candidate_seconds: float = 2.0
