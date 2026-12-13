"""Bounded contiguous ISO-BMFF candidate reading."""

import hashlib
from collections import OrderedDict
from dataclasses import dataclass
import time

from infrastructure.formats.additional import (
    MAX_ISO_BMFF_BOXES,
    MAX_ISO_BMFF_FTYP_BYTES,
)
from infrastructure.formats.contracts import CandidateReadContext, CandidateReadResult
from infrastructure.formats.registry import ISO_BMFF_FILE_TYPE


MAX_STREAMED_ISO_BMFF_BYTES = 512 * 1024 * 1024
MAX_STREAMED_ISO_BMFF_METADATA_BYTES = 64 * 1024 * 1024
MAX_STREAMED_ISO_BMFF_BOXES = MAX_ISO_BMFF_BOXES
MAX_STREAMED_ISO_BMFF_SECONDS = 30.0
STREAMED_ISO_BMFF_READ_CHUNK_BYTES = 1024 * 1024
_ISO_VIEW_BLOCK_BYTES = 64 * 1024
_ISO_VIEW_CACHE_BLOCKS = 32
_LEGACY_MATERIALIZED_CANDIDATE_BYTES = 32 * 1024 * 1024


@dataclass(frozen=True)
class ISOStreamReadResult:
    """Validated contiguous candidate with optional small in-memory contents."""

    extension: str | None
    size_bytes: int
    sha256: str | None
    data: bytes | None
    bytes_read: int
    validation_bytes_read: int
    digest_bytes_read: int
    source_bytes_requested: int
    source_bytes_returned: int
    source_read_operations: int
    max_read_request_bytes: int
    stop_reason: str | None = None


class _ISOReadStop(Exception):
    def __init__(self, reason):
        self.reason = reason


class _CandidateReader:
    """Enforce one finite read/time budget across metadata validation and hashing."""

    def __init__(self, context, start, end, byte_budget, cancelled, max_seconds):
        self.context = context
        self.start = int(start)
        self.end = int(end)
        self.byte_budget = max(0, int(byte_budget))
        self.cancelled = cancelled
        self.clock = context.monotonic
        self.started = self.clock()
        self.max_seconds = float(max_seconds)
        self.validation_bytes = 0
        self.digest_bytes = 0
        self.requested_bytes = 0
        self.returned_bytes = 0
        self.read_operations = 0
        self.max_read_request = 0

    @property
    def bytes_read(self):
        return self.validation_bytes + self.digest_bytes

    def check(self):
        if self.cancelled is not None and self.cancelled():
            raise _ISOReadStop("cancelled")
        if self.clock() - self.started >= self.max_seconds:
            raise _ISOReadStop("time_limit")

    def read(self, offset, size, *, digest=False):
        self.check()
        offset, size = int(offset), int(size)
        if size < 0 or offset < self.start or offset + size > self.end:
            raise _ISOReadStop("candidate_boundary")
        if self.bytes_read + size > self.byte_budget:
            raise _ISOReadStop("candidate_budget")
        self.requested_bytes += size
        self.read_operations += 1
        self.max_read_request = max(self.max_read_request, size)
        result = self.context.read_bounded(
            offset, size, self.end, self.byte_budget - self.bytes_read,
        )
        if result is None or len(result) != size:
            raise _ISOReadStop("read_error")
        self.returned_bytes += len(result)
        if digest:
            self.digest_bytes += len(result)
        else:
            self.validation_bytes += len(result)
        return bytes(result)


class _ISOSourceView:
    """Bounded random-access view; cache is limited to 2 MiB of metadata blocks."""

    def __init__(self, reader, candidate_start, candidate_size):
        self.reader = reader
        self.start = int(candidate_start)
        self.size = int(candidate_size)
        self._blocks = OrderedDict()

    def __len__(self):
        return self.size

    def __getitem__(self, key):
        if isinstance(key, int):
            index = key + self.size if key < 0 else key
            if index < 0 or index >= self.size:
                raise IndexError(index)
            return self._read(index, index + 1)[0]
        if not isinstance(key, slice):
            raise TypeError("ISO-BMFF source view accepts integer and slice indexes")
        start, stop, step = key.indices(self.size)
        if step != 1:
            return bytes(self._read(start, stop)[::step])
        return self._read(start, stop)

    def _read(self, start, end):
        self.reader.check()
        if end <= start:
            return b""
        chunks = []
        cursor = start
        while cursor < end:
            block_index = cursor // _ISO_VIEW_BLOCK_BYTES
            block_start = block_index * _ISO_VIEW_BLOCK_BYTES
            block_end = min(self.size, block_start + _ISO_VIEW_BLOCK_BYTES)
            block = self._blocks.get(block_index)
            if block is None:
                if (self.reader.validation_bytes + (block_end - block_start)
                        > MAX_STREAMED_ISO_BMFF_METADATA_BYTES):
                    raise _ISOReadStop("metadata_budget")
                block = self.reader.read(
                    self.start + block_start, block_end - block_start,
                )
                self._blocks[block_index] = block
                if len(self._blocks) > _ISO_VIEW_CACHE_BLOCKS:
                    self._blocks.popitem(last=False)
            else:
                self._blocks.move_to_end(block_index)
            take_end = min(end, block_end)
            chunks.append(block[cursor - block_start:take_end - block_start])
            cursor = take_end
        return b"".join(chunks)


