"""Bounded contiguous PDF candidate reading."""

from infrastructure.formats.contracts import CandidateReadContext, CandidateReadResult
from infrastructure.formats.pdf.validator import valid_pdf


def read_pdf(context: CandidateReadContext, offset: int, range_end: int,
             byte_budget: int) -> CandidateReadResult:
    content = bytearray()
    cursor = offset
    bytes_read = 0
    while (cursor < range_end and len(content) < context.max_file_bytes
           and bytes_read < byte_budget):
        request_size = min(4096, context.chunk_size, range_end - cursor,
                           context.max_file_bytes - len(content), byte_budget - bytes_read)
        if request_size <= 0:
            break
        data = bytes(context.read_at(cursor, request_size))
        if len(data) != request_size:
            raise OSError(
                f"Short PDF candidate read at {cursor:#x}: {len(data)} of {request_size} bytes"
            )
        content.extend(data)
        bytes_read += request_size
        cursor += request_size
        marker = content.rfind(b"%%EOF")
        if marker >= 0:
            candidate_end = marker + len(b"%%EOF")
            candidate = bytes(content[:candidate_end]).rstrip(b"\x00\t\n\x0c\r ")
            if valid_pdf(candidate):
                return candidate, bytes_read, None
    if len(content) >= context.max_file_bytes:
        return None, bytes_read, "file_size"
    if bytes_read >= byte_budget:
        return None, bytes_read, "candidate_budget"
    return None, bytes_read, None
