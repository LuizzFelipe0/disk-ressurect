import hashlib
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from modules.disk.entities import NTFSVolume
from modules.recovery.entities import ContentReadError
from infrastructure.filesystems.ntfs.readers.file_content_reader import NTFSFileContentReader
from infrastructure.filesystems.ntfs.mft.data_extent_resolver import MFTDataExtentResolver
from infrastructure.filesystems.ntfs.mft.parser import MFTRecord
from infrastructure.filesystems.ntfs.catalog_builder import CatalogBuilder
from infrastructure.filesystems.ntfs.readers.content_reference_reader import NTFSContentReferenceReader
from modules.catalog.mapper import CatalogMapper
from helpers import make_recovery_workflow, make_record as build_raw_mft_record


def resident_attribute(attribute_type, content, attribute_id):
    length = (24 + len(content) + 7) & ~7
    attribute = bytearray(length)
    struct.pack_into("<II", attribute, 0, attribute_type, length)
    struct.pack_into("<H", attribute, 14, attribute_id)
    struct.pack_into("<I", attribute, 16, len(content))
    struct.pack_into("<H", attribute, 20, 24)
    attribute[24:24 + len(content)] = content
    return attribute


def nonresident_data_attribute(
    lowest_vcn, highest_vcn, lcn, file_size, attribute_id, flags=0,
    allocated_size=None,
):
    runlist = bytes((0x11, highest_vcn - lowest_vcn + 1, lcn, 0))
    length = (64 + len(runlist) + 7) & ~7
    attribute = bytearray(length)
    struct.pack_into("<II", attribute, 0, 0x80, length)
    struct.pack_into("<H", attribute, 12, flags)
    attribute[8] = 1
    struct.pack_into("<H", attribute, 14, attribute_id)
    struct.pack_into("<QQ", attribute, 16, lowest_vcn, highest_vcn)
    struct.pack_into("<H", attribute, 32, 64)
    if allocated_size is None:
        allocated_size = (highest_vcn - lowest_vcn + 1) * 4
    struct.pack_into("<Q", attribute, 40, allocated_size)
    struct.pack_into("<Q", attribute, 48, file_size)
    attribute[64:64 + len(runlist)] = runlist
    return attribute


def attribute_list_entry(record_number, sequence_number, lowest_vcn, attribute_id=3):
    entry = bytearray(32)
    struct.pack_into("<I H B B Q Q H", entry, 0, 0x80, 32, 0, 26, lowest_vcn,
                     (sequence_number << 48) | record_number, attribute_id)
    return entry


def make_record(index, sequence, attrs, *, base_reference=0, name="photo.jpg"):
    raw = bytearray(1024)
    raw[:4] = b"FILE"
    struct.pack_into("<HH", raw, 4, 0x30, 3)
    struct.pack_into("<H", raw, 16, sequence)
    raw[0x30:0x36] = b"\xAA\xBB\0\0\0\0"
    raw[510:512] = b"\xAA\xBB"
    raw[1022:1024] = b"\xAA\xBB"
    attr_offset = 0x38
    struct.pack_into("<HH", raw, 20, attr_offset, 1)
    struct.pack_into("<Q", raw, 32, base_reference)
    struct.pack_into("<I", raw, 44, index)

    file_name = bytearray(66 + len(name.encode("utf-16le")))
    struct.pack_into("<Q", file_name, 0, 5)
    file_name[64] = len(name)
    file_name[65] = 1
    file_name[66:] = name.encode("utf-16le")
    attributes = resident_attribute(0x30, file_name, 1) + b"".join(attrs)
    attributes += struct.pack("<I", 0xFFFFFFFF)
    attributes += bytes((-len(attributes)) % 8)
    raw[attr_offset:attr_offset + len(attributes)] = attributes
    struct.pack_into("<I", raw, 24, attr_offset + len(attributes))
    return MFTRecord(raw, index, record_size=1024)


