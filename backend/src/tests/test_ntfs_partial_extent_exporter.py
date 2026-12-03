"""Bounded partial NTFS extent export with independent source verification."""

import hashlib
import json
import os
from pathlib import Path
from dataclasses import replace
import sys
import tempfile
import unittest
import zipfile

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))

from infrastructure.disk.output_safety import OutputSafetyGuard
from infrastructure.filesystems.ntfs.mft.parser import MFTRecord
from infrastructure.filesystems.ntfs.readers.content_reference_reader import NTFSContentReferenceReader
from infrastructure.filesystems.ntfs.readers.content_reference_store import NTFSContentReferenceStore
from infrastructure.recovery.extractor import Extractor
from infrastructure.recovery.ntfs_partial_extent_exporter import (
    NTFSPartialExtentExporter,
    PartialExtentExportLimits,
)
from modules.catalog.entities import CatalogNode
from modules.disk.entities import NTFSVolume
from modules.recovery.entities import ContentReference, RecoveryCandidate
from modules.storage.entities import StorageSource
from test_mft_data_extent_resolver import make_record, serialize_record


CLUSTER_BYTES = 4096
PARTITION_OFFSET = 65536
VOLUME_BYTES = 65536
SOURCE_BYTES = PARTITION_OFFSET + VOLUME_BYTES
# Logical run order deliberately moves backward across the physical source.
RUN_LCNS = (8, 6, 4, 2)
FILE_SIZE = len(RUN_LCNS) * CLUSTER_BYTES


def _nonresident_runlist_attribute(lcns, file_size):
    encoded_runs = bytearray()
    previous_lcn = 0
    for lcn in lcns:
        delta = int(lcn) - previous_lcn
        encoded_runs.extend((0x21, 1))  # one-byte cluster count, signed two-byte LCN delta
        encoded_runs.extend(delta.to_bytes(2, "little", signed=True))
        previous_lcn = int(lcn)
    encoded_runs.append(0)
    length = (64 + len(encoded_runs) + 7) & ~7
    attribute = bytearray(length)
    attribute[0:4] = (0x80).to_bytes(4, "little")
    attribute[4:8] = length.to_bytes(4, "little")
    attribute[8] = 1
    attribute[14:16] = (3).to_bytes(2, "little")
    attribute[16:24] = (0).to_bytes(8, "little")
    attribute[24:32] = (len(lcns) - 1).to_bytes(8, "little")
    attribute[32:34] = (64).to_bytes(2, "little")
    attribute[40:48] = (len(lcns) * CLUSTER_BYTES).to_bytes(8, "little")
    attribute[48:56] = int(file_size).to_bytes(8, "little")
    attribute[64:64 + len(encoded_runs)] = encoded_runs
    return bytes(attribute)


