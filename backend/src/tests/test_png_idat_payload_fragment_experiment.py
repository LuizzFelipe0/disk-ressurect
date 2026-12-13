"""Synthetic coverage for the bounded PNG IDAT payload reconstruction path.

Fixture oracles (original bytes, SHA-256, actual cut and continuation location)
remain outside the production search and are consulted only after each search.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import os
import random
import struct
import sys
import tempfile
import time
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))

from infrastructure.carving.content_carver import RawContentCarver
from infrastructure.carving.png_idat_fragment_reconstructor import PNGIDATFragmentReconstructor
from infrastructure.filesystems.ntfs.catalog_builder import CatalogBuilder
from infrastructure.filesystems.ntfs.readers.content_reference_reader import NTFSContentReferenceReader
from infrastructure.recovery.extractor import Extractor
from infrastructure.carving.png_idat_payload_fragment_reconstructor import (
    PNGIDATPayloadFragmentReconstructor,
    PNGIDATPayloadSearchLimits as Limits,
)
from infrastructure.filesystems.ntfs.catalog_png import reconstruct_png_payload_fragments
from infrastructure.recovery.png_fragment_content_reader import PNGFragmentContentReferenceReader
from infrastructure.disk.output_safety import OutputSafetyGuard
from modules.catalog.entities import CatalogNode, RecoveryCatalog, RecoveryCatalogSnapshot
from modules.catalog.dto import CarvingOptionsDto
from modules.disk.entities import NTFSVolume
from modules.recovery.entities import ContentReadError, RecoveryCandidate, RecoveryEvidence
from modules.storage.entities import StorageSource
from test_png_idat_fragment_reconstructor import MemoryDisk
from test_png_progressive_reconstruction_experiment import _parts_png
from helpers import make_recovery_workflow


PNG = b"\x89PNG\r\n\x1a\n"
CLUSTER = 4096


@dataclass(frozen=True)
class _FixtureOracle:
    source: MemoryDisk
    original: bytes
    expected_sha256: str
    signature_offsets: tuple[int, ...]
    eligible_ranges: tuple[tuple[int, int], ...]
    actual_cut: int
    actual_continuation: int


def _chunk(kind, payload):
    return (struct.pack(">I", len(payload)) + kind + payload
            + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF))


def _idat_png(seed=2301, *, level=0, different_suffix=False):
    rng = random.Random(seed)
    rows = []
    for row in range(32):
        pixels = bytes(rng.randrange(256) for _ in range(32 * 4))
        rows.append(b"\x00" + pixels)
    raw = bytearray(b"".join(rows))
    if different_suffix:
        # Preserve enough raw bytes that the level-0 zlib stream has a common
        # prefix across the fixture cut; vary only later scanline bytes.
        for index in range(len(raw) - 64, len(raw)):
            raw[index] ^= 0x5A
    ihdr = _chunk(b"IHDR", struct.pack(">IIBBBBB", 32, 32, 8, 6, 0, 0, 0))
    compressed = zlib.compress(bytes(raw), level)
    return PNG + ihdr + _chunk(b"IDAT", compressed) + _chunk(b"IEND", b"")


def _fragmented_fixture(*, tail_cluster=12, signature_cluster=0,
                        include_decoys=False, include_interleaved=False,
                        ambiguity=False, damage=None):
    original = _idat_png()
    cut = 4096
    signature = signature_cluster * CLUSTER
    continuation = tail_cluster * CLUSTER
    clusters = 64
    data = bytearray(b"\xA5" * (clusters * CLUSTER))
    data[signature:signature + cut] = original[:cut]
    foreign_gap = b"FOREIGN-FILE-CONTENT-BETWEEN-PNG-EXTENTS"
    data[6 * CLUSTER:6 * CLUSTER + len(foreign_gap)] = foreign_gap
    tail = original[cut:]
    if damage == "overwrite":
        tail = tail[:-5] + bytes((tail[-5] ^ 1,)) + tail[-4:]
    elif damage == "crc":
        corrupted = bytearray(tail)
        # The split tail includes the original IDAT CRC; corrupt its first byte.
        crc_index = (33 + 8 + int.from_bytes(original[33:37], "big") + 4) - cut
        corrupted[crc_index] ^= 1
        tail = bytes(corrupted)
    if damage != "missing":
        data[continuation:continuation + len(tail)] = tail
    eligible = [(signature, signature + 8 * CLUSTER),
                (continuation, continuation + CLUSTER)]
    if include_decoys:
        decoy = _idat_png(seed=993, level=0)
        data[16 * CLUSTER:16 * CLUSTER + len(decoy) - cut] = decoy[cut:]
        eligible.append((16 * CLUSTER, 17 * CLUSTER))
    signatures = [signature]
    if include_interleaved:
        contiguous = _idat_png(seed=781, level=6)
        other_offset = (52 if signature_cluster == 40 else 40) * CLUSTER
        data[other_offset:other_offset + len(contiguous)] = contiguous
        signatures.append(other_offset)
        eligible.append((other_offset, other_offset + 4 * CLUSTER))
    if ambiguity:
        alternative = _idat_png(seed=2301, level=0, different_suffix=True)
        alt_continuation = 24 * CLUSTER
        data[alt_continuation:alt_continuation + len(alternative) - cut] = alternative[cut:]
        eligible.append((alt_continuation, alt_continuation + CLUSTER))
    eligible = tuple(sorted(set(eligible)))
    source = MemoryDisk(data)
    source.identity = "synthetic-source-v1"
    return _FixtureOracle(
        source, original, hashlib.sha256(original).hexdigest(),
        tuple(signatures), eligible, signature + cut, continuation,
    )


class PNGIDATPayloadFragmentExperimentTests(unittest.TestCase):
    def _run(self, fixture, *, limits=Limits(), clock=time.monotonic,
             signature_offsets=None, eligible_ranges=None, cancelled=lambda: False):
        return PNGIDATPayloadFragmentReconstructor(
            fixture.source, source_identity="synthetic-source-v1",
            identity_validator=lambda expected: fixture.source.identity == expected,
            volume_start=0, volume_end=fixture.source.size,
            cluster_size=CLUSTER, limits=limits, monotonic=clock,
            cancelled=cancelled,
        ).search(
            fixture.signature_offsets if signature_offsets is None else signature_offsets,
            fixture.eligible_ranges if eligible_ranges is None else eligible_ranges,
        )

    def _oracle_matches(self, fixture, result):
        # Test-only evaluation, performed after the algorithm has returned.
        return [item.candidate_sha256 == fixture.expected_sha256
                for item in result.hypotheses]

    def test_baselines_miss_split_idat_while_bounded_experiment_recovers_exact_original(self):
        fixture = _fragmented_fixture(tail_cluster=12)
        idat_start = 33
        idat_payload_start = idat_start + 8
        idat_end = idat_start + 12 + int.from_bytes(
            fixture.original[idat_start:idat_start + 4], "big",
        )
        self.assertGreater(fixture.actual_cut, idat_payload_start)
        self.assertLess(fixture.actual_cut, idat_end)
        contiguous = RawContentCarver(fixture.source).scan(fixture.eligible_ranges)
        contiguous_reads = fixture.source.read_bytes
        fixture.source.read_log.clear()
        fixture.source.read_bytes = 0
        previous = PNGIDATFragmentReconstructor(
            fixture.source, volume_start=0, volume_end=fixture.source.size,
            cluster_size=CLUSTER,
        ).reconstruct(fixture.signature_offsets, fixture.eligible_ranges)
        previous_reads = previous.bytes_read
        fixture.source.read_log.clear()
        fixture.source.read_bytes = 0
        result = self._run(fixture)

        self.assertFalse(any(item.extension == ".png" for item in contiguous.files))
        self.assertFalse(previous.candidates)
        self.assertEqual("search_exhausted", previous.stop_reason)
        self.assertEqual("search_exhausted", result.stop_reason)
        self.assertEqual("unique_structural_hypothesis_in_scope", result.classification)
        self.assertEqual([True], self._oracle_matches(fixture, result))
        self.assertEqual(1, len(result.hypotheses))
        # The discovered tuple is later checked against the evaluator's private
        # expected positions to report what was inferred.
        self.assertEqual(fixture.actual_cut, result.hypotheses[0].cut_offset)
        self.assertEqual(fixture.actual_continuation, result.hypotheses[0].continuation_offset)
        self.assertGreater(result.bytes_read, 0)
        self.assertGreater(contiguous_reads, 0)
        self.assertGreaterEqual(previous_reads, 0)
        self.assertLessEqual(result.combinations, 256)
        self.assertLessEqual(result.bytes_read, 32 * 1024 * 1024)
        self.assertLessEqual(result.retained_bytes_estimate, 16 * 1024 * 1024)

    def test_opt_in_catalog_scan_publishes_and_extracts_payload_hypothesis(self):
        fixture = _fragmented_fixture(tail_cluster=12)
        source = StorageSource(
            "synthetic-source-v1", "physical_disk", "Synthetic source",
            fixture.source.size, 512, "7",
        )
        volume = NTFSVolume(
            7, 1, 0, fixture.source.size, 512, CLUSTER, 1024, 0, 0, (),
        )
        builder = CatalogBuilder(
            lambda _disk_number: fixture.source,
            source_resolver=lambda _disk_number: source,
        )
        snapshot = builder.build(
            volume,
            include_orphaned=True,
            precomputed_orphans={},
            precomputed_carving_ranges=fixture.eligible_ranges,
            carving_options=CarvingOptionsDto(
                enable_png_fragment_reconstruction=True,
            ),
        )
        nodes = [
            node for node in snapshot.catalog.nodes.values()
            if node.candidate is not None
            and node.properties.get("fragmentReconstruction", {}).get("strategy")
            == "single_idat_payload_split"
        ]
        self.assertEqual(1, len(nodes))
        self.assertEqual("unknown", nodes[0].candidate.integrity_state)
        self.assertEqual("search_exhausted", snapshot.content_carving_summary[
            "pngPayloadFragmentReconstruction"]["stopReason"])
        self.assertEqual(
            "unique_structural_hypothesis_in_scope",
            snapshot.content_carving_summary[
                "pngPayloadFragmentReconstruction"]["classification"],
        )

        content_reader = NTFSContentReferenceReader(
            lambda _source: fixture.source, builder.content_reference_store,
        )
        extractor = Extractor(
            snapshot.source, snapshot.catalog.nodes,
            root_nodes=snapshot.catalog.root_nodes,
            content_reader=content_reader,
        )
        repo = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
        with tempfile.TemporaryDirectory(dir=repo, prefix=".phase7e-png-output-") as output:
            self.assertEqual(1, extractor.extract(output, [nodes[0]]))
            extracted_path = next(Path(output).rglob("*.png"))
            extracted = extracted_path.read_bytes()
        self.assertEqual(fixture.original, extracted)
        self.assertEqual(fixture.expected_sha256, hashlib.sha256(extracted).hexdigest())

    def test_payload_candidate_rereads_extents_and_rejects_changed_content(self):
        fixture = _fragmented_fixture(tail_cluster=12)
        source = StorageSource(
            "synthetic-source-v1", "physical_disk", "Synthetic source",
            fixture.source.size, 512, "7",
        )
        volume = NTFSVolume(
            7, 1, 0, fixture.source.size, 512, CLUSTER, 1024, 0, 0, (),
        )
        builder = CatalogBuilder(
            lambda _disk_number: fixture.source,
            source_resolver=lambda _disk_number: source,
        )
        snapshot = builder.build(
            volume,
            include_orphaned=True,
            precomputed_orphans={},
            precomputed_carving_ranges=fixture.eligible_ranges,
            carving_options=CarvingOptionsDto(
                enable_png_fragment_reconstruction=True,
            ),
        )
        node = next(
            node for node in snapshot.catalog.nodes.values()
            if node.candidate is not None
            and node.properties.get("fragmentReconstruction", {}).get("strategy")
            == "single_idat_payload_split"
        )
        self.assertIsNone(
            builder.content_reference_store.resolve(
                node.candidate.content_reference.reference_id,
            )[2].record.resident_data,
        )
        changed = bytearray(fixture.source.data)
        changed[fixture.actual_continuation + 32] ^= 0x01
        fixture.source.data = bytes(changed)

        content_reader = NTFSContentReferenceReader(
            lambda _source: fixture.source, builder.content_reference_store,
            lambda source_id: source_id == "synthetic-source-v1",
        )
        extractor = Extractor(
            snapshot.source, snapshot.catalog.nodes,
            root_nodes=snapshot.catalog.root_nodes,
            content_reader=content_reader,
        )
        repo = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
        with tempfile.TemporaryDirectory(dir=repo, prefix=".phase7e-png-changed-") as output:
            self.assertEqual(0, extractor.extract(output, [node]))
            self.assertFalse(tuple(Path(output).rglob("*.png")))
        self.assertEqual("content_mismatch", extractor.results[0].status)

    def test_catalog_scan_propagates_cancellation_to_payload_search(self):
        fixture = _fragmented_fixture(tail_cluster=12)
        source = StorageSource(
            "synthetic-source-v1", "physical_disk", "Synthetic source",
            fixture.source.size, 512, "7",
        )
        volume = NTFSVolume(7, 1, 0, fixture.source.size, 512, CLUSTER, 1024, 0, 0, ())
        snapshot = CatalogBuilder(
            lambda _disk_number: fixture.source,
            source_resolver=lambda _disk_number: source,
        ).build(
            volume,
            include_orphaned=True,
            precomputed_orphans={},
            precomputed_carving_ranges=fixture.eligible_ranges,
            carving_options=CarvingOptionsDto(
                enable_png_fragment_reconstruction=True,
            ),
            cancellation_requested=lambda: True,
        )

        result = snapshot.content_carving_summary["pngPayloadFragmentReconstruction"]
        self.assertEqual("cancelled", result["stopReason"])
        self.assertEqual("cancelled", result["classification"])
        self.assertEqual(0, result["catalogCandidatesAdded"])

    def test_incomplete_window_is_not_reported_as_a_completed_payload_search(self):
        partial = reconstruct_png_payload_fragments(
            None, None, (), (), volume_start=0, volume_end=4096,
            cluster_size=CLUSTER, source=None, volume=None, source_id="synthetic",
            source_resolver=None, ranges_complete=False,
        )
        self.assertEqual("signature_discovery_incomplete", partial["stopReason"])
        self.assertEqual("inconclusive_search", partial["classification"])

        cancelled = reconstruct_png_payload_fragments(
            None, None, (), (), volume_start=0, volume_end=4096,
            cluster_size=CLUSTER, source=None, volume=None, source_id="synthetic",
            source_resolver=None, ranges_complete=False, cancelled=lambda: True,
        )
        self.assertEqual("cancelled", cancelled["stopReason"])
        self.assertEqual("cancelled", cancelled["classification"])

    def test_second_fragment_distance_is_discovered_without_oracle_offsets(self):
        fixture = _fragmented_fixture(tail_cluster=24)
        result = self._run(fixture)
        self.assertEqual("search_exhausted", result.stop_reason)
        self.assertEqual([True], self._oracle_matches(fixture, result))
        self.assertEqual(fixture.actual_continuation,
                         result.hypotheses[0].continuation_offset)

    def test_contiguous_and_existing_complete_idat_controls_remain_separate(self):
        original, _, _ = _parts_png(8, 4, 2, level=3, seed=18)
        source = MemoryDisk(original)
        self.assertTrue(any(item.extension == ".png"
                            for item in RawContentCarver(source).scan(((0, len(original)),)).files))

        from test_png_idat_fragment_reconstructor import _fixture as complete_fixture
        complete_original, complete_data = complete_fixture(foreign=True, seed=73)
        complete_source = MemoryDisk(complete_data)
        old = PNGIDATFragmentReconstructor(
            complete_source, volume_start=0, volume_end=complete_source.size,
            cluster_size=CLUSTER,
        ).reconstruct((0,), ((0, complete_source.size),))
        self.assertTrue(any(item.data == complete_original for item in old.candidates))

    def test_second_fragment_can_precede_first_extent_and_interleaved_png_is_not_a_hint(self):
        fixture = _fragmented_fixture(tail_cluster=8, signature_cluster=40,
                                      include_interleaved=True)
        contiguous = RawContentCarver(fixture.source).scan(fixture.eligible_ranges)
        result = self._run(fixture)
        matches = self._oracle_matches(fixture, result)
        self.assertTrue(any(matches))
        self.assertTrue(any(item.offset == 52 * CLUSTER and item.extension == ".png"
                            for item in contiguous.files))
        self.assertEqual("unique_structural_hypothesis_in_scope", result.classification)
        self.assertEqual(1, len(result.hypotheses))
        self.assertEqual(1, sum(matches))
        match = result.hypotheses[matches.index(True)]
        self.assertLess(match.continuation_offset, match.signature_offset)
        self.assertEqual("search_exhausted", result.stop_reason)

    def test_foreign_plausible_tail_missing_overwritten_and_bad_crc_are_not_originals(self):
        cases = [
            (_fragmented_fixture(tail_cluster=12, include_decoys=True), True),
            (_fragmented_fixture(tail_cluster=12, damage="missing"), False),
            (_fragmented_fixture(tail_cluster=12, damage="overwrite"), False),
            (_fragmented_fixture(tail_cluster=12, damage="crc"), False),
        ]
        for fixture, expected_match in cases:
            with self.subTest(ranges=fixture.eligible_ranges):
                result = self._run(fixture)
                matches = self._oracle_matches(fixture, result)
                self.assertEqual(expected_match, any(matches))
                if expected_match:
                    self.assertEqual(1, sum(matches))
                    self.assertEqual(1, len(result.hypotheses),
                                     "plausible foreign continuation was accepted")
                if result.stop_reason == "search_exhausted":
                    if not expected_match:
                        self.assertNotEqual("unique_structural_hypothesis_in_scope",
                                            result.classification)

    def test_two_structurally_valid_continuations_remain_ambiguous(self):
        fixture = _fragmented_fixture(tail_cluster=12, ambiguity=True)
        result = self._run(fixture)
        matches = self._oracle_matches(fixture, result)
        self.assertGreaterEqual(len(result.hypotheses), 2)
        self.assertEqual("ambiguous", result.classification)
        self.assertEqual("search_exhausted", result.stop_reason)
        self.assertEqual(1, sum(matches))

    def test_budget_exhaustion_never_reports_a_unique_hypothesis(self):
        fixture = _fragmented_fixture(tail_cluster=12)
        limits = Limits(combinations=1)
        result = self._run(fixture, limits=limits)
        self.assertEqual("combination_limit", result.stop_reason)
        self.assertNotEqual("unique_structural_hypothesis_in_scope", result.classification)
        self.assertLessEqual(result.combinations, 1)

    def test_incomplete_search_keeps_observed_hypothesis_inconclusive(self):
        fixture = _fragmented_fixture(tail_cluster=8, signature_cluster=40)
        result = self._run(fixture, limits=Limits(combinations=9),
                           eligible_ranges=((0, fixture.source.size),))
        self.assertEqual("combination_limit", result.stop_reason)
        self.assertEqual("inconclusive_search", result.classification)
        self.assertEqual(1, len(result.hypotheses))
        self.assertFalse(result.hypotheses[0].search_complete)
        self.assertEqual("inconclusive_search", result.hypotheses[0].search_classification)

    def test_independent_resource_limits_have_distinct_stop_reasons(self):
        cases = (
            (Limits(bytes_read=8), "byte_limit"),
            (Limits(read_operations=1), "read_operation_limit"),
            (Limits(seconds=0.5), "time_limit"),
            (Limits(retained_bytes=1), "memory_limit"),
            (Limits(max_continuation_offsets=2), "continuation_offset_limit"),
            (Limits(max_cut_offsets=1), "cut_offset_limit"),
            (Limits(max_signatures=1), "signature_limit"),
            (Limits(max_eligible_ranges=1), "eligible_range_limit"),
        )
        for limits, expected_reason in cases:
            fixture = _fragmented_fixture(tail_cluster=12)
            with self.subTest(reason=expected_reason):
                signatures = fixture.signature_offsets
                ranges = fixture.eligible_ranges
                if expected_reason == "signature_limit":
                    signatures = (0, CLUSTER)
                elif expected_reason == "eligible_range_limit":
                    ranges = ((0, 8 * CLUSTER), (12 * CLUSTER, 13 * CLUSTER))
                clock = time.monotonic
                if expected_reason == "time_limit":
                    class AdvancingClock:
                        def __init__(self):
                            self.value = 0.0

                        def __call__(self):
                            self.value += 0.25
                            return self.value

                    clock = AdvancingClock()
                result = self._run(
                    fixture, limits=limits, signature_offsets=signatures,
                    eligible_ranges=ranges, clock=clock,
                )
                self.assertEqual(expected_reason, result.stop_reason)
                self.assertNotEqual("unique_structural_hypothesis_in_scope",
                                    result.classification)

    def test_candidate_ranges_and_source_identity_are_enforced(self):
        fixture = _fragmented_fixture(tail_cluster=12)
        source = fixture.source
        source.identity = "changed-source"
        result = self._run(fixture)
        self.assertEqual("source_identity_changed", result.stop_reason)
        self.assertNotEqual("unique_structural_hypothesis_in_scope", result.classification)
        with self.assertRaises(ValueError):
            PNGIDATPayloadFragmentReconstructor(
                MemoryDisk(b"0" * (8 * CLUSTER)),
                source_identity="synthetic-source-v1",
                identity_validator=lambda _expected: True,
                volume_start=0, volume_end=8 * CLUSTER, cluster_size=CLUSTER,
            ).search((0,), ((0, 5 * CLUSTER), (4 * CLUSTER, 8 * CLUSTER)))

    def test_cancellation_is_reported_without_claiming_search_completion(self):
        fixture = _fragmented_fixture(tail_cluster=12)
        result = self._run(fixture, cancelled=lambda: True)
        self.assertEqual("cancelled", result.stop_reason)
        self.assertNotEqual("unique_structural_hypothesis_in_scope", result.classification)

    def test_source_read_error_is_distinct_from_resource_limit(self):
        fixture = _fragmented_fixture(tail_cluster=12)
        original_read = fixture.source.read_at

        def fail_prefix(offset, size):
            if (offset, size) == (0, 8):
                raise OSError("synthetic read failure")
            return original_read(offset, size)

        fixture.source.read_at = fail_prefix
        result = self._run(fixture)
        self.assertEqual("read_error", result.stop_reason)
        self.assertEqual("error", result.classification)
        self.assertEqual(8, result.bytes_read)
        self.assertEqual(1, result.read_operations)

    def test_discovery_reconstruction_and_reverse_order_extraction_are_end_to_end(self):
        fixture = _fragmented_fixture(tail_cluster=8, signature_cluster=40)
        size = fixture.source.size
        discovered = RawContentCarver(fixture.source).scan(
            ((0, size),), collect_png_signatures=True,
        )
        self.assertIn(40 * CLUSTER, discovered.png_signature_offsets)
        self.assertEqual((), discovered.files)

        source_id = "synthetic-source-v1"
        result = PNGIDATPayloadFragmentReconstructor(
            fixture.source, source_identity=source_id,
            identity_validator=lambda expected: (
                expected == source_id and fixture.source.identity == expected
            ),
            volume_start=0, volume_end=size, cluster_size=CLUSTER,
        ).search(discovered.png_signature_offsets, ((0, size),))
        self.assertEqual("search_exhausted", result.stop_reason)
        self.assertEqual("unique_structural_hypothesis_in_scope", result.classification)
        self.assertEqual(1, len(result.hypotheses))
        hypothesis = result.hypotheses[0]
        self.assertGreater(hypothesis.source_ranges[0][0], hypothesis.source_ranges[1][0])

        reader = PNGFragmentContentReferenceReader(
            fixture.source, source_id,
            lambda expected: expected == source_id and fixture.source.identity == expected,
            result.hypotheses, volume_start=0, volume_end=size,
            eligible_ranges=((0, size),),
        )
        reference = reader.reference_for(0)
        candidate = RecoveryCandidate(
            candidate_id=hypothesis.search_id, source_id=source_id,
            volume_id="synthetic-volume-v1", name="reconstructed.png",
            original_path="reconstructed.png", size_bytes=hypothesis.candidate_size_bytes,
            filesystem_id="synthetic", discovery_methods=("internal_png_fragment_test",),
            evidence=(RecoveryEvidence(
                "fragment_reconstruction", "internal_png_fragment_test",
                (("searchId", hypothesis.search_id),
                 ("candidateSha256", hypothesis.candidate_sha256),
                 ("searchClassification", hypothesis.search_classification),
                 ("searchComplete", hypothesis.search_complete),
                 ("searchStopReason", hypothesis.search_stop_reason),
                 ("sourceRanges", repr(hypothesis.source_ranges))),
            ),), integrity_state="unknown", recoverability="recoverable",
            content_reference=reference,
        )
        node = CatalogNode(
            candidate.candidate_id, "reconstructed.png", "reconstructed.png",
            False, hypothesis.candidate_size_bytes, candidate,
        )
        node.properties["fragmentReconstruction"] = hypothesis.evidence
        storage_source = StorageSource(
            source_id, "physical_disk", "synthetic source", size, 512, "1",
        )
        workflow = make_recovery_workflow(
            output_guard=OutputSafetyGuard(disk_mapper=lambda _path: {2}),
            content_reader_factory=lambda _source: reader,
        )
        snapshot = RecoveryCatalogSnapshot(
            RecoveryCatalog({node.node_id: node}, [node]),
            source=storage_source, source_id=source_id, volume_id="synthetic-volume-v1",
        )
        repo = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
        source_digest_before = hashlib.sha256(fixture.source.data).hexdigest()
        with tempfile.TemporaryDirectory(dir=repo, prefix=".phase7c2-output-") as destination:
            summary = workflow.extract_selection(snapshot, [node], destination, {".png"})
            extracted = (Path(destination) / "reconstructed.png").read_bytes()
            self.assertEqual(1, summary.recovered_count)
            self.assertEqual("recovered", summary.results[0].status)
            self.assertEqual(fixture.expected_sha256, hashlib.sha256(extracted).hexdigest())
            self.assertEqual(fixture.original, extracted)
            self.assertEqual(hypothesis.candidate_sha256, hashlib.sha256(extracted).hexdigest())
        self.assertEqual(source_digest_before, hashlib.sha256(fixture.source.data).hexdigest())
        # The fixture oracle is consulted only after the normal extraction path.
        self.assertEqual(fixture.actual_cut, hypothesis.cut_offset)
        self.assertEqual(fixture.actual_continuation, hypothesis.continuation_offset)

    def test_source_mutation_before_extraction_is_not_published(self):
        fixture = _fragmented_fixture(tail_cluster=8, signature_cluster=40)
        result = self._run(fixture, eligible_ranges=((0, fixture.source.size),))
        self.assertEqual(1, len(result.hypotheses))
        hypothesis = result.hypotheses[0]
        reader = PNGFragmentContentReferenceReader(
            fixture.source, "synthetic-source-v1",
            lambda expected: fixture.source.identity == expected,
            result.hypotheses, volume_start=0, volume_end=fixture.source.size,
            eligible_ranges=((0, fixture.source.size),),
        )
        reference = reader.reference_for(0)
        candidate = RecoveryCandidate(
            candidate_id=hypothesis.search_id, source_id="synthetic-source-v1",
            volume_id="synthetic-volume-v1", name="changed.png", original_path="changed.png",
            size_bytes=hypothesis.candidate_size_bytes, filesystem_id="synthetic",
            discovery_methods=("internal_png_fragment_test",), evidence=(),
            content_reference=reference,
        )
        node = CatalogNode(candidate.candidate_id, "changed.png", "changed.png", False,
                           hypothesis.candidate_size_bytes, candidate)
        data = bytearray(fixture.source.data)
        data[8 * CLUSTER] ^= 1
        fixture.source.data = bytes(data)
        storage_source = StorageSource("synthetic-source-v1", "physical_disk", "synthetic",
                                       fixture.source.size, 512, "1")
        snapshot = RecoveryCatalogSnapshot(
            RecoveryCatalog({node.node_id: node}, [node]), source=storage_source,
            source_id=storage_source.source_id,
        )

        workflow = make_recovery_workflow(
            output_guard=OutputSafetyGuard(disk_mapper=lambda _path: {2}),
            content_reader_factory=lambda _source: reader,
        )
        repo = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
        with tempfile.TemporaryDirectory(dir=repo, prefix=".phase7c2-mutated-") as destination:
            summary = workflow.extract_selection(snapshot, [node], destination, {".png"})
            self.assertEqual("content_mismatch", summary.results[0].status)
            self.assertFalse((Path(destination) / "changed.png").exists())

    def test_fragment_reader_rejects_changed_identity_and_overlapping_provenance(self):
        fixture = _fragmented_fixture(tail_cluster=8, signature_cluster=40)
        result = self._run(fixture, eligible_ranges=((0, fixture.source.size),))
        hypothesis = result.hypotheses[0]
        reference = PNGFragmentContentReferenceReader(
            fixture.source, "synthetic-source-v1", lambda _expected: False,
            result.hypotheses, volume_start=0, volume_end=fixture.source.size,
            eligible_ranges=((0, fixture.source.size),),
        ).reference_for(0)
        reader = PNGFragmentContentReferenceReader(
            fixture.source, "synthetic-source-v1", lambda _expected: False,
            result.hypotheses, volume_start=0, volume_end=fixture.source.size,
            eligible_ranges=((0, fixture.source.size),),
        )
        with self.assertRaisesRegex(ContentReadError, "source changed"):
            next(reader.iter_chunks(reference))

        overlapping = replace(hypothesis, source_ranges=((0, 10), (5, 15)))
        reader = PNGFragmentContentReferenceReader(
            fixture.source, "synthetic-source-v1", lambda expected: expected == "synthetic-source-v1",
            (overlapping,), volume_start=0, volume_end=fixture.source.size,
            eligible_ranges=((0, fixture.source.size),),
        )
        with self.assertRaisesRegex(ContentReadError, "provenance validation"):
            next(reader.iter_chunks(reference))


if __name__ == "__main__":
    unittest.main()