def make_fragmented_records(
    *, extension_sequence=9, listed_extension_sequence=None,
    extension_vcns=(1, 1), extension_lcn=20, flags=0, extension_flags=None,
    file_size=8, allocated_size=None, name="photo.jpg",
):
    base_index, base_sequence = 42, 7
    extension_index = 43
    entries = (
        attribute_list_entry(base_index, base_sequence, 0),
        attribute_list_entry(
            extension_index,
            extension_sequence if listed_extension_sequence is None else listed_extension_sequence,
            extension_vcns[0],
        ),
    )
    base_reference = (base_sequence << 48) | base_index
    base = make_record(
        base_index,
        base_sequence,
        [resident_attribute(0x20, b"".join(entries), 2),
         nonresident_data_attribute(
             0, 0, 10, file_size, 3, flags, allocated_size,
         )], name=name,
    )
    extension = make_record(
        extension_index,
        extension_sequence,
        [nonresident_data_attribute(
            extension_vcns[0], extension_vcns[1], extension_lcn, file_size, 3,
            flags if extension_flags is None else extension_flags,
            allocated_size,
        )],
        base_reference=base_reference,
        name="extension",
    )
    return base, extension


def serialize_record(record):
    """Restore the update-sequence words expected at on-disk sector tails."""
    raw = bytearray(record.raw_data)
    usa_offset, usa_count = struct.unpack_from("<HH", raw, 4)
    for index in range(1, usa_count):
        sector_end = index * 512 - 2
        raw[sector_end:sector_end + 2] = raw[usa_offset:usa_offset + 2]
    return bytes(raw)


def mark_record_deleted(raw_record):
    deleted = bytearray(raw_record)
    struct.pack_into("<H", deleted, 22, 0)
    return bytes(deleted)


class FakeDisk:
    def __init__(self, data):
        self.data = bytearray(data)

    def read_at(self, offset, size):
        return bytes(self.data[offset:offset + size])

    @property
    def size(self):
        return len(self.data)

    def close(self):
        pass


class SafeDestination:
    def validate_source(self, _path, _source):
        return None


