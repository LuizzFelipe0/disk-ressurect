"""Test-only evidence about ISO-BMFF logical offsets and physical fragments."""

from __future__ import annotations

import hashlib
import os
import struct
import sys
import tempfile
import time
import tracemalloc
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from infrastructure.carving.content_carver import RawContentCarver
from infrastructure.filesystems.ntfs.catalog_builder import (
    CarvedCandidateCatalog,
    CatalogBuilder,
)
from infrastructure.formats.additional import validate_additional_candidate
from infrastructure.formats.candidate_readers.iso_bmff import read_iso_bmff
from infrastructure.formats.contracts import CandidateReadContext
from infrastructure.filesystems.ntfs.catalog_builder import CarvedContentRecord
from infrastructure.filesystems.ntfs.readers.content_reference_reader import NTFSContentReferenceReader
from infrastructure.filesystems.ntfs.readers.content_reference_store import NTFSContentReferenceStore
from infrastructure.recovery.extractor import Extractor
from modules.storage.entities import StorageSource


def _box(kind, payload):
    return struct.pack(">I4s", len(payload) + 8, kind) + payload


def _movie(sample_data):
    def fullbox(kind, payload):
        return _box(kind, b"\x00" * 4 + payload)

    ftyp = _box(b"ftyp", b"isom\x00\x00\x00\x00isom")
    stsd = fullbox(b"stsd", struct.pack(">I", 1) + _box(b"avc1", bytes(78)))
    stts = fullbox(b"stts", struct.pack(">III", 1, 1, 1))
    stsc = fullbox(b"stsc", struct.pack(">IIII", 1, 1, 1, 1))
    stsz = fullbox(b"stsz", struct.pack(">II", len(sample_data), 1))
    tables = stsd + stts + stsc + stsz
    moov_size = 40 + len(tables) + 20
    sample_offset = len(ftyp) + moov_size + 8
    stco = fullbox(b"stco", struct.pack(">II", 1, sample_offset))
    stbl = _box(b"stbl", tables + stco)
    moov = _box(b"moov", _box(b"trak", _box(b"mdia", _box(b"minf", stbl))))
    return ftyp + moov + _box(b"mdat", sample_data), sample_offset


def _movie_with_multiple_mdats(first_sample, second_sample, *, moov_before_mdats=False):
    def fullbox(kind, payload):
        return _box(kind, b"\x00" * 4 + payload)

    ftyp = _box(b"ftyp", b"isom\x00\x00\x00\x00isom")
    first_mdat = _box(b"mdat", first_sample)
    second_mdat = _box(b"mdat", second_sample)
    stsd = fullbox(b"stsd", struct.pack(">I", 1) + _box(b"avc1", bytes(78)))
    stts = fullbox(b"stts", struct.pack(">III", 1, 2, 1))
    stsc = fullbox(b"stsc", struct.pack(">IIII", 1, 1, 1, 1))
    stsz = fullbox(
        b"stsz", struct.pack(">II", 0, 2)
        + struct.pack(">II", len(first_sample), len(second_sample)),
    )
    tables = stsd + stts + stsc + stsz
    moov_size = 40 + len(tables) + 24
    mdat_start = len(ftyp) + (moov_size if moov_before_mdats else 0)
    first_sample_offset = mdat_start + 8
    second_sample_offset = mdat_start + len(first_mdat) + 8
    stco = fullbox(
        b"stco", struct.pack(">I", 2)
        + struct.pack(">II", first_sample_offset, second_sample_offset),
    )
    stbl = _box(b"stbl", tables + stco)
    moov = _box(b"moov", _box(b"trak", _box(b"mdia", _box(b"minf", stbl))))
    assert len(moov) == moov_size
    if moov_before_mdats:
        return ftyp + moov + first_mdat + second_mdat
    return ftyp + first_mdat + second_mdat + moov


