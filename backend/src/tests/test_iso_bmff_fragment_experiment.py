"""Test-only evidence about ISO-BMFF logical offsets and physical fragments."""

from __future__ import annotations

import hashlib
import os
import struct
import sys
import tempfile
import tracemalloc
import unittest
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from infrastructure.carving.content_carver import RawContentCarver
from infrastructure.formats.additional import validate_additional_candidate
from infrastructure.filesystems.ntfs.catalog_builder import CarvedContentRecord
from infrastructure.filesystems.ntfs.readers.content_reference_reader import NTFSContentReferenceReader
from infrastructure.filesystems.ntfs.readers.content_reference_store import NTFSContentReferenceStore
from infrastructure.recovery.extractor import Extractor
from modules.catalog.entities import CatalogNode
from modules.recovery.entities import ContentReference, RecoveryCandidate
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


class IsoBmffFragmentEvidenceExperimentTests(unittest.TestCase):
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
        self.assertEqual(len(original), stats[".mp4"].candidate_bytes_read)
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

    def test_bounded_33_mib_candidate_streams_from_source_after_cataloging(self):
        sample_size = 33 * 1024 * 1024
        sample = bytes(sample_size)
        original, _sample_offset = _movie(sample)
        del sample
        expected_sha256 = hashlib.sha256(original).hexdigest()
        disk = _MemoryDisk(original)

        default = RawContentCarver(disk).scan(((0, len(original)),))
        default_stats = {item.extension: item for item in default.format_stats}[".mp4"]
        self.assertEqual((), tuple(item for item in default.files if item.extension == ".mp4"))
        self.assertTrue(default_stats.file_size_limit_reached)

        candidate_limit = 40 * 1024 * 1024
        disk.bytes_read = disk.bytes_requested = disk.read_operations = 0
        tracemalloc.start()
        extended = RawContentCarver(
            disk,
            max_file_bytes=candidate_limit,
            max_total_file_bytes=candidate_limit,
            max_candidate_read_bytes=candidate_limit,
            max_candidate_read_bytes_per_format=candidate_limit,
            max_scan_bytes=len(original),
            max_files=1,
        ).scan(((0, len(original)),))
        _current_bytes, peak_python_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        movies = [item for item in extended.files if item.extension == ".mp4"]
        self.assertEqual(1, len(movies))
        carved = movies[0]
        self.assertEqual(len(original), carved.size_bytes)
        self.assertEqual(len(original), extended.candidate_bytes_read)
        self.assertLess(peak_python_bytes, 256 * 1024 * 1024)

        source = StorageSource(
            "synthetic-large-source", "raw_image", "synthetic source", disk.size, 512,
        )
        volume = SimpleNamespace(partition_offset=0, partition_size=disk.size)
        candidate_id = "synthetic-large-movie"
        content_digest = hashlib.sha256(carved.data).hexdigest()
        reference = ContentReference(candidate_id, source.source_id, len(carved.data), content_digest)
        record = CarvedContentRecord(
            index=-1,
            offset=carved.offset,
            name=f"Carved_{carved.offset:016X}.mp4",
            resident_data=carved.data,
            file_size=len(carved.data),
            raw_source_ranges=((carved.offset, carved.offset + len(carved.data)),),
        )
        store = NTFSContentReferenceStore()
        store.begin_catalog()
        store.register(candidate_id, source, volume, SimpleNamespace(record=record))
        store.commit_catalog()
        _stored_source, _stored_volume, stored_node = store.resolve(candidate_id)
        self.assertIsNone(stored_node.record.resident_data)
        bytes_read_before_extraction = disk.bytes_read

        recovery_candidate = RecoveryCandidate(
            candidate_id=candidate_id,
            source_id=source.source_id,
            volume_id="synthetic-volume",
            name=record.name,
            original_path=record.name,
            size_bytes=reference.size_bytes,
            filesystem_id="ntfs",
            discovery_methods=("content_carving",),
            evidence=(),
            integrity_state="validated",
            recoverability="recoverable",
            content_reference=reference,
        )
        node = CatalogNode(candidate_id, record.name, record.name, False, len(carved.data), recovery_candidate)
        extractor = Extractor(
            source,
            (node,),
            content_reader=NTFSContentReferenceReader(lambda _source: disk, store),
        )
        extractor.set_filters(exts=[".mp4"], min_kb=0)
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        with tempfile.TemporaryDirectory(dir=repo_root) as output_directory:
            recovered_count = extractor.extract(output_directory, (node,))
            self.assertEqual(1, recovered_count)
            recovered_path = os.path.join(output_directory, record.name)
            digest = hashlib.sha256()
            with open(recovered_path, "rb") as recovered_file:
                for chunk in iter(lambda: recovered_file.read(1024 * 1024), b""):
                    digest.update(chunk)
            self.assertEqual(expected_sha256, digest.hexdigest())

        self.assertEqual(len(original), reference.size_bytes)
        self.assertEqual(len(original), disk.bytes_read - bytes_read_before_extraction)
        self.assertEqual(expected_sha256, hashlib.sha256(disk.data).hexdigest())
        if os.environ.get("DISK_RESSURECT_TEST_METRICS") == "1":
            print(
                "LARGE_MEDIA_METRICS "
                f"logical_bytes={len(original)} candidate_bytes_read={extended.candidate_bytes_read} "
                f"scan_bytes={extended.bytes_scanned} extraction_bytes={len(original)} "
                f"source_bytes_requested={disk.bytes_requested} source_bytes_returned={disk.bytes_read} "
                f"unique_source_coverage_bytes={len(original)} read_operations={disk.read_operations} "
                f"peak_tracemalloc_bytes={peak_python_bytes}"
            )


if __name__ == "__main__":
    unittest.main()