class MemoryDisk:
    def __init__(self, data, *, source_id, failures=(), identity_change_at=None,
                 mutate_before_read=None, short_reads=()):
        self.data = bytearray(data)
        self.source_id = source_id
        self.failures = set(failures)
        self.identity_change_at = identity_change_at
        self.mutate_before_read = mutate_before_read
        self.short_reads = set(short_reads)
        self.short_reads_used = set()
        self.read_count = 0
        self.identity_checks = 0
        self.closed = False

    def validate_source(self):
        self.identity_checks += 1
        if self.identity_change_at and self.identity_checks >= self.identity_change_at:
            return "different-source"
        return self.source_id

    def read_at(self, offset, size):
        self.read_count += 1
        if self.mutate_before_read == self.read_count:
            self.data[offset] ^= 0xFF
        if offset in self.failures:
            raise OSError("synthetic source range unavailable")
        result = bytes(self.data[offset:offset + size])
        if offset in self.short_reads and offset not in self.short_reads_used:
            self.short_reads_used.add(offset)
            return result[:max(1, len(result) // 2)]
        return result

    def close(self):
        self.closed = True


class AcceptAnySignature:
    @staticmethod
    def supported_extensions():
        return {".bin"}

    @staticmethod
    def header_window(_extension):
        return 1

    @staticmethod
    def matches(_extension, header):
        return bool(header)

    @staticmethod
    def validate_container(_path, _extension, _header):
        return None


class NTFSPartialExtentExporterTests(unittest.TestCase):
    def test_nonfinite_time_budget_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "finite and positive"):
            PartialExtentExportLimits(time_limit_seconds=float("nan"))

    def _fixture(self, *, failures=(), disk_options=None, limits=None,
                 output_guard=None, monotonic=None):
        original_segments = tuple(
            bytes(((run_index + 1) * 31 + offset) & 0xFF for offset in range(CLUSTER_BYTES))
            for run_index in range(len(RUN_LCNS))
        )
        physical_segments = list(original_segments)
        # A readable overwritten extent must remain uncertain; only the test oracle knows this.
        physical_segments[2] = b"X" * CLUSTER_BYTES
        image = bytearray(SOURCE_BYTES)
        for lcn, content in zip(RUN_LCNS, physical_segments):
            offset = PARTITION_OFFSET + lcn * CLUSTER_BYTES
            image[offset:offset + CLUSTER_BYTES] = content

        source_id = "synthetic-physical-source"
        source = StorageSource(
            source_id, "physical_disk", "synthetic disk", SOURCE_BYTES, 512, "21",
        )
        volume = NTFSVolume(
            21, 1, PARTITION_OFFSET, VOLUME_BYTES, 512, CLUSTER_BYTES,
            1024, 0, 1024, (), source_id=source_id,
        )
        parsed = make_record(
            42, 7, [_nonresident_runlist_attribute(RUN_LCNS, FILE_SIZE)],
            name="partial-target.bin",
        )
        record = MFTRecord(serialize_record(parsed), 42, record_size=1024)
        self.assertTrue(record.is_valid)
        self.assertTrue(record.data_is_complete)
        self.assertEqual(tuple((lcn, 1) for lcn in RUN_LCNS), tuple(record.data_runs))

        reference = ContentReference("reference-42", source_id, FILE_SIZE)
        volume_id = hashlib.sha256(json.dumps(
            [source_id, "ntfs", 1, VOLUME_BYTES, ""], separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        candidate = RecoveryCandidate(
            "candidate-42", source_id, volume_id, "partial-target.bin",
            "folder/partial-target.bin", FILE_SIZE, "ntfs", ("mft_metadata",), (),
            deletion_state="deleted", allocation_state="unknown",
            integrity_state="unknown", recoverability="partial",
            content_reference=reference,
        )
        store = NTFSContentReferenceStore()
        store.register("reference-42", source, volume, type("Node", (), {"record": record})())

        disk_options = dict(disk_options or {})
        failures = set(failures)
        failure_offsets = {
            PARTITION_OFFSET + lcn * CLUSTER_BYTES for lcn in failures
        }
        disks = []

        def reader_factory(_source):
            disk = MemoryDisk(
                image, source_id=source_id, failures=failure_offsets, **disk_options,
            )
            disks.append(disk)
            return disk

        guard = output_guard or OutputSafetyGuard(lambda _path: {22})
        exporter = NTFSPartialExtentExporter(
            reader_factory, store,
            lambda source, _disk: source.source_id,
            guard, limits=limits,
            **({} if monotonic is None else {"monotonic": monotonic}),
        )
        node = CatalogNode(
            candidate.candidate_id, candidate.name, candidate.original_path,
            False, FILE_SIZE, candidate,
        )
        return {
            "original_segments": original_segments,
            "physical_segments": tuple(physical_segments),
            "source": source,
            "volume": volume,
            "reference": reference,
            "candidate": candidate,
            "store": store,
            "reader_factory": reader_factory,
            "disks": disks,
            "exporter": exporter,
            "node": node,
        }

    def test_partial_bundle_preserves_surviving_intervals_and_explicit_gap(self):
        fixture = self._fixture(failures=(RUN_LCNS[1],))
        with tempfile.TemporaryDirectory() as output_directory:
            # Existing complete-file extraction fails closed and publishes no complete file.
            complete_reader = NTFSContentReferenceReader(
                fixture["reader_factory"], fixture["store"],
            )
            extractor = Extractor(
                fixture["source"], {fixture["node"].node_id: fixture["node"]},
                content_reader=complete_reader,
                signature_validator=AcceptAnySignature,
            )
            self.assertEqual(0, extractor.extract(output_directory, [fixture["node"]]))
            self.assertEqual("io_error", extractor.results[0].status)
            self.assertEqual([], list(Path(output_directory).rglob("*.bin")))

            result = fixture["exporter"].export(fixture["candidate"], output_directory)

            self.assertEqual("partial_exported", result.status)
            self.assertEqual("partial_content_with_unavailable_ranges", result.stop_reason)
            self.assertEqual(FILE_SIZE, result.declared_size_bytes)
            self.assertEqual(3 * CLUSTER_BYTES, result.available_bytes)
            self.assertEqual(CLUSTER_BYTES, result.unavailable_bytes)
            self.assertEqual(result.available_bytes, result.uncertain_bytes)
            self.assertEqual(7 * CLUSTER_BYTES, result.requested_source_bytes)
            self.assertEqual(FILE_SIZE, result.unique_physical_coverage_bytes)
            self.assertEqual(7, result.read_operations)
            self.assertGreater(result.retained_metadata_estimate_bytes, 0)
            self.assertGreater(result.retained_buffer_estimate_bytes,
                               result.retained_metadata_estimate_bytes)
            self.assertGreater(result.output_bytes, 0)
            self.assertEqual(1, len(result.missing_intervals))
            self.assertEqual((
                CLUSTER_BYTES,
                PARTITION_OFFSET + RUN_LCNS[1] * CLUSTER_BYTES,
                CLUSTER_BYTES,
                "read_error",
            ), (
                result.missing_intervals[0].logical_start,
                result.missing_intervals[0].source_offset,
                result.missing_intervals[0].length,
                result.missing_intervals[0].reason,
            ))
            self.assertIsNotNone(result.output_path)
            self.assertTrue(Path(result.output_path).name.endswith(".partial.zip"))

            with zipfile.ZipFile(result.output_path) as bundle:
                manifest = json.loads(bundle.read("manifest.json"))
                intervals = manifest["availableIntervals"]
                self.assertEqual("partial_ntfs_extent_bundle", manifest["artifactType"])
                self.assertFalse(manifest["completeOriginal"])
                self.assertEqual("unknown", manifest["originalIntegrity"])
                self.assertEqual("uncertain", manifest["historicalAttribution"])
                self.assertEqual("unknown", manifest["mftEvidence"]["allocationState"])
                self.assertEqual(3, len(intervals))
                self.assertEqual(
                    PARTITION_OFFSET + RUN_LCNS[1] * CLUSTER_BYTES,
                    manifest["missingIntervals"][0]["sourceOffset"],
                )
                extracted = [bundle.read(item["archivePath"]) for item in intervals]
            self.assertEqual(
                [PARTITION_OFFSET + RUN_LCNS[index] * CLUSTER_BYTES
                 for index in (0, 2, 3)],
                [item["sourceOffset"] for item in intervals],
            )
            self.assertEqual(
                [index * CLUSTER_BYTES for index in (0, 2, 3)],
                [item["logicalStart"] for item in intervals],
            )

        # The test oracle alone identifies two intact originals and one readable overwrite.
        self.assertEqual(fixture["original_segments"][0], extracted[0])
        self.assertEqual(b"X" * CLUSTER_BYTES, extracted[1])
        self.assertEqual(fixture["original_segments"][3], extracted[2])
        self.assertNotEqual(
            hashlib.sha256(extracted[1]).hexdigest(),
            hashlib.sha256(fixture["original_segments"][2]).hexdigest(),
        )
        self.assertEqual(
            hashlib.sha256(fixture["original_segments"][0]).hexdigest(),
            intervals[0]["sourceBytesSha256"],
        )
        self.assertEqual(
            hashlib.sha256(fixture["original_segments"][3]).hexdigest(),
            intervals[2]["sourceBytesSha256"],
        )
        self.assertTrue(all(item["historicalAttribution"] == "uncertain" for item in intervals))
        self.assertTrue(all(disk.closed for disk in fixture["disks"]))

    def test_complete_control_stays_on_existing_extractor_path(self):
        fixture = self._fixture()
        # Build a separate complete source using the same parsed runlist and contracts.
        complete_data = bytearray(SOURCE_BYTES)
        for lcn, content in zip(RUN_LCNS, fixture["original_segments"]):
            offset = PARTITION_OFFSET + lcn * CLUSTER_BYTES
            complete_data[offset:offset + CLUSTER_BYTES] = content
        source_id = fixture["source"].source_id
        complete_disks = []

        def complete_reader(_source):
            disk = MemoryDisk(complete_data, source_id=source_id)
            complete_disks.append(disk)
            return disk

        exporter = NTFSPartialExtentExporter(
            complete_reader, fixture["store"],
            lambda source, _disk: source.source_id,
            OutputSafetyGuard(lambda _path: {22}),
        )
        with tempfile.TemporaryDirectory() as output_directory:
            partial = exporter.export(fixture["candidate"], output_directory)
            extractor = Extractor(
                fixture["source"], {fixture["node"].node_id: fixture["node"]},
                content_reader=NTFSContentReferenceReader(complete_reader, fixture["store"]),
                signature_validator=AcceptAnySignature,
            )
            self.assertEqual(1, extractor.extract(output_directory, [fixture["node"]]))
            recovered = Path(output_directory) / "folder" / "partial-target.bin"
            self.assertEqual(b"".join(fixture["original_segments"]), recovered.read_bytes())
            self.assertEqual("not_partial", partial.status)
            self.assertIsNone(partial.output_path)
            self.assertFalse(list(Path(output_directory).rglob("*.partial.zip")))
        self.assertTrue(all(disk.closed for disk in complete_disks))

    def test_destination_on_synthetic_source_disk_is_rejected(self):
        fixture = self._fixture(failures=(RUN_LCNS[1],), output_guard=OutputSafetyGuard(lambda _path: {21}))
        with tempfile.TemporaryDirectory() as output_directory:
            result = fixture["exporter"].export(fixture["candidate"], output_directory)
            self.assertEqual("unsafe_destination", result.status)
            self.assertIsNone(result.output_path)
            self.assertEqual([], list(Path(output_directory).rglob("*")))

    def test_source_identity_change_prevents_publication(self):
        fixture = self._fixture(failures=(RUN_LCNS[1],), disk_options={"identity_change_at": 2})
        with tempfile.TemporaryDirectory() as output_directory:
            result = fixture["exporter"].export(fixture["candidate"], output_directory)
            self.assertEqual("error", result.status)
            self.assertEqual("source_identity_changed", result.stop_reason)
            self.assertIsNone(result.output_path)
            self.assertEqual([], list(Path(output_directory).rglob("*.zip")))

    def test_injected_source_identity_mismatch_prevents_publication(self):
        fixture = self._fixture(failures=(RUN_LCNS[1],))
        fixture["exporter"].source_identity_validator = lambda _source, _disk: "other-source"
        with tempfile.TemporaryDirectory() as output_directory:
            result = fixture["exporter"].export(fixture["candidate"], output_directory)
            self.assertEqual("error", result.status)
            self.assertEqual("source_identity_changed", result.stop_reason)
            self.assertIsNone(result.output_path)
            self.assertEqual([], list(Path(output_directory).rglob("*.zip")))

    def test_source_content_change_during_revalidation_prevents_publication(self):
        fixture = self._fixture(
            failures=(RUN_LCNS[1],), disk_options={"mutate_before_read": 5},
        )
        with tempfile.TemporaryDirectory() as output_directory:
            result = fixture["exporter"].export(fixture["candidate"], output_directory)
            self.assertEqual("error", result.status)
            self.assertEqual("source_content_changed", result.stop_reason)
            self.assertIsNone(result.output_path)
            self.assertEqual([], list(Path(output_directory).rglob("*.zip")))

    def test_read_operation_budget_exhaustion_never_publishes_partial_archive(self):
        fixture = self._fixture(
            failures=(RUN_LCNS[1],),
            limits=PartialExtentExportLimits(max_read_operations=1),
        )
        with tempfile.TemporaryDirectory() as output_directory:
            result = fixture["exporter"].export(fixture["candidate"], output_directory)
            self.assertEqual("resource_limited", result.status)
            self.assertEqual("read_operation_limit", result.stop_reason)
            self.assertIsNone(result.output_path)
            self.assertEqual([], list(Path(output_directory).rglob("*.zip")))
            self.assertEqual([], list(Path(output_directory).rglob("*.tmp")))

    def test_source_read_byte_budget_exhaustion_never_publishes_partial_archive(self):
        fixture = self._fixture(
            failures=(RUN_LCNS[1],),
            limits=PartialExtentExportLimits(max_source_read_bytes=CLUSTER_BYTES),
        )
        with tempfile.TemporaryDirectory() as output_directory:
            result = fixture["exporter"].export(fixture["candidate"], output_directory)
            self.assertEqual("resource_limited", result.status)
            self.assertEqual("source_read_byte_limit", result.stop_reason)
            self.assertEqual(CLUSTER_BYTES, result.requested_source_bytes)
            self.assertIsNone(result.output_path)
            self.assertEqual([], list(Path(output_directory).rglob("*.partial.zip")))

    def test_retained_memory_estimate_limit_never_publishes_partial_archive(self):
        fixture = self._fixture(
            failures=(RUN_LCNS[1],),
            limits=PartialExtentExportLimits(max_retained_bytes=1),
        )
        with tempfile.TemporaryDirectory() as output_directory:
            result = fixture["exporter"].export(fixture["candidate"], output_directory)
            self.assertEqual("resource_limited", result.status)
            self.assertEqual("retained_memory_limit", result.stop_reason)
            self.assertIsNone(result.output_path)
            self.assertEqual([], list(Path(output_directory).rglob("*.partial.zip")))

    def test_short_read_preserves_returned_prefix_and_marks_remainder_missing(self):
        short_offset = PARTITION_OFFSET + RUN_LCNS[0] * CLUSTER_BYTES
        fixture = self._fixture(disk_options={"short_reads": (short_offset,)})
        with tempfile.TemporaryDirectory() as output_directory:
            result = fixture["exporter"].export(fixture["candidate"], output_directory)
            self.assertEqual("partial_exported", result.status)
            self.assertEqual(CLUSTER_BYTES // 2, result.intervals[0].length)
            self.assertEqual("short_read", result.missing_intervals[0].reason)
            self.assertEqual(CLUSTER_BYTES // 2, result.missing_intervals[0].length)
            with zipfile.ZipFile(result.output_path) as bundle:
                prefix = bundle.read(result.intervals[0].archive_path)
        self.assertEqual(fixture["original_segments"][0][:CLUSTER_BYTES // 2], prefix)

    def test_time_limit_is_deterministic_and_publishes_nothing(self):
        class Clock:
            values = iter((0.0, 1.0, 1.0, 1.0))

            def __call__(self):
                return next(self.values, 1.0)

        fixture = self._fixture(
            failures=(RUN_LCNS[1],), limits=PartialExtentExportLimits(time_limit_seconds=0.5),
            monotonic=Clock(),
        )
        with tempfile.TemporaryDirectory() as output_directory:
            result = fixture["exporter"].export(fixture["candidate"], output_directory)
            self.assertEqual("resource_limited", result.status)
            self.assertEqual("time_limit", result.stop_reason)
            self.assertEqual(0, result.read_operations)
            self.assertEqual([], list(Path(output_directory).rglob("*")))

    def test_no_readable_ranges_returns_no_artifact(self):
        fixture = self._fixture(failures=RUN_LCNS)
        with tempfile.TemporaryDirectory() as output_directory:
            result = fixture["exporter"].export(fixture["candidate"], output_directory)
            self.assertEqual("no_available_content", result.status)
            self.assertEqual(FILE_SIZE, result.unavailable_bytes)
            self.assertEqual(0, result.available_bytes)
            self.assertIsNone(result.output_path)
            self.assertEqual([], list(Path(output_directory).rglob("*")))

    def test_cancellation_before_read_does_not_create_output(self):
        fixture = self._fixture(failures=(RUN_LCNS[1],))
        with tempfile.TemporaryDirectory() as output_directory:
            result = fixture["exporter"].export(
                fixture["candidate"], output_directory, cancelled=lambda: True,
            )
            self.assertEqual("cancelled", result.status)
            self.assertEqual("cancelled", result.stop_reason)
            self.assertEqual(0, result.read_operations)
            self.assertEqual([], list(Path(output_directory).rglob("*")))

    def test_run_outside_volume_is_rejected_before_source_reads(self):
        fixture = self._fixture(failures=(RUN_LCNS[1],))
        _source, _volume, node = fixture["store"].resolve("reference-42")
        node.record.data_runs = ((2, 1), (4, 1), (6, 1), (16, 1))
        with tempfile.TemporaryDirectory() as output_directory:
            result = fixture["exporter"].export(fixture["candidate"], output_directory)
            self.assertEqual("invalid_data", result.status)
            self.assertIn("beyond the selected volume", result.reason)
            self.assertEqual(0, result.read_operations)
            self.assertEqual([], list(Path(output_directory).rglob("*")))

    def test_candidate_volume_mismatch_is_rejected_before_source_reads(self):
        fixture = self._fixture(failures=(RUN_LCNS[1],))
        candidate = replace(fixture["candidate"], volume_id="different-volume")
        with tempfile.TemporaryDirectory() as output_directory:
            result = fixture["exporter"].export(candidate, output_directory)
            self.assertEqual("invalid_data", result.status)
            self.assertIn("volume identity", result.reason)
            self.assertEqual(0, result.read_operations)
            self.assertEqual([], list(Path(output_directory).rglob("*")))

if __name__ == "__main__":
    unittest.main()