def _large_movie_prefix(sample_size):
    """Build classic ftyp/moov/mdat headers without allocating its media payload."""
    def fullbox(kind, payload):
        return _box(kind, b"\x00" * 4 + payload)

    ftyp = _box(b"ftyp", b"isom\x00\x00\x00\x00isom")
    stsd = fullbox(b"stsd", struct.pack(">I", 1) + _box(b"avc1", bytes(78)))
    stts = fullbox(b"stts", struct.pack(">III", 1, 1, 1))
    stsc = fullbox(b"stsc", struct.pack(">IIII", 1, 1, 1, 1))
    stsz = fullbox(b"stsz", struct.pack(">II", sample_size, 1))
    tables = stsd + stts + stsc + stsz
    moov_size = 40 + len(tables) + 20
    sample_offset = len(ftyp) + moov_size + 8
    stco = fullbox(b"stco", struct.pack(">II", 1, sample_offset))
    stbl = _box(b"stbl", tables + stco)
    moov = _box(b"moov", _box(b"trak", _box(b"mdia", _box(b"minf", stbl))))
    return ftyp + moov + struct.pack(">I4s", sample_size + 8, b"mdat"), sample_offset


def _fragmented_movie_shape():
    def fullbox(kind, payload):
        return _box(kind, b"\x00" * 4 + payload)

    ftyp = _box(b"ftyp", b"isom\x00\x00\x00\x00isom")
    trak = _box(b"trak", _box(b"mdia", _box(b"minf", _box(b"stbl", b""))))
    trex = fullbox(b"trex", b"\x00\x00\x00\x01" + b"\x00" * 16)
    moov = _box(b"moov", trak + _box(b"mvex", trex))
    mfhd = fullbox(b"mfhd", b"\x00\x00\x00\x01")
    tfhd = fullbox(b"tfhd", b"\x00\x00\x00\x01")
    trun = fullbox(b"trun", b"\x00\x00\x00\x01")
    moof = _box(b"moof", mfhd + _box(b"traf", tfhd + trun))
    return ftyp + moov + moof + _box(b"mdat", b"synthetic sample")


class _MemoryDisk:
    def __init__(self, data):
        self.data = bytes(data)
        self.size = len(self.data)
        self.bytes_read = 0
        self.bytes_requested = 0
        self.read_operations = 0

    def read_at(self, offset, size):
        self.read_operations += 1
        self.bytes_requested += size
        chunk = self.data[offset:offset + size]
        self.bytes_read += len(chunk)
        return chunk

    def close(self):
        return None


class _SparseMediaDisk:
    """Read-only in-memory layout whose large mdat payload is generated as zeros."""

    def __init__(self, prefix, payload_size, *, leading=b"", trailing=b""):
        self.leading = bytes(leading)
        self.prefix = bytes(prefix)
        self.payload_size = int(payload_size)
        self.trailing = bytes(trailing)
        self.payload_start = len(self.leading) + len(self.prefix)
        self.trailing_start = self.payload_start + self.payload_size
        self.size = self.trailing_start + len(self.trailing)
        self.bytes_read = 0
        self.bytes_requested = 0
        self.read_operations = 0
        self.max_request_bytes = 0
        self.coverage = []

    def read_at(self, offset, size):
        self.read_operations += 1
        self.bytes_requested += size
        self.max_request_bytes = max(self.max_request_bytes, size)
        if offset < 0 or size < 0 or offset + size > self.size:
            raise OSError("Synthetic read escaped the source bounds")
        output = bytearray(size)
        self._copy_intersection(output, offset, self.leading, 0)
        self._copy_intersection(output, offset, self.prefix, len(self.leading))
        self._copy_intersection(output, offset, self.trailing, self.trailing_start)
        self.bytes_read += size
        if size:
            self.coverage.append((offset, offset + size))
        return bytes(output)

    @staticmethod
    def _copy_intersection(output, request_start, content, content_start):
        start = max(request_start, content_start)
        end = min(request_start + len(output), content_start + len(content))
        if start < end:
            output[start - request_start:end - request_start] = content[
                start - content_start:end - content_start
            ]

    def unique_coverage_bytes(self):
        merged = []
        for start, end in sorted(self.coverage):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        return sum(end - start for start, end in merged)

    def source_sha256(self):
        digest = hashlib.sha256()
        for part in (self.leading, self.prefix):
            digest.update(part)
        zero_block = bytes(1024 * 1024)
        remaining = self.payload_size
        while remaining:
            chunk_size = min(len(zero_block), remaining)
            digest.update(memoryview(zero_block)[:chunk_size])
            remaining -= chunk_size
        digest.update(self.trailing)
        return digest.hexdigest()

    def close(self):
        return None


