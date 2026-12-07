"""Bounded contiguous ISO-BMFF candidate reading."""

from infrastructure.formats.additional import MAX_ISO_BMFF_BOXES
from infrastructure.formats.contracts import CandidateReadContext, CandidateReadResult
from infrastructure.formats.registry import ISO_BMFF_FILE_TYPE


def read_iso_bmff(context: CandidateReadContext, offset: int, range_end: int,
                  byte_budget: int) -> CandidateReadResult:
    content = bytearray()
    cursor = offset
    bytes_read = 0
    saw_ftyp = saw_mdat = saw_movie_metadata = False
    box_count = 0
    while (cursor < range_end and len(content) < context.max_file_bytes
           and bytes_read < byte_budget):
        if bytes_read + 8 > byte_budget:
            return None, bytes_read, "candidate_budget"
        is_first_box = bytes_read == 0
        header = context.read_bounded(cursor, 8, range_end, byte_budget - bytes_read)
        if header is None:
            return None, bytes_read, None
        content.extend(header)
        cursor += 8
        bytes_read += 8
        size32 = int.from_bytes(header[:4], "big")
        header_size = 8
        if size32 == 1:
            if bytes_read + 8 > byte_budget:
                return None, bytes_read, "candidate_budget"
            extended_size = context.read_bounded(cursor, 8, range_end, byte_budget - bytes_read)
            if extended_size is None:
                return None, bytes_read, None
            content.extend(extended_size)
            cursor += 8
            bytes_read += 8
            box_size = int.from_bytes(extended_size, "big")
            header_size = 16
        elif size32 == 0:
            # The carver's eligible range is not proof of the original file
            # boundary, so including its remainder could absorb unrelated data.
            return None, bytes_read, None
        else:
            box_size = size32
        box_type = header[4:8]
        if box_type == b"uuid":
            if bytes_read + 16 > byte_budget:
                return None, bytes_read, "candidate_budget"
            user_type = context.read_bounded(cursor, 16, range_end, byte_budget - bytes_read)
            if user_type is None:
                return None, bytes_read, None
            content.extend(user_type)
            cursor += 16
            bytes_read += 16
            header_size += 16
        if box_size < header_size:
            return None, bytes_read, None
        if is_first_box:
            if box_type != ISO_BMFF_FILE_TYPE or box_size < 16 or (box_size - 16) % 4 != 0:
                return None, bytes_read, None
            saw_ftyp = True
        saw_mdat |= box_type == b"mdat"
        saw_movie_metadata |= box_type in (b"moov", b"moof")
        box_count += 1
        if box_count > MAX_ISO_BMFF_BOXES:
            return None, bytes_read, None
        payload_size = box_size - header_size
        if len(content) + payload_size > context.max_file_bytes:
            return None, bytes_read, "file_size"
        if bytes_read + payload_size > byte_budget:
            return None, bytes_read, "candidate_budget"
        payload = context.read_bounded(
            cursor, payload_size, range_end, byte_budget - bytes_read,
        )
        if payload is None:
            return None, bytes_read, None
        content.extend(payload)
        cursor += payload_size
        bytes_read += payload_size
        if saw_ftyp and saw_mdat and saw_movie_metadata:
            return bytes(content), bytes_read, None
    if len(content) >= context.max_file_bytes:
        return None, bytes_read, "file_size"
    if bytes_read >= byte_budget:
        return None, bytes_read, "candidate_budget"
    return None, bytes_read, None
