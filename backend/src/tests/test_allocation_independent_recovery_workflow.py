"""Synthetic profile-to-extraction coverage when NTFS allocation is unavailable."""

import hashlib
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))

from application.workflows.catalog_scan import CatalogScanWorkflow
from application.session import RecoverySession
from helpers import make_record as make_raw_record
from infrastructure.carving.content_carver import RawContentCarver
from infrastructure.filesystems.ntfs.catalog_builder import CatalogBuilder
from infrastructure.filesystems.ntfs.readers.content_reference_reader import NTFSContentReferenceReader
from infrastructure.recovery.extractor import Extractor
from modules.disk.entities import NTFSVolume
from modules.storage.entities import StorageSource
from test_jpeg_bifragment_reconstruction import _split_forward
from test_jpeg_reconstruction_integration import _jpeg_fixture
from test_png_idat_fragment_reconstructor import CLUSTER, _fixture
from test_content_carver import pdf as contiguous_pdf_fixture


PARTITION_OFFSET = 4096
PARTITION_BYTES = 10 * CLUSTER
MFT_OFFSET = PARTITION_OFFSET
FRAGMENT_OFFSET = PARTITION_OFFSET + CLUSTER


class MemoryReader:
    def __init__(self, factory, source):
        self.factory = factory
        self.source = source
        self.data = factory.data
        self.size = len(self.data)
        self.size_bytes = self.size
        self.size_bytes = self.size
        self.bytes_per_sector = 512
        self.closed = False

    def read_at(self, offset, size):
        return bytes(self.data[offset:offset + size])

    def validate_source(self):
        return self.factory.source.source_id

    def close(self):
        self.closed = True


class MemorySourceFactory:
    def __init__(self, data, source_id):
        self.data = bytes(data)
        self.source = StorageSource(
            source_id=source_id, source_type="raw_image", display_name="Synthetic NTFS image",
            size_bytes=len(self.data), bytes_per_sector=512, locator="memory-fixture",
        )
        self.readers = []

    def get_source(self, source_id):
        if source_id != self.source.source_id:
            raise OSError("Synthetic source identity changed")
        return self.source

    def __call__(self, source_id):
        return self.get_source(source_id)

    def open_reader(self, source):
        self.get_source(source.source_id)
        reader = MemoryReader(self, source)
        self.readers.append(reader)
        return reader


class MissingBitmapValidation:
    def __init__(self, source_size, partition_bytes=PARTITION_BYTES):
        self.source_size = source_size
        self.partition_bytes = partition_bytes
        self.validation_snapshots = []

    def validate_source(self, source, _progress, *, retain_orphans_for_offset, **kwargs):
        self.validation_snapshots.append(kwargs.get("validation_snapshot"))
        end = retain_orphans_for_offset + self.partition_bytes
        return {
            "ntfs_checks": ({
                "partitionOffset": retain_orphans_for_offset,
                "bitmapRecordValid": False,
                "bitmapAllocation": {"bytesRead": 0, "expectedBytes": 1},
            },),
            "orphan_records_by_partition": {retain_orphans_for_offset: {}},
            "content_carving_ranges_by_partition": {retain_orphans_for_offset: ()},
            "content_carving_ranges_truncated_by_partition": {
                retain_orphans_for_offset: False,
            },
            "uncertain_content_carving_ranges_by_partition": {
                retain_orphans_for_offset: {"bitmapUnobserved": ((retain_orphans_for_offset, end),)},
            },
            "uncertain_content_carving_ranges_truncated_by_partition": {
                retain_orphans_for_offset: {"bitmapUnobserved": False},
            },
            "validation_scan_snapshot": {
                "version": 1, "identity": {"sourceId": source.source_id},
                "issues": [],
            },
        }

    @staticmethod
    def summary(_report):
        return {"coverageStatus": "complete", "assessment": "inconclusive"}


def _fixture_for(extension):
    image = bytearray(PARTITION_OFFSET + PARTITION_BYTES)
    resident = b"%PDF-1.4\n1 0 obj\n<<>>\nendobj\n%%EOF\n"
    current_pdf = b"%PDF-1.4\n2 0 obj\n<<>>\nendobj\n%%EOF\n"
    deleted_record = bytearray(make_raw_record(
        name="deleted-survivor.pdf", payload=resident, record_number=42,
    ))
    struct.pack_into("<H", deleted_record, 22, 0)
    active_record = bytearray(make_raw_record(
        name="allocated-note.pdf", payload=current_pdf, record_number=43,
    ))
    struct.pack_into("<H", active_record, 22, 1)
    image[MFT_OFFSET:MFT_OFFSET + 1024] = deleted_record
    image[MFT_OFFSET + 1024:MFT_OFFSET + 2048] = active_record

    if extension == ".jpg":
        original = _jpeg_fixture(
            width=64, height=64, seed=931, quality=96, subsampling=2,
        )
        fragmented, _oracle_continuation = _split_forward(
            original, cut=CLUSTER, continuation=2 * CLUSTER,
        )
        image[FRAGMENT_OFFSET:FRAGMENT_OFFSET + len(fragmented)] = fragmented
    else:
        original, fragmented = _fixture(seed=941, foreign=True)
        image[FRAGMENT_OFFSET:FRAGMENT_OFFSET + len(fragmented)] = fragmented
    return bytes(image), original, resident


