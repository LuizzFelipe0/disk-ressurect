"""Synthetic baseline for evidence outside trusted-free and orphan ranges."""

from types import SimpleNamespace
from dataclasses import replace
import hashlib
import os
import sys
import struct
import unittest
import zlib
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from infrastructure.carving.content_carver import (
    CarvedContent,
    ContentCarveResult,
    RawContentCarver,
)
from infrastructure.carving.expanded_physical_discovery import (
    ExpandedDiscoveryLimits,
    ExpandedPhysicalDiscovery,
)
from infrastructure.filesystems.ntfs.allocation.cluster_allocation import (
    ClusterAllocationEvidence,
    FreeClusterRangeCollector,
)


CLUSTER_BYTES = 4096
VOLUME_START = 4096
CLUSTER_COUNT = 64
VOLUME_END = VOLUME_START + CLUSTER_BYTES * CLUSTER_COUNT


def _png(pixel):
    def chunk(kind, payload):
        crc = zlib.crc32(kind + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + kind + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", 1, 1, 8, 6, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr)
            + chunk(b"IDAT", zlib.compress(b"\x00" + bytes(pixel)))
            + chunk(b"IEND", b""))


class MemorySource:
    def __init__(self, data):
        self.data = bytearray(data)
        self.size = len(data)
        self.bytes_per_sector = 512
        self.read_events = []

    def read_at(self, offset, size):
        self.read_events.append((offset, size))
        return bytes(self.data[offset:offset + size])


