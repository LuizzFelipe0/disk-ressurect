"""Bounded contiguous JPEG candidate reading."""

from infrastructure.formats.contracts import CandidateReadContext, CandidateReadResult
from infrastructure.formats.jpeg.validator import jpeg_header_status, valid_jpeg
from infrastructure.formats.registry import JPEG_SIGNATURE


def read_jpeg(context: CandidateReadContext, offset: int, range_end: int,
              byte_budget: int) -> CandidateReadResult:
    if offset < 0 or offset + len(JPEG_SIGNATURE) > range_end:
        return None, 0, None
    content = bytearray()
    cursor = offset
    bytes_read = 0
    eoi_search_position = 0
    header_valid = False
    while (cursor < range_end and len(content) < context.max_file_bytes
           and bytes_read < byte_budget):
        request_size = min(
            min(context.chunk_size, 64 * 1024) if header_valid else 512,
            range_end - cursor,
            context.max_file_bytes - len(content),
            byte_budget - bytes_read,
        )
        if request_size <= 0:
            break
        data = bytes(context.read_at(cursor, request_size))
        if len(data) != request_size:
            raise OSError(
                f"Short candidate read at {cursor:#x}: received {len(data)} of {request_size} bytes"
            )
        content.extend(data)
        bytes_read += len(data)
        header_status = jpeg_header_status(content)
        if header_status is False:
            return None, bytes_read, None
        header_valid = header_status is True
        while True:
            marker = content.find(b"\xff\xd9", eoi_search_position)
            if marker < 0:
                break
            end = marker + 2
            candidate = bytes(content[:end])
            if valid_jpeg(candidate):
                return candidate, bytes_read, None
            eoi_search_position = marker + 2
        cursor += request_size
    if len(content) >= context.max_file_bytes:
        return None, bytes_read, "file_size"
    if bytes_read >= byte_budget:
        return None, bytes_read, "candidate_budget"
    return None, bytes_read, None