class AllocationIndependentRecoveryWorkflowTests(unittest.TestCase):
    def _build(self, image, source_id, recovery_level, authorize=False):
        source_factory = MemorySourceFactory(image, source_id)
        validator = MissingBitmapValidation(len(image))
        builder = CatalogBuilder(source_factory=source_factory)
        workflow = CatalogScanWorkflow(None, None, validator, builder)
        volume = NTFSVolume(
            7, 1, PARTITION_OFFSET, PARTITION_BYTES, 512, CLUSTER, 1024,
            MFT_OFFSET, 2048, ((MFT_OFFSET, 2, 42),), "synthetic",
            False, source_id,
        )
        outcome = workflow.run(
            volume, include_orphaned=False, force_fresh_validation=False,
            carving_options=None, recovery_level=recovery_level,
            authorize_unknown_allocation=authorize,
            progress_callback=lambda *_args: None,
            validation_progress_callback=lambda *_args: None,
            phase_callback=lambda *_args: None,
        )
        return builder, source_factory, volume, outcome.snapshot

    @staticmethod
    def _candidates(snapshot):
        return [node for node in snapshot.catalog.nodes.values() if node.candidate is not None]

    def test_advanced_profile_reconstructs_jpeg_and_png_from_unknown_allocation(self):
        for extension in (".jpg", ".png"):
            with self.subTest(extension=extension):
                image, original, resident_original = _fixture_for(extension)
                source_before = hashlib.sha256(image).digest()
                source_id = f"raw-image:allocation-independent-{extension[1:]}"
                contiguous_factory = MemorySourceFactory(image, source_id)
                contiguous_reader = MemoryReader(contiguous_factory, contiguous_factory.source)
                contiguous = RawContentCarver(contiguous_reader).scan(
                    ((PARTITION_OFFSET, PARTITION_OFFSET + PARTITION_BYTES),),
                )
                original_hash = hashlib.sha256(original).hexdigest()
                self.assertNotIn(
                    original_hash,
                    {hashlib.sha256(item.data).hexdigest() for item in contiguous.files},
                )
                profile_results = {}
                for profile in ("basic", "intermediate", "advanced"):
                    builder, factory, _volume, snapshot = self._build(
                        image, source_id, profile, authorize=(profile == "advanced"),
                    )
                    profile_results[profile] = (builder, factory, snapshot)

                basic = profile_results["basic"][2]
                intermediate = profile_results["intermediate"][2]
                advanced_builder, advanced_factory, advanced = profile_results["advanced"]

                deleted = next(
                    node for node in basic.catalog.nodes.values()
                    if node.name == "deleted-survivor.pdf"
                )
                allocated = next((
                    node for node in basic.catalog.nodes.values()
                    if node.name == "allocated-note.pdf"
                ), None)
                self.assertEqual("deleted", deleted.candidate.deletion_state)
                self.assertIsNotNone(allocated, [node.name for node in basic.catalog.nodes.values()])
                self.assertEqual("not_deleted", allocated.candidate.deletion_state)

                intermediate_hashes = {
                    node.candidate.content_reference.sha256
                    for node in self._candidates(intermediate)
                }
                advanced_hashes = {
                    node.candidate.content_reference.sha256
                    for node in self._candidates(advanced)
                }
                self.assertTrue(intermediate_hashes.issubset(advanced_hashes))

                fragment_nodes = [
                    node for node in self._candidates(advanced)
                    if "fragment_reconstruction" in node.candidate.discovery_methods
                    and node.name.lower().endswith(extension)
                ]
                fragment_hash = original_hash
                self.assertTrue(any(
                    node.candidate.content_reference.sha256 == fragment_hash
                    for node in fragment_nodes
                ), {
                    "candidates": [(node.name, node.candidate.content_reference.sha256)
                                   for node in fragment_nodes],
                    "jpeg": advanced.content_carving_summary.get("jpegFragmentReconstruction"),
                    "png": advanced.content_carving_summary.get("pngFragmentReconstruction"),
                    "payload": advanced.content_carving_summary.get("pngPayloadFragmentReconstruction"),
                })
                for node in fragment_nodes:
                    self.assertEqual("unknown", node.candidate.integrity_state)
                    self.assertEqual(
                        "unknown", node.properties["clusterAllocationStatus"],
                    )

                progress = advanced.content_carving_summary["allocationIndependentSearch"]
                self.assertEqual("window_scanned", progress["status"])
                self.assertEqual(PARTITION_BYTES, progress["examinedBytes"])
                self.assertEqual("unknown", progress["allocationEvidence"])
                self.assertGreater(len(advanced_hashes), len(intermediate_hashes))

                reader = NTFSContentReferenceReader(
                    advanced_factory.open_reader, advanced_builder.content_reference_store,
                )
                extractor = Extractor(
                    advanced.source, advanced.catalog.nodes,
                    root_nodes=advanced.catalog.root_nodes, content_reader=reader,
                )
                with tempfile.TemporaryDirectory() as destination:
                    recovered = extractor.extract(destination, selected_nodes=fragment_nodes)
                    recovered_hashes = {
                        hashlib.sha256(Path(root, name).read_bytes()).hexdigest()
                        for root, _dirs, names in os.walk(destination)
                        for name in names
                    }
                self.assertEqual(len(fragment_nodes), recovered)
                self.assertIn(fragment_hash, recovered_hashes)

                resident_reader = NTFSContentReferenceReader(
                    profile_results["basic"][1].open_reader,
                    profile_results["basic"][0].content_reference_store,
                )
                metadata_extractor = Extractor(
                    basic.source, basic.catalog.nodes,
                    root_nodes=basic.catalog.root_nodes, content_reader=resident_reader,
                )
                with tempfile.TemporaryDirectory() as destination:
                    self.assertEqual(1, metadata_extractor.extract(
                        destination, selected_nodes=(deleted,),
                    ))
                    outputs = [
                        Path(root, name).read_bytes()
                        for root, _dirs, names in os.walk(destination)
                        for name in names
                    ]
                self.assertEqual([resident_original], outputs)
                self.assertEqual(source_before, hashlib.sha256(image).digest())
                self.assertTrue(all(reader.closed for reader in advanced_factory.readers))

    def test_advanced_operation_advances_sparse_synthetic_windows_and_extracts_results(self):
        partition_bytes = 10 * CLUSTER
        image = bytearray(PARTITION_OFFSET + partition_bytes)
        resident = b"%PDF-1.4\n1 0 obj\n<< /Type /Catalog >>\nendobj\n%%EOF\n"
        record = bytearray(make_raw_record(
            name="deleted-survivor.pdf", payload=resident, record_number=42,
        ))
        struct.pack_into("<H", record, 22, 0)
        image[MFT_OFFSET:MFT_OFFSET + 1024] = record

        jpeg_original = _jpeg_fixture(
            width=64, height=64, seed=1007, quality=94, subsampling=2,
        )
        jpeg_fragments, _jpeg_continuation_oracle = _split_forward(
            jpeg_original, cut=CLUSTER, continuation=2 * CLUSTER,
        )
        jpeg_start = PARTITION_OFFSET + CLUSTER
        image[jpeg_start:jpeg_start + len(jpeg_fragments)] = jpeg_fragments

        contiguous_pdf = contiguous_pdf_fixture()
        contiguous_start = PARTITION_OFFSET + 1024
        image[contiguous_start:contiguous_start + len(contiguous_pdf)] = contiguous_pdf

        png_original, png_fragments = _fixture(seed=1009, foreign=True)
        png_start = PARTITION_OFFSET + 4 * CLUSTER
        image[png_start:png_start + len(png_fragments)] = png_fragments

        fixture = bytes(image)
        source_before = hashlib.sha256(fixture).digest()
        source_id = "raw-image:multi-window-advanced-synthetic"
        source_factory = MemorySourceFactory(fixture, source_id)
        builder = CatalogBuilder(source_factory=source_factory)
        session = RecoverySession()
        workflow = CatalogScanWorkflow(
            None, None, MissingBitmapValidation(len(fixture), partition_bytes),
            builder, session=session,
        )
        volume = NTFSVolume(
            7, 1, PARTITION_OFFSET, partition_bytes, 512, CLUSTER, 1024,
            MFT_OFFSET, 2048, ((MFT_OFFSET, 2, 42),), "synthetic multi-window",
            False, source_id,
        )
        session.register_volume(volume, source_id)
        phase_events = []

        with patch.object(CatalogScanWorkflow, "UNKNOWN_ALLOCATION_PAGE_BYTES", CLUSTER):
            outcome = workflow.run(
                volume, include_orphaned=True, force_fresh_validation=True,
                carving_options=None, recovery_level="advanced",
                authorize_unknown_allocation=True,
                progress_callback=lambda *_args: None,
                validation_progress_callback=lambda *_args: None,
                phase_callback=lambda *args: phase_events.append(args),
                session_source_id=source_id,
                source_identity_validator=lambda: source_factory.source.source_id == source_id,
            )

        continuation = outcome.snapshot.content_carving_summary["continuation"]
        progress = outcome.snapshot.content_carving_summary["allocationIndependentSearch"]
        validation_snapshots = workflow.validation_service.validation_snapshots
        self.assertEqual(10, continuation["passes"])
        self.assertEqual("scope_complete", continuation["stopReason"])
        self.assertEqual(0, continuation["pendingRangeCount"])
        self.assertEqual(CLUSTER, progress["examinedBytes"])
        self.assertEqual(partition_bytes, progress["totalExaminedBytes"])
        self.assertEqual(partition_bytes, progress["authorizedBytes"])
        self.assertEqual(partition_bytes, progress["scanBudgetBytes"])
        self.assertEqual("unknown", progress["allocationEvidence"])
        self.assertEqual(10, len(validation_snapshots))
        self.assertIsNone(validation_snapshots[0])
        self.assertTrue(all(item == validation_snapshots[1] for item in validation_snapshots[1:]))
        scan_progress = [
            completed for stage, completed, _total in phase_events
            if stage == "unknown_allocation_search"
        ]
        self.assertEqual(partition_bytes, scan_progress[-1])
        self.assertEqual(sorted(scan_progress), scan_progress)

        candidates = self._candidates(outcome.snapshot)
        methods_by_hash = {
            node.candidate.content_reference.sha256: set(node.candidate.discovery_methods)
            for node in candidates
        }
        jpeg_hash = hashlib.sha256(jpeg_original).hexdigest()
        png_hash = hashlib.sha256(png_original).hexdigest()
        contiguous_reader = MemoryReader(source_factory, source_factory.source)
        contiguous_baseline = RawContentCarver(contiguous_reader).scan(
            ((PARTITION_OFFSET, PARTITION_OFFSET + partition_bytes),),
        )
        contiguous_hashes = {
            hashlib.sha256(item.data).hexdigest() for item in contiguous_baseline.files
            if item.offset == contiguous_start
        }
        advanced_hashes = set(methods_by_hash)
        self.assertIn("fragment_reconstruction", methods_by_hash.get(jpeg_hash, set()), {
            "candidates": [(node.name, node.candidate.content_reference.sha256,
                            node.candidate.discovery_methods) for node in candidates],
            "jpeg": outcome.snapshot.content_carving_summary.get("jpegFragmentReconstruction"),
            "png": outcome.snapshot.content_carving_summary.get("pngFragmentReconstruction"),
        })
        self.assertIn("fragment_reconstruction", methods_by_hash.get(png_hash, set()), {
            "candidates": [(node.name, node.candidate.content_reference.sha256,
                            node.candidate.discovery_methods) for node in candidates],
            "png": outcome.snapshot.content_carving_summary.get("pngFragmentReconstruction"),
        })
        self.assertTrue(contiguous_hashes)
        self.assertTrue(contiguous_hashes.issubset(advanced_hashes), {
            "candidates": [(node.name, node.candidate.content_reference.sha256,
                            node.candidate.discovery_methods) for node in candidates],
            "baseline": contiguous_hashes,
        })
        self.assertEqual("unknown", next(
            node.candidate.integrity_state for node in candidates
            if node.candidate.content_reference.sha256 == jpeg_hash
        ))
        self.assertEqual(source_before, hashlib.sha256(source_factory.data).digest())

        content_reader = NTFSContentReferenceReader(
            source_factory.open_reader, builder.content_reference_store,
        )
        extractor = Extractor(
            outcome.snapshot.source, outcome.snapshot.catalog.nodes,
            root_nodes=outcome.snapshot.catalog.root_nodes, content_reader=content_reader,
        )
        chosen = [node for node in candidates if node.candidate.content_reference.sha256 in {
            hashlib.sha256(resident).hexdigest(), jpeg_hash, png_hash,
        } | contiguous_hashes]
        with tempfile.TemporaryDirectory(
            dir=Path(__file__).resolve().parents[3],
        ) as destination:
            recovered = extractor.extract(destination, selected_nodes=chosen)
            outputs = {
                hashlib.sha256(Path(root, name).read_bytes()).hexdigest()
                for root, _dirs, names in os.walk(destination) for name in names
            }
        self.assertEqual(len(chosen), recovered)
        self.assertTrue({jpeg_hash, png_hash}.issubset(outputs))
        self.assertTrue(contiguous_hashes.issubset(outputs))


if __name__ == "__main__":
    unittest.main()
