"""Deterministic tests for EXIF JPEG components and entropy-prefix evidence."""

from __future__ import annotations

from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import os
import struct
import sys
import time
import unittest

from PIL import Image

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from infrastructure.carving.content_carver import RawContentCarver
from infrastructure.formats.jpeg.exif_thumbnail import (
    EXIFThumbnailResult,
    ExifThumbnailLimits,
    extract_exif_jpeg_thumbnail,
)
from infrastructure.formats.jpeg.entropy import JPEGEntropyLimits
from infrastructure.formats.jpeg.partial_entropy import (
    PartialEntropyLimits,
    inspect_baseline_entropy_prefix,
)


def jpeg_bytes(size: tuple[int, int], seed: int, *, progressive=False) -> bytes:
    width, height = size
    pixels = bytes((index * 29 + seed * 43) & 0xFF for index in range(width * height * 3))
    image = Image.frombytes("RGB", size, pixels)
    result = BytesIO()
    image.save(result, "JPEG", quality=84, progressive=progressive,
               optimize=False, subsampling=0)
    return result.getvalue()


def _entry(endian: str, tag: int, field_type: int, value: int) -> bytes:
    value_bytes = (struct.pack(endian + "H", value) + b"\x00\x00"
                   if field_type == 3 else struct.pack(endian + "I", value))
    return struct.pack(endian + "HHI", tag, field_type, 1) + value_bytes


def exif_app1(thumbnail: bytes, *, endian="<") -> bytes:
    byte_order = b"II" if endian == "<" else b"MM"
    ifd0_offset = 8
    ifd1_offset = ifd0_offset + 6
    entries = (
        _entry(endian, 0x0103, 3, 6),
        _entry(endian, 0x0201, 4, ifd1_offset + 2 + 36 + 4),
        _entry(endian, 0x0202, 4, len(thumbnail)),
    )
    tiff = bytearray(byte_order + struct.pack(endian + "HI", 42, ifd0_offset))
    tiff += struct.pack(endian + "H", 0) + struct.pack(endian + "I", ifd1_offset)
    tiff += struct.pack(endian + "H", len(entries)) + b"".join(entries)
    tiff += struct.pack(endian + "I", 0) + thumbnail
    payload = b"Exif\x00\x00" + bytes(tiff)
    return b"\xff\xe1" + struct.pack(">H", len(payload) + 2) + payload


