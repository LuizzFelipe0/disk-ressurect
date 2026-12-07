"""Deterministic structural tests for bounded MP3 recovery."""

from __future__ import annotations

import hashlib
import os
import random
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))

from infrastructure.carving.content_carver import RawContentCarver
from infrastructure.formats.candidate_readers.mp3 import read_mp3
from infrastructure.formats.contracts import CandidateReadContext
from infrastructure.formats.mp3.validator import (
    MAX_ID3_TAG_BYTES,
    parse_frame_header,
    parse_id3v2_header,
    validate_mp3_bytes,
)
from infrastructure.filesystems.ntfs.catalog_builder import CarvedCandidateCatalog, CatalogBuilder, CatalogContentValidator
from infrastructure.filesystems.ntfs.discovery.tree_builder import FileNode
from infrastructure.filesystems.ntfs.readers.content_reference_reader import NTFSContentReferenceReader
from infrastructure.filesystems.ntfs.readers.content_reference_store import NTFSContentReferenceStore
from infrastructure.recovery.extractor import Extractor
from modules.disk.entities import NTFSVolume
from modules.storage.entities import StorageSource
from test_content_carver import jpeg as _jpeg_fixture, pdf as _pdf_fixture, png as _png_fixture


def _synchsafe(value: int) -> bytes:
    return bytes((value >> 21 & 0x7F, value >> 14 & 0x7F,
                  value >> 7 & 0x7F, value & 0x7F))


def _frame_header(*, version_id=3, bitrate_index=9, sample_rate_index=0,
                  channel_mode=0, crc_present=False, padding=0):
    protection_bit = 0 if crc_present else 1
    word = (
        (0x7FF << 21) | (version_id << 19) | (1 << 17)
        | (protection_bit << 16) | (bitrate_index << 12)
        | (sample_rate_index << 10) | (padding << 9) | (channel_mode << 6)
    )
    return word.to_bytes(4, "big")


def _frame(*, version_id=3, bitrate_index=9, sample_rate_index=0,
           channel_mode=0, crc_present=False, padding=0, main_data_begin=0):
    header = _frame_header(
        version_id=version_id, bitrate_index=bitrate_index,
        sample_rate_index=sample_rate_index, channel_mode=channel_mode,
        crc_present=crc_present, padding=padding,
    )
    parsed = parse_frame_header(header).frame
    assert parsed is not None
    payload = bytearray(parsed.frame_length - 4)
    side_offset = 2 if crc_present else 0
    if version_id == 3:
        payload[side_offset] = (main_data_begin >> 1) & 0xFF
        payload[side_offset + 1] = (main_data_begin & 1) << 7
    else:
        payload[side_offset] = main_data_begin & 0xFF
    return header + bytes(payload)


def _id3v2(version=3, *, footer=False, tag_bytes=0):
    if tag_bytes:
        payload = bytes(tag_bytes)
    else:
        frame_data = b"\x00test"
        if version == 4:
            frame_size = _synchsafe(len(frame_data))
        else:
            frame_size = len(frame_data).to_bytes(4, "big")
        payload = b"TIT2" + frame_size + b"\x00\x00" + frame_data
    flags = 0x10 if footer else 0
    header = b"ID3" + bytes((version, 0, flags)) + _synchsafe(len(payload))
    if not footer:
        return header + payload
    return header + payload + b"3DI" + bytes((version, 0, flags)) + _synchsafe(len(payload))


def _stream(frames, *, leading_tag=b"", trailing_tag=b""):
    return leading_tag + b"".join(frames) + trailing_tag


class MemoryDisk:
    def __init__(self, data):
        self.data = bytearray(data)
        self.size = len(self.data)
        self.bytes_per_sector = 512
        self.reads = []

    def read_at(self, offset, size):
        self.reads.append((offset, size))
        return bytes(self.data[offset:offset + size])

    def close(self):
        return None


