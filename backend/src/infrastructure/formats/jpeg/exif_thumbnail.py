"""Bounded, explicit extraction of JPEG thumbnails referenced by EXIF IFD1.

This helper is not connected to carving, catalog publication, or extraction.
It preserves the embedded component and its source range without asserting
that it is historically identical to the parent photograph.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import math
import time
from typing import Callable, Literal, Protocol

from infrastructure.formats.jpeg.entropy import (
    JPEGEntropyLimits,
    validate_baseline_jpeg,
)
from infrastructure.formats.jpeg.validator import valid_jpeg


ExifThumbnailStatus = Literal[
    "extracted", "not_found", "ambiguous", "rejected", "unsupported",
    "resource_limited", "cancelled", "source_changed", "error",
]


@dataclass(frozen=True, slots=True)
class ExifThumbnailLimits:
    max_parent_bytes: int = 2 * 1024 * 1024
    max_component_bytes: int = 256 * 1024
    max_source_bytes: int = 2 * 1024 * 1024
    max_read_operations: int = 128
    max_app_segments: int = 24
    max_metadata_entries: int = 4096
    max_retained_bytes: int = 16 * 1024 * 1024
    max_seconds: float = 2.0

    def __post_init__(self):
        integer_fields = (
            "max_parent_bytes", "max_component_bytes", "max_source_bytes",
            "max_read_operations", "max_app_segments", "max_metadata_entries",
            "max_retained_bytes",
        )
        for field in integer_fields:
            value = getattr(self, field)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError("EXIF thumbnail limits must be positive integers")
        if (not math.isfinite(float(self.max_seconds))
                or self.max_seconds <= 0 or self.max_seconds > 2.0):
            raise ValueError("EXIF thumbnail time limit must be in (0, 2 seconds]")
        defaults = (2 * 1024 * 1024, 256 * 1024, 2 * 1024 * 1024,
                    128, 24, 4096, 16 * 1024 * 1024)
        if any(getattr(self, field) > maximum
               for field, maximum in zip(integer_fields, defaults)):
            raise ValueError("EXIF thumbnail limits cannot exceed the declared defaults")


@dataclass(frozen=True, slots=True)
class EXIFThumbnailResult:
    status: ExifThumbnailStatus
    reason: str
    source_identity: str
    jpeg_offset: int
    component_source_range: tuple[int, int] | None
    component_size: int
    data: bytes
    sha256: str | None
    component_validation: str
    metadata_association: str
    historical_integrity: Literal["unknown"]
    parent_completeness: Literal["unknown"]
    components_considered: int
    requested_source_bytes: int
    unique_source_bytes: int
    read_operations: int
    retained_bytes_estimate: int
    peak_transient_bytes_estimate: int
    elapsed_seconds: float


class EXIFJPEGSource(Protocol):
    size: int
    identity: str

    def read_at(self, offset: int, size: int) -> bytes: ...


class _Stop(Exception):
    def __init__(self, status: ExifThumbnailStatus, reason: str):
        super().__init__(reason)
        self.status = status
        self.reason = reason


def extract_exif_jpeg_thumbnail(
    source: EXIFJPEGSource,
    jpeg_offset: int,
    *,
    limits: ExifThumbnailLimits = ExifThumbnailLimits(),
    entropy_limits: JPEGEntropyLimits = JPEGEntropyLimits(),
    monotonic: Callable[[], float] = time.monotonic,
    cancelled: Callable[[], bool] | None = None,
) -> EXIFThumbnailResult:
    """Extract a unique, referenced baseline JPEG thumbnail from APP1/IFD1.

    The source must have a stable identity, a byte size and bounded random
    access. The supported TIFF subset is IFD0 followed by its next-IFD IFD1;
    the thumbnail must be Compression=6 with LONG/count=1 offset and length.
    TIFF-relative offsets are resolved against the TIFF header within APP1.
    """
    started = monotonic()
    safe_jpeg_offset = (
        jpeg_offset if isinstance(jpeg_offset, int) and not isinstance(jpeg_offset, bool) else 0
    )
    try:
        identity = str(source.identity)
        if not identity:
            raise _Stop("error", "source_identity_missing")
        if jpeg_offset != safe_jpeg_offset or jpeg_offset < 0 or jpeg_offset + 2 > source.size:
            raise _Stop("rejected", "jpeg_offset_out_of_bounds")
        if limits.max_parent_bytes > limits.max_source_bytes:
            raise _Stop("resource_limited", "source_read_limit")
    except _Stop as stop:
        return _result(stop.status, stop.reason, "", safe_jpeg_offset, started,
                       monotonic, 0, 0, 0, 0, 0, None)
    except (AttributeError, TypeError, ValueError):
        return _result("error", "invalid_source_contract", "", safe_jpeg_offset,
                       started, monotonic, 0, 0, 0, 0, 0, None)

    requested = 0
    operations = 0
    covered: list[tuple[int, int]] = []
    candidate_count = 0
    app_segment_count = 0
    metadata_entries_seen = 0
    retained_component_bytes = 0
    peak_retained_estimate = 0
    components: list[tuple[int, bytes]] = []
    stop: _Stop | None = None

    def check_budget():
        if cancelled is not None and cancelled():
            raise _Stop("cancelled", "cancelled")
        if monotonic() - started >= limits.max_seconds:
            raise _Stop("resource_limited", "time_limit")
        if str(source.identity) != identity:
            raise _Stop("source_changed", "source_identity_changed")

    def read_at(offset: int, size: int) -> bytes:
        nonlocal requested, operations
        check_budget()
        if (offset < jpeg_offset or size < 0 or offset + size > source.size
                or offset + size > jpeg_offset + limits.max_parent_bytes):
            raise _Stop("rejected", "source_range_out_of_bounds")
        if operations + 1 > limits.max_read_operations:
            raise _Stop("resource_limited", "read_operation_limit")
        if requested + size > limits.max_source_bytes:
            raise _Stop("resource_limited", "source_byte_limit")
        try:
            data = source.read_at(offset, size)
        except OSError as error:
            raise _Stop("error", "source_read_error") from error
        operations += 1
        requested += size
        if len(data) != size:
            raise _Stop("error", "short_source_read")
        covered.append((offset, offset + size))
        return data

    def parse_app1(segment: bytes, absolute_payload_start: int) -> tuple[int, bytes] | None:
        nonlocal candidate_count, peak_retained_estimate, metadata_entries_seen
        if not segment.startswith(b"Exif\x00\x00"):
            return None
        tiff = segment[6:]
        if len(tiff) < 8:
            raise _Stop("rejected", "tiff_header_truncated")
        byte_order = tiff[:2]
        endian = ">" if byte_order == b"MM" else "<" if byte_order == b"II" else None
        if endian is None:
            raise _Stop("rejected", "tiff_byte_order_invalid")
        if int.from_bytes(tiff[2:4], "big" if endian == ">" else "little") != 42:
            raise _Stop("rejected", "tiff_magic_invalid")

        def u16(offset: int) -> int:
            if offset < 0 or offset + 2 > len(tiff):
                raise _Stop("rejected", "ifd_offset_out_of_bounds")
            return int.from_bytes(tiff[offset:offset + 2], "big" if endian == ">" else "little")

        def u32(offset: int) -> int:
            if offset < 0 or offset + 4 > len(tiff):
                raise _Stop("rejected", "ifd_offset_out_of_bounds")
            return int.from_bytes(tiff[offset:offset + 4], "big" if endian == ">" else "little")

        def read_ifd(offset: int, visited: set[int]
                     ) -> tuple[dict[int, tuple[int, int]], int, int]:
            nonlocal metadata_entries_seen
            if offset in visited:
                raise _Stop("rejected", "ifd_cycle")
            visited.add(offset)
            count = u16(offset)
            metadata_entries_seen += count
            if metadata_entries_seen > limits.max_metadata_entries:
                raise _Stop("resource_limited", "metadata_entry_limit")
            end = offset + 2 + count * 12
            if end + 4 > len(tiff):
                raise _Stop("rejected", "ifd_table_truncated")
            tags: dict[int, tuple[int, int]] = {}
            for index in range(count):
                if index % 64 == 0:
                    check_budget()
                entry_offset = offset + 2 + index * 12
                tag = u16(entry_offset)
                value_type = u16(entry_offset + 2)
                value_count = u32(entry_offset + 4)
                if tag in (0x0103, 0x0201, 0x0202):
                    if tag in tags:
                        raise _Stop("rejected", "duplicate_thumbnail_tag")
                    if value_count != 1:
                        raise _Stop("unsupported", "thumbnail_tag_count_unsupported")
                    if tag == 0x0103 and value_type == 3:
                        value = u16(entry_offset + 8)
                    elif tag in (0x0201, 0x0202) and value_type == 4:
                        value = u32(entry_offset + 8)
                    else:
                        raise _Stop("unsupported", "thumbnail_tag_type_unsupported")
                    tags[tag] = (value_type, value)
            return tags, u32(end), end + 4

        ifd0_offset = u32(4)
        if ifd0_offset < 8:
            raise _Stop("rejected", "ifd0_offset_invalid")
        ifd0, ifd1_offset, _ifd0_end = read_ifd(ifd0_offset, set())
        # IFD0's thumbnail-related tags are not a supported association.
        del ifd0
        if ifd1_offset == 0:
            return None
        if ifd1_offset < 8:
            raise _Stop("rejected", "ifd1_offset_invalid")
        ifd1, _next_ifd, ifd1_end = read_ifd(ifd1_offset, {ifd0_offset})
        if (ifd1_offset < _ifd0_end and ifd1_end > ifd0_offset):
            raise _Stop("rejected", "ifd_tables_overlap")
        compression = ifd1.get(0x0103)
        offset_value = ifd1.get(0x0201)
        length_value = ifd1.get(0x0202)
        present = sum(value is not None for value in
                      (compression, offset_value, length_value))
        if present == 0:
            return None
        if present != 3:
            raise _Stop("rejected", "thumbnail_tags_incomplete")
        if compression[1] != 6:
            raise _Stop("unsupported", "thumbnail_compression_unsupported")
        tiff_thumbnail_offset = offset_value[1]
        thumbnail_length = length_value[1]
        if thumbnail_length == 0:
            raise _Stop("rejected", "thumbnail_length_invalid")
        thumbnail_end = tiff_thumbnail_offset + thumbnail_length
        if (tiff_thumbnail_offset < 8 or thumbnail_end < tiff_thumbnail_offset
                or thumbnail_end > len(tiff)):
            raise _Stop("rejected", "thumbnail_out_of_app1_bounds")
        if thumbnail_length > limits.max_component_bytes:
            raise _Stop("resource_limited", "component_size_limit")
        # The component must not overlap the TIFF header or the IFD tables.
        if tiff_thumbnail_offset < max(8, _ifd0_end, ifd1_end):
            raise _Stop("rejected", "thumbnail_overlaps_ifd_metadata")
        thumbnail = tiff[tiff_thumbnail_offset:thumbnail_end]
        peak_retained_estimate = max(
            peak_retained_estimate,
            retained_component_bytes + (len(segment) * 2) + len(thumbnail),
        )
        candidate_count += 1
        if not valid_jpeg(thumbnail):
            raise _Stop("rejected", "thumbnail_jpeg_invalid")
        remaining = limits.max_seconds - (monotonic() - started)
        if remaining <= 0:
            raise _Stop("resource_limited", "time_limit")
        bounded_entropy_limits = JPEGEntropyLimits(
            max_input_bytes=min(entropy_limits.max_input_bytes, limits.max_component_bytes),
            max_dimension=entropy_limits.max_dimension,
            max_mcus=entropy_limits.max_mcus,
            max_components=entropy_limits.max_components,
            max_segments=entropy_limits.max_segments,
            max_huffman_symbols=entropy_limits.max_huffman_symbols,
            max_entropy_bits=entropy_limits.max_entropy_bits,
            max_seconds=min(entropy_limits.max_seconds, remaining),
            check_interval_mcus=entropy_limits.check_interval_mcus,
        )
        entropy = validate_baseline_jpeg(
            thumbnail, limits=bounded_entropy_limits, monotonic=monotonic, cancelled=cancelled,
        )
        if entropy.status == "unsupported":
            raise _Stop("unsupported", "thumbnail_entropy_unsupported")
        if entropy.status == "resource_limited":
            raise _Stop("resource_limited", "thumbnail_entropy_resource_limit")
        if entropy.status == "cancelled":
            raise _Stop("cancelled", "cancelled")
        if entropy.status != "valid":
            raise _Stop("rejected", "thumbnail_entropy_invalid")
        return absolute_payload_start + 6 + tiff_thumbnail_offset, thumbnail

    try:
        if read_at(jpeg_offset, 2) != b"\xff\xd8":
            raise _Stop("rejected", "jpeg_signature_invalid")
        position = jpeg_offset + 2
        while position < min(source.size, jpeg_offset + limits.max_parent_bytes):
            check_budget()
            marker_prefix = read_at(position, 1)[0]
            if marker_prefix != 0xFF:
                raise _Stop("rejected", "jpeg_header_marker_invalid")
            marker_start = position
            while marker_prefix == 0xFF:
                position += 1
                marker_prefix = read_at(position, 1)[0]
            marker = marker_prefix
            position += 1
            if marker == 0xDA:
                break
            if marker == 0x01:
                continue
            if marker in (0xD8, 0xD9, 0x00) or 0xD0 <= marker <= 0xD7:
                raise _Stop("rejected", "jpeg_header_marker_invalid")
            length_bytes = read_at(position, 2)
            segment_length = int.from_bytes(length_bytes, "big")
            if segment_length < 2:
                raise _Stop("rejected", "jpeg_segment_length_invalid")
            segment_payload_length = segment_length - 2
            payload_start = position + 2
            segment_end = position + segment_length
            if segment_end > jpeg_offset + limits.max_parent_bytes:
                raise _Stop("resource_limited", "parent_byte_limit")
            if segment_end > source.size:
                raise _Stop("rejected", "jpeg_segment_out_of_bounds")
            if 0xE0 <= marker <= 0xEF:
                app_segment_count += 1
                if app_segment_count > limits.max_app_segments:
                    raise _Stop("resource_limited", "app_segment_limit")
            if marker == 0xE1:
                payload = read_at(payload_start, segment_payload_length)
                if payload.startswith(b"Exif\x00\x00"):
                    component = parse_app1(payload, payload_start)
                    if component is not None:
                        retained_component_bytes += len(component[1])
                        if (retained_component_bytes + len(payload) * 2
                                + len(component[1])
                                > limits.max_retained_bytes):
                            raise _Stop("resource_limited", "retained_memory_limit")
                        components.append(component)
                        retained_component_bytes += len(component[1])
            position = segment_end
            if position <= marker_start:
                raise _Stop("rejected", "jpeg_marker_progress_invalid")
        check_budget()
    except _Stop as error:
        stop = error

    if str(source.identity) != identity and stop is None:
        stop = _Stop("source_changed", "source_identity_changed")
    if stop is not None:
        return _result(stop.status, stop.reason, identity, jpeg_offset, started, monotonic,
                       _unique_bytes(covered), requested, operations, candidate_count,
                       peak_retained_estimate, None)
    if len(components) > 1:
        return _result("ambiguous", "multiple_valid_exif_thumbnails", identity, jpeg_offset,
                       started, monotonic, _unique_bytes(covered), requested, operations,
                       candidate_count, peak_retained_estimate,
                       None)
    if not components:
        return _result("not_found", "exif_thumbnail_not_found", identity, jpeg_offset,
                       started, monotonic, _unique_bytes(covered), requested, operations,
                       candidate_count, limits.max_parent_bytes, None)

    start, data = components[0]
    if len(data) + limits.max_component_bytes > limits.max_retained_bytes:
        return _result("resource_limited", "retained_memory_limit", identity, jpeg_offset,
                       started, monotonic, _unique_bytes(covered), requested, operations,
                       candidate_count, len(data), None)
    return _result("extracted", "referenced_exif_thumbnail", identity, jpeg_offset,
                   started, monotonic, _unique_bytes(covered), requested, operations,
                   candidate_count, peak_retained_estimate, (start, data))


def _unique_bytes(ranges: list[tuple[int, int]]) -> int:
    merged: list[list[int]] = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], end)
        else:
            merged.append([start, end])
    return sum(end - start for start, end in merged)


def _result(status, reason, identity, jpeg_offset, started, monotonic,
            unique_bytes, requested, operations, candidates, retained, component):
    data = component[1] if component else b""
    source_range = (component[0], component[0] + len(data)) if component else None
    digest = hashlib.sha256(data).hexdigest() if data else None
    return EXIFThumbnailResult(
        status=status, reason=reason, source_identity=identity,
        jpeg_offset=jpeg_offset, component_source_range=source_range,
        component_size=len(data), data=data, sha256=digest,
        component_validation="baseline_entropy_valid" if data else "not_validated",
        metadata_association="exif_ifd1_jpeg_interchange" if data else "none",
        historical_integrity="unknown", parent_completeness="unknown",
        components_considered=candidates, requested_source_bytes=requested,
        unique_source_bytes=unique_bytes, read_operations=operations,
        retained_bytes_estimate=len(data), peak_transient_bytes_estimate=retained,
        elapsed_seconds=max(0.0, monotonic() - started),
    )
