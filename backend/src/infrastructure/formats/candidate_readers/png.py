"""Bounded contiguous PNG candidate reading."""

from infrastructure.formats.contracts import CandidateReadContext, CandidateReadResult
from infrastructure.formats.png.stream import PNGStreamValidator


def read_png(context: CandidateReadContext, offset: int, range_end: int,
             byte_budget: int) -> CandidateReadResult:
    result = PNGStreamValidator(
        context.read_at,
        max_file_bytes=context.max_file_bytes,
        max_decoded_png_bytes=context.max_decoded_png_bytes,
    ).read_candidate(offset, range_end, byte_budget)
    return result.data, result.bytes_read, result.stop_reason
