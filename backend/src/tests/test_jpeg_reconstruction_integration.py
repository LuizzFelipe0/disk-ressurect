"""Synthetic catalog-to-extraction coverage for opt-in JPEG reconstruction."""

from __future__ import annotations

import hashlib
from io import BytesIO
import os
import random
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).parent))
from test_jpeg_bifragment_reconstruction import (
    CLUSTER, _jpeg_fixture, _split_forward, jpeg_fixture,
)
from test_jpeg_orphan_partial_recovery import jpeg_bytes, parent_with_thumbnail
from test_jpeg_three_extent_reconstruction import _three_extent_source

from infrastructure.carving.content_carver import RawContentCarver
from infrastructure.filesystems.ntfs.catalog_builder import CatalogBuilder
from infrastructure.filesystems.ntfs.readers.content_reference_reader import NTFSContentReferenceReader
from infrastructure.recovery.extractor import Extractor
from application.workflows.catalog_scan import CatalogScanWorkflow
from modules.catalog.dto import CarvingOptionsDto, VolumeSelectionRequestDto
from modules.disk.entities import NTFSVolume


SOURCE_ID = "physical-device:7"


class MemoryDisk:
    def __init__(self, data: bytes, *, changed_identity: bool = False):
        self.data = bytes(data)
        self.size = len(self.data)
        self.bytes_per_sector = 512
        self.closed = False
        self.changed_identity = changed_identity

    def read_at(self, offset: int, size: int) -> bytes:
        return self.data[offset:offset + size]

    def validate_source(self):
        return SOURCE_ID + ("-changed" if self.changed_identity else "")

    def close(self):
        self.closed = True


def _progressive_jpeg() -> bytes:
    rng = random.Random(815)
    pixels = bytes(rng.randrange(256) for _ in range(160 * 128 * 3))
    image = Image.frombytes("RGB", (160, 128), pixels)
    output = BytesIO()
    image.save(output, "JPEG", quality=84, progressive=True, optimize=False)
    return output.getvalue()


def _catalog(data: bytes, *, enabled: bool, changed_identity: bool = False,
             builder_type=CatalogBuilder, cancelled=None, operation_budget=None,
             recovery_level=None, phase_events=None, allocation_status="free",
             reconstruction_ranges=None):
    builder_disks = []

    def disk_factory(_disk_number):
        disk = MemoryDisk(data, changed_identity=changed_identity)
        builder_disks.append(disk)
        return disk

    volume = NTFSVolume(7, 1, 0, len(data), 512, CLUSTER, 1024, 0, 0, ())
    builder = builder_type(disk_factory)
    profile = None
    if recovery_level is not None:
        profile = VolumeSelectionRequestDto.from_payload({
            "volumeId": "synthetic-volume", "recoveryLevel": recovery_level,
        })
        include_orphaned, force_fresh_validation, carving_options = (
            CatalogScanWorkflow._resolve_recovery_level(
                profile.recovery_level, profile.include_orphaned,
                profile.force_fresh_validation, profile.carving_options,
            )
        )
    else:
        include_orphaned = True
        force_fresh_validation = True
        carving_options = CarvingOptionsDto(
            enable_jpeg_fragment_reconstruction=enabled,
        )
    snapshot = builder.build(
        volume,
        include_orphaned=include_orphaned,
        precomputed_orphans={},
        precomputed_carving_ranges=((0, len(data)),) if include_orphaned else None,
        carving_options=carving_options,
        phase_callback=(
            (lambda phase, completed, total: phase_events.append((phase, completed, total)))
            if phase_events is not None else None
        ),
        cancellation_requested=cancelled,
        jpeg_operation_budget_usage=operation_budget,
        allocation_status=allocation_status,
        reconstruction_ranges=reconstruction_ranges,
    )
    return builder, snapshot, volume, builder_disks