def read_iso_bmff_streaming(
    context, offset, range_end, byte_budget, *, candidate_end=None,
    cancellation_requested=None, max_candidate_bytes=MAX_STREAMED_ISO_BMFF_BYTES,
    max_seconds=MAX_STREAMED_ISO_BMFF_SECONDS,
):
    """Validate and hash classic ISO-BMFF without retaining large media payloads.

    The top-level box sizes establish a conservative candidate end. Size-zero
    boxes are rejected because an eligible range is not proof of original EOF.
    The structural validator reads metadata through a small bounded block cache;
    the full-content SHA-256 pass is incremental and independently budgeted by
    the candidate read budget. Small candidates retain legacy byte contents.
    """
    end = min(int(range_end), int(candidate_end or range_end))
    if int(offset) < 0 or end <= int(offset):
        return _iso_result(None, 0, None, None, 0, 0, 0, 0, 0, 0, "candidate_boundary")
    reader = _CandidateReader(
        context, offset, end, byte_budget, cancellation_requested, max_seconds,
    )
    cursor = int(offset)
    saw_ftyp = saw_mdat = saw_moov = False
    box_count = 0
    candidate_size = 0
    validation = None
    awaiting_additional_mdat = False
    try:
        while cursor < end:
            reader.check()
            header = reader.read(cursor, 8)
            size32 = int.from_bytes(header[:4], "big")
            box_type = header[4:8]
            if awaiting_additional_mdat and box_type != b"mdat":
                raise _ISOReadStop("invalid_or_unsupported_container")
            header_size = 8
            if size32 == 0:
                raise _ISOReadStop("size_zero_ambiguous")
            if size32 == 1:
                extended = reader.read(cursor + 8, 8)
                box_size = int.from_bytes(extended, "big")
                header_size = 16
            else:
                box_size = size32
            if box_type == b"uuid":
                reader.read(cursor + header_size, 16)
                header_size += 16
            if box_size < header_size:
                raise _ISOReadStop("invalid_box_size")
            box_end = cursor + box_size
            if box_end <= cursor or box_end > end:
                raise _ISOReadStop("candidate_boundary")
            if box_count == 0:
                ftyp_payload_size = box_size - header_size
                if (box_type != ISO_BMFF_FILE_TYPE or ftyp_payload_size < 8
                        or ftyp_payload_size > MAX_ISO_BMFF_FTYP_BYTES
                        or (ftyp_payload_size - 8) % 4 != 0):
                    raise _ISOReadStop("invalid_ftyp")
                saw_ftyp = True
            saw_mdat |= box_type == b"mdat"
            saw_moov |= box_type == b"moov"
            box_count += 1
            if box_count > MAX_STREAMED_ISO_BMFF_BOXES:
                raise _ISOReadStop("box_limit")
            candidate_size = box_end - int(offset)
            if candidate_size > int(max_candidate_bytes):
                raise _ISOReadStop("file_size")
            cursor = box_end
            if saw_ftyp and saw_mdat and saw_moov:
                view = _ISOSourceView(reader, offset, candidate_size)
                from infrastructure.formats.additional import validate_iso_bmff_candidate

                validation = validate_iso_bmff_candidate(
                    view, max_boxes=MAX_STREAMED_ISO_BMFF_BOXES,
                )
                if (validation is not None
                        and validation.extension in {".mp4", ".mov"}
                        and validation.support_status == "supported"
                        and validation.size_bytes == candidate_size):
                    break
                awaiting_additional_mdat = True
        if not (saw_ftyp and saw_mdat and saw_moov):
            raise _ISOReadStop("incomplete_container")
        if (validation is None or validation.extension not in {".mp4", ".mov"}
                or validation.support_status != "supported"
                or validation.size_bytes != candidate_size):
            raise _ISOReadStop("invalid_or_unsupported_container")

        digest = hashlib.sha256()
        materialize = candidate_size <= min(
            int(context.max_file_bytes), _LEGACY_MATERIALIZED_CANDIDATE_BYTES,
        )
        content = bytearray() if materialize else None
        cursor = int(offset)
        candidate_end_offset = cursor + candidate_size
        while cursor < candidate_end_offset:
            reader.check()
            request = min(
                STREAMED_ISO_BMFF_READ_CHUNK_BYTES,
                candidate_end_offset - cursor,
            )
            chunk = reader.read(cursor, request, digest=True)
            digest.update(chunk)
            if content is not None:
                content.extend(chunk)
            cursor += request
        return _iso_result(
            validation.extension, candidate_size, digest.hexdigest(),
            bytes(content) if content is not None else None,
            reader.bytes_read, reader.validation_bytes, reader.digest_bytes,
            reader.requested_bytes, reader.returned_bytes, reader.read_operations,
            reader.max_read_request,
        )
    except _ISOReadStop as stop:
        return _iso_result(
            None, candidate_size, None, None, reader.bytes_read,
            reader.validation_bytes, reader.digest_bytes, reader.requested_bytes,
            reader.returned_bytes, reader.read_operations, reader.max_read_request,
            stop.reason,
        )


def _iso_result(extension, size, digest, data, bytes_read, validation_bytes,
                digest_bytes, requested, returned, operations, max_request,
                stop_reason=None):
    return ISOStreamReadResult(
        extension, int(size), digest, data, int(bytes_read),
        int(validation_bytes), int(digest_bytes), int(requested),
        int(returned), int(operations), int(max_request), stop_reason,
    )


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