class FrameProfileTests(unittest.TestCase):
    def test_calculates_mpeg_1_2_and_2_5_layer_iii_frames(self):
        cases = (
            (3, 9, 44_100, 417, 1152),
            (2, 8, 22_050, 208, 576),
            (0, 8, 11_025, 417, 576),
        )
        for version, bitrate_index, sample_rate, frame_length, samples in cases:
            with self.subTest(version=version):
                parsed = parse_frame_header(_frame_header(
                    version_id=version, bitrate_index=bitrate_index,
                ))
                self.assertEqual("valid", parsed.status)
                self.assertEqual(sample_rate, parsed.frame.sample_rate)
                self.assertEqual(frame_length, parsed.frame.frame_length)
                self.assertEqual(samples, parsed.frame.samples_per_frame)

    def test_supports_cbr_and_vbr_header_chains_and_channel_mode_variations(self):
        cbr = _stream([_frame(bitrate_index=9, channel_mode=0) for _ in range(4)])
        vbr = _stream([_frame(bitrate_index=value, channel_mode=1) for value in (8, 9, 10, 8)])

        self.assertEqual("valid", validate_mp3_bytes(cbr).status)
        self.assertEqual(4, validate_mp3_bytes(vbr).frame_count)

    def test_crc_presence_is_reported_but_crc_bytes_are_not_claimed_as_verified(self):
        frames = [_frame(crc_present=True) for _ in range(3)]
        result = validate_mp3_bytes(_stream(frames))

        self.assertEqual("valid", result.status)
        self.assertTrue(parse_frame_header(frames[0]).frame.crc_present)

    def test_rejects_reserved_values_free_format_and_non_layer_three(self):
        cases = (
            (_frame_header(version_id=1), "unsupported"),
            (_frame_header(bitrate_index=0), "unsupported"),
            (_frame_header(bitrate_index=15), "invalid"),
            (_frame_header(sample_rate_index=3), "invalid"),
            (((0x7FF << 21) | (3 << 19) | (2 << 17) | (9 << 12)).to_bytes(4, "big"), "unsupported"),
        )
        for header, expected_status in cases:
            with self.subTest(expected=expected_status, header=header.hex()):
                self.assertEqual(expected_status, parse_frame_header(header).status)

    def test_requires_three_complete_consistent_frames(self):
        self.assertEqual("invalid", validate_mp3_bytes(_frame()).status)
        self.assertEqual("incomplete", validate_mp3_bytes(_stream([_frame(), _frame(), _frame()[:-1]])).status)
        self.assertEqual("invalid", validate_mp3_bytes(_stream([
            _frame(), _frame(), _frame(version_id=2),
        ])).status)

    def test_rejects_layer_three_bit_reservoir_reference_before_available_audio(self):
        dependent_first_frame = _stream([_frame(main_data_begin=1), _frame(), _frame()])
        later_missing_dependency = _stream([_frame(), _frame(main_data_begin=400), _frame()])

        self.assertEqual("invalid", validate_mp3_bytes(dependent_first_frame).status)
        self.assertEqual("invalid", validate_mp3_bytes(later_missing_dependency).status)