class JPEGReconstructionIntegrationTests(unittest.TestCase):
    def test_unknown_allocation_candidate_reconstructs_and_extracts_without_integrity_claim(self):
        original = jpeg_fixture(seed=418, quality=81)
        fragmented, _oracle_continuation = _split_forward(original)
        source_hash_before = hashlib.sha256(fragmented).digest()
        contiguous = RawContentCarver(MemoryDisk(fragmented)).scan(((0, len(fragmented)),))
        self.assertFalse(any(item.data == original for item in contiguous.files))

        builder, snapshot, _volume, opened = _catalog(
            fragmented, enabled=True, recovery_level="advanced",
            allocation_status="unknown", reconstruction_ranges=((0, len(fragmented)),),
        )
        candidates = [
            node for node in snapshot.catalog.nodes.values()
            if node.candidate is not None
            and (node.properties.get("fragmentReconstruction") or {}).get("strategy")
            == "jpeg_fragment_reconstruction"
        ]
        self.assertEqual(1, len(candidates))
        self.assertEqual("unknown", candidates[0].properties["clusterAllocationStatus"])
        self.assertEqual("unknown", candidates[0].candidate.integrity_state)
        self.assertEqual("unknown", candidates[0].properties[
            "fragmentReconstruction"]["historicalIntegrity"])

        reader = NTFSContentReferenceReader(
            lambda _source: MemoryDisk(fragmented), builder.content_reference_store,
        )
        extractor = Extractor(
            snapshot.source, snapshot.catalog.nodes,
            root_nodes=snapshot.catalog.root_nodes, content_reader=reader,
        )
        with tempfile.TemporaryDirectory() as destination:
            self.assertGreaterEqual(extractor.extract(destination), 1)
            recovered_hashes = {
                hashlib.sha256(Path(os.path.join(root, name)).read_bytes()).digest()
                for root, _directories, names in os.walk(destination)
                for name in names
            }

        expected_hash = hashlib.sha256(original).digest()
        self.assertNotIn(expected_hash, {
            hashlib.sha256(item.data).digest() for item in contiguous.files
        })
        self.assertIn(expected_hash, recovered_hashes)
        self.assertEqual(source_hash_before, hashlib.sha256(fragmented).digest())
        self.assertTrue(all(disk.closed for disk in opened))

    def test_opt_in_reconstructs_and_extracts_a_candidate_missed_by_contiguous_carving(self):
        original = jpeg_fixture(seed=181, quality=78)
        self.assertGreater(len(original), CLUSTER * 3)
        fragmented, _oracle_continuation = _split_forward(original)
        contiguous = RawContentCarver(MemoryDisk(fragmented)).scan(((0, len(fragmented)),))
        self.assertFalse(any(item.data == original for item in contiguous.files))
        self.assertEqual(1, len(contiguous.files))

        _basic_builder, basic_snapshot, _basic_volume, _basic_opened = _catalog(
            fragmented, enabled=False, recovery_level="basic",
        )
        _intermediate_builder, intermediate_snapshot, _intermediate_volume, _intermediate_opened = _catalog(
            fragmented, enabled=False, recovery_level="intermediate",
        )
        self.assertIsNone(basic_snapshot.content_carving_summary)
        self.assertNotIn(
            "jpegFragmentReconstruction",
            intermediate_snapshot.content_carving_summary or {},
        )
        self.assertFalse(any(
            node.candidate is not None
            and "fragment_reconstruction" in node.candidate.discovery_methods
            for node in intermediate_snapshot.catalog.nodes.values()
        ))

        advanced_phases = []
        builder, snapshot, _volume, opened = _catalog(
            fragmented, enabled=False, recovery_level="advanced", phase_events=advanced_phases,
        )
        self.assertLess(
            next(i for i, event in enumerate(advanced_phases)
                 if event[0] in {"content_carving", "unknown_allocation_search"}),
            next(i for i, event in enumerate(advanced_phases) if event[0] == "jpeg_reconstruction"),
        )
        candidates = [
            node for node in snapshot.catalog.nodes.values()
            if node.candidate is not None
            and "fragment_reconstruction" in node.candidate.discovery_methods
            and (node.properties.get("fragmentReconstruction") or {}).get("strategy")
            == "jpeg_fragment_reconstruction"
        ]
        self.assertEqual(1, len(candidates))
        node = candidates[0]
        self.assertEqual("unknown", node.candidate.integrity_state)
        self.assertEqual("unique_structural_hypothesis_in_scope",
                         node.properties["fragmentReconstruction"]["searchClassification"])
        self.assertEqual("search_exhausted", snapshot.content_carving_summary[
            "jpegFragmentReconstruction"]["stopReason"])
        self.assertEqual(2, node.properties["fragmentReconstruction"]["extentCount"])

        reader = NTFSContentReferenceReader(
            lambda _source: MemoryDisk(fragmented), builder.content_reference_store,
        )
        extractor = Extractor(
            snapshot.source, snapshot.catalog.nodes,
            root_nodes=snapshot.catalog.root_nodes, content_reader=reader,
        )
        with tempfile.TemporaryDirectory() as destination:
            recovered_count = extractor.extract(destination)
            recovered_paths = [
                os.path.join(root, name)
                for root, _directories, names in os.walk(destination)
                for name in names
            ]
            self.assertEqual(recovered_count, len(recovered_paths))
            recovered_hashes = {
                hashlib.sha256(Path(path).read_bytes()).hexdigest()
                for path in recovered_paths
            }

        # The expected bytes and hash are test-oracle data only.
        expected_hash = hashlib.sha256(original).hexdigest()
        self.assertNotIn(expected_hash, {
            hashlib.sha256(item.data).hexdigest() for item in contiguous.files
        })
        self.assertIn(expected_hash, recovered_hashes)
        self.assertEqual(2, recovered_count)
        self.assertEqual(1, len(recovered_hashes - {expected_hash}))
        self.assertTrue(all(disk.closed for disk in opened))

    def test_integrated_three_extent_reconstruction_extracts_exact_fixture_bytes(self):
        original = _jpeg_fixture(
            width=96, height=96, seed=9001, quality=95, subsampling=2,
        )
        fragmented, continuation_offsets, cut_positions = _three_extent_source(original)
        source_hash_before = hashlib.sha256(fragmented).digest()

        contiguous = RawContentCarver(MemoryDisk(fragmented)).scan(((0, len(fragmented)),))
        self.assertFalse(any(item.data == original for item in contiguous.files))

        builder, snapshot, _volume, opened = _catalog(fragmented, enabled=True)
        candidates = [
            node for node in snapshot.catalog.nodes.values()
            if node.candidate is not None
            and (node.properties.get("fragmentReconstruction") or {}).get("strategy")
            == "jpeg_fragment_reconstruction"
        ]
        self.assertEqual(1, len(candidates))
        candidate = candidates[0]
        evidence = candidate.properties["fragmentReconstruction"]
        self.assertEqual(3, evidence["extentCount"])
        self.assertEqual("unknown", candidate.candidate.integrity_state)
        self.assertEqual("search_exhausted", snapshot.content_carving_summary[
            "jpegFragmentReconstruction"]["stopReason"])
        self.assertEqual(
            (0, cut_positions[0], cut_positions[1]),
            tuple(item["logicalOffset"] for item in evidence["orderedFragments"]),
        )
        self.assertEqual(
            (0, continuation_offsets[0], continuation_offsets[1]),
            tuple(item["physicalOffset"] for item in evidence["orderedFragments"]),
        )

        reader = NTFSContentReferenceReader(
            lambda _source: MemoryDisk(fragmented), builder.content_reference_store,
        )
        extractor = Extractor(
            snapshot.source, snapshot.catalog.nodes,
            root_nodes=snapshot.catalog.root_nodes, content_reader=reader,
        )
        with tempfile.TemporaryDirectory() as destination:
            recovered_count = extractor.extract(destination)
            recovered_hashes = {
                hashlib.sha256(Path(os.path.join(root, name)).read_bytes()).digest()
                for root, _directories, names in os.walk(destination)
                for name in names
            }

        # The oracle hash, cuts and continuation positions are used only after extraction.
        expected_hash = hashlib.sha256(original).digest()
        self.assertNotIn(expected_hash, {
            hashlib.sha256(item.data).digest() for item in contiguous.files
        })
        self.assertIn(expected_hash, recovered_hashes)
        self.assertGreaterEqual(recovered_count, 1)
        self.assertEqual(source_hash_before, hashlib.sha256(fragmented).digest())
        self.assertTrue(all(disk.closed for disk in opened))

    def test_integrated_restart_enabled_jpeg_is_reconstructed_and_extracted(self):
        original = _jpeg_fixture(
            width=96, height=96, seed=771, quality=94,
            subsampling=2, restart_blocks=4,
        )
        with Image.open(BytesIO(original)) as image:
            image.load()
        fragmented, _oracle_continuation = _split_forward(original)
        source_hash_before = hashlib.sha256(fragmented).digest()

        contiguous = RawContentCarver(MemoryDisk(fragmented)).scan(((0, len(fragmented)),))
        self.assertFalse(any(item.data == original for item in contiguous.files))

        builder, snapshot, _volume, opened = _catalog(fragmented, enabled=True)
        candidates = [
            node for node in snapshot.catalog.nodes.values()
            if node.candidate is not None
            and (node.properties.get("fragmentReconstruction") or {}).get("strategy")
            == "jpeg_fragment_reconstruction"
        ]
        self.assertEqual(1, len(candidates))
        self.assertEqual("search_exhausted", snapshot.content_carving_summary[
            "jpegFragmentReconstruction"]["stopReason"])

        reader = NTFSContentReferenceReader(
            lambda _source: MemoryDisk(fragmented), builder.content_reference_store,
        )
        extractor = Extractor(
            snapshot.source, snapshot.catalog.nodes,
            root_nodes=snapshot.catalog.root_nodes, content_reader=reader,
        )
        with tempfile.TemporaryDirectory() as destination:
            recovered_count = extractor.extract(destination)
            recovered_hashes = {
                hashlib.sha256(Path(os.path.join(root, name)).read_bytes()).digest()
                for root, _directories, names in os.walk(destination)
                for name in names
            }

        expected_hash = hashlib.sha256(original).digest()
        self.assertNotIn(expected_hash, {
            hashlib.sha256(item.data).digest() for item in contiguous.files
        })
        self.assertIn(expected_hash, recovered_hashes)
        self.assertGreaterEqual(recovered_count, 1)
        self.assertEqual("unknown", candidates[0].candidate.integrity_state)
        self.assertEqual(source_hash_before, hashlib.sha256(fragmented).digest())
        self.assertTrue(all(disk.closed for disk in opened))

    def test_reconstruction_is_disabled_by_default_and_progressive_jpeg_stays_contiguous(self):
        original = _progressive_jpeg()
        self.assertGreater(len(original), CLUSTER * 2)
        contiguous = RawContentCarver(MemoryDisk(original)).scan(((0, len(original)),))
        self.assertTrue(any(item.data == original for item in contiguous.files))

        builder, snapshot, _volume, _opened = _catalog(original, enabled=False)
        self.assertNotIn("jpegFragmentReconstruction", snapshot.content_carving_summary)
        self.assertFalse(any(
            node.candidate is not None
            and (node.properties.get("fragmentReconstruction") or {}).get("strategy")
            in {"jpeg_fragment_reconstruction", "jpeg_exif_thumbnail"}
            for node in snapshot.catalog.nodes.values()
        ))

        _builder, advanced_snapshot, _volume, _opened = _catalog(original, enabled=True)
        advanced_summary = advanced_snapshot.content_carving_summary[
            "jpegFragmentReconstruction"
        ]
        self.assertGreater(advanced_summary["unsupportedCandidates"], 0)
        self.assertEqual("unknown", advanced_summary["integrity"])
        self.assertTrue(any(
            node.candidate is not None
            and node.name.startswith("Carved_")
            and node.name.casefold().endswith(".jpg")
            for node in advanced_snapshot.catalog.nodes.values()
        ))
        self.assertFalse(any(
            node.candidate is not None
            and (node.properties.get("fragmentReconstruction") or {}).get("strategy")
            == "jpeg_fragment_reconstruction"
            for node in advanced_snapshot.catalog.nodes.values()
        ))

    def test_resource_limited_search_does_not_publish_a_unique_candidate(self):
        original = jpeg_fixture(seed=181, quality=78)
        fragmented, _oracle_continuation = _split_forward(original)
        with patch.object(CatalogBuilder, "JPEG_ADVANCED_MAX_WORK_UNITS", 1):
            _builder, snapshot, _volume, _opened = _catalog(fragmented, enabled=True)
        summary = snapshot.content_carving_summary["jpegFragmentReconstruction"]
        self.assertNotEqual("search_exhausted", summary["stopReason"])
        self.assertEqual("inconclusive_search", summary["classification"])
        self.assertEqual(0, summary["catalogCandidatesAdded"])
        self.assertFalse(any(
            node.candidate is not None
            and (node.properties.get("fragmentReconstruction") or {}).get("strategy")
            == "jpeg_fragment_reconstruction"
            for node in snapshot.catalog.nodes.values()
        ))

    def test_missing_prior_signature_history_is_inconclusive_not_unique(self):
        original = jpeg_fixture(seed=181, quality=78)
        fragmented, _oracle_continuation = _split_forward(original)
        _builder, snapshot, _volume, _opened = _catalog(
            fragmented,
            enabled=True,
            operation_budget={"jpegSignatureHistoryComplete": False},
        )
        summary = snapshot.content_carving_summary["jpegFragmentReconstruction"]
        self.assertEqual("signature_history_incomplete", summary["stopReason"])
        self.assertEqual("inconclusive_search", summary["classification"])
        self.assertFalse(summary["scopeComplete"])
        self.assertEqual(0, summary["catalogCandidatesAdded"])
        self.assertFalse(any(
            node.candidate is not None
            and (node.properties.get("fragmentReconstruction") or {}).get("strategy")
            == "jpeg_fragment_reconstruction"
            for node in snapshot.catalog.nodes.values()
        ))

    def test_competing_structural_hypotheses_remain_ambiguous_and_unpublished(self):
        original = jpeg_fixture(seed=721, quality=84)
        cut = CLUSTER * 2
        fragmented = bytearray(original[:cut])
        fragmented.extend(b"\xa5" * (CLUSTER * 3 - len(fragmented)))
        fragmented.extend(original[cut:])
        fragmented.extend(b"\x5a" * ((CLUSTER - len(fragmented) % CLUSTER) % CLUSTER))
        fragmented.extend(original[cut:])
        fragmented = bytes(fragmented)
        _builder, snapshot, _volume, _opened = _catalog(fragmented, enabled=True)
        summary = snapshot.content_carving_summary["jpegFragmentReconstruction"]
        self.assertEqual("ambiguous", summary["classification"])
        self.assertEqual("ambiguous", summary["stopReason"])
        self.assertGreaterEqual(summary["structuralHypotheses"], 1)
        self.assertEqual(0, summary["catalogCandidatesAdded"])
        self.assertFalse(any(
            node.candidate is not None
            and (node.properties.get("fragmentReconstruction") or {}).get("strategy")
            == "jpeg_fragment_reconstruction"
            for node in snapshot.catalog.nodes.values()
        ))

    def test_referenced_exif_thumbnail_is_published_as_an_unverified_component(self):
        thumbnail = jpeg_bytes((37, 25), 59)
        _original_parent, damaged_parent, _oracle_offset = parent_with_thumbnail(
            thumbnail, damage="overwrite",
        )
        contiguous = RawContentCarver(MemoryDisk(damaged_parent)).scan(
            ((0, len(damaged_parent)),),
        )
        thumbnail_hash = hashlib.sha256(thumbnail).hexdigest()
        self.assertNotIn(thumbnail_hash, {
            hashlib.sha256(item.data).hexdigest() for item in contiguous.files
        })
        builder, snapshot, _volume, _opened = _catalog(damaged_parent, enabled=True)
        summary = snapshot.content_carving_summary["jpegFragmentReconstruction"]
        self.assertEqual("extracted", summary["thumbnailOutcomes"][0]["status"])
        nodes = [
            node for node in snapshot.catalog.nodes.values()
            if node.candidate is not None
            and (node.properties.get("fragmentReconstruction") or {}).get("strategy")
            == "jpeg_exif_thumbnail"
        ]
        self.assertEqual(1, len(nodes))
        self.assertEqual("unknown", nodes[0].candidate.integrity_state)
        self.assertEqual("unknown", nodes[0].properties["fragmentReconstruction"][
            "historicalIntegrity"])
        reader = NTFSContentReferenceReader(
            lambda _source: MemoryDisk(damaged_parent), builder.content_reference_store,
        )
        extractor = Extractor(
            snapshot.source, snapshot.catalog.nodes,
            root_nodes=snapshot.catalog.root_nodes, content_reader=reader,
        )
        with tempfile.TemporaryDirectory() as destination:
            extractor.extract(destination)
            recovered_hashes = {
                hashlib.sha256(Path(os.path.join(root, name)).read_bytes()).hexdigest()
                for root, _directories, names in os.walk(destination)
                for name in names
            }
        self.assertIn(thumbnail_hash, recovered_hashes)

        component = nodes[0]
        source_range = component.properties["fragmentReconstruction"]["sourceRanges"][0]
        changed_parent = bytearray(damaged_parent)
        changed_parent[source_range[0]] ^= 0x01
        changed_reader = NTFSContentReferenceReader(
            lambda _source: MemoryDisk(bytes(changed_parent)),
            builder.content_reference_store,
        )
        changed_extractor = Extractor(
            snapshot.source, snapshot.catalog.nodes,
            root_nodes=snapshot.catalog.root_nodes, content_reader=changed_reader,
        )
        with tempfile.TemporaryDirectory() as destination:
            recovered_count = changed_extractor.extract(
                destination, selected_nodes=[component],
            )
            output_paths = [
                os.path.join(root, name)
                for root, _directories, names in os.walk(destination)
                for name in names
            ]
        self.assertEqual(0, recovered_count)
        self.assertEqual([], output_paths)
        self.assertEqual("content_mismatch", changed_extractor.results[0].status)

    def test_option_contract_is_false_by_default_and_boolean_only(self):
        self.assertFalse(CarvingOptionsDto.from_payload({}).enable_jpeg_fragment_reconstruction)
        self.assertTrue(CarvingOptionsDto.from_payload({
            "enableJpegFragmentReconstruction": True,
        }).enable_jpeg_fragment_reconstruction)
        with self.assertRaises(ValueError):
            CarvingOptionsDto.from_payload({"enableJpegFragmentReconstruction": 1})

    def test_cancellation_stops_before_publishing_fragment_candidates(self):
        original = jpeg_fixture(seed=181, quality=78)
        fragmented, _oracle_continuation = _split_forward(original)
        _builder, snapshot, _volume, _opened = _catalog(
            fragmented, enabled=True, cancelled=lambda: True,
        )
        summary = snapshot.content_carving_summary["jpegFragmentReconstruction"]
        self.assertEqual("cancelled", summary["classification"])
        self.assertEqual("cancelled", summary["stopReason"])
        self.assertEqual(0, summary["catalogCandidatesAdded"])
        self.assertFalse(any(
            node.candidate is not None
            and (node.properties.get("fragmentReconstruction") or {}).get("strategy")
            == "jpeg_fragment_reconstruction"
            for node in snapshot.catalog.nodes.values()
        ))

    def test_source_identity_change_rejects_catalog_references_before_output(self):
        original = jpeg_fixture(seed=181, quality=78)
        fragmented, _oracle_continuation = _split_forward(original)
        builder, snapshot, _volume, _opened = _catalog(fragmented, enabled=True)
        reader = NTFSContentReferenceReader(
            lambda _source: MemoryDisk(fragmented, changed_identity=True),
            builder.content_reference_store,
        )
        extractor = Extractor(
            snapshot.source, snapshot.catalog.nodes,
            root_nodes=snapshot.catalog.root_nodes, content_reader=reader,
        )
        with tempfile.TemporaryDirectory() as destination:
            self.assertEqual(0, extractor.extract(destination))
            self.assertEqual([], [
                name for _root, _directories, names in os.walk(destination) for name in names
            ])
        self.assertTrue(extractor.results)
        self.assertTrue(all(item.status == "invalid_data" for item in extractor.results))

    def test_source_byte_change_after_catalog_publication_fails_digest_check(self):
        original = jpeg_fixture(seed=181, quality=78)
        fragmented, _oracle_continuation = _split_forward(original)
        builder, snapshot, _volume, _opened = _catalog(fragmented, enabled=True)
        candidate = next(
            node for node in snapshot.catalog.nodes.values()
            if node.candidate is not None
            and (node.properties.get("fragmentReconstruction") or {}).get("strategy")
            == "jpeg_fragment_reconstruction"
        )
        first_range_start = candidate.properties["fragmentReconstruction"]["sourceRanges"][0][0]
        changed = bytearray(fragmented)
        changed[first_range_start] ^= 0x01
        reader = NTFSContentReferenceReader(
            lambda _source: MemoryDisk(bytes(changed)), builder.content_reference_store,
        )
        extractor = Extractor(
            snapshot.source, snapshot.catalog.nodes,
            root_nodes=snapshot.catalog.root_nodes, content_reader=reader,
        )
        with tempfile.TemporaryDirectory() as destination:
            recovered_count = extractor.extract(destination)
            recovered_paths = [
                os.path.join(root, name)
                for root, _directories, names in os.walk(destination)
                for name in names
            ]
            recovered_hashes = {
                hashlib.sha256(Path(path).read_bytes()).hexdigest()
                for path in recovered_paths
            }
        self.assertEqual(recovered_count, len(recovered_paths))
        self.assertTrue(any(
            item.status == "content_mismatch"
            and (item.node.properties.get("fragmentReconstruction") or {}).get("strategy")
            == "jpeg_fragment_reconstruction"
            for item in extractor.results
        ))
        self.assertNotIn(hashlib.sha256(original).hexdigest(), recovered_hashes)


if __name__ == "__main__":
    unittest.main()