class IsoBmffFragmentEvidenceExperimentTests(unittest.TestCase):
    def _stream_read(self, candidate, *, byte_budget=None, candidate_end=None,
                     cancellation_requested=None, monotonic=None, max_seconds=30.0):
        disk = _MemoryDisk(candidate)
        carver = RawContentCarver(
            disk, monotonic=monotonic or time.monotonic,
            max_iso_bmff_seconds=max_seconds,
        )
        return carver._read_candidate(
            ".mp4", 0, len(candidate), byte_budget or len(candidate) * 2,
            candidate_end=candidate_end,
            cancellation_requested=cancellation_requested,
        )[0]

    def test_streaming_reader_fails_closed_for_ambiguous_scope_and_limits(self):
        original, _sample_offset = _movie(bytes(range(64)))

        size_zero = bytearray(original)
        size_zero[:4] = b"\x00" * 4
        self.assertEqual("size_zero_ambiguous", self._stream_read(size_zero).stop_reason)

        self.assertEqual(
            "candidate_boundary",
            self._stream_read(original, candidate_end=len(original) - 1).stop_reason,
        )
        self.assertEqual(
            "candidate_budget",
            self._stream_read(original, byte_budget=16).stop_reason,
        )
        self.assertEqual(
            "cancelled",
            self._stream_read(original, cancellation_requested=lambda: True).stop_reason,
        )

        ticks = iter((0.0, 0.0, 2.0))
        self.assertEqual(
            "time_limit",
            self._stream_read(original, monotonic=lambda: next(ticks), max_seconds=1.0).stop_reason,
        )
        with patch.object(RawContentCarver, "MAX_STREAMED_ISO_BMFF_BYTES", len(original) - 1):
            self.assertEqual("file_size", self._stream_read(original).stop_reason)
        with patch("infrastructure.formats.candidate_readers.iso_bmff.MAX_STREAMED_ISO_BMFF_METADATA_BYTES", 16):
            self.assertEqual("metadata_budget", self._stream_read(original).stop_reason)
        with patch("infrastructure.formats.candidate_readers.iso_bmff.MAX_STREAMED_ISO_BMFF_BOXES", 2):
            self.assertEqual("box_limit", self._stream_read(original).stop_reason)

    def test_streaming_reader_rejects_truncated_invalid_and_fragmented_containers(self):
        original, _sample_offset = _movie(bytes(range(64)))
        self.assertIsNone(self._stream_read(original[:-2]).sha256)

        invalid_offset = bytearray(original)
        stco_type = invalid_offset.index(b"stco")
        invalid_offset[stco_type + 12:stco_type + 16] = b"\xff" * 4
        self.assertEqual(
            "invalid_or_unsupported_container",
            self._stream_read(invalid_offset).stop_reason,
        )
        self.assertEqual(
            "invalid_or_unsupported_container",
            self._stream_read(_fragmented_movie_shape()).stop_reason,
        )

    def test_streaming_reader_preserves_multiple_mdat_sample_ranges(self):
        for moov_before_mdats in (False, True):
            with self.subTest(moov_before_mdats=moov_before_mdats):
                candidate = _movie_with_multiple_mdats(
                    b"first sample", b"second sample",
                    moov_before_mdats=moov_before_mdats,
                )

                result = self._stream_read(candidate, byte_budget=len(candidate) * 4)

                self.assertEqual(".mp4", result.extension)
                self.assertEqual(len(candidate), result.size_bytes)
                self.assertEqual(hashlib.sha256(candidate).hexdigest(), result.sha256)

    def test_carver_does_not_read_candidates_outside_their_authorized_range(self):
        candidate, _sample_offset = _movie(bytes(range(64)))
        disk = _MemoryDisk(candidate)
        result = RawContentCarver(disk).scan(
            ((0, disk.size),), candidate_ranges=((disk.size - 8, disk.size),),
        )
        stats = {item.extension: item for item in result.format_stats}[".mp4"]
        self.assertFalse(any(item.extension == ".mp4" for item in result.files))
        self.assertEqual(0, stats.candidates_examined)

    def test_stco_points_into_logical_file_not_to_the_physical_continuation(self):
        sample = bytes(range(128))
        original, logical_sample_offset = _movie(sample)
        split_at = logical_sample_offset + 32
        prefix, continuation = original[:split_at], original[split_at:]
        foreign = b"foreign-data!!"
        image = prefix + foreign + continuation
        physical_continuation_offset = len(prefix) + len(foreign)

        self.assertEqual(sample[:8], original[logical_sample_offset:logical_sample_offset + 8])
        self.assertNotEqual(logical_sample_offset + 32, physical_continuation_offset)
        self.assertEqual(foreign[:8], image[logical_sample_offset + 32:logical_sample_offset + 40])
        self.assertNotEqual(original, image[:len(original)])

    def test_existing_contiguous_carver_accepts_foreign_bytes_inside_mdat_as_false_positive(self):
        sample = bytes(range(128))
        original, logical_sample_offset = _movie(sample)
        split_at = logical_sample_offset + 32
        prefix, continuation = original[:split_at], original[split_at:]
        source = prefix + b"foreign-data!!" + continuation
        disk = _MemoryDisk(source)

        result = RawContentCarver(disk).scan(((0, len(source)),))

        candidates = [item for item in result.files if item.extension == ".mp4"]
        self.assertEqual(1, len(candidates))
        stats = {item.extension: item for item in result.format_stats}
        self.assertEqual(1, stats[".mp4"].candidates_examined)
        self.assertEqual(
            result.streaming_validation_bytes_read + result.streaming_digest_bytes_read,
            stats[".mp4"].candidate_bytes_read,
        )
        self.assertEqual(len(source), disk.bytes_read)
        self.assertEqual(len(source), result.bytes_scanned)
        self.assertNotEqual(hashlib.sha256(original).digest(),
                            hashlib.sha256(candidates[0].data).digest())
        self.assertEqual(len(original), len(candidates[0].data))

    def test_same_declared_mdat_shape_cannot_disambiguate_correct_and_decoy_payloads(self):
        sample = bytes(range(128))
        original, _logical_sample_offset = _movie(sample)
        structural_hypotheses = (
            original,
            _movie(bytes(reversed(sample)))[0],
        )

        accepted = [validate_additional_candidate(item) for item in structural_hypotheses]

        self.assertEqual([".mp4", ".mp4"], [item.extension for item in accepted if item])
        self.assertEqual(1, sum(
            hashlib.sha256(item).digest() == hashlib.sha256(original).digest()
            for item in structural_hypotheses
        ))
        # Both tables remain consistent and sample bytes are not decoded, so
        # structure alone cannot distinguish the original payload from a decoy.

    def test_missing_or_invalid_sample_offsets_are_rejected(self):
        sample = bytes(range(32))
        ftyp = _box(b"ftyp", b"isom\x00\x00\x00\x00isom")
        no_sample_table = ftyp + _box(b"moov", b"") + _box(b"mdat", sample)
        original, _sample_offset = _movie(sample)
        invalid_offset = bytearray(original)
        stco_type = invalid_offset.index(b"stco")
        invalid_offset[stco_type + 12:stco_type + 16] = b"\xff" * 4

        self.assertIsNone(validate_additional_candidate(no_sample_table))
        self.assertIsNone(validate_additional_candidate(bytes(invalid_offset)))

    def test_partial_sample_overwrite_stays_top_level_valid_but_fails_oracle_hash(self):
        sample = bytes(range(128))
        original, sample_offset = _movie(sample)
        overwritten = bytearray(original)
        overwritten[sample_offset + 24:sample_offset + 32] = b"OVERWRIT"

        self.assertIsNotNone(validate_additional_candidate(bytes(overwritten)))
        self.assertNotEqual(hashlib.sha256(original).digest(),
                            hashlib.sha256(overwritten).digest())

    def test_physically_reordered_fragments_are_not_recovered_by_contiguous_carver(self):
        sample = bytes(range(128))
        original, sample_offset = _movie(sample)
        split_at = sample_offset + 32
        prefix, continuation = original[:split_at], original[split_at:]
        reordered = continuation + b"foreign-data!!" + prefix
        disk = _MemoryDisk(reordered)

        result = RawContentCarver(disk).scan(((0, len(reordered)),))

        self.assertEqual((), result.files)
        stats = {item.extension: item for item in result.format_stats}
        self.assertEqual(0, stats[".mp4"].files_found)

    def test_standalone_moof_without_track_initialization_is_not_a_complete_movie(self):
        candidate = (
            _box(b"ftyp", b"isom\x00\x00\x00\x00isom")
            + _box(b"moof", b"synthetic fragment metadata")
            + _box(b"mdat", b"sample bytes")
        )

        result = validate_additional_candidate(candidate)

        self.assertIsNone(result)

    def test_bounded_fragmented_movie_is_unsupported_and_not_carved(self):
        candidate = _fragmented_movie_shape()

        validation = validate_additional_candidate(candidate)
        self.assertEqual(".mp4", validation.extension)
        self.assertEqual("unsupported", validation.support_status)

        result = RawContentCarver(_MemoryDisk(candidate)).scan(((0, len(candidate)),))
        self.assertFalse(any(item.extension == ".mp4" for item in result.files))

    def test_default_carver_streams_large_candidate_through_catalog_and_extractor(self):
        sample_size = 40 * 1024 * 1024
        movie_prefix, _sample_offset = _large_movie_prefix(sample_size)
        leading = b"\xCC" * 512
        trailing = b"foreign bytes after the declared mdat"
        disk = _SparseMediaDisk(movie_prefix, sample_size, leading=leading, trailing=trailing)
        candidate_offset = len(leading)
        candidate_size = len(movie_prefix) + sample_size

        # Test-only oracle: the candidate range and expected digest are not passed
        # to the carver or the catalog/extraction code.
        expected_sha256 = hashlib.sha256()
        expected_sha256.update(movie_prefix)
        zero_block = bytes(1024 * 1024)
        remaining = sample_size
        while remaining:
            take = min(len(zero_block), remaining)
            expected_sha256.update(memoryview(zero_block)[:take])
            remaining -= take
        expected_sha256 = expected_sha256.hexdigest()
        source_hash_before = disk.source_sha256()

        # The previous materializing reader and default 32 MiB cap reject it.
        legacy_carver = RawContentCarver(disk)
        legacy_context = CandidateReadContext(
            read_at=legacy_carver._read_candidate_source,
            read_bounded=legacy_carver._read_candidate_bytes,
            chunk_size=legacy_carver.chunk_size,
            max_file_bytes=legacy_carver.max_file_bytes,
            max_decoded_png_bytes=legacy_carver.max_decoded_png_bytes,
        )
        legacy, _legacy_bytes_read, legacy_limit = read_iso_bmff(
            legacy_context, candidate_offset, disk.size, 128 * 1024 * 1024,
        )
        self.assertIsNone(legacy)
        self.assertEqual("file_size", legacy_limit)

        disk.bytes_read = disk.bytes_requested = disk.read_operations = 0
        disk.max_request_bytes = 0
        disk.coverage.clear()
        builder = SimpleNamespace(nodes={}, root_nodes=[])
        source = StorageSource(
            "synthetic-large-source", "raw_image", "synthetic source", disk.size, 512,
        )
        volume = SimpleNamespace(partition_offset=0, partition_size=disk.size)
        store = NTFSContentReferenceStore()
        wall_started = time.perf_counter()
        cpu_started = time.process_time()
        tracemalloc.start()
        extended = RawContentCarver(
            disk, chunk_size=4096, max_scan_bytes=4096, max_files=1,
        ).scan(((0, 4096),), candidate_ranges=((0, disk.size),))
        source_bytes_after_scan = disk.bytes_requested
        source_operations_after_scan = disk.read_operations
        movies = [item for item in extended.files if item.extension == ".mp4"]
        self.assertEqual(1, len(movies))
        carved = movies[0]
        self.assertIsNone(carved.data)
        self.assertEqual(candidate_size, carved.size_bytes)
        self.assertEqual(disk.size, carved.candidate_range_end)
        self.assertGreater(carved.size_bytes, 32 * 1024 * 1024)
        self.assertEqual(0, extended.streaming_retained_payload_bytes)
        self.assertGreaterEqual(extended.bytes_scanned, 520)
        self.assertLessEqual(extended.bytes_scanned, 4096)
        self.assertEqual(candidate_size, extended.streaming_digest_bytes_read)
        self.assertGreater(extended.streaming_validation_bytes_read, 0)

        self.assertEqual(1, CarvedCandidateCatalog(builder, disk.size).add(
            (carved,), ("Lost_Files_DeepScan", "ContentCarving"),
            allocation_status="unknown",
        ))
        file_node = next(iter(builder.nodes.values()))
        record = file_node.record
        self.assertIsNone(record.resident_data)
        self.assertEqual(candidate_size, record.file_size)
        self.assertEqual(((candidate_offset, candidate_offset + candidate_size),),
                         record.raw_source_ranges)
        self.assertEqual(expected_sha256, record.raw_content_sha256)

        store.begin_catalog()
        recovery_catalog = CatalogBuilder(
            content_reference_store=store,
        )._to_recovery_catalog(
            builder.nodes, builder.root_nodes, source, volume, "synthetic-volume",
        )
        store.commit_catalog()
        catalog_node = next(iter(recovery_catalog.nodes.values()))
        recovery_candidate = catalog_node.candidate
        self.assertEqual("unknown", recovery_candidate.integrity_state)
        self.assertEqual("content_carving", recovery_candidate.evidence[0].kind)
        self.assertEqual(expected_sha256, recovery_candidate.content_reference.sha256)
        self.assertEqual(candidate_size, recovery_candidate.content_reference.size_bytes)
        _stored_source, _stored_volume, stored_node = store.resolve(
            recovery_candidate.content_reference.reference_id,
        )
        self.assertIsNone(stored_node.record.resident_data)
        self.assertEqual(disk.size,
                         stored_node.record.raw_candidate_range_end)
        extractor = Extractor(
            source,
            (catalog_node,),
            content_reader=NTFSContentReferenceReader(lambda _source: disk, store),
        )
        extractor.set_filters(exts=[".mp4"], min_kb=0)
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        with tempfile.TemporaryDirectory(dir=repo_root) as output_directory:
            recovered_count = extractor.extract(output_directory, (catalog_node,))
            self.assertEqual(1, recovered_count)
            wall_seconds = time.perf_counter() - wall_started
            cpu_seconds = time.process_time() - cpu_started
            recovered_path = os.path.join(
                output_directory,
                *catalog_node.full_path.replace("\\", "/").split("/"),
            )
            digest = hashlib.sha256()
            with open(recovered_path, "rb") as recovered_file:
                for chunk in iter(lambda: recovered_file.read(1024 * 1024), b""):
                    digest.update(chunk)
            self.assertEqual(expected_sha256, digest.hexdigest())
        _current_bytes, peak_python_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        self.assertEqual(candidate_size, recovery_candidate.content_reference.size_bytes)
        self.assertGreater(disk.bytes_requested, candidate_size * 2)
        self.assertEqual(disk.bytes_requested, disk.bytes_read)
        self.assertLessEqual(extended.streaming_max_read_request_bytes, 1024 * 1024)
        self.assertLessEqual(disk.max_request_bytes, 4 * 1024 * 1024)
        self.assertGreaterEqual(disk.unique_coverage_bytes(), candidate_size)
        self.assertLess(peak_python_bytes, 16 * 1024 * 1024)
        self.assertEqual(source_hash_before, disk.source_sha256())
        if os.environ.get("DISK_RESSURECT_TEST_METRICS") == "1":
            print(
                "LARGE_MEDIA_METRICS "
                f"logical_bytes={candidate_size} candidate_bytes_read={extended.candidate_bytes_read} "
                f"validation_bytes={extended.streaming_validation_bytes_read} "
                f"digest_bytes={extended.streaming_digest_bytes_read} "
                f"scan_bytes={extended.bytes_scanned} extraction_bytes={candidate_size} "
                f"source_bytes_requested={disk.bytes_requested} source_bytes_returned={disk.bytes_read} "
                f"discovery_source_bytes_requested={source_bytes_after_scan - extended.streaming_source_bytes_requested} "
                f"streaming_candidate_source_bytes_requested={extended.streaming_source_bytes_requested} "
                f"extraction_source_bytes_requested={disk.bytes_requested - source_bytes_after_scan} "
                f"unique_source_coverage_bytes={disk.unique_coverage_bytes()} "
                f"read_operations={disk.read_operations} "
                f"discovery_plus_candidate_read_operations={source_operations_after_scan} "
                f"candidate_max_read_request={extended.streaming_max_read_request_bytes} "
                f"max_read_request={disk.max_request_bytes} "
                f"peak_tracemalloc_bytes={peak_python_bytes} "
                f"carve_catalog_extract_wall_seconds={wall_seconds:.6f} "
                f"carve_catalog_extract_cpu_seconds={cpu_seconds:.6f}"
            )


if __name__ == "__main__":
    unittest.main()