class ID3Tests(unittest.TestCase):
    def test_supports_bounded_id3v2_2_3_4_envelopes_and_v24_footer(self):
        for version in (2, 3, 4):
            with self.subTest(version=version):
                tag = _id3v2(version)
                self.assertEqual("valid", parse_id3v2_header(tag).status)
                self.assertEqual("valid", validate_mp3_bytes(tag + _stream([_frame()] * 3)).status)
        footer_tag = _id3v2(4, footer=True)
        self.assertEqual("valid", validate_mp3_bytes(footer_tag + _stream([_frame()] * 3)).status)
        self.assertEqual("invalid", validate_mp3_bytes(
            footer_tag[:-1] + bytes((footer_tag[-1] ^ 1,)) + _stream([_frame()] * 3),
        ).status)

    def test_supports_id3v1_and_id3less_audio(self):
        id3v1 = b"TAG" + bytes(125)
        self.assertEqual("ID3v1", validate_mp3_bytes(_stream([_frame()] * 3, trailing_tag=id3v1)).trailing_tag)
        self.assertEqual("valid", validate_mp3_bytes(_stream([_frame()] * 3)).status)
        appended_v24 = _stream([_frame()] * 3, trailing_tag=_id3v2(4, footer=True))
        self.assertEqual("ID3v2.4", validate_mp3_bytes(appended_v24).trailing_tag)

    def test_rejects_invalid_synchsafe_unsupported_version_and_oversized_tag(self):
        invalid_size = bytearray(_id3v2())
        invalid_size[8] = 0x80
        unsupported_version = b"ID3\x05\x00\x00\x00\x00\x00\x00"
        oversized_size = _synchsafe(MAX_ID3_TAG_BYTES + 1)
        oversized = b"ID3\x04\x00\x00" + oversized_size

        self.assertEqual("invalid", parse_id3v2_header(invalid_size).status)
        self.assertEqual("unsupported", parse_id3v2_header(unsupported_version).status)
        self.assertEqual("unsupported", parse_id3v2_header(oversized).status)
        self.assertNotEqual("valid", validate_mp3_bytes(b"ID3\x04\x00\x00\x00\x00\x00\x00").status)

    def test_id3v1_without_three_audio_frames_is_not_an_mp3(self):
        self.assertEqual("invalid", validate_mp3_bytes(b"TAG" + bytes(125)).status)