def parent_with_thumbnail(thumbnail: bytes, *, endian="<", progressive=False,
                          damage=None) -> tuple[bytes, bytes, int]:
    main = jpeg_bytes((160, 112), 4, progressive=progressive)
    app1 = exif_app1(thumbnail, endian=endian)
    complete = main[:2] + app1 + main[2:]
    tiff_start = 2 + 4 + 6
    tiff = complete[tiff_start:]
    ifd1_offset = int.from_bytes(tiff[10:14], "little" if endian == "<" else "big")
    thumbnail_offset = int.from_bytes(
        tiff[ifd1_offset + 2 + 12 + 8:ifd1_offset + 2 + 12 + 12],
        "little" if endian == "<" else "big",
    )
    component_start = tiff_start + thumbnail_offset
    if damage is None:
        return complete, complete, component_start
    sos = complete.index(b"\xff\xda", 2 + len(app1))
    entropy_start = sos + 2 + int.from_bytes(complete[sos + 2:sos + 4], "big")
    if damage == "truncate":
        cut = entropy_start + max(1, (len(complete) - entropy_start) // 3)
        return complete, complete[:cut], component_start
    if damage == "overwrite":
        altered = bytearray(complete)
        altered[entropy_start:entropy_start + 32] = bytes(32)
        return complete, bytes(altered), component_start
    raise ValueError(damage)


class MemorySource:
    def __init__(self, data: bytes, *, identity="fixture-1", fail=False,
                 change_after_read=False):
        self.data = data
        self.size = len(data)
        self._identity = identity
        self.fail = fail
        self.change_after_read = change_after_read
        self.reads: list[tuple[int, int]] = []

    @property
    def identity(self):
        if self.change_after_read and self.reads:
            return self._identity + "-changed"
        return self._identity

    def read_at(self, offset, size):
        if self.fail:
            raise OSError("fixture read failure")
        self.reads.append((offset, size))
        return self.data[offset:offset + size]


class _CarverReader:
    def __init__(self, data: bytes):
        self.data = data
        self.size = len(data)

    def read_at(self, offset, size):
        return self.data[offset:offset + size]


def _tiff_and_thumbnail_offsets(parent: bytes) -> tuple[int, int, int]:
    app1 = parent.index(b"Exif\x00\x00") - 4
    tiff_start = app1 + 10
    endian = "little" if parent[tiff_start:tiff_start + 2] == b"II" else "big"
    ifd1 = int.from_bytes(parent[tiff_start + 10:tiff_start + 14], endian)
    thumbnail_offset = int.from_bytes(
        parent[tiff_start + ifd1 + 2 + 12 + 8:tiff_start + ifd1 + 2 + 12 + 12],
        endian,
    )
    return app1, tiff_start, thumbnail_offset


def _app1_end(parent: bytes) -> int:
    app1 = parent.index(b"\xff\xe1")
    return app1 + 2 + int.from_bytes(parent[app1 + 2:app1 + 4], "big")


def _malform(parent: bytes, kind: str) -> bytes:
    data = bytearray(parent)
    app1, tiff_start, thumb_offset = _tiff_and_thumbnail_offsets(parent)
    ifd1 = int.from_bytes(
        parent[tiff_start + 10:tiff_start + 14],
        "little" if parent[tiff_start:tiff_start + 2] == b"II" else "big",
    )
    endian = "little" if parent[tiff_start:tiff_start + 2] == b"II" else "big"
    if kind == "ifd_cycle":
        data[tiff_start + 10:tiff_start + 14] = (8).to_bytes(4, endian)
    elif kind == "bad_offset":
        field = tiff_start + ifd1 + 2 + 12 + 8
        data[field:field + 4] = (0x7FFFFFFF).to_bytes(4, endian)
    elif kind == "bad_length":
        field = tiff_start + ifd1 + 2 + 24 + 8
        data[field:field + 4] = (0x7FFFFFFF).to_bytes(4, endian)
    elif kind == "outside_app1":
        field = tiff_start + ifd1 + 2 + 12 + 8
        data[field:field + 4] = (len(data) + 100).to_bytes(4, endian)
    elif kind == "truncated_app1":
        data[app1 + 2:app1 + 4] = (0xFFFF).to_bytes(2, "big")
    elif kind == "bad_compression":
        field = tiff_start + ifd1 + 2 + 8
        data[field:field + 2] = (1).to_bytes(2, endian)
    elif kind == "corrupt_thumbnail":
        data[tiff_start + thumb_offset + 2:tiff_start + thumb_offset + 4] = b"\x00\x00"
    else:
        raise ValueError(kind)
    return bytes(data)


class JPEGOrphanPartialRecoveryTests(unittest.TestCase):
    def test_complete_truncated_overwritten_and_endian_exif_thumbnails_are_exact(self):
        cases = (
            ("complete-little", jpeg_bytes((29, 21), 13), "<", False, None),
            ("truncated-big", jpeg_bytes((35, 23), 31), ">", False, "truncate"),
            ("overwrite-little", jpeg_bytes((37, 25), 59), "<", True, "overwrite"),
            ("progressive-parent", jpeg_bytes((41, 27), 67), ">", True, "truncate"),
        )
        exact_count = 0
        for name, expected, endian, progressive, damage in cases:
            with self.subTest(case=name):
                with Image.open(BytesIO(expected)) as image:
                    image.load()
                original_parent, observed_parent, expected_offset = parent_with_thumbnail(
                    expected, endian=endian, progressive=progressive, damage=damage,
                )
                if damage is None:
                    with Image.open(BytesIO(original_parent)) as image:
                        image.load()
                source_prefix = bytes(37) if name == "truncated-big" else b""
                source = MemorySource(source_prefix + observed_parent)
                started_cpu = time.process_time()
                source_offset = len(source_prefix)
                result = extract_exif_jpeg_thumbnail(source, source_offset)
                cpu_seconds = time.process_time() - started_cpu
                self.assertIsInstance(result, EXIFThumbnailResult)
                self.assertEqual("extracted", result.status)
                self.assertEqual((source_offset + expected_offset,
                                  source_offset + expected_offset + len(expected)),
                                 result.component_source_range)
                with Image.open(BytesIO(result.data)) as image:
                    image.load()
                # Oracle bytes/hash are evaluated only after the helper returns.
                self.assertEqual(expected, result.data)
                self.assertEqual(sha256(expected).hexdigest(), result.sha256)
                self.assertEqual("unknown", result.historical_integrity)
                self.assertEqual("unknown", result.parent_completeness)
                self.assertEqual("exif_ifd1_jpeg_interchange", result.metadata_association)
                self.assertLessEqual(result.requested_source_bytes, 1024 * 1024)
                self.assertEqual(result.unique_source_bytes, result.requested_source_bytes)
                self.assertLessEqual(result.read_operations, 128)
                self.assertLessEqual(result.peak_transient_bytes_estimate, 16 * 1024 * 1024)
                self.assertLessEqual(result.elapsed_seconds, 2.0)
                self.assertGreaterEqual(cpu_seconds, 0)
                exact_count += 1
        self.assertGreaterEqual(exact_count, 2)

    def test_carver_already_finds_exact_nested_thumbnail(self):
        expected = jpeg_bytes((32, 24), 101)
        _complete, damaged, _offset = parent_with_thumbnail(expected, damage="truncate")
        extracted = extract_exif_jpeg_thumbnail(MemorySource(damaged), 0)
        carved = RawContentCarver(
            _CarverReader(damaged), max_file_bytes=len(damaged),
        ).scan(((0, len(damaged)),))
        jpeg_candidates = [item.data for item in carved.files if item.extension == ".jpg"]
        self.assertIn(expected, jpeg_candidates)
        self.assertEqual("extracted", extracted.status)
        # No additional original bytes are attributed to EXIF extraction here.
        self.assertEqual(0, len(extracted.data) - len(expected))

    def test_exif_reference_recovers_thumbnail_hidden_by_a_contiguous_parent_candidate(self):
        expected = jpeg_bytes((37, 25), 59)
        _original, damaged, _offset = parent_with_thumbnail(
            expected, endian=">", damage="overwrite",
        )
        result = extract_exif_jpeg_thumbnail(MemorySource(damaged), 0)
        carved = RawContentCarver(
            _CarverReader(damaged), max_file_bytes=len(damaged),
        ).scan(((0, len(damaged)),))
        self.assertEqual("extracted", result.status)
        self.assertEqual(expected, result.data)
        self.assertFalse(any(item.data == expected for item in carved.files))
        self.assertGreater(result.component_size, 0)
        # Component provenance is additional; parent-image integrity remains unknown.
        self.assertEqual("unknown", result.historical_integrity)

    def test_valid_metadata_reference_cannot_prove_historical_parentage(self):
        stale_component = jpeg_bytes((27, 20), 111)
        evaluator_original_thumbnail = jpeg_bytes((27, 20), 112)
        parent, _damaged, _offset = parent_with_thumbnail(stale_component)
        result = extract_exif_jpeg_thumbnail(MemorySource(parent), 0)
        self.assertEqual("extracted", result.status)
        self.assertEqual(stale_component, result.data)
        # A valid reference is association evidence only; it cannot distinguish
        # a stale/foreign component from a thumbnail historically belonging here.
        self.assertNotEqual(evaluator_original_thumbnail, result.data)
        self.assertEqual("unknown", result.historical_integrity)

    def test_missing_unreferenced_ambiguous_and_malformed_metadata_fail_closed(self):
        original = jpeg_bytes((160, 112), 4)
        no_exif_source = MemorySource(original)
        self.assertEqual("not_found", extract_exif_jpeg_thumbnail(no_exif_source, 0).status)

        thumb_a = jpeg_bytes((24, 18), 3)
        thumb_b = jpeg_bytes((26, 19), 5)
        parent_a, _damaged, _offset = parent_with_thumbnail(thumb_a)
        parent_b, _damaged, _offset = parent_with_thumbnail(thumb_b)
        app_a = parent_a[2:_app1_end(parent_a)]
        app_b = parent_b[2:_app1_end(parent_b)]
        ambiguous_source = MemorySource(b"\xff\xd8" + app_a + app_b + b"\xff\xda\x00\x02")
        self.assertEqual("ambiguous", extract_exif_jpeg_thumbnail(ambiguous_source, 0).status)

        unreferenced_app2 = b"\xff\xe2" + (len(thumb_a) + 2).to_bytes(2, "big") + thumb_a
        unreferenced = b"\xff\xd8" + unreferenced_app2 + original[2:]
        self.assertEqual("not_found", extract_exif_jpeg_thumbnail(
            MemorySource(unreferenced), 0,
        ).status)

        cases = {
            "bad_offset": "rejected",
            "bad_length": "rejected",
            "outside_app1": "rejected",
            "truncated_app1": "rejected",
            "ifd_cycle": "rejected",
            "bad_compression": "unsupported",
            "corrupt_thumbnail": "rejected",
        }
        for kind, expected_status in cases.items():
            with self.subTest(kind=kind):
                damaged = _malform(parent_a, kind)
                result = extract_exif_jpeg_thumbnail(MemorySource(damaged), 0)
                self.assertEqual(expected_status, result.status)
                self.assertFalse(result.data)

    def test_resource_limits_cancellation_read_errors_and_source_identity(self):
        thumbnail = jpeg_bytes((24, 18), 89)
        parent, _damaged, _offset = parent_with_thumbnail(thumbnail)
        limited = extract_exif_jpeg_thumbnail(
            MemorySource(parent), 0,
            limits=replace(ExifThumbnailLimits(), max_parent_bytes=64, max_source_bytes=64),
        )
        self.assertEqual("resource_limited", limited.status)
        self.assertEqual("parent_byte_limit", limited.reason)

        metadata_limited = extract_exif_jpeg_thumbnail(
            MemorySource(parent), 0,
            limits=replace(ExifThumbnailLimits(), max_metadata_entries=1),
        )
        self.assertEqual("resource_limited", metadata_limited.status)
        self.assertEqual("metadata_entry_limit", metadata_limited.reason)

        retained_limited = extract_exif_jpeg_thumbnail(
            MemorySource(parent), 0,
            limits=replace(ExifThumbnailLimits(), max_retained_bytes=128),
        )
        self.assertEqual("resource_limited", retained_limited.status)
        self.assertEqual("retained_memory_limit", retained_limited.reason)

        too_many_app = b"\xff\xd8" + (b"\xff\xe0\x00\x02" * 25) + parent[2:]
        app_limited = extract_exif_jpeg_thumbnail(MemorySource(too_many_app), 0)
        self.assertEqual("resource_limited", app_limited.status)
        self.assertEqual("app_segment_limit", app_limited.reason)

        operations_limited = extract_exif_jpeg_thumbnail(
            MemorySource(parent), 0,
            limits=replace(ExifThumbnailLimits(), max_read_operations=1),
        )
        self.assertEqual("resource_limited", operations_limited.status)
        self.assertEqual("read_operation_limit", operations_limited.reason)

        cancelled = extract_exif_jpeg_thumbnail(
            MemorySource(parent), 0, cancelled=lambda: True,
        )
        self.assertEqual("cancelled", cancelled.status)

        changed = extract_exif_jpeg_thumbnail(
            MemorySource(parent, change_after_read=True), 0,
        )
        self.assertEqual("source_changed", changed.status)

        read_error = extract_exif_jpeg_thumbnail(MemorySource(parent, fail=True), 0)
        self.assertEqual("error", read_error.status)

        class Clock:
            value = 0.0

            def __call__(self):
                self.value += 0.02
                return self.value

        timed = extract_exif_jpeg_thumbnail(
            MemorySource(parent), 0,
            limits=replace(ExifThumbnailLimits(), max_seconds=0.01), monotonic=Clock(),
        )
        self.assertEqual("resource_limited", timed.status)
        self.assertEqual("time_limit", timed.reason)

    def test_partial_baseline_prefix_is_preserved_as_evidence_not_as_an_image(self):
        original = jpeg_bytes((180, 120), 7)
        with Image.open(BytesIO(original)) as image:
            image.load()
        sos = original.index(b"\xff\xda")
        entropy_start = sos + 2 + int.from_bytes(original[sos + 2:sos + 4], "big")
        cut = entropy_start + (len(original) - entropy_start) // 3
        observed = original[:cut]
        # The eligible source range includes foreign bytes after the fixture cut;
        # the exact cut exists only in this test evaluator.
        foreign_tail = bytes(256)
        eligible = observed + foreign_tail
        result = inspect_baseline_entropy_prefix(
            MemorySource(eligible), (0, len(eligible)),
        )
        self.assertEqual("partial_evidence", result.status)
        self.assertEqual("truncated_entropy_data", result.reason)
        self.assertGreater(result.validated_mcus, 0)
        self.assertLess(result.validated_mcus, result.expected_mcus)
        self.assertEqual((0, len(eligible)), result.source_range)
        # The oracle checks exact observed source bytes after analysis only.
        self.assertEqual(sha256(eligible).digest(), sha256(result.observed_bytes).digest())
        self.assertEqual(sha256(observed).digest(),
                         sha256(result.observed_bytes[:cut]).digest())
        self.assertFalse(result.rendered_image)
        self.assertEqual("unknown", result.attribution)
        self.assertEqual("unknown", result.historical_integrity)
        carved = RawContentCarver(
            _CarverReader(eligible), max_file_bytes=len(eligible),
        ).scan(((0, len(eligible)),))
        self.assertEqual((), carved.files)
        self.assertEqual(len(eligible), result.unique_source_bytes)
        self.assertEqual(1, result.read_operations)

    def test_partial_controls_do_not_upgrade_complete_progressive_or_false_data(self):
        baseline = jpeg_bytes((180, 120), 8)
        complete = inspect_baseline_entropy_prefix(MemorySource(baseline), (0, len(baseline)))
        self.assertEqual("complete_input", complete.status)
        self.assertFalse(complete.observed_bytes)

        progressive = jpeg_bytes((180, 120), 9, progressive=True)
        truncated_progressive = progressive[:len(progressive) // 2]
        progressive_result = inspect_baseline_entropy_prefix(
            MemorySource(truncated_progressive), (0, len(truncated_progressive)),
        )
        self.assertEqual("unsupported", progressive_result.status)
        self.assertFalse(progressive_result.observed_bytes)

        cancel = inspect_baseline_entropy_prefix(
            MemorySource(baseline), (0, len(baseline)), cancelled=lambda: True,
        )
        self.assertEqual("cancelled", cancel.status)
        limit = inspect_baseline_entropy_prefix(
            MemorySource(baseline), (0, len(baseline)),
            limits=replace(PartialEntropyLimits(), max_candidate_bytes=128),
        )
        self.assertEqual("resource_limited", limit.status)
        self.assertEqual("candidate_byte_limit", limit.reason)
        changed = inspect_baseline_entropy_prefix(
            MemorySource(baseline, change_after_read=True), (0, len(baseline)),
        )
        self.assertEqual("source_changed", changed.status)
        read_error = inspect_baseline_entropy_prefix(
            MemorySource(baseline, fail=True), (0, len(baseline)),
        )
        self.assertEqual("error", read_error.status)
        entropy_limited = inspect_baseline_entropy_prefix(
            MemorySource(baseline), (0, len(baseline)),
            entropy_limits=replace(JPEGEntropyLimits(), max_entropy_bits=1),
        )
        self.assertEqual("resource_limited", entropy_limited.status)
        self.assertFalse(entropy_limited.observed_bytes)

        class Clock:
            value = 0.0

            def __call__(self):
                self.value += 0.02
                return self.value

        timed = inspect_baseline_entropy_prefix(
            MemorySource(baseline), (0, len(baseline)),
            limits=replace(PartialEntropyLimits(), max_seconds=0.01), monotonic=Clock(),
        )
        self.assertEqual("resource_limited", timed.status)
        self.assertEqual("time_limit", timed.reason)


if __name__ == "__main__":
    unittest.main()
