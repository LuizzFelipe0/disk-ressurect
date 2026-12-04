"""Bounded contiguous RTF and compound-office candidate reading."""

from infrastructure.formats.additional import validate_additional_candidate
from infrastructure.formats.contracts import CandidateReadContext, CandidateReadResult
from infrastructure.formats.registry import EXTENSIONS_BY_FAMILY


def read_structured_additional(context: CandidateReadContext, offset: int, range_end: int,
                               byte_budget: int, family: str) -> CandidateReadResult:
    content = bytearray()
    cursor = offset
    bytes_read = 0
    while (cursor < range_end and len(content) < context.max_file_bytes
           and bytes_read < byte_budget):
        request_size = min(
            context.chunk_size, range_end - cursor,
            context.max_file_bytes - len(content), byte_budget - bytes_read,
        )
        if request_size <= 0:
            break
        data = bytes(context.read_at(cursor, request_size))
        if len(data) != request_size:
            raise OSError(
                f"Short {family} candidate read at {cursor:#x}: "
                f"received {len(data)} of {request_size} bytes"
            )
        content.extend(data)
        cursor += request_size
        bytes_read += request_size
        candidate = validate_additional_candidate(content)
        if candidate is not None and candidate.extension in EXTENSIONS_BY_FAMILY[family]:
            return bytes(content[:candidate.size_bytes]), bytes_read, None
    if len(content) >= context.max_file_bytes:
        return None, bytes_read, "file_size"
    if bytes_read >= byte_budget:
        return None, bytes_read, "candidate_budget"
    return None, bytes_read, None