class MP3CandidateReaderTests(unittest.TestCase):
    def _read(self, data, *, offset=0, range_end=None, budget=None, max_file=None):
        disk = MemoryDisk(data)
        context = CandidateReadContext(
            read_at=disk.read_at,
            read_bounded=lambda start, size, end, remaining: disk.read_at(start, size)
            if start + size <= end and size <= remaining else None,
            chunk_size=512,
            max_file_bytes=max_file or len(data),
            max_decoded_png_bytes=0,
        )
        return read_mp3(context, offset, range_end or len(data), budget or len(data)), disk

    @staticmethod
    def _xing_first_frame(frame_count):
        frame = bytearray(_frame())
        marker_offset = 4 + 32
        frame[marker_offset:marker_offset + 4] = b"Xing"
        frame[marker_offset + 4:marker_offset + 8] = (1).to_bytes(4, "big")
        frame[marker_offset + 8:marker_offset + 12] = frame_count.to_bytes(4, "big")
        return bytes(frame)

    def test_reads_three_frames_from_id3_and_id3less_offsets(self):
        for prefix in (b"", _id3v2(4, footer=True)):
            with self.subTest(tagged=bool(prefix)):
                original = prefix + _stream([_frame()] * 3)
                (candidate, bytes_read, stop), disk = self._read(original)
                self.assertEqual(original, candidate)
                self.assertGreaterEqual(bytes_read, len(original))
                self.assertIsNone(stop)
                self.assertTrue(disk.reads)

    def test_stops_before_a_foreign_or_incompatible_sequence(self):
        original_frames = _stream([_frame()] * 3)
        data = original_frames + b"foreign bytes" + _stream([_frame(version_id=2)] * 3)
        candidate, _, _ = self._read(data)[0]

        self.assertEqual(original_frames, candidate)
        self.assertEqual("valid", validate_mp3_bytes(candidate).status)

    def test_rejects_single_or_two_accidental_sync_headers(self):
        rng = random.Random(0x7A)
        for count in (1, 2):
            with self.subTest(count=count):
                data = bytearray(rng.randbytes(1200))
                for index in range(count):
                    offset = 64 + index * 420
                    data[offset:offset + 4] = _frame_header()
                (candidate, _, _), _ = self._read(bytes(data))
                self.assertIsNone(candidate)

    def test_three_structurally_compatible_synthetic_frames_can_still_be_false_positive(self):
        # These are parser fixtures, not encoded audio and have no decoder evidence.
        candidate, _, _ = self._read(_stream([_frame()] * 3))[0]
        self.assertEqual("valid", validate_mp3_bytes(candidate).status)

    def test_xing_frame_count_bounds_the_observed_candidate_without_proving_identity(self):
        data = self._xing_first_frame(3) + _stream([_frame()] * 5)
        candidate, _, _ = self._read(data)[0]

        self.assertEqual(self._xing_first_frame(3) + _stream([_frame()] * 2), candidate)
        self.assertEqual("valid", validate_mp3_bytes(candidate).status)
        self.assertEqual("valid", validate_mp3_bytes(data).status)

    def test_adjacent_tagged_mp3_streams_remain_separate(self):
        first = _id3v2(4) + _stream([_frame()] * 3)
        second = _id3v2(3) + _stream([_frame(bitrate_index=8)] * 3)
        source = bytearray(first + second)
        carved = RawContentCarver(MemoryDisk(source), chunk_size=512).scan(((0, len(source)),))

        self.assertEqual([first, second], [item.data for item in carved.files])

    def test_vbri_marker_does_not_supply_an_unvalidated_frame_count(self):
        first = bytearray(_frame())
        first[4 + 32:4 + 36] = b"VBRI"
        data = bytes(first) + _stream([_frame()] * 4)
        candidate, _, _ = self._read(data)[0]
        self.assertEqual(data, candidate)

    def test_false_synchronization_patterns_are_bounded_and_not_published(self):
        data = bytearray(4096)
        data[100:104] = _frame_header()
        data[517:521] = _frame_header()
        disk = MemoryDisk(data)

        result = RawContentCarver(disk, chunk_size=512).scan(((0, len(data)),))
        stats = next(item for item in result.format_stats if item.extension == ".mp3")

        self.assertEqual((), result.files)
        self.assertEqual(2, stats.candidates_examined)
        self.assertLessEqual(stats.candidate_bytes_read, 2 * 3 * len(_frame()))

    def test_random_and_mixed_media_bytes_do_not_publish_mp3_false_candidates(self):
        rng = random.Random(0x7A11)
        noise = bytearray(rng.randbytes(256))
        noise[31:35] = _frame_header()
        noise[173:177] = _frame_header(version_id=2)
        source = bytes(noise) + _jpeg_fixture() + _png_fixture() + _pdf_fixture()

        result = RawContentCarver(MemoryDisk(source), chunk_size=512).scan(((0, len(source)),))
        stats = next(item for item in result.format_stats if item.extension == ".mp3")

        self.assertEqual({".jpg", ".png", ".pdf"}, {item.extension for item in result.files})
        self.assertEqual(0, stats.files_found)
        self.assertLessEqual(stats.candidates_examined, 64)
        self.assertLessEqual(stats.candidate_bytes_read, 64 * 2 * len(_frame()))

    def test_candidate_amplification_stops_at_registry_cap(self):
        data = bytearray(65 * 512)
        for offset in range(0, len(data), 512):
            data[offset:offset + 4] = _frame_header()
        result = RawContentCarver(MemoryDisk(data), chunk_size=512).scan(((0, len(data)),))
        stats = next(item for item in result.format_stats if item.extension == ".mp3")

        self.assertEqual(64, stats.candidates_examined)
        self.assertTrue(stats.candidate_limit_reached)
        self.assertEqual((), result.files)

    def test_candidate_monotonic_time_budget_is_injectable(self):
        data = _stream([_frame()] * 3)
        disk = MemoryDisk(data)
        ticks = iter((0.0, 0.2, 0.4, 0.6, 0.8))
        context = CandidateReadContext(
            read_at=disk.read_at,
            read_bounded=lambda *_args: None,
            chunk_size=512,
            max_file_bytes=len(data),
            max_decoded_png_bytes=0,
            monotonic=lambda: next(ticks),
            max_candidate_seconds=0.5,
        )

        candidate, _, stop = read_mp3(context, 0, len(data), len(data))

        self.assertIsNone(candidate)
        self.assertEqual("time_budget", stop)

    def test_candidate_read_budget_and_file_limit_stop_without_claiming_full_file(self):
        data = _stream([_frame()] * 5)
        candidate, bytes_read, stop = self._read(data, budget=100)[0]
        self.assertIsNone(candidate)
        self.assertEqual("candidate_budget", stop)
        self.assertLessEqual(bytes_read, 100)

        candidate, _, stop = self._read(data, max_file=len(data) - 1)[0]
        self.assertIsNone(candidate)
        self.assertEqual("file_size", stop)

    def test_raw_carver_finds_id3less_mp3_across_scan_chunk_boundary(self):
        original = _stream([_frame()] * 4)
        source = bytearray(4096)
        source[511:511 + len(original)] = original
        disk = MemoryDisk(source)

        result = RawContentCarver(disk, chunk_size=512).scan(((0, disk.size),))

        self.assertEqual([(511, ".mp3", original)], [
            (item.offset, item.extension, item.data) for item in result.files
        ])
        mp3_stats = [item for item in result.format_stats if item.extension == ".mp3"]
        self.assertEqual(1, len(mp3_stats))
        self.assertEqual(1, mp3_stats[0].candidates_examined)