class MFTDataExtentResolverTests(unittest.TestCase):
    def test_deleted_fragmented_mp4_recovers_through_ntfs_catalog_and_extractor(self):
        def box(kind, payload):
            return struct.pack(">I4s", len(payload) + 8, kind) + payload

        def fullbox(kind, payload):
            return box(kind, b"\x00" * 4 + payload)

        ftyp = box(b"ftyp", b"isom\x00\x00\x00\x00isom")
        stsd = fullbox(b"stsd", struct.pack(">I", 1) + box(b"avc1", bytes(78)))
        stts = fullbox(b"stts", struct.pack(">III", 1, 1, 1))
        stsc = fullbox(b"stsc", struct.pack(">IIII", 1, 1, 1, 1))
        media_bytes = 600 - len(ftyp) - 40 - len(stsd) - len(stts) - len(stsc) - 20 - 20 - 8
        stsz = fullbox(b"stsz", struct.pack(">II", media_bytes, 1))
        tables = stsd + stts + stsc + stsz
        moov_size = 40 + len(tables) + 20
        stco = fullbox(b"stco", struct.pack(">II", 1, len(ftyp) + moov_size + 8))
        moov = box(b"moov", box(b"trak", box(b"mdia", box(b"minf", box(b"stbl", tables + stco)))))
        expected_content = ftyp + moov + b"\x00\x00\x00\x00mdat" + bytes(media_bytes)
        self.assertEqual(600, len(expected_content))
        self.assertEqual(b"ftyp", expected_content[4:8])

        base, extension = make_fragmented_records(
            file_size=len(expected_content), allocated_size=1024, name="fragmented.mp4",
        )
        disk_image = bytearray(40_960)
        mft_offset = 20_480
        disk_image[mft_offset:mft_offset + 1024] = mark_record_deleted(serialize_record(base))
        disk_image[mft_offset + 1024:mft_offset + 2048] = mark_record_deleted(serialize_record(extension))
        first_run = 4096 + 10 * 512
        second_run = 4096 + 20 * 512
        disk_image[first_run:first_run + 512] = expected_content[:512]
        disk_image[second_run:second_run + 88] = expected_content[512:]
        volume = NTFSVolume(
            3, 1, 4096, 32_768, 512, 512, 1024, mft_offset, 2048,
            ((mft_offset, 2, 42),),
        )
        builder = CatalogBuilder(lambda _disk_number: FakeDisk(disk_image))
        snapshot = builder.build(volume)
        node = next(iter(snapshot.catalog.nodes.values()))
        self.assertEqual("deleted", node.candidate.deletion_state)
        self.assertEqual(((10, 1), (20, 1)), tuple(
            builder.content_reference_store.resolve(
                node.candidate.content_reference.reference_id,
            )[2].record.data_runs
        ))

        with tempfile.TemporaryDirectory() as output_directory:
            result = make_recovery_workflow(
                output_guard=SafeDestination(),
                content_reader_factory=lambda _source: NTFSContentReferenceReader(
                    lambda _source: FakeDisk(disk_image), builder.content_reference_store,
                ),
            ).extract_selection(snapshot, (node,), output_directory, (".mp4",))
            recovered = list(Path(output_directory).rglob("*.mp4"))
            self.assertEqual(1, result.recovered_count)
            self.assertEqual(1, len(recovered))
            self.assertEqual(expected_content, recovered[0].read_bytes())
            self.assertEqual(
                hashlib.sha256(expected_content).hexdigest(),
                hashlib.sha256(recovered[0].read_bytes()).hexdigest(),
            )

        # Corrupt the sample chunk's logical offset in the independent fixture;
        # structural validation must fail closed and avoid publishing output.
        stco = expected_content.index(b"stco")
        disk_image[first_run + stco + 12:first_run + stco + 16] = b"\xff" * 4
        with tempfile.TemporaryDirectory() as output_directory:
            result = make_recovery_workflow(
                output_guard=SafeDestination(),
                content_reader_factory=lambda _source: NTFSContentReferenceReader(
                    lambda _source: FakeDisk(disk_image), builder.content_reference_store,
                ),
            ).extract_selection(snapshot, (node,), output_directory, (".mp4",))
            self.assertEqual(0, result.recovered_count)
            self.assertEqual("invalid_container", result.results[0].status)
            self.assertEqual([], list(Path(output_directory).rglob("*.mp4")))

    def test_resolves_exact_base_and_extension_generations_into_ordered_runs(self):
        base, extension = make_fragmented_records()

        result = MFTDataExtentResolver().resolve(
            base, (base, extension), cluster_size=4, volume_size_bytes=128,
        )

        self.assertEqual("resolved", result.status)
        self.assertEqual(((10, 1), (20, 1)), result.data_runs)
        self.assertEqual(2, result.extent_count)
        self.assertEqual(8, result.file_size)

    def test_resolved_runs_stream_fragmented_file_in_logical_order(self):
        base, extension = make_fragmented_records()
        result = MFTDataExtentResolver().resolve(
            base, (base, extension), cluster_size=4, volume_size_bytes=128,
        )
        disk = FakeDisk(bytes(128))
        disk.data[40:44] = b"head"
        disk.data[80:84] = b"tail"
        base.data_runs = result.data_runs
        base.data_is_complete = result.status == "resolved"

        content = b"".join(NTFSFileContentReader(
            disk, 0, 4, volume_size_bytes=128,
        ).iter_chunks(type("Node", (), {"record": base})()))

        self.assertEqual(b"headtail", content)

    def test_stale_extension_sequence_is_inconclusive(self):
        base, extension = make_fragmented_records(
            extension_sequence=10, listed_extension_sequence=9,
        )

        result = MFTDataExtentResolver().resolve(
            base, (base, extension), cluster_size=4, volume_size_bytes=128,
        )

        self.assertEqual("inconclusive", result.status)
        self.assertEqual("missing_or_ambiguous_extent_record_generation", result.reason)
        self.assertFalse(base.data_is_complete)

    def test_vcn_gap_is_not_promoted_to_a_complete_runlist(self):
        base, extension = make_fragmented_records(extension_vcns=(2, 2))

        result = MFTDataExtentResolver().resolve(
            base, (base, extension), cluster_size=4, volume_size_bytes=128,
        )

        self.assertEqual("inconclusive", result.status)
        self.assertEqual("data_extent_vcn_gap_or_overlap", result.reason)

    def test_extent_outside_volume_is_rejected(self):
        base, extension = make_fragmented_records(extension_lcn=32)

        result = MFTDataExtentResolver().resolve(
            base, (base, extension), cluster_size=4, volume_size_bytes=128,
        )

        self.assertEqual("inconclusive", result.status)
        self.assertEqual("data_extent_outside_selected_volume", result.reason)

    def test_extent_count_limit_is_enforced(self):
        base, extension = make_fragmented_records()

        class OneExtentResolver(MFTDataExtentResolver):
            MAX_DATA_EXTENTS = 1

        result = OneExtentResolver().resolve(
            base, (base, extension), cluster_size=4, volume_size_bytes=128,
        )

        self.assertEqual("inconclusive", result.status)
        self.assertEqual("data_extent_count_outside_supported_bounds", result.reason)

    def test_compressed_and_encrypted_attribute_list_extents_are_rejected(self):
        for flag, reason in (
            (0x0001, "compressed_data_is_unsupported"),
            (0x4000, "encrypted_data_is_unsupported"),
        ):
            with self.subTest(flag=flag):
                base, extension = make_fragmented_records(flags=flag)
                result = MFTDataExtentResolver().resolve(
                    base, (base, extension), cluster_size=4, volume_size_bytes=128,
                )
                self.assertEqual("inconclusive", result.status)
                self.assertEqual(reason, result.reason)

    def test_sparse_flag_is_preserved_and_extent_flags_must_match(self):
        base, extension = make_fragmented_records(flags=0x8000)
        result = MFTDataExtentResolver().resolve(
            base, (base, extension), cluster_size=4, volume_size_bytes=128,
        )
        self.assertEqual("resolved", result.status)
        self.assertEqual(0x8000, result.data_attribute_flags)

        base, extension = make_fragmented_records(flags=0, extension_flags=0x8000)
        result = MFTDataExtentResolver().resolve(
            base, (base, extension), cluster_size=4, volume_size_bytes=128,
        )
        self.assertEqual("inconclusive", result.status)
        self.assertEqual("data_extent_attribute_flags_differ", result.reason)

    def test_catalog_and_extractor_recover_fragmented_deleted_file_without_listing_extension(self):
        base, extension = make_fragmented_records(
            file_size=600, allocated_size=1024,
        )
        disk_image = bytearray(40_960)
        mft_offset = 20_480
        first_fragment_offset = 4096 + 10 * 512
        second_fragment_offset = 4096 + 20 * 512
        disk_image[mft_offset:mft_offset + 1024] = mark_record_deleted(
            serialize_record(base),
        )
        disk_image[mft_offset + 1024:mft_offset + 2048] = mark_record_deleted(
            serialize_record(extension),
        )
        expected_content = b"\xff\xd8\xff\xe0" + bytes(594) + b"\xff\xd9"
        disk_image[first_fragment_offset:first_fragment_offset + 512] = expected_content[:512]
        disk_image[second_fragment_offset:second_fragment_offset + 88] = expected_content[512:]
        self.assertEqual(expected_content[:512], disk_image[first_fragment_offset:first_fragment_offset + 512])
        self.assertEqual(expected_content[512:], disk_image[second_fragment_offset:second_fragment_offset + 88])
        volume = NTFSVolume(
            3, 1, 4096, 32_768, 512, 512, 1024, mft_offset, 2048,
            ((mft_offset, 2, 42),),
        )

        builder = CatalogBuilder(lambda _disk_number: FakeDisk(disk_image))
        snapshot = builder.build(volume)

        self.assertEqual(1, len(snapshot.catalog.nodes))
        node = next(iter(snapshot.catalog.nodes.values()))
        self.assertEqual("deleted", node.candidate.deletion_state)
        _source, _volume, legacy_node = builder.content_reference_store.resolve(
            node.candidate.content_reference.reference_id,
        )
        self.assertFalse(hasattr(legacy_node.record, "raw_data"))
        self.assertEqual(((10, 1), (20, 1)), tuple(legacy_node.record.data_runs))
        self.assertTrue(legacy_node.record.data_is_complete)
        self.assertTrue(legacy_node.record.is_metadata_consistent)
        self.assertEqual("resolved", legacy_node.record.data_extent_resolution)
        self.assertEqual(2, legacy_node.record.data_extent_count)
        mapped = CatalogMapper.node(node, {id(node): "file-42"}).to_dict()
        self.assertEqual("resolved", mapped["dataExtentResolution"])
        self.assertEqual(2, mapped["dataExtentCount"])

        with tempfile.TemporaryDirectory() as output_directory:
            result = make_recovery_workflow(
                output_guard=SafeDestination(),
                content_reader_factory=lambda _source: NTFSContentReferenceReader(
                    lambda _source: FakeDisk(disk_image), builder.content_reference_store,
                ),
            ).extract_selection(
                snapshot, (node,), output_directory, (".jpg",),
            )

            self.assertEqual(1, result.recovered_count)
            recovered_files = list(Path(output_directory).rglob("*.jpg"))
            self.assertEqual(1, len(recovered_files))
            self.assertEqual(expected_content, recovered_files[0].read_bytes())
            self.assertEqual(
                "ba03748a98866bd8e2de48bae8de21aa7a03962ca05c8fa744ae33d4dd7397d6",
                hashlib.sha256(recovered_files[0].read_bytes()).hexdigest(),
            )

    def test_catalog_and_extractor_recover_deleted_resident_data_exactly(self):
        expected_content = b"\xff\xd8\xff\xe0\x00\x04\x00\x00"
        disk_image = bytearray(16_384)
        disk_image[4096:5120] = mark_record_deleted(build_raw_mft_record(
            name="known.jpg", payload=expected_content, record_number=42,
        ))
        volume = NTFSVolume(
            3, 1, 4096, 8192, 512, 512, 1024, 4096, 1024, ((4096, 1, 42),),
        )
        builder = CatalogBuilder(lambda _disk_number: FakeDisk(disk_image))
        snapshot = builder.build(volume)
        node = next(iter(snapshot.catalog.nodes.values()))
        self.assertEqual("deleted", node.candidate.deletion_state)
        _source, _volume, retained = builder.content_reference_store.resolve(
            node.candidate.content_reference.reference_id,
        )
        self.assertIsNotNone(retained.record.resident_data)

        with tempfile.TemporaryDirectory() as output_directory:
            result = make_recovery_workflow(
                output_guard=SafeDestination(),
                content_reader_factory=lambda _source: NTFSContentReferenceReader(
                    lambda _source: FakeDisk(disk_image), builder.content_reference_store,
                ),
            ).extract_selection(snapshot, (node,), output_directory, (".jpg",))
            recovered = list(Path(output_directory).rglob("*.jpg"))
            self.assertEqual(1, result.recovered_count)
            self.assertEqual(expected_content, recovered[0].read_bytes())
            self.assertEqual(
                "23152d769db932c421eb357d26dcbbe768bff0cb72f8042e5906c19c7f64e5d9",
                hashlib.sha256(recovered[0].read_bytes()).hexdigest(),
            )

    def test_extractor_rejects_zeroed_deleted_resident_data_without_publishing(self):
        zeroed_content = bytes(8)
        disk_image = bytearray(16_384)
        disk_image[4096:5120] = mark_record_deleted(build_raw_mft_record(
            name="known.jpg", payload=zeroed_content, record_number=42,
        ))
        volume = NTFSVolume(
            3, 1, 4096, 8192, 512, 512, 1024, 4096, 1024, ((4096, 1, 42),),
        )
        builder = CatalogBuilder(lambda _disk_number: FakeDisk(disk_image))
        snapshot = builder.build(volume)
        node = next(iter(snapshot.catalog.nodes.values()))
        self.assertEqual("deleted", node.candidate.deletion_state)
        _source, _volume, retained = builder.content_reference_store.resolve(
            node.candidate.content_reference.reference_id,
        )
        self.assertIsNotNone(retained.record.resident_data)
        self.assertEqual(
            "af5570f5a1810b7af78caf4bc70a660f0df51e42baf91d4de5b2328de0e83dfc",
            hashlib.sha256(zeroed_content).hexdigest(),
        )

        with tempfile.TemporaryDirectory() as output_directory:
            result = make_recovery_workflow(
                output_guard=SafeDestination(),
                content_reader_factory=lambda _source: NTFSContentReferenceReader(
                    lambda _source: FakeDisk(disk_image), builder.content_reference_store,
                ),
            ).extract_selection(snapshot, (node,), output_directory, (".jpg",))
            self.assertEqual(0, result.recovered_count)
            self.assertEqual("signature_mismatch", result.results[0].status)
            self.assertEqual([], list(Path(output_directory).rglob("*")))

    def test_catalog_keeps_stale_extent_inconclusive_and_not_recoverable(self):
        base, extension = make_fragmented_records(
            extension_sequence=10, listed_extension_sequence=9,
        )
        disk_image = bytearray(16_384)
        disk_image[4096:5120] = serialize_record(base)
        disk_image[5120:6144] = serialize_record(extension)
        volume = NTFSVolume(
            3, 1, 4096, 8192, 512, 4, 1024, 4096, 2048, ((4096, 2, 42),),
        )

        builder = CatalogBuilder(lambda _disk_number: FakeDisk(disk_image))
        snapshot = builder.build(volume)
        self.assertEqual(1, len(snapshot.catalog.nodes))
        node = next(iter(snapshot.catalog.nodes.values()))
        _source, _volume, legacy_node = builder.content_reference_store.resolve(
            node.candidate.content_reference.reference_id,
        )
        self.assertFalse(hasattr(legacy_node.record, "raw_data"))
        record = legacy_node.record
        self.assertFalse(record.data_is_complete)
        self.assertTrue(record.is_metadata_consistent)
        self.assertEqual("inconclusive", record.data_extent_resolution)
        self.assertEqual("missing_or_ambiguous_extent_record_generation",
                         record.data_extent_resolution_reason)
        mapped = CatalogMapper.node(
            node, {id(node): "file-42"},
        ).to_dict()
        self.assertEqual("inconclusive", mapped["dataExtentResolution"])
        self.assertEqual("missing_or_ambiguous_extent_record_generation",
                         mapped["dataExtentResolutionReason"])

        class SafeDestination:
            def validate_source(self, _path, _source):
                return None

        with tempfile.TemporaryDirectory() as output_directory:
            result = make_recovery_workflow(
                output_guard=SafeDestination(),
                content_reader_factory=lambda _source: NTFSContentReferenceReader(
                    lambda _source: FakeDisk(disk_image), builder.content_reference_store,
                ),
            ).extract_selection(
                snapshot, (node,), output_directory, (".jpg",),
            )

        self.assertEqual(0, result.recovered_count)
        self.assertEqual("incomplete_mft", result.results[0].status)

    def test_catalog_marks_unsupported_data_unavailable_and_extraction_fails_closed(self):
        base, extension = make_fragmented_records(flags=0x0001)
        disk_image = bytearray(16_384)
        disk_image[4096:5120] = serialize_record(base)
        disk_image[5120:6144] = serialize_record(extension)
        disk_image[4096 + 40:4096 + 44] = b"\xff\xd8\xff\xe0"
        disk_image[4096 + 80:4096 + 84] = b"\x00\x00\x00\x00"
        volume = NTFSVolume(
            3, 1, 4096, 8192, 512, 4, 1024, 4096, 2048, ((4096, 2, 42),),
        )
        builder = CatalogBuilder(lambda _disk_number: FakeDisk(disk_image))
        snapshot = builder.build(volume)
        node = next(iter(snapshot.catalog.nodes.values()))

        self.assertEqual("unavailable", node.candidate.recoverability)
        self.assertEqual([], snapshot.catalog.eligible_files({".jpg"}))
        self.assertFalse(snapshot.catalog.is_eligible(node, {".jpg"}))
        _source, _volume, retained = builder.content_reference_store.resolve(
            node.candidate.content_reference.reference_id,
        )
        self.assertEqual("compressed_data_is_unsupported", retained.record.data_unsupported_reason)

        class SafeDestination:
            def validate_source(self, _path, _source):
                return None

        opened_readers = []

        def reader_factory(_source):
            disk = FakeDisk(disk_image)
            original_read_at = disk.read_at

            def read_at(offset, size):
                opened_readers.append((offset, size))
                return original_read_at(offset, size)

            disk.read_at = read_at
            return disk

        with tempfile.TemporaryDirectory() as output_directory:
            result = make_recovery_workflow(
                output_guard=SafeDestination(),
                content_reader_factory=lambda _source: NTFSContentReferenceReader(
                    reader_factory, builder.content_reference_store,
                ),
            ).extract_selection(snapshot, (node,), output_directory, (".jpg",))

            self.assertEqual(0, result.recovered_count)
            self.assertEqual((), result.results)
            self.assertEqual([], opened_readers)
            self.assertEqual([], list(Path(output_directory).rglob("*.jpg")))

        reference_reader = NTFSContentReferenceReader(
            reader_factory, builder.content_reference_store,
        )
        with self.assertRaises(ContentReadError) as raised:
            b"".join(reference_reader.iter_chunks(node.candidate.content_reference))
        self.assertEqual("unsupported_data_attribute", raised.exception.status)
        self.assertIn("compressed_data_is_unsupported", raised.exception.reason)
        self.assertEqual([], opened_readers)


if __name__ == "__main__":
    unittest.main()
