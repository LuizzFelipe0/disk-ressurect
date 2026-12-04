"""Bounded feasibility probe for one-cut baseline JPEG restart evidence.

This remains test-only. It reuses the Phase 3B.1 bounded hypothesis search,
then checks whether DRI plus MCU geometry removes any candidates without
consulting fixture-oracle data.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
from io import BytesIO
import random
import sys
import time
from pathlib import Path
import unittest
from PIL import Image

sys.path.insert(0, str(Path(__file__).parent))
from test_jpeg_fragment_reconstruction_experiment import (
    ALIGNMENT,
    JpegEvidenceDiscovery,
    _carve_contiguous_jpeg,
    decode_jpeg_with_warnings,
    jpeg_fixture,
    similar_jpeg_fixtures,
    strict_jpeg_scan,
)
from infrastructure.carving.content_carver import RawContentCarver
from infrastructure.formats.jpeg.validator import valid_jpeg

PAIR_LIMIT = 256
READ_LIMIT = 32 * 1024 * 1024
OPERATION_LIMIT = 4096
CANDIDATE_LIMIT = 2 * 1024 * 1024
TIME_LIMIT = 8.0
MEMORY_LIMIT = 16 * 1024 * 1024
PIXEL_LIMIT = 1_048_576  # Enforced by strict_jpeg_scan before Pillow decoding.
DECODED_IMAGE_BYTES_LIMIT = 4 * 1024 * 1024


@dataclass(frozen=True)
class RestartEvidence:
    supported: bool
    reason: str
    expected_restart_markers: int = 0
    observed_restart_markers: int = 0
    dimensions: tuple[int, int] | None = None


@dataclass(frozen=True)
class ExperimentResult:
    search: object
    evidence: tuple[RestartEvidence, ...]
    classification: str
    elapsed_seconds: float


class MemorySource:
    def __init__(self, data: bytes):
        self.data = bytes(data)
        self.size = len(data)
        self.read_operations = 0

    def read_at(self, offset: int, size: int) -> bytes:
        self.read_operations += 1
        return self.data[offset:offset + size]


def _restart_coverage_evidence(candidate: bytes) -> RestartEvidence:
    """Check baseline single-scan structure and full-frame MCU restart coverage."""
    strict, frame, scans, observed = strict_jpeg_scan(candidate)
    if not strict:
        return RestartEvidence(False, "marker_or_rst_sequence")
    if frame != "baseline" or scans != 1:
        return RestartEvidence(False, "unsupported_frame_or_scan_scope", observed_restart_markers=observed)
    position = 2
    width = height = component_count = restart_interval = 0
    max_h = max_v = 0
    frame_component_ids: tuple[int, ...] = ()
    scan_component_ids: tuple[int, ...] = ()
    scan_component_count = 0
    sequential_scan = False
    while position < len(candidate):
        if candidate[position] != 0xFF:
            return RestartEvidence(False, "marker_framing")
        while position < len(candidate) and candidate[position] == 0xFF:
            position += 1
        if position >= len(candidate):
            return RestartEvidence(False, "truncated_marker")
        marker = candidate[position]
        position += 1
        if marker == 0xD9:
            break
        if marker in (0x00, 0xD8) or 0xD0 <= marker <= 0xD7:
            return RestartEvidence(False, "unexpected_standalone_marker")
        if position + 2 > len(candidate):
            return RestartEvidence(False, "truncated_segment")
        length = int.from_bytes(candidate[position:position + 2], "big")
        if length < 2 or position + length > len(candidate):
            return RestartEvidence(False, "segment_bounds")
        segment_end = position + length
        if marker == 0xC0:
            height = int.from_bytes(candidate[position + 3:position + 5], "big")
            width = int.from_bytes(candidate[position + 5:position + 7], "big")
            component_count = candidate[position + 7]
            if length != 8 + 3 * component_count or component_count not in (1, 3):
                return RestartEvidence(False, "unsupported_frame_components")
            frame_component_ids = tuple(candidate[position + 8 + index * 3]
                                         for index in range(component_count))
            for index in range(component_count):
                sampling = candidate[position + 9 + index * 3]
                horizontal, vertical = sampling >> 4, sampling & 0x0F
                if horizontal < 1 or vertical < 1 or horizontal > 4 or vertical > 4:
                    return RestartEvidence(False, "invalid_sampling_factors")
                max_h = max(max_h, horizontal)
                max_v = max(max_v, vertical)
        elif marker == 0xDD:
            if length != 4:
                return RestartEvidence(False, "invalid_dri")
            restart_interval = int.from_bytes(candidate[position + 2:position + 4], "big")
        elif marker == 0xDA:
            scan_component_count = candidate[position + 2] if length >= 3 else 0
            if scan_component_count:
                scan_component_ids = tuple(candidate[position + 3 + index * 2]
                                           for index in range(scan_component_count))
                scan_end = position + 3 + scan_component_count * 2
                sequential_scan = (candidate[scan_end] == 0
                                   and candidate[scan_end + 1] == 63
                                   and candidate[scan_end + 2] == 0)
            break
        position = segment_end

    if width <= 0 or height <= 0 or not max_h or not max_v:
        return RestartEvidence(False, "frame_geometry_missing")
    if width * height > PIXEL_LIMIT:
        return RestartEvidence(False, "pixel_limit", dimensions=(width, height))
    decoded_channels = 3 if component_count == 3 else 1
    if width * height * decoded_channels > DECODED_IMAGE_BYTES_LIMIT:
        return RestartEvidence(False, "decoded_image_size_limit", dimensions=(width, height))
    if restart_interval <= 0 or observed <= 0:
        return RestartEvidence(False, "restart_markers_required", dimensions=(width, height))
    if (not sequential_scan or scan_component_count != component_count
            or len(set(scan_component_ids)) != component_count
            or set(scan_component_ids) != set(frame_component_ids)):
        return RestartEvidence(False, "not_one_full_interleaved_scan", dimensions=(width, height))

    mcus_wide = (width + 8 * max_h - 1) // (8 * max_h)
    mcus_high = (height + 8 * max_v - 1) // (8 * max_v)
    total_mcus = mcus_wide * mcus_high
    expected = (total_mcus - 1) // restart_interval
    if observed != expected:
        return RestartEvidence(False, "restart_count_does_not_cover_frame", expected,
                               observed, (width, height))
    return RestartEvidence(True, "baseline_single_scan_complete", expected, observed,
                           (width, height))


def _baseline_single_scan_restart_evidence(candidate: bytes) -> RestartEvidence:
    """Require structural, restart-coverage and warning-free decode evidence."""
    evidence = _restart_coverage_evidence(candidate)
    if not evidence.supported:
        return evidence
    if not valid_jpeg(candidate):
        return RestartEvidence(False, "structural_validator_rejected",
                               evidence.expected_restart_markers,
                               evidence.observed_restart_markers, evidence.dimensions)
    try:
        _decoded, warnings = decode_jpeg_with_warnings(candidate)
    except Exception:
        return RestartEvidence(False, "decoder_rejected", evidence.expected_restart_markers,
                               evidence.observed_restart_markers, evidence.dimensions)
    if warnings:
        return RestartEvidence(False, "decoder_warning", evidence.expected_restart_markers,
                               evidence.observed_restart_markers, evidence.dimensions)
    return evidence


class RestartMarkerJpegEvidenceDiscovery(JpegEvidenceDiscovery):
    """Reject decoded hypotheses unless DRI covers the complete baseline scan."""

    def _accept_decoded_candidate(self, candidate, decoder_warnings):
        return (not decoder_warnings
                and _restart_coverage_evidence(candidate).supported)


def _run_experiment(source: MemorySource, signature_offset: int, eligible_ranges,
                    *, cancelled=None, **limits) -> ExperimentResult:
    started = time.perf_counter()
    options = dict(max_pairs=PAIR_LIMIT, max_reads=READ_LIMIT,
                   max_candidate=CANDIDATE_LIMIT, max_seconds=TIME_LIMIT,
                   max_memory=MEMORY_LIMIT)
    options.update(limits)
    search = RestartMarkerJpegEvidenceDiscovery(
        source, signature_offset=signature_offset,
        candidate_ranges=eligible_ranges, cancelled=cancelled, **options,
    ).run()
    evidence = tuple(_restart_coverage_evidence(item[2])
                     for item in search.hypotheses)
    supported = sum(item.supported for item in evidence)
    if search.stop_reason == "ambiguous":
        classification = ("ambiguous" if supported > 1 else
                          "inconclusive_after_early_stop")
    elif search.stop_reason == "cancelled":
        classification = "inconclusive_cancelled"
    elif search.stop_reason != "search_exhausted":
        classification = "inconclusive_resource_limited"
    else:
        classification = ("rejected" if supported == 0 else
                          "unique_within_completed_scope" if supported == 1 else "ambiguous")
    return ExperimentResult(search, evidence, classification,
                            time.perf_counter() - started)


def _signature_offset(data: bytes) -> int:
    found = RawContentCarver._find_next_signature(data, 0)
    if found is None or found[0] != ".jpg":
        raise AssertionError("synthetic scan did not discover a JPEG signature")
    return found[1]


def _forward_split(original: bytes, *, cut=ALIGNMENT, tail_offset=ALIGNMENT * 2,
                   decoy: bytes | None = None):
    data = bytearray(original[:cut])
    data.extend(b"\xA5" * (tail_offset - len(data)))
    first_tail = len(data)
    data.extend(original[cut:])
    second_tail = None
    if decoy is not None:
        data.extend(b"\x5A" * ((ALIGNMENT - len(data) % ALIGNMENT) % ALIGNMENT))
        second_tail = len(data)
        data.extend(decoy[cut:])
    return bytes(data), first_tail, second_tail


class RestartMarkerFragmentExperimentTests(unittest.TestCase):
    def test_genuine_baseline_restart_fixture_has_exact_mcu_coverage(self):
        fixtures = (
            jpeg_fixture(width=128, height=128, progressive=False, quality=77,
                         seed=711, restart_blocks=4),
            jpeg_fixture(width=256, height=192, progressive=False, quality=91,
                         seed=712, restart_blocks=8),
        )
        for original in fixtures:
            with self.subTest(size=len(original)):
                evidence = _baseline_single_scan_restart_evidence(original)
                self.assertTrue(evidence.supported, evidence.reason)
                self.assertEqual(evidence.expected_restart_markers,
                                 evidence.observed_restart_markers)

    def test_grayscale_is_supported_and_progressive_is_explicitly_out_of_scope(self):
        width, height = 128, 96
        generator = random.Random(719)
        pixels = bytes(generator.randrange(256) for _ in range(width * height))
        output = BytesIO()
        Image.frombytes("L", (width, height), pixels).save(
            output, format="JPEG", quality=83, optimize=False,
            restart_marker_blocks=4,
        )
        grayscale = output.getvalue()
        decoded, warnings = decode_jpeg_with_warnings(grayscale)
        self.assertEqual(("JPEG", (width, height), "L"), decoded)
        self.assertEqual((), warnings)
        self.assertTrue(_baseline_single_scan_restart_evidence(grayscale).supported)

        progressive = jpeg_fixture(progressive=True, quality=83, seed=719,
                                   restart_blocks=4)
        self.assertEqual((), decode_jpeg_with_warnings(progressive)[1])
        evidence = _baseline_single_scan_restart_evidence(progressive)
        self.assertFalse(evidence.supported)
        self.assertEqual("unsupported_frame_or_scan_scope", evidence.reason)

    def test_contiguous_baselines_show_carver_scope_and_no_restart_scope(self):
        with_rst = jpeg_fixture(progressive=False, quality=80, seed=713,
                                restart_blocks=4)
        without_rst = jpeg_fixture(progressive=False, quality=80, seed=713)
        self.assertEqual(_carve_contiguous_jpeg(with_rst), with_rst)
        self.assertEqual(_carve_contiguous_jpeg(without_rst), without_rst)
        self.assertTrue(_baseline_single_scan_restart_evidence(with_rst).supported)
        self.assertEqual("restart_markers_required",
                         _baseline_single_scan_restart_evidence(without_rst).reason)

    def test_one_cluster_split_inside_scan_is_discovered_without_cut_oracle(self):
        original = jpeg_fixture(width=256, height=256, progressive=False,
                                 quality=86, seed=714, restart_blocks=4)
        data, _oracle_tail, _ = _forward_split(original)
        scan_marker = original.find(b"\xFF\xDA")
        scan_header_length = int.from_bytes(original[scan_marker + 2:scan_marker + 4], "big")
        entropy_start = scan_marker + 2 + scan_header_length
        scan_end = original.rfind(b"\xFF\xD9")
        rst_offsets = [position for position in range(len(original) - 1)
                       if original[position] == 0xFF
                       and 0xD0 <= original[position + 1] <= 0xD7]
        self.assertLess(entropy_start, ALIGNMENT)
        self.assertLess(ALIGNMENT, scan_end)
        self.assertLess(min(abs(position - ALIGNMENT) for position in rst_offsets), ALIGNMENT)
        source = MemorySource(data)
        result = _run_experiment(source, _signature_offset(data), ((ALIGNMENT, len(data)),))
        original_hash = hashlib.sha256(original).hexdigest()
        matches = [item for item in result.search.hypotheses
                   if hashlib.sha256(item[2]).hexdigest() == original_hash]
        self.assertTrue(matches, (result.classification, result.search.stop_reason))
        self.assertEqual("ambiguous", result.classification)
        self.assertEqual(2, len(result.search.hypotheses))
        self.assertEqual(1, len(matches))
        self.assertEqual(2, sum(item.supported for item in result.evidence))
        contiguous = _carve_contiguous_jpeg(data)
        self.assertIsNotNone(contiguous)
        self.assertNotEqual(hashlib.sha256(contiguous).digest(),
                            hashlib.sha256(original).digest())
        self.assertEqual((), decode_jpeg_with_warnings(contiguous)[1])
        self.assertLessEqual(result.search.pairs, PAIR_LIMIT)
        self.assertLessEqual(result.search.bytes_read, READ_LIMIT)
        self.assertLessEqual(result.search.peak_buffer_estimate, MEMORY_LIMIT)
        self.assertLessEqual(source.read_operations, OPERATION_LIMIT)
        self.assertIn(result.classification, ("unique_within_completed_scope", "ambiguous"))

    def test_compatible_interleaved_continuations_remain_ambiguous(self):
        original, decoy = similar_jpeg_fixtures(progressive=False, quality=84,
                                                restart_blocks=4)
        data, _true_tail, _ = _forward_split(original, decoy=decoy)
        self.assertEqual(original[:ALIGNMENT], decoy[:ALIGNMENT])
        self.assertTrue(_baseline_single_scan_restart_evidence(decoy).supported)
        source = MemorySource(data)
        result = _run_experiment(source, _signature_offset(data), ((ALIGNMENT, len(data)),))
        hashes = {hashlib.sha256(item[2]).hexdigest() for item in result.search.hypotheses}
        self.assertEqual("ambiguous", result.classification)
        self.assertEqual("ambiguous", result.search.stop_reason)
        self.assertIn(hashlib.sha256(original).hexdigest(), hashes)
        self.assertGreater(len(hashes), 1)
        self.assertTrue(all(item.supported for item in result.evidence))
        self.assertNotEqual(hashlib.sha256(original).digest(), hashlib.sha256(decoy).digest())

    def test_backward_continuation_is_inferred_from_broad_eligible_extent(self):
        original = jpeg_fixture(width=192, height=192, progressive=False,
                                 quality=82, seed=715, restart_blocks=4)
        cut = ALIGNMENT
        prefix_offset = ALIGNMENT * 16
        data = bytearray(original[cut:])
        data.extend(b"\x44" * (prefix_offset - len(data)))
        data.extend(original[:cut])
        data.extend(b"\x44" * ((ALIGNMENT - len(data) % ALIGNMENT) % ALIGNMENT))
        data.extend(b"\x44" * ALIGNMENT)
        source = MemorySource(bytes(data))
        result = _run_experiment(source, _signature_offset(bytes(data)), ((0, prefix_offset),))
        self.assertEqual("search_exhausted", result.search.stop_reason)
        self.assertEqual("unique_within_completed_scope", result.classification)
        self.assertEqual(1, len(result.search.hypotheses))
        self.assertEqual(hashlib.sha256(original).digest(),
                         hashlib.sha256(result.search.hypotheses[0][2]).digest())
        self.assertIsNone(_carve_contiguous_jpeg(bytes(data)))
        self.assertGreater(result.search.safe_marker_rejections, 0)
        self.assertEqual("baseline_single_scan_complete", result.evidence[0].reason)

    def test_missing_overwritten_and_bad_restart_tails_do_not_match_original(self):
        original = jpeg_fixture(width=192, height=192, progressive=False,
                                 quality=83, seed=716, restart_blocks=4)
        missing, _, _ = _forward_split(original, decoy=None)
        missing = missing[:ALIGNMENT * 2]
        overwritten_tail = bytearray(original[ALIGNMENT:])
        overwritten_tail[len(overwritten_tail) // 2] ^= 0x7F
        overwritten, _, _ = _forward_split(original)
        overwritten = overwritten[:ALIGNMENT * 2] + bytes(overwritten_tail)
        invalid = bytearray(original)
        bad_rst = invalid.find(b"\xFF\xD0", ALIGNMENT)
        self.assertGreaterEqual(bad_rst, 0)
        invalid[bad_rst + 1] = 0xD3
        strict, reason, _scans, _markers = strict_jpeg_scan(bytes(invalid))
        self.assertFalse(strict)
        self.assertEqual("restart_sequence", reason)
        bad_sequence, _, _ = _forward_split(bytes(invalid))
        expected = hashlib.sha256(original).digest()
        for label, fixture in (("missing", missing), ("overwritten", overwritten),
                               ("bad_rst", bad_sequence)):
            with self.subTest(label=label):
                result = _run_experiment(MemorySource(fixture), _signature_offset(fixture),
                                         ((ALIGNMENT, len(fixture)),))
                self.assertFalse(any(hashlib.sha256(item[2]).digest() == expected
                                     for item in result.search.hypotheses))

    def test_pair_budget_stop_cannot_be_reported_as_unique(self):
        original = jpeg_fixture(width=192, height=192, progressive=False,
                                 quality=84, seed=717, restart_blocks=4)
        data, _, _ = _forward_split(original)
        source = MemorySource(data)
        result = _run_experiment(source, _signature_offset(data), ((ALIGNMENT, len(data)),),
                                 max_pairs=1)
        self.assertEqual("combination_limit", result.search.stop_reason)
        self.assertEqual("inconclusive_resource_limited", result.classification)
        self.assertLessEqual(result.search.pairs, 1)

    def test_cancelled_search_is_inconclusive(self):
        original = jpeg_fixture(width=192, height=192, progressive=False,
                                 quality=84, seed=718, restart_blocks=4)
        data, _, _ = _forward_split(original)
        result = _run_experiment(MemorySource(data), _signature_offset(data),
                                 ((ALIGNMENT, len(data)),), cancelled=lambda: True)
        self.assertEqual("cancelled", result.search.stop_reason)
        self.assertEqual("inconclusive_cancelled", result.classification)
        self.assertEqual(0, result.search.pairs)


if __name__ == "__main__":
    unittest.main()