class MP3WorkflowTests(unittest.TestCase):
    def _extract(self, source, nodes, store, disk, volume):
        reader = NTFSContentReferenceReader(lambda _source: disk, store)
        extractor = Extractor(source, nodes, content_reader=reader)
        extractor.set_filters({".mp3"}, min_kb=0)
        output_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        with tempfile.TemporaryDirectory(dir=output_root) as destination:
            recovered = extractor.extract(destination)
            output_files = list(Path(destination).rglob("*.mp3"))
            outputs = [(path.name, path.read_bytes()) for path in output_files]
            return recovered, extractor.results, outputs

    def test_ntfs_metadata_catalog_and_extraction_recover_nonresident_mp3_exactly(self):
        original = _id3v2(3) + _stream([_frame(bitrate_index=index) for index in (9, 8, 9)])
        cluster_size = 4096
        lcn = 3
        source_bytes = bytearray(64 * 1024)
        source_bytes[lcn * cluster_size:lcn * cluster_size + len(original)] = original
        disk = MemoryDisk(source_bytes)
        source = StorageSource("synthetic-mp3-source", "raw_image", "in-memory fixture", len(source_bytes), 512)
        volume = NTFSVolume(0, 1, 0, len(source_bytes), 512, cluster_size, 1024, 0, 0, (), source_id=source.source_id)
        record = SimpleNamespace(
            name="test-track.mp3", file_size=len(original), is_dir=False, is_allocated=False,
            data_is_complete=True, resident_data=None, data_runs=((lcn, 1),), raw_data=b"",
            is_valid=True, index=42, sequence_number=2, mft_offset=1024,
            is_metadata_consistent=True, data_attribute_flags=0, data_unsupported_reason=None,
            data_extent_resolution=None, data_extent_count=1,
            data_extent_resolution_reason=None, named_data_streams={}, original_path="Music/test-track.mp3",
        )
        source_node = FileNode(record)
        source_node.full_path = "Music/test-track.mp3"
        validator = CatalogContentValidator(disk, 0, len(source_bytes), cluster_size)
        self.assertEqual("signature_match", validator.validate(record).status)

        store = NTFSContentReferenceStore()
        builder = CatalogBuilder(content_reference_store=store)
        catalog = builder._to_recovery_catalog(
            {42: source_node}, [source_node], source, volume, "synthetic-volume",
        )
        candidate_node = next(iter(catalog.file_nodes))
        self.assertIn(".mp3", CatalogBuilder.supported_extensions())
        self.assertEqual("validated", candidate_node.candidate.integrity_state)

        recovered, results, files = self._extract(source, catalog.nodes, store, disk, volume)
        self.assertEqual(1, recovered)
        self.assertEqual("recovered", results[0].status)
        self.assertEqual(1, len(files))
        self.assertEqual(original, files[0][1])
        self.assertEqual(hashlib.sha256(original).hexdigest(), hashlib.sha256(files[0][1]).hexdigest())
        self.assertEqual(original, bytes(disk.data[lcn * cluster_size:lcn * cluster_size + len(original)]))

    def test_carving_catalog_and_safe_extraction_preserve_unknown_historical_integrity(self):
        original = _stream([_frame()] * 4)
        source_bytes = bytearray(4096)
        source_bytes[512:512 + len(original)] = original
        disk = MemoryDisk(source_bytes)
        source = StorageSource("synthetic-carve-source", "raw_image", "in-memory fixture", len(source_bytes), 512)
        volume = NTFSVolume(0, 1, 0, len(source_bytes), 512, 4096, 1024, 0, 0, (), source_id=source.source_id)
        carved = RawContentCarver(disk, chunk_size=512).scan(((0, disk.size),))
        store = NTFSContentReferenceStore()
        builder = CatalogBuilder(content_reference_store=store)
        # The NTFS adapter's existing candidate catalog is exercised directly.
        # Its source tree is attached to a small builder object to avoid disk/MFT setup.
        candidate_catalog_builder = SimpleNamespace(nodes={}, root_nodes=[])
        CarvedCandidateCatalog(candidate_catalog_builder, disk.size).add(
            carved.files, ("Lost_Files_DeepScan", "ContentCarving"),
        )
        catalog = builder._to_recovery_catalog(
            candidate_catalog_builder.nodes, candidate_catalog_builder.root_nodes,
            source, volume, "synthetic-volume",
        )
        candidate_node = next(iter(catalog.file_nodes))
        self.assertEqual("unknown", candidate_node.candidate.integrity_state)
        self.assertEqual("content_carving", candidate_node.candidate.evidence[0].kind)

        recovered, results, files = self._extract(source, catalog.nodes, store, disk, volume)
        self.assertEqual(1, recovered)
        self.assertEqual("recovered", results[0].status)
        self.assertEqual(original, files[0][1])
        self.assertEqual(hashlib.sha256(original).hexdigest(), hashlib.sha256(files[0][1]).hexdigest())

    def test_extraction_rejects_invalid_or_overwritten_mp3_without_publishing(self):
        source = StorageSource("invalid-mp3-source", "raw_image", "memory", 4096, 512)
        bad_content = b"ID3\x04\x00\x00\x00\x00\x00\x00" + bytes(200)
        candidate_id = hashlib.sha256(b"invalid-mp3").hexdigest()
        from modules.catalog.entities import CatalogNode
        from modules.recovery.entities import ContentReference, RecoveryCandidate

        reference = ContentReference(candidate_id, source.source_id, len(bad_content), hashlib.sha256(bad_content).hexdigest())
        candidate = RecoveryCandidate(
            candidate_id, source.source_id, "volume", "invalid.mp3", "invalid.mp3",
            len(bad_content), "synthetic", ("ntfs_metadata",), (),
            integrity_state="unknown", recoverability="recoverable", content_reference=reference,
        )
        node = CatalogNode(candidate_id, "invalid.mp3", "invalid.mp3", False, len(bad_content), candidate)
        store = NTFSContentReferenceStore()
        record = SimpleNamespace(file_size=len(bad_content), resident_data=bad_content, data_runs=(), data_is_complete=True)
        store.register(candidate_id, source, NTFSVolume(0, 1, 0, 4096, 512, 4096, 1024, 0, 0, ()), SimpleNamespace(record=record))
        reader = NTFSContentReferenceReader(lambda _source: MemoryDisk(bytes(4096)), store)
        extractor = Extractor(source, {node.node_id: node}, content_reader=reader)
        extractor.set_filters({".mp3"}, min_kb=0)
        output_root = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
        with tempfile.TemporaryDirectory(dir=output_root) as destination:
            self.assertEqual(0, extractor.extract(destination))
            self.assertEqual("invalid_container", extractor.results[0].status)
            self.assertEqual([], list(Path(destination).iterdir()))


if __name__ == "__main__":
    unittest.main()
