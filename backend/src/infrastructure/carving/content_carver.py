"""Bounded, read-only recovery of structurally validated contiguous files."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Callable, Iterable

from modules.deep_scan.entities import CarvedCandidateReference, CarvingCheckpoint
from infrastructure.formats.candidate_readers import candidate_extension, reader_for
from infrastructure.formats.contracts import CandidateReadContext
from infrastructure.formats.candidate_readers.iso_bmff import (
    MAX_STREAMED_ISO_BMFF_BYTES,
    MAX_STREAMED_ISO_BMFF_BOXES,
    MAX_STREAMED_ISO_BMFF_METADATA_BYTES,
    MAX_STREAMED_ISO_BMFF_SECONDS,
    STREAMED_ISO_BMFF_READ_CHUNK_BYTES,
    read_iso_bmff_streaming,
)
from infrastructure.formats.registry import (
    EXTENSIONS_BY_FAMILY,
    FORMAT_SIGNATURES,
    FORMATS_BY_EXTENSION,
    JPEG_SIGNATURE,
    SIGNATURES_BY_EXTENSION,
    SIGNATURE_OFFSETS,
    format_for_family,
)


@dataclass(frozen=True)
class CarvedContent:
    """A structurally validated contiguous file with no inferred original name."""

    offset: int
    extension: str
    data: bytes | None
    strategy: str = "contiguous_carving"
    evidence: dict | None = None
    logical_size_bytes: int | None = None
    sha256_digest: bytes | None = None
    candidate_range_end: int | None = None

    @property
    def size_bytes(self):
        return len(self.data) if self.logical_size_bytes is None else self.logical_size_bytes

    @property
    def content_digest(self):
        if self.sha256_digest is not None:
            return bytes(self.sha256_digest)
        return hashlib.sha256(self.data or b"").digest()


@dataclass(frozen=True)
class ContentCarveResult:
    files: tuple[CarvedContent, ...]
    bytes_scanned: int
    scan_limit_reached: bool
    candidate_bytes_read: int
    candidate_limit_reached: bool
    file_count_limit_reached: bool
    retained_bytes_limit_reached: bool
    format_stats: tuple["FormatCarveStats", ...] = ()
    candidate_read_cap_bytes: int = 0
    candidate_read_cap_bytes_per_format: int = 0
    max_file_bytes: int = 0
    max_decoded_png_bytes: int = 0
    max_scan_bytes: int = 0
    max_total_file_bytes: int = 0
    max_files: int = 0
    checkpoint: CarvingCheckpoint | None = None
    candidate_restore_bytes_read: int = 0
    cumulative_bytes_scanned: int = 0
    png_signature_offsets: tuple[int, ...] = ()
    png_signature_set_truncated: bool = False
    jpeg_signature_offsets: tuple[int, ...] = ()
    jpeg_signature_set_truncated: bool = False
    cancelled: bool = False
    streaming_iso_bmff_candidates: int = 0
    streaming_validation_bytes_read: int = 0
    streaming_digest_bytes_read: int = 0
    streaming_source_bytes_requested: int = 0
    streaming_source_bytes_returned: int = 0
    streaming_source_read_operations: int = 0
    streaming_max_read_request_bytes: int = 0
    streaming_stop_reasons: tuple[tuple[str, int], ...] = ()
    streaming_retained_payload_bytes: int = 0


@dataclass(frozen=True)
class FormatCarveStats:
    extension: str
    candidates_examined: int
    files_found: int
    candidate_bytes_read: int
    candidate_limit_reached: bool = False
    file_size_limit_reached: bool = False
    decoded_data_limit_reached: bool = False


class RawContentCarver:
    """Find bounded contiguous candidates for supported formats in disk ranges.

    The algorithm does not infer filenames or reconstruct fragmented files. Both
    the byte scan and retained output are bounded to keep disk reads and memory
    use predictable. The caller is responsible for choosing ranges, such as
    unallocated clusters reported by NTFS metadata.
    """

    SIGNATURE = JPEG_SIGNATURE
    EXTENSION = ".jpg"
    FORMAT_SIGNATURES = FORMAT_SIGNATURES
    SIGNATURE_OFFSETS = SIGNATURE_OFFSETS
    EXTENSIONS_BY_FAMILY = EXTENSIONS_BY_FAMILY
    SIGNATURES_BY_EXTENSION = MappingProxyType({
        extension: signatures[0][1]
        for extension, signatures in SIGNATURES_BY_EXTENSION.items()
    })
    FAMILY_BY_EXTENSION = MappingProxyType({
        extension: definition.family
        for extension, definition in FORMATS_BY_EXTENSION.items()
    })
    DEFAULT_CHUNK_SIZE = 1024 * 1024
    DEFAULT_MAX_SCAN_BYTES = 1024 * 1024 * 1024
    DEFAULT_MAX_FILE_BYTES = 32 * 1024 * 1024
    DEFAULT_MAX_TOTAL_FILE_BYTES = 128 * 1024 * 1024
    DEFAULT_MAX_CANDIDATE_READ_BYTES = 768 * 1024 * 1024
    DEFAULT_MAX_CANDIDATE_READ_BYTES_PER_FORMAT = 256 * 1024 * 1024
    DEFAULT_MAX_FILES = 256
    DEFAULT_MAX_DECODED_PNG_BYTES = 64 * 1024 * 1024
    MAX_PNG_SIGNATURE_OFFSETS = 256
    MAX_STREAMED_ISO_BMFF_BYTES = MAX_STREAMED_ISO_BMFF_BYTES
    STREAMING_PROFILE_VERSION = "iso-bmff-stream-v1"

    def __init__(
        self,
        disk,
        *,
        chunk_size=DEFAULT_CHUNK_SIZE,
        max_scan_bytes=DEFAULT_MAX_SCAN_BYTES,
        max_file_bytes=DEFAULT_MAX_FILE_BYTES,
        max_total_file_bytes=DEFAULT_MAX_TOTAL_FILE_BYTES,
        max_candidate_read_bytes=DEFAULT_MAX_CANDIDATE_READ_BYTES,
        max_candidate_read_bytes_per_format=DEFAULT_MAX_CANDIDATE_READ_BYTES_PER_FORMAT,
        max_candidate_restore_bytes=None,
        max_decoded_png_bytes=DEFAULT_MAX_DECODED_PNG_BYTES,
        max_files=DEFAULT_MAX_FILES,
        monotonic=time.monotonic,
        max_iso_bmff_seconds=MAX_STREAMED_ISO_BMFF_SECONDS,
    ):
        self.disk = disk
        self.chunk_size = max(512, int(chunk_size))
        self.max_scan_bytes = max(0, int(max_scan_bytes))
        self.max_file_bytes = max(1, int(max_file_bytes))
        self.max_total_file_bytes = max(0, int(max_total_file_bytes))
        self.max_candidate_read_bytes = max(0, int(max_candidate_read_bytes))
        self.max_candidate_read_bytes_per_format = max(
            0, int(max_candidate_read_bytes_per_format),
        )
        self.max_candidate_restore_bytes = (
            None if max_candidate_restore_bytes is None
            else max(0, int(max_candidate_restore_bytes))
        )
        self.max_files = max(0, int(max_files))
        self.max_decoded_png_bytes = max(0, int(max_decoded_png_bytes))
        self.monotonic = monotonic
        self.max_iso_bmff_seconds = max(0.001, float(max_iso_bmff_seconds))

    def scan(
        self,
        ranges: Iterable[tuple[int, int]],
        *,
        progress_callback: Callable[[int, int], None] | None = None,
        resume_checkpoint: CarvingCheckpoint | None = None,
        retained_candidates: Iterable | None = None,
        retained_candidate_data: dict | None = None,
        candidate_restore_ranges: Iterable[tuple[int, int]] | None = None,
        candidate_ranges: Iterable[tuple[int, int]] | None = None,
        require_all_retained_candidates: bool = False,
        checkpoint_callback: Callable[[CarvingCheckpoint | None], None] | None = None,
        ranges_truncated: bool = False,
        collect_png_signatures: bool = False,
        collect_jpeg_signatures: bool = False,
        defer_png_signature_scan: bool = False,
        cancellation_requested: Callable[[], bool] | None = None,
    ) -> ContentCarveResult:
        """Scan half-open physical disk intervals and return validated files.

        Short reads raise ``OSError`` so callers cannot mistake an incomplete
        scan for a complete result. ``scan_limit_reached`` explicitly reports
        when the configured raw-byte budget prevented full range coverage.
        """
        merged_ranges = self._merge_ranges(ranges, int(self.disk.size))
        disk_size = int(self.disk.size)
        merged_candidate_ranges = self._merge_ranges(
            candidate_ranges if candidate_ranges is not None else merged_ranges,
            disk_size,
        )
        candidate_range_fingerprint = (
            self._range_fingerprint(merged_candidate_ranges, disk_size)
            if candidate_ranges is not None else ""
        )
        bytes_per_sector = int(getattr(self.disk, "bytes_per_sector", 512) or 512)
        range_fingerprint = self._range_fingerprint(merged_ranges, disk_size)
        collect_png_signatures = bool(collect_png_signatures)
        collect_jpeg_signatures = bool(collect_jpeg_signatures)
        scan_profile = self._scan_profile(collect_png_signatures, collect_jpeg_signatures)
        if not self._checkpoint_matches(
            resume_checkpoint, merged_ranges, disk_size, bytes_per_sector,
            range_fingerprint, scan_profile, candidate_range_fingerprint,
            merged_candidate_ranges,
        ):
            resume_checkpoint = None

        png_signature_offsets = list(
            resume_checkpoint.png_signature_offsets
            if collect_png_signatures and resume_checkpoint is not None else ()
        )
        png_signature_offsets_seen = set(png_signature_offsets)
        png_signature_set_truncated = bool(
            collect_png_signatures and resume_checkpoint is not None
            and resume_checkpoint.png_signature_set_truncated
        )
        # JPEG search inputs remain session scoped; never persist them in a
        # carving checkpoint. The catalog operation aggregates each page's result.
        jpeg_signature_offsets = []
        jpeg_signature_offsets_seen = set()
        jpeg_signature_set_truncated = False

        def make_checkpoint(*args):
            return self._make_checkpoint(
                *args,
                png_signature_offsets=tuple(sorted(png_signature_offsets)),
                png_signature_set_truncated=png_signature_set_truncated,
                candidate_range_fingerprint=candidate_range_fingerprint,
            )

        if resume_checkpoint is not None:
            range_index, next_offset = self._resume_position(
                merged_ranges, resume_checkpoint.next_offset,
            )
        else:
            range_index = 0
            next_offset = merged_ranges[0][0] if merged_ranges else 0
        remaining_bytes = self._remaining_bytes(merged_ranges, range_index, next_offset)
        scan_target = min(remaining_bytes, self.max_scan_bytes)
        scan_limit_reached = remaining_bytes > self.max_scan_bytes
        if defer_png_signature_scan:
            scan_limit_reached = False
        completed = 0
        cumulative_bytes_scanned = resume_checkpoint.bytes_scanned if resume_checkpoint else 0
        retained_bytes = 0
        candidate_bytes_read = 0
        candidate_restore_bytes_read = 0
        candidate_limit_reached = False
        file_count_limit_reached = False
        retained_bytes_limit_reached = False
        files: list[CarvedContent] = []
        seen_content: set[bytes] = set()
        seen_offsets: set[tuple[str, int]] = set()
        if retained_candidates is not None:
            candidate_references = tuple(retained_candidates)
        elif resume_checkpoint is not None:
            candidate_references = resume_checkpoint.candidates
        else:
            candidate_references = ()
        if candidate_references:
            files, candidate_restore_bytes_read = self._restore_candidates(
                candidate_references,
                self._merge_ranges(candidate_restore_ranges, disk_size)
                if candidate_restore_ranges is not None else merged_ranges,
                retained_candidate_data,
                max_bytes=self.max_candidate_restore_bytes,
            )
            if require_all_retained_candidates and len(files) != len(candidate_references):
                raise OSError(
                    "A committed raw candidate failed source revalidation; "
                    "the previous catalog generation was preserved."
                )
            retained_bytes = sum(len(item.data or b"") for item in files)
            seen_content.update(item.content_digest for item in files)
            seen_offsets.update((item.extension, item.offset) for item in files)
        candidates_by_extension = {extension: 0 for extension, _ in self.FORMAT_SIGNATURES}
        bytes_by_extension = {extension: 0 for extension, _ in self.FORMAT_SIGNATURES}
        candidate_limits_by_extension = {extension: False for extension, _ in self.FORMAT_SIGNATURES}
        file_size_limits_by_extension = {extension: False for extension, _ in self.FORMAT_SIGNATURES}
        decoded_size_limits_by_extension = {extension: False for extension, _ in self.FORMAT_SIGNATURES}

        stop_scan = False
        cancelled = False
        streaming_iso_bmff_candidates = 0
        streaming_validation_bytes_read = 0
        streaming_digest_bytes_read = 0
        streaming_source_bytes_requested = 0
        streaming_source_bytes_returned = 0
        streaming_source_read_operations = 0
        streaming_max_read_request_bytes = 0
        streaming_stop_reasons = {}
        streaming_retained_payload_bytes = 0
        cursor_checkpoint = None
        initial_carry = (
            resume_checkpoint.signature_carry
            if (resume_checkpoint is not None and range_index < len(merged_ranges)
                and merged_ranges[range_index][0] <= resume_checkpoint.next_offset
                < merged_ranges[range_index][1]
                and next_offset == resume_checkpoint.next_offset)
            else b""
        )
        if defer_png_signature_scan and resume_checkpoint is not None:
            cursor_checkpoint = make_checkpoint(
                merged_ranges,
                resume_checkpoint.range_index,
                resume_checkpoint.next_offset,
                b"",
                range_fingerprint,
                scan_profile,
                disk_size,
                bytes_per_sector,
                cumulative_bytes_scanned,
                files,
            )
        scan_range = () if defer_png_signature_scan else range(
            range_index, len(merged_ranges),
        )
        for index in scan_range:
            range_start, range_end = merged_ranges[index]
            signature_skip_until = range_start
            cursor = max(range_start, next_offset) if index == range_index else range_start
            carry = initial_carry if index == range_index else b""
            if cursor >= range_end:
                continue
            while cursor < range_end and completed < self.max_scan_bytes:
                if cancellation_requested is not None and cancellation_requested():
                    cursor_checkpoint = make_checkpoint(
                        merged_ranges, index, cursor, carry, range_fingerprint, scan_profile,
                        disk_size, bytes_per_sector, cumulative_bytes_scanned + completed, files,
                    )
                    cancelled = True
                    stop_scan = True
                    break
                request_size = min(self.chunk_size, range_end - cursor,
                                   self.max_scan_bytes - completed)
                if request_size <= 0:
                    break
                chunk_start = cursor
                data = bytes(self.disk.read_at(cursor, request_size))
                if len(data) != request_size:
                    raise OSError(
                        f"Short content-carving read at {cursor:#x}: "
                        f"received {len(data)} of {request_size} bytes"
                    )

                combined = carry + data
                buffer_start = cursor - len(carry)
                pos = max(0, signature_skip_until - buffer_start)
                stop_offset = None
                while True:
                    if len(files) >= self.max_files:
                        file_count_limit_reached = True
                        stop_offset = buffer_start + pos
                        break
                    if retained_bytes >= self.max_total_file_bytes:
                        retained_bytes_limit_reached = True
                        stop_offset = buffer_start + pos
                        break
                    found = self._find_next_signature(combined, pos)
                    if found is None:
                        break
                    family, pos = found
                    candidate_offset = buffer_start + pos
                    pos += 1
                    if family == ".png" and collect_png_signatures:
                        if candidate_offset not in png_signature_offsets_seen:
                            if len(png_signature_offsets) < self.MAX_PNG_SIGNATURE_OFFSETS:
                                png_signature_offsets_seen.add(candidate_offset)
                                png_signature_offsets.append(candidate_offset)
                            else:
                                png_signature_set_truncated = True
                                stop_offset = candidate_offset
                                break
                    if family == ".jpg" and collect_jpeg_signatures:
                        if candidate_offset not in jpeg_signature_offsets_seen:
                            if len(jpeg_signature_offsets) < self.MAX_PNG_SIGNATURE_OFFSETS:
                                jpeg_signature_offsets_seen.add(candidate_offset)
                                jpeg_signature_offsets.append(candidate_offset)
                            else:
                                jpeg_signature_set_truncated = True
                                stop_offset = candidate_offset
                                break
                    candidate_key = (family, candidate_offset)
                    if candidate_key in seen_offsets:
                        continue
                    seen_offsets.add(candidate_key)
                    format_definition = format_for_family(family)
                    if (format_definition is not None
                            and format_definition.max_candidates is not None
                            and candidates_by_extension[family]
                            >= format_definition.max_candidates):
                        candidate_limits_by_extension[family] = True
                        candidate_limit_reached = True
                        stop_offset = candidate_offset
                        break
                    if candidate_bytes_read >= self.max_candidate_read_bytes:
                        candidate_limit_reached = True
                        stop_offset = candidate_offset
                        break
                    format_remaining = min(
                        self.max_candidate_read_bytes_per_format - bytes_by_extension[family],
                        self.max_candidate_read_bytes - candidate_bytes_read,
                    )
                    if format_remaining <= 0:
                        candidate_limits_by_extension[family] = True
                        continue
                    candidate_range_end = self._candidate_range_end(
                        candidate_offset, merged_candidate_ranges,
                    )
                    if candidate_range_end is None:
                        continue
                    candidates_by_extension[family] += 1
                    # Reuse only the bytes read in this iteration. A saved carry
                    # may come from an earlier pass and must be revalidated.
                    self._candidate_scan_window = (cursor, data)
                    try:
                        candidate, bytes_read, limit_reason = self._read_candidate(
                            family,
                            candidate_offset,
                            candidate_range_end,
                            format_remaining,
                            cancellation_requested=cancellation_requested,
                        )
                    finally:
                        self._candidate_scan_window = None
                    candidate_bytes_read += bytes_read
                    bytes_by_extension[family] += bytes_read
                    file_size_limits_by_extension[family] |= limit_reason == "file_size"
                    decoded_size_limits_by_extension[family] |= limit_reason == "decoded_data"
                    candidate_limits_by_extension[family] |= limit_reason == "candidate_budget"
                    streaming_result = candidate if hasattr(candidate, "sha256") and hasattr(
                        candidate, "digest_bytes_read",
                    ) else None
                    if streaming_result is not None:
                        streaming_iso_bmff_candidates += 1
                        streaming_retained_payload_bytes += len(streaming_result.data or b"")
                        if streaming_result.stop_reason is not None:
                            reason = str(streaming_result.stop_reason)
                            streaming_stop_reasons[reason] = (
                                streaming_stop_reasons.get(reason, 0) + 1
                            )
                        streaming_validation_bytes_read += streaming_result.validation_bytes_read
                        streaming_digest_bytes_read += streaming_result.digest_bytes_read
                        streaming_source_bytes_requested += streaming_result.source_bytes_requested
                        streaming_source_bytes_returned += streaming_result.source_bytes_returned
                        streaming_source_read_operations += streaming_result.source_read_operations
                        streaming_max_read_request_bytes = max(
                            streaming_max_read_request_bytes,
                            streaming_result.max_read_request_bytes,
                        )
                        if streaming_result.stop_reason == "cancelled":
                            cancelled = True
                            stop_offset = candidate_offset
                            cursor_checkpoint = make_checkpoint(
                                merged_ranges, index, candidate_offset, b"", range_fingerprint,
                                scan_profile, disk_size, bytes_per_sector,
                                cumulative_bytes_scanned + completed, files,
                            )
                            stop_scan = True
                            break
                        if streaming_result.stop_reason in {
                            "candidate_budget", "metadata_budget", "time_limit",
                        }:
                            candidate_limits_by_extension[family] = True
                            candidate_limit_reached |= (
                                streaming_result.stop_reason != "candidate_budget"
                                or candidate_bytes_read >= self.max_candidate_read_bytes
                            )
                            stop_offset = candidate_offset
                            cursor_checkpoint = make_checkpoint(
                                merged_ranges, index, candidate_offset, b"", range_fingerprint,
                                scan_profile, disk_size, bytes_per_sector,
                                cumulative_bytes_scanned + completed, files,
                            )
                            stop_scan = True
                            break
                        file_size_limits_by_extension[family] |= (
                            streaming_result.stop_reason == "file_size"
                        )
                        if streaming_result.stop_reason is not None:
                            candidate = None
                    if candidate is not None:
                        digest = (
                            bytes.fromhex(streaming_result.sha256)
                            if streaming_result is not None and streaming_result.sha256
                            else hashlib.sha256(candidate).digest()
                        )
                        if digest in seen_content:
                            continue
                        payload_bytes = len(candidate.data or b"") if streaming_result is not None else len(candidate)
                        if retained_bytes + payload_bytes > self.max_total_file_bytes:
                            retained_bytes_limit_reached = True
                            stop_offset = candidate_offset
                            break
                        if digest not in seen_content:
                            seen_content.add(digest)
                            extension = (
                                streaming_result.extension
                                if streaming_result is not None else candidate_extension(
                                    format_for_family(family).reader_id, family, candidate,
                                )
                            )
                            if extension is None:
                                continue
                            if streaming_result is not None:
                                candidate = CarvedContent(
                                    candidate_offset, extension, streaming_result.data,
                                    logical_size_bytes=streaming_result.size_bytes,
                                    sha256_digest=digest,
                                    candidate_range_end=candidate_range_end,
                                )
                            else:
                                candidate = CarvedContent(
                                    candidate_offset, extension, candidate,
                                    candidate_range_end=candidate_range_end,
                                )
                            files.append(candidate)
                            signature_skip_until = max(
                                signature_skip_until, candidate_offset + candidate.size_bytes,
                            )
                            retained_bytes += payload_bytes
                            pos = max(
                                pos, candidate_offset - buffer_start + candidate.size_bytes,
                            )
                            if len(files) >= self.max_files:
                                file_count_limit_reached = True
                                signature_offset = self.SIGNATURE_OFFSETS.get(family, 0)
                                stop_offset = candidate_offset + signature_offset + len(
                                    dict(self.FORMAT_SIGNATURES)[family]
                                )
                                break
                            if retained_bytes >= self.max_total_file_bytes:
                                retained_bytes_limit_reached = True
                                break
                    if candidate_bytes_read >= self.max_candidate_read_bytes:
                        candidate_limit_reached = True
                        stop_offset = candidate_offset if candidate is None else buffer_start + pos
                        break

                max_signature_span = max(
                    self.SIGNATURE_OFFSETS.get(family, 0) + len(signature)
                    for family, signature in self.FORMAT_SIGNATURES
                )
                carry = combined[-(max_signature_span - 1):]
                cursor += request_size
                if stop_offset is None:
                    completed += request_size
                else:
                    completed += max(0, min(request_size, stop_offset - chunk_start))
                if progress_callback is not None:
                    progress_callback(completed, scan_target)
                if stop_offset is not None:
                    resume_offset = max(range_start, stop_offset)
                    cursor_checkpoint = make_checkpoint(
                        merged_ranges, index, resume_offset, b"", range_fingerprint, scan_profile,
                        disk_size, bytes_per_sector, cumulative_bytes_scanned + completed, files,
                    )
                    stop_scan = True
                    break
                if cursor < range_end and completed < self.max_scan_bytes:
                    cursor_checkpoint = make_checkpoint(
                        merged_ranges, index, cursor, carry, range_fingerprint, scan_profile,
                        disk_size, bytes_per_sector, cumulative_bytes_scanned + completed, files,
                    )
                    if checkpoint_callback is not None:
                        checkpoint_callback(cursor_checkpoint)
                if candidate_limit_reached or retained_bytes_limit_reached:
                    if cursor_checkpoint is None:
                        if cursor < range_end:
                            cursor_checkpoint = make_checkpoint(
                                merged_ranges, index, cursor, carry, range_fingerprint, scan_profile,
                                disk_size, bytes_per_sector,
                                cumulative_bytes_scanned + completed, files,
                            )
                        elif index + 1 < len(merged_ranges):
                            cursor_checkpoint = make_checkpoint(
                                merged_ranges, index + 1, merged_ranges[index + 1][0], b"",
                                range_fingerprint, scan_profile, disk_size, bytes_per_sector,
                                cumulative_bytes_scanned + completed, files,
                            )
                    stop_scan = True
                    break

            if stop_scan:
                break
            if cursor >= range_end:
                next_range_index = index + 1
                if next_range_index < len(merged_ranges):
                    cursor_checkpoint = make_checkpoint(
                        merged_ranges, next_range_index, merged_ranges[next_range_index][0], b"",
                        range_fingerprint, scan_profile, disk_size, bytes_per_sector,
                        cumulative_bytes_scanned + completed, files,
                    )
                else:
                    cursor_checkpoint = None
            if completed >= self.max_scan_bytes:
                if cursor < range_end:
                    cursor_checkpoint = make_checkpoint(
                        merged_ranges, index, cursor, carry, range_fingerprint, scan_profile,
                        disk_size, bytes_per_sector,
                        cumulative_bytes_scanned + completed, files,
                    )
                elif index + 1 < len(merged_ranges):
                    cursor_checkpoint = make_checkpoint(
                        merged_ranges, index + 1, merged_ranges[index + 1][0], b"",
                        range_fingerprint, scan_profile, disk_size, bytes_per_sector,
                        cumulative_bytes_scanned + completed, files,
                    )
                break

        if (cursor_checkpoint is None and range_index < len(merged_ranges)
                and completed == 0 and not stop_scan):
            final_index = min(range_index, len(merged_ranges) - 1)
            final_offset = max(merged_ranges[final_index][0], next_offset)
            cursor_checkpoint = make_checkpoint(
                merged_ranges, final_index, final_offset, initial_carry,
                range_fingerprint, scan_profile, disk_size, bytes_per_sector,
                cumulative_bytes_scanned, files,
            )

        if cursor_checkpoint is None and ranges_truncated and merged_ranges:
            cursor_checkpoint = make_checkpoint(
                merged_ranges, len(merged_ranges), merged_ranges[-1][1], b"",
                range_fingerprint, scan_profile, disk_size, bytes_per_sector,
                cumulative_bytes_scanned + completed, files,
            )

        if (cursor_checkpoint is None and (collect_png_signatures or collect_jpeg_signatures)
                and (png_signature_offsets or jpeg_signature_offsets) and merged_ranges):
            # Keep bounded signature offsets on the completed raw cursor for
            # the selected format-specific strategies and resumable scans.
            cursor_checkpoint = make_checkpoint(
                merged_ranges, len(merged_ranges), merged_ranges[-1][1], b"",
                range_fingerprint, scan_profile, disk_size, bytes_per_sector,
                cumulative_bytes_scanned + completed, files,
            )

        if checkpoint_callback is not None:
            checkpoint_callback(cursor_checkpoint)

        return ContentCarveResult(
            tuple(files), completed, scan_limit_reached, candidate_bytes_read, candidate_limit_reached,
            file_count_limit_reached, retained_bytes_limit_reached,
            tuple(FormatCarveStats(
                family,
                candidates_by_extension[family],
                sum(item.extension in self.EXTENSIONS_BY_FAMILY[family] for item in files),
                bytes_by_extension[family],
                candidate_limits_by_extension[family],
                file_size_limits_by_extension[family],
                decoded_size_limits_by_extension[family],
            ) for family in dict.fromkeys(family for family, _ in self.FORMAT_SIGNATURES)),
            self.max_candidate_read_bytes,
            self.max_candidate_read_bytes_per_format,
            self.max_file_bytes,
            self.max_decoded_png_bytes,
            self.max_scan_bytes,
            self.max_total_file_bytes,
            self.max_files,
            cursor_checkpoint,
            candidate_restore_bytes_read,
            cumulative_bytes_scanned + completed,
            tuple(sorted(png_signature_offsets)),
            png_signature_set_truncated,
            tuple(sorted(jpeg_signature_offsets)),
            jpeg_signature_set_truncated,
            cancelled,
            streaming_iso_bmff_candidates,
            streaming_validation_bytes_read,
            streaming_digest_bytes_read,
            streaming_source_bytes_requested,
            streaming_source_bytes_returned,
            streaming_source_read_operations,
            streaming_max_read_request_bytes,
            tuple(sorted(streaming_stop_reasons.items())),
            streaming_retained_payload_bytes,
        )

    def _restore_candidates(self, references, ranges, retained_candidate_data=None,
                            *, max_bytes=None):
        restored = []
        bytes_read_total = 0
        for reference in references:
            range_end = next((end for start, end in ranges
                              if start <= reference.offset < end), None)
            if range_end is None or reference.extension not in self.SIGNATURES_BY_EXTENSION:
                continue
            if reference.range_end is not None:
                range_end = min(range_end, reference.range_end)
            remaining_budget = None
            if max_bytes is not None:
                remaining_budget = int(max_bytes) - bytes_read_total
                if remaining_budget <= 0:
                    raise OSError(
                        "Candidate restoration read budget exhausted; "
                        "the previous catalog generation was preserved."
                    )
            original_max_file_bytes = self.max_file_bytes
            self.max_file_bytes = max(self.max_file_bytes, reference.size_bytes + self.chunk_size)
            try:
                candidate, bytes_read, _ = self._read_candidate(
                    reference.extension,
                    reference.offset,
                    range_end,
                    min(
                        max(reference.size_bytes + self.chunk_size,
                            self.max_candidate_read_bytes),
                        remaining_budget,
                    ) if remaining_budget is not None else max(
                        reference.size_bytes + self.chunk_size,
                        self.max_candidate_read_bytes,
                    ),
                    candidate_end=range_end,
                )
            finally:
                self.max_file_bytes = original_max_file_bytes
            bytes_read_total += bytes_read
            if (max_bytes is not None and bytes_read_total >= int(max_bytes)
                    and candidate is None):
                raise OSError(
                    "Candidate restoration read budget exhausted; "
                    "the previous catalog generation was preserved."
                )
            candidate_digest = (
                candidate.sha256 if hasattr(candidate, "sha256")
                else hashlib.sha256(candidate).hexdigest() if candidate is not None else None
            )
            candidate_size = (
                candidate.size_bytes if hasattr(candidate, "size_bytes")
                else len(candidate) if candidate is not None else None
            )
            if (candidate is not None and candidate_size == reference.size_bytes
                    and candidate_digest == reference.sha256):
                retained_data = (retained_candidate_data or {}).get(
                    (reference.offset, reference.sha256),
                )
                if (retained_data is not None and len(retained_data) == reference.size_bytes
                        and hashlib.sha256(retained_data).hexdigest() == reference.sha256):
                    candidate = retained_data
                if hasattr(candidate, "sha256"):
                    restored.append(CarvedContent(
                        reference.offset, candidate.extension, candidate.data,
                        logical_size_bytes=candidate.size_bytes,
                        sha256_digest=bytes.fromhex(candidate.sha256),
                        candidate_range_end=range_end,
                    ))
                else:
                    restored.append(CarvedContent(
                        reference.offset, reference.extension, candidate,
                        candidate_range_end=range_end,
                    ))
        return restored, bytes_read_total

    @classmethod
    def _range_fingerprint(cls, ranges, disk_size):
        payload = json.dumps(
            {"diskSize": disk_size, "ranges": ranges}, separators=(",", ":"),
        ).encode("ascii")
        return hashlib.sha256(payload).hexdigest()

    @staticmethod
    def _processed_ranges(ranges, range_index, next_offset):
        """Return only normalized intervals whose scan positions are consumed."""
        processed = list(ranges[:min(range_index, len(ranges))])
        if range_index < len(ranges):
            start, end = ranges[range_index]
            clipped_end = min(end, max(start, next_offset))
            if clipped_end > start:
                processed.append((start, clipped_end))
        return tuple(processed)

    @staticmethod
    def _prefix_ranges_through_offset(ranges, next_offset):
        """Clip a normalized range set to the physical scan cursor."""
        prefix = []
        for start, end in ranges:
            if start >= next_offset:
                break
            clipped_end = min(end, next_offset)
            if clipped_end > start:
                prefix.append((start, clipped_end))
            if end >= next_offset:
                break
        return tuple(prefix)

    @staticmethod
    def _resume_position(ranges, next_offset):
        """Map a saved physical cursor into a possibly expanded range set."""
        for index, (start, end) in enumerate(ranges):
            if start <= next_offset < end:
                return index, next_offset
            if start >= next_offset:
                return index, start
        return len(ranges), 0

    @classmethod
    def _scan_profile(cls, collect_png_signatures=False, collect_jpeg_signatures=False):
        payload = json.dumps(
            [(family, signature.hex(), cls.SIGNATURE_OFFSETS.get(family, 0),
              format_for_family(family).max_candidates)
             for family, signature in cls.FORMAT_SIGNATURES],
            separators=(",", ":"),
        ).encode("ascii")
        stream_limits = ":".join(str(value) for value in (
            MAX_STREAMED_ISO_BMFF_BYTES,
            MAX_STREAMED_ISO_BMFF_METADATA_BYTES,
            MAX_STREAMED_ISO_BMFF_BOXES,
            MAX_STREAMED_ISO_BMFF_SECONDS,
            STREAMED_ISO_BMFF_READ_CHUNK_BYTES,
        )).encode("ascii")
        profile = (
            b"raw-carver-structure-v3:" + cls.STREAMING_PROFILE_VERSION.encode("ascii")
            + b":" + stream_limits + b":" + payload
        )
        if collect_png_signatures:
            profile += b":png-signatures-v2-paged"
        if collect_jpeg_signatures:
            profile += b":jpeg-signatures-v1-paged"
        return hashlib.sha256(profile).hexdigest()

    @staticmethod
    def _remaining_bytes(ranges, range_index, next_offset):
        if range_index >= len(ranges):
            return 0
        first_start, first_end = ranges[range_index]
        total = max(0, first_end - max(first_start, next_offset))
        return total + sum(end - start for start, end in ranges[range_index + 1:])

    @classmethod
    def _checkpoint_matches(cls, checkpoint, ranges, disk_size, bytes_per_sector,
                            range_fingerprint, scan_profile,
                            candidate_range_fingerprint=None, candidate_ranges=None):
        if checkpoint is None:
            return False
        if (not isinstance(checkpoint, CarvingCheckpoint)
                or checkpoint.scan_profile != scan_profile
                or checkpoint.disk_size != disk_size
                or checkpoint.bytes_per_sector != bytes_per_sector
                or checkpoint.next_offset > disk_size
                or (candidate_range_fingerprint is not None
                    and checkpoint.candidate_range_fingerprint != candidate_range_fingerprint)):
            return False
        if checkpoint.processed_range_fingerprint:
            prefix = cls._prefix_ranges_through_offset(ranges, checkpoint.next_offset)
            if cls._range_fingerprint(prefix, disk_size) != checkpoint.processed_range_fingerprint:
                return False
        else:
            if (checkpoint.range_fingerprint != range_fingerprint
                    or checkpoint.range_index > len(ranges)):
                return False
            if checkpoint.range_index < len(ranges):
                start, end = ranges[checkpoint.range_index]
                if not start <= checkpoint.next_offset <= end:
                    return False
            elif checkpoint.next_offset != 0:
                return False
        eligible_candidate_ranges = candidate_ranges if candidate_ranges is not None else ranges
        return all(
            item.extension in cls.SIGNATURES_BY_EXTENSION
            and item.offset + item.size_bytes <= disk_size
            and item.size_bytes <= (
                cls.MAX_STREAMED_ISO_BMFF_BYTES
                if item.extension.casefold() in {".mp4", ".mov"}
                else cls.DEFAULT_MAX_FILE_BYTES
            )
            and (item.range_end is None or (
                item.offset + item.size_bytes <= item.range_end <= disk_size
            ))
            and (item.size_bytes <= cls.DEFAULT_MAX_FILE_BYTES or item.range_end is not None)
            and any(start <= item.offset and item.offset + item.size_bytes <= end
                    for start, end in eligible_candidate_ranges)
            for item in checkpoint.candidates
        ) and len(checkpoint.png_signature_offsets) <= cls.MAX_PNG_SIGNATURE_OFFSETS and all(
            any(start <= offset < end for start, end in ranges)
            for offset in checkpoint.png_signature_offsets
        )

    @classmethod
    def _make_checkpoint(cls, ranges, range_index, next_offset, carry, range_fingerprint,
                         scan_profile, disk_size, bytes_per_sector, bytes_scanned, files,
                         *, png_signature_offsets=(), png_signature_set_truncated=False,
                         candidate_range_fingerprint=""):
        references = tuple(CarvedCandidateReference(
            offset=item.offset,
            extension=item.extension,
            size_bytes=item.size_bytes,
            sha256=item.content_digest.hex(),
            range_end=item.candidate_range_end,
        ) for item in files)
        return CarvingCheckpoint(
            range_fingerprint=range_fingerprint,
            range_index=range_index,
            next_offset=next_offset,
            disk_size=disk_size,
            bytes_per_sector=bytes_per_sector,
            scan_profile=scan_profile,
            candidates=references,
            bytes_scanned=bytes_scanned,
            signature_carry=carry,
            processed_range_fingerprint=cls._range_fingerprint(
                cls._processed_ranges(ranges, range_index, next_offset), disk_size,
            ),
            png_signature_offsets=tuple(png_signature_offsets),
            png_signature_set_truncated=bool(png_signature_set_truncated),
            candidate_range_fingerprint=candidate_range_fingerprint,
        )

    @classmethod
    def _find_next_signature(cls, data, start):
        candidates = []
        for family, signature in cls.FORMAT_SIGNATURES:
            signature_offset = cls.SIGNATURE_OFFSETS.get(family, 0)
            position = data.find(signature, start + signature_offset)
            if position >= signature_offset:
                candidate_position = position - signature_offset
                if candidate_position >= start:
                    candidates.append((candidate_position, family))
        if not candidates:
            return None
        position, family = min(candidates)
        return family, position

    def _read_candidate(self, extension, offset, range_end, byte_budget, *,
                        cancellation_requested=None, candidate_end=None):
        family = self.FAMILY_BY_EXTENSION.get(extension, extension)
        definition = format_for_family(family)
        if definition is None:
            definition = FORMATS_BY_EXTENSION.get(extension)
        if definition is None:
            return None, 0, None
        reader = reader_for(definition.reader_id)
        if reader is None:
            return None, 0, None
        context = CandidateReadContext(
            read_at=self._read_candidate_source,
            read_bounded=self._read_candidate_bytes,
            chunk_size=self.chunk_size,
            max_file_bytes=self.max_file_bytes,
            max_decoded_png_bytes=self.max_decoded_png_bytes,
            monotonic=self.monotonic,
        )
        if definition.reader_id == "iso_bmff":
            max_candidate_bytes = self.MAX_STREAMED_ISO_BMFF_BYTES
            if self.max_file_bytes != self.DEFAULT_MAX_FILE_BYTES:
                max_candidate_bytes = min(max_candidate_bytes, self.max_file_bytes)
            io_metrics = {"requested": 0, "returned": 0, "operations": 0, "max_request": 0}
            self._active_iso_bmff_io_metrics = io_metrics
            try:
                result = read_iso_bmff_streaming(
                    context, offset, range_end, byte_budget,
                    candidate_end=candidate_end,
                    cancellation_requested=cancellation_requested,
                    max_candidate_bytes=max_candidate_bytes,
                    max_seconds=self.max_iso_bmff_seconds,
                )
            finally:
                self._active_iso_bmff_io_metrics = None
            result = replace(
                result,
                source_bytes_requested=io_metrics["requested"],
                source_bytes_returned=io_metrics["returned"],
                source_read_operations=io_metrics["operations"],
                max_read_request_bytes=io_metrics["max_request"],
            )
            return result, result.bytes_read, result.stop_reason
        if definition.reader_id == "structured_additional":
            return reader(context, offset, range_end, byte_budget, definition.family)
        return reader(context, offset, range_end, byte_budget)

    @staticmethod
    def _candidate_range_end(offset, ranges):
        for start, end in ranges:
            if start <= offset < end:
                return end
            if start > offset:
                break
        return None

    def _read_candidate_bytes(self, offset, size, range_end, byte_budget):
        if (size < 0 or offset + size > range_end or size > byte_budget
                or offset + size > int(self.disk.size)):
            return None
        data = bytes(self._read_candidate_source(offset, size))
        if len(data) != size:
            raise OSError(
                f"Short candidate read at {offset:#x}: received {len(data)} of {size} bytes"
            )
        return data

    def _read_candidate_source(self, offset, size):
        """Reuse bytes already read by signature discovery for this candidate."""
        def read_source(read_offset, read_size):
            metrics = getattr(self, "_active_iso_bmff_io_metrics", None)
            if metrics is not None:
                metrics["requested"] += int(read_size)
                metrics["operations"] += 1
                metrics["max_request"] = max(metrics["max_request"], int(read_size))
            result = self.disk.read_at(read_offset, read_size)
            if metrics is not None:
                metrics["returned"] += len(result)
            return result

        window = getattr(self, "_candidate_scan_window", None)
        if window is None or size <= 0:
            return read_source(offset, size)

        window_start, window_data = window
        window_end = window_start + len(window_data)
        read_end = offset + size
        overlap_start = max(offset, window_start)
        overlap_end = min(read_end, window_end)
        if overlap_start >= overlap_end:
            return read_source(offset, size)

        parts = []
        if offset < overlap_start:
            parts.append(read_source(offset, overlap_start - offset))
        parts.append(window_data[overlap_start - window_start:overlap_end - window_start])
        if overlap_end < read_end:
            parts.append(read_source(overlap_end, read_end - overlap_end))
        return b"".join(parts)

    @staticmethod
    def _merge_ranges(ranges, disk_size):
        normalized = []
        for item in ranges:
            if len(item) != 2:
                raise ValueError("Each carving range must be a (start, end) pair")
            start, end = int(item[0]), int(item[1])
            if start < 0 or end < start or end > disk_size:
                raise ValueError("Carving range is outside the physical disk")
            if end > start:
                normalized.append((start, end))
        merged = []
        for start, end in sorted(normalized):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        return tuple(merged)