def _set_bit(bitmap, cluster):
    bitmap[cluster // 8] |= 1 << (cluster % 8)


def _bitmap_with_allocations(clusters):
    bitmap = bytearray((CLUSTER_COUNT + 7) // 8)
    for cluster in clusters:
        _set_bit(bitmap, cluster)
    return bytes(bitmap)


def _place(data, cluster, content):
    offset = VOLUME_START + cluster * CLUSTER_BYTES
    data[offset:offset + len(content)] = content
    return offset


def _trusted_free_ranges(bitmap):
    collector = FreeClusterRangeCollector(
        VOLUME_START, CLUSTER_BYTES, CLUSTER_COUNT,
        max_bytes=CLUSTER_BYTES * CLUSTER_COUNT,
    )
    collector.consume(bitmap, 0)
    return collector.finish()["ranges"]


def _orphan_ranges(bitmap, cluster):
    evidence = ClusterAllocationEvidence(
        {41: SimpleNamespace(data_runs=((cluster, 1),))}, CLUSTER_COUNT,
    )
    evidence.consume(bitmap, 0)
    return evidence.uncertain_content_ranges(VOLUME_START, CLUSTER_BYTES)


def _carve(source, ranges):
    return RawContentCarver(
        source,
        chunk_size=CLUSTER_BYTES,
        max_scan_bytes=CLUSTER_BYTES * CLUSTER_COUNT,
        max_file_bytes=2 * 1024 * 1024,
        max_total_file_bytes=8 * 1024 * 1024,
        max_candidate_read_bytes=8 * 1024 * 1024,
        max_candidate_read_bytes_per_format=4 * 1024 * 1024,
        max_files=64,
    ).scan(ranges)


class ExpandedPhysicalDiscoveryBaselineTests(unittest.TestCase):
    def test_complete_bitmap_baseline_excludes_non_orphan_allocated_ranges(self):
        trusted_original = _png((10, 20, 30, 255))
        allocated_original = _png((40, 50, 60, 255))
        orphan_original = _png((70, 80, 90, 255))
        current_file = _png((100, 110, 120, 255))
        overwritten_original = _png((10, 200, 30, 255))
        bitmap = _bitmap_with_allocations((0, 2, 3, 5))
        source_data = bytearray(VOLUME_END)
        known_hashes = {
            hashlib.sha256(value).hexdigest()
            for value in (trusted_original, allocated_original, orphan_original,
                          overwritten_original)
        }
        known_offsets = {
            "trusted": _place(source_data, 1, trusted_original),
            "allocated": _place(source_data, 2, allocated_original),
            "orphan": _place(source_data, 3, orphan_original),
            "current": _place(source_data, 5, current_file),
        }
        overwritten_offset = _place(source_data, 7, overwritten_original)
        source_data[overwritten_offset + len(overwritten_original) - 8] ^= 0x01
        source = MemorySource(source_data)

        trusted = _carve(source, _trusted_free_ranges(bitmap))
        orphan_ranges = _orphan_ranges(bitmap, 3)["possiblyReused"]
        orphan = _carve(source, orphan_ranges)
        found = {
            hashlib.sha256(candidate.data).hexdigest()
            for candidate in (*trusted.files, *orphan.files)
        }

        # Oracle values are evaluated after both production strategies finish.
        self.assertEqual(known_hashes & found, {
            hashlib.sha256(trusted_original).hexdigest(),
            hashlib.sha256(orphan_original).hexdigest(),
        })
        self.assertNotIn(hashlib.sha256(allocated_original).hexdigest(), found)
        self.assertNotIn(hashlib.sha256(current_file).hexdigest(), found)
        self.assertNotIn(hashlib.sha256(overwritten_original).hexdigest(), found)
        self.assertEqual(len(trusted.files), 1)
        self.assertEqual(len(orphan.files), 1)
        self.assertEqual(known_offsets["allocated"], VOLUME_START + 2 * CLUSTER_BYTES)

    def test_incomplete_bitmap_baseline_only_scans_referenced_orphan_tail(self):
        unknown_original = _png((130, 140, 150, 255))
        orphan_original = _png((160, 170, 180, 255))
        partial_bitmap = bytes((0x01,))
        source_data = bytearray(VOLUME_END)
        unknown_offset = _place(source_data, 10, unknown_original)
        _place(source_data, 20, orphan_original)
        source = MemorySource(source_data)

        uncertain = _orphan_ranges(partial_bitmap, 20)
        found = _carve(source, uncertain["bitmapUnobserved"]).files
        found_hashes = {hashlib.sha256(item.data).hexdigest() for item in found}

        self.assertIn(hashlib.sha256(orphan_original).hexdigest(), found_hashes)
        self.assertNotIn(hashlib.sha256(unknown_original).hexdigest(), found_hashes)
        self.assertEqual(len(found), 1)
        self.assertEqual(unknown_offset, VOLUME_START + 10 * CLUSTER_BYTES)


def _discovery(source, **kwargs):
    return ExpandedPhysicalDiscovery(
        source,
        source_identity="synthetic-volume-1",
        volume_start=VOLUME_START,
        volume_end=VOLUME_END,
        cluster_size=CLUSTER_BYTES,
        **kwargs,
    )


class ExpandedPhysicalDiscoveryTests(unittest.TestCase):
    def test_source_backed_candidates_remain_compact_evidence(self):
        source = MemorySource(bytes(VOLUME_END))
        candidate_bytes = b"synthetic streamed candidate"
        candidate = CarvedContent(
            offset=VOLUME_START + CLUSTER_BYTES,
            extension=".mp4",
            data=None,
            logical_size_bytes=len(candidate_bytes),
            sha256_digest=hashlib.sha256(candidate_bytes).digest(),
        )
        carve_result = ContentCarveResult(
            files=(candidate,),
            bytes_scanned=CLUSTER_BYTES,
            scan_limit_reached=False,
            candidate_bytes_read=len(candidate_bytes),
            candidate_limit_reached=False,
            file_count_limit_reached=False,
            retained_bytes_limit_reached=False,
            format_stats=(),
        )

        with patch.object(RawContentCarver, "scan", return_value=carve_result):
            result = _discovery(source).discover(
                enabled=True,
                bitmap_bytes=bytes((0xFF,) * 8),
                bitmap_valid=True,
                identity_validator=lambda identity: identity == "synthetic-volume-1",
            )

        self.assertEqual(result.status, "complete")
        self.assertEqual(len(result.candidates), 1)
        self.assertEqual(result.candidates[0].size_bytes, len(candidate_bytes))
        self.assertEqual(
            result.candidates[0].sha256,
            hashlib.sha256(candidate_bytes).hexdigest(),
        )
        self.assertEqual(result.peak_candidate_buffer_bytes, 0)

    def test_complete_bitmap_finds_additional_allocated_content_without_attribution(self):
        trusted_original = _png((10, 20, 30, 255))
        allocated_original = _png((40, 50, 60, 255))
        orphan_original = _png((70, 80, 90, 255))
        current_file = _png((100, 110, 120, 255))
        overwritten_original = _png((10, 200, 30, 255))
        bitmap = _bitmap_with_allocations((0, 2, 3, 5))
        content = bytearray(VOLUME_END)
        offsets = {
            "trusted": _place(content, 1, trusted_original),
            "allocated": _place(content, 2, allocated_original),
            "orphan": _place(content, 3, orphan_original),
            "current": _place(content, 5, current_file),
        }
        # A false signature is present in an eligible allocated cluster.
        false_signature = b"\x89PNG\r\n\x1a\n" + bytes(80)
        false_offset = _place(content, 6, false_signature)
        overwritten_offset = _place(content, 7, overwritten_original)
        content[overwritten_offset + len(overwritten_original) - 8] ^= 0x01
        source = MemorySource(content)
        orphan = _orphan_ranges(bitmap, 3)

        result = _discovery(source).discover(
            enabled=True,
            bitmap_bytes=bitmap,
            bitmap_valid=True,
            orphan_ranges=orphan,
            identity_validator=lambda identity: identity == "synthetic-volume-1",
        )

        by_hash = {item.sha256: item for item in result.candidates}
        oracle = {name: hashlib.sha256(value).hexdigest() for name, value in {
            "trusted": trusted_original,
            "allocated": allocated_original,
            "orphan": orphan_original,
            "current": current_file,
        }.items()}
        self.assertEqual(result.status, "complete")
        self.assertEqual(result.stop_reason, "scope_complete")
        self.assertTrue(all(digest in by_hash for digest in oracle.values()))
        self.assertEqual(by_hash[oracle["allocated"]].offset, offsets["allocated"])
        self.assertEqual(by_hash[oracle["allocated"]].allocation_statuses,
                         ("currently_allocated",))
        self.assertEqual(set(by_hash[oracle["orphan"]].allocation_statuses),
                         {"currently_allocated", "possibly_reused"})
        self.assertEqual(by_hash[oracle["current"]].historical_attribution, "unverified")
        self.assertFalse(any(item.offset == false_offset for item in result.candidates))
        self.assertNotIn(hashlib.sha256(overwritten_original).hexdigest(), by_hash)
        self.assertGreater(result.candidate_validation_bytes, 0)
        self.assertGreater(result.source_read_operations, 0)
        self.assertLessEqual(result.peak_candidate_buffer_bytes,
                             ExpandedDiscoveryLimits().retained_candidate_bytes)

    def test_incomplete_bitmap_scans_unknown_allocation_as_separate_evidence(self):
        unknown_original = _png((130, 140, 150, 255))
        orphan_original = _png((160, 170, 180, 255))
        partial_bitmap = b"\x01"
        content = bytearray(VOLUME_END)
        unknown_offset = _place(content, 10, unknown_original)
        _place(content, 20, orphan_original)
        result = _discovery(MemorySource(content)).discover(
            enabled=True,
            bitmap_bytes=partial_bitmap,
            bitmap_valid=False,
            orphan_ranges=_orphan_ranges(partial_bitmap, 20),
            identity_validator=lambda identity: identity == "synthetic-volume-1",
        )
        by_hash = {item.sha256: item for item in result.candidates}
        unknown_hash = hashlib.sha256(unknown_original).hexdigest()
        orphan_hash = hashlib.sha256(orphan_original).hexdigest()

        self.assertEqual(result.status, "complete")
        self.assertEqual(result.bitmap_status, "unavailable_or_invalid")
        self.assertEqual(by_hash[unknown_hash].offset, unknown_offset)
        self.assertIn("unknown_allocation", by_hash[unknown_hash].allocation_statuses)
        self.assertIn("bitmap_unobserved", by_hash[orphan_hash].allocation_statuses)

    def test_disabled_run_reads_nothing_and_invalid_ranges_fail_closed(self):
        source = MemorySource(bytes(VOLUME_END))
        result = _discovery(source).discover(enabled=False)
        self.assertEqual(result.stop_reason, "disabled")
        self.assertEqual(source.read_events, [])
        with self.assertRaises(ValueError):
            _discovery(source).discover(
                enabled=True,
                bitmap_valid=False,
                orphan_ranges={"possiblyReused": ((VOLUME_END, VOLUME_END + CLUSTER_BYTES),)},
                identity_validator=lambda identity: identity == "synthetic-volume-1",
            )
        self.assertEqual(source.read_events, [])

    def test_read_operation_budget_reports_pending_ranges_and_no_unique_result(self):
        content = bytearray(VOLUME_END)
        _place(content, 2, _png((40, 50, 60, 255)))
        source = MemorySource(content)
        limits = replace(ExpandedDiscoveryLimits(), source_read_operations=1)
        result = _discovery(source, limits=limits).discover(
            enabled=True,
            bitmap_bytes=_bitmap_with_allocations((2,)),
            bitmap_valid=True,
            identity_validator=lambda identity: identity == "synthetic-volume-1",
        )
        self.assertEqual(result.status, "stopped")
        self.assertEqual(result.stop_reason, "read_operation_budget")
        self.assertGreater(result.pending_range_bytes, 0)

    def test_scan_read_candidate_and_retained_candidate_limits_stop_inconclusively(self):
        content = bytearray(VOLUME_END)
        _place(content, 2, _png((40, 50, 60, 255)))
        bitmap = _bitmap_with_allocations((2,))
        identity = lambda value: value == "synthetic-volume-1"

        cases = (
            (replace(ExpandedDiscoveryLimits(), scan_bytes_per_tier=512,
                     scan_bytes_total=512), "scan_budget"),
            (replace(ExpandedDiscoveryLimits(), source_read_bytes_total=512),
             "source_read_budget"),
            (replace(ExpandedDiscoveryLimits(), candidate_read_bytes_total=1,
                     candidate_read_bytes_per_format=1), "candidate_budget"),
            (replace(ExpandedDiscoveryLimits(), retained_candidate_bytes=1),
             "candidate_budget"),
            (replace(ExpandedDiscoveryLimits(), candidate_count=1),
             "candidate_budget"),
            (replace(ExpandedDiscoveryLimits(), range_bytes_per_tier=CLUSTER_BYTES),
             "range_budget"),
        )
        for limits, expected_reason in cases:
            with self.subTest(expected_reason=expected_reason, limits=limits):
                result = _discovery(MemorySource(content), limits=limits).discover(
                    enabled=True, bitmap_bytes=bitmap, bitmap_valid=True,
                    identity_validator=identity,
                )
                self.assertEqual(result.status, "stopped")
                self.assertEqual(result.stop_reason, expected_reason)
                if expected_reason != "candidate_budget":
                    self.assertGreater(result.pending_range_bytes, 0)

    def test_cancellation_and_source_identity_change_stop_before_reads(self):
        source = MemorySource(bytes(VOLUME_END))
        cancelled = _discovery(source).discover(
            enabled=True, bitmap_valid=False, cancelled=lambda: True,
            identity_validator=lambda identity: identity == "synthetic-volume-1",
        )
        self.assertEqual(cancelled.stop_reason, "cancelled")
        self.assertEqual(source.read_events, [])

        changed = _discovery(source).discover(
            enabled=True,
            bitmap_valid=False,
            identity_validator=lambda identity: False,
        )
        self.assertEqual(changed.stop_reason, "source_identity_changed")
        self.assertEqual(changed.candidates, ())
        self.assertEqual(source.read_events, [])

    def test_identity_change_during_read_discards_candidates_and_read_errors_stop(self):
        content = bytearray(VOLUME_END)
        _place(content, 2, _png((40, 50, 60, 255)))
        source = MemorySource(content)
        checks = iter((True, True, False))
        changed = _discovery(source).discover(
            enabled=True,
            bitmap_valid=False,
            identity_validator=lambda identity: next(checks, False),
        )
        self.assertEqual(changed.stop_reason, "source_identity_changed")
        self.assertEqual(changed.candidates, ())

        class FailingSource(MemorySource):
            def read_at(self, offset, size):
                self.read_events.append((offset, size))
                raise OSError("synthetic read failure")

        failing = FailingSource(bytes(VOLUME_END))
        failed = _discovery(failing).discover(
            enabled=True,
            bitmap_valid=False,
            identity_validator=lambda identity: identity == "synthetic-volume-1",
        )
        self.assertEqual(failed.stop_reason, "read_error")
        self.assertEqual(failed.candidates, ())

    def test_unverified_source_identity_stops_without_reading(self):
        source = MemorySource(bytes(VOLUME_END))
        result = _discovery(source).discover(enabled=True, bitmap_valid=False)
        self.assertEqual(result.stop_reason, "source_identity_unverified")
        self.assertEqual(source.read_events, [])

    def test_invalid_time_budget_is_rejected(self):
        with self.assertRaises(ValueError):
            _discovery(MemorySource(bytes(VOLUME_END)), limits=replace(
                ExpandedDiscoveryLimits(), time_seconds=float("nan"),
            ))

    def test_time_budget_is_checked_with_injected_monotonic_clock(self):
        content = bytearray(VOLUME_END)
        _place(content, 2, _png((40, 50, 60, 255)))
        source = MemorySource(content)
        ticks = iter((0.0, 0.1, 0.1, 0.1, 0.1, 1.1, 1.1, 1.1))
        clock = lambda: next(ticks, 1.1)
        limits = replace(ExpandedDiscoveryLimits(), time_seconds=1.0)
        result = _discovery(source, limits=limits, clock=clock).discover(
            enabled=True,
            bitmap_bytes=_bitmap_with_allocations((2,)),
            bitmap_valid=True,
            identity_validator=lambda identity: identity == "synthetic-volume-1",
        )
        self.assertEqual(result.status, "stopped")
        self.assertEqual(result.stop_reason, "time_budget")
        self.assertGreater(result.pending_range_bytes, 0)

    def test_time_limit_starts_after_range_planning(self):
        content = bytearray(VOLUME_END)
        _place(content, 2, _png((40, 50, 60, 255)))
        source = MemorySource(content)
        ticks = iter((0.0, 5.0, 5.0, 5.0, 5.0, 5.0))
        clock = lambda: next(ticks, 5.0)
        result = _discovery(
            source, limits=replace(ExpandedDiscoveryLimits(), time_seconds=1.0),
            clock=clock,
        ).discover(
            enabled=True, bitmap_valid=False,
            identity_validator=lambda identity: identity == "synthetic-volume-1",
        )
        self.assertGreater(result.bytes_scanned, 0)
        self.assertGreater(result.elapsed_seconds, result.scan_elapsed_seconds)

    def test_read_completed_at_deadline_remains_counted_as_examined(self):
        content = bytearray(VOLUME_END)
        _place(content, 2, _png((40, 50, 60, 255)))
        clock_state = [0.0]

        class SlowSource(MemorySource):
            def read_at(self, offset, size):
                data = super().read_at(offset, size)
                clock_state[0] = 1.1
                return data

        result = _discovery(
            SlowSource(content),
            limits=replace(ExpandedDiscoveryLimits(), time_seconds=1.0),
            clock=lambda: clock_state[0],
        ).discover(
            enabled=True, bitmap_valid=False,
            identity_validator=lambda identity: identity == "synthetic-volume-1",
        )
        self.assertEqual("time_budget", result.stop_reason)
        self.assertGreater(result.bytes_scanned, 0)
        self.assertEqual(result.bytes_scanned, result.tiers["unknown_allocation"]["scannedBytes"])

    def test_collector_range_cap_reports_retained_and_pending_ranges(self):
        bitmap = bytes((0b01010101,)) * (CLUSTER_COUNT // 8)
        result = _discovery(MemorySource(bytes(VOLUME_END)), limits=replace(
            ExpandedDiscoveryLimits(), range_count_per_tier=1,
        ))._plan_ranges(bitmap, True, {})[0]
        trusted = result["trusted_free"]
        self.assertEqual(len(trusted["ranges"]), 1)
        self.assertTrue(trusted["truncated"])
        self.assertGreater(trusted["pendingBytes"], 0)


if __name__ == "__main__":
    unittest.main()
