"""Bounded contiguous OOXML ZIP candidate reading."""

from infrastructure.formats.additional import (
    ZIP_END_OF_CENTRAL_DIRECTORY,
    is_plausible_office_local_header,
    validate_additional_candidate,
)
from infrastructure.formats.contracts import CandidateReadContext, CandidateReadResult
from infrastructure.formats.registry import EXTENSIONS_BY_FAMILY


def read_office_zip(context: CandidateReadContext, offset: int, range_end: int,
                    byte_budget: int) -> CandidateReadResult:
    if byte_budget < 30:
        partial = context.read_bounded(offset, byte_budget, range_end, byte_budget)
        if partial is None:
            return None, 0, "candidate_budget"
        return None, len(partial), "candidate_budget"
    fixed_header = context.read_bounded(offset, 30, range_end, byte_budget)
    if fixed_header is None:
        return None, 0, None
    name_length = int.from_bytes(fixed_header[26:28], "little")
    extra_length = int.from_bytes(fixed_header[28:30], "little")
    variable_length = name_length + extra_length
    bytes_read = len(fixed_header)
    variable_header = context.read_bounded(
        offset + bytes_read, variable_length, range_end, byte_budget - bytes_read,
    )
    if variable_header is None:
        return None, bytes_read, None
    bytes_read += len(variable_header)
    content = bytearray(fixed_header + variable_header)
    if not is_plausible_office_local_header(content):
        return None, bytes_read, None
    cursor = offset + len(content)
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
                f"Short OOXML candidate read at {cursor:#x}: {len(data)} of {request_size} bytes"
            )
        content.extend(data)
        bytes_read += request_size
        cursor += request_size
        if ZIP_END_OF_CENTRAL_DIRECTORY in content[-(22 + 65535):]:
            candidate = validate_additional_candidate(content)
            if (candidate is not None
                    and candidate.extension in EXTENSIONS_BY_FAMILY[".office_zip"]):
                return bytes(content[:candidate.size_bytes]), bytes_read, None
    if len(content) >= context.max_file_bytes:
        return None, bytes_read, "file_size"
    if bytes_read >= byte_budget:
        return None, bytes_read, "candidate_budget"
    return None, bytes_read, None
