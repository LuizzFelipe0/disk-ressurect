"""Deterministic in-memory evaluation for bounded JPEG bifragment search."""

from __future__ import annotations

import hashlib
from io import BytesIO
import random
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).parent))
from test_jpeg_fragment_reconstruction_experiment import (
    _carve_contiguous_jpeg,
    JpegEvidenceDiscovery,
    decode_jpeg,
    jpeg_fixture,
)
from infrastructure.carving.jpeg_fragment_reconstructor import (
    JPEGFragmentReconstructor,
    JPEGReconstructionLimits,
)
from infrastructure.formats.jpeg.entropy import JPEGEntropyLimits
from infrastructure.formats.jpeg import entropy as jpeg_entropy_module


CLUSTER = 4096
PAIR_LIMIT = 256
READ_LIMIT = 32 * 1024 * 1024
CANDIDATE_LIMIT = 2 * 1024 * 1024
TIME_LIMIT = 8.0
MEMORY_LIMIT = 16 * 1024 * 1024


class MemorySource:
    def __init__(self, data: bytes, identity: str = "synthetic-volume"):
        self.data = bytes(data)
        self.size = len(data)
        self.identity = identity
        self.requested_bytes = 0
        self.returned_bytes = 0
        self.read_operations = 0

    def read_at(self, offset: int, size: int) -> bytes:
        self.read_operations += 1
        self.requested_bytes += size
        result = self.data[offset:offset + size]
        self.returned_bytes += len(result)
        return result


def _split_forward(original: bytes, *, cut: int = CLUSTER * 2, continuation: int = CLUSTER * 3):
    data = bytearray(original[:cut])
    data.extend(b"\xa5" * (continuation - len(data)))
    target = len(data)
    data.extend(original[cut:])
    return bytes(data), target


def _split_reverse(original: bytes, *, cut: int = CLUSTER * 2):
    continuation_offset = CLUSTER
    data = bytearray(b"\x5a" * continuation_offset)
    data.extend(original[cut:])
    prefix_offset = ((len(data) + CLUSTER - 1) // CLUSTER) * CLUSTER
    if len(data) < prefix_offset:
        data.extend(b"\xa5" * (prefix_offset - len(data)))
    data.extend(original[:cut])
    return bytes(data), prefix_offset, continuation_offset


def _search(source, signature, eligible_ranges, **options):
    use_resumable_checkpoints = options.pop("use_resumable_checkpoints", True)
    limits = options.pop("limits", JPEGReconstructionLimits(
        max_candidate_work_units=PAIR_LIMIT,
        max_source_bytes=READ_LIMIT,
        max_read_operations=4096,
        max_candidate_bytes=CANDIDATE_LIMIT,
        max_seconds=TIME_LIMIT,
        max_retained_bytes=MEMORY_LIMIT,
    ))
    operation = JPEGFragmentReconstructor(
        source,
        source_identity="synthetic-volume",
        volume_start=0,
        volume_end=source.size,
        cluster_size=CLUSTER,
        limits=limits,
        **options,
    )
    return operation.reconstruct(
        signature_offset=signature,
        eligible_ranges=eligible_ranges,
        use_resumable_checkpoints=use_resumable_checkpoints,
    )


def _jpeg_fixture(*, width: int, height: int, seed: int, quality: int,
                  subsampling: int, restart_blocks: int | None = None) -> bytes:
    rng = random.Random(seed)
    pixels = bytes(rng.randrange(256) for _ in range(width * height * 3))
    image = Image.frombytes("RGB", (width, height), pixels)
    output = BytesIO()
    options = dict(format="JPEG", quality=quality, optimize=False,
                   subsampling=subsampling, progressive=False)
    if restart_blocks is not None:
        options["restart_marker_blocks"] = restart_blocks
    image.save(output, **options)
    return output.getvalue()


def _grayscale_jpeg_fixture(*, width: int, height: int, seed: int, quality: int) -> bytes:
    rng = random.Random(seed)
    pixels = bytes(rng.randrange(256) for _ in range(width * height))
    image = Image.frombytes("L", (width, height), pixels)
    output = BytesIO()
    image.save(output, format="JPEG", quality=quality, optimize=False)
    return output.getvalue()


class JPEGBifragmentReconstructionTests(unittest.TestCase):
    def test_overlapping_continuation_reads_reuse_source_bytes_within_budget(self):
        source = MemorySource(bytes(range(256)) * 64)
        operation = JPEGFragmentReconstructor(
            source,
            source_identity=source.identity,
            volume_start=0,
            volume_end=source.size,
            cluster_size=CLUSTER,
        )
        counters = {"operations": 0, "requested": 0, "returned": 0}
        spans = []

        first = operation._read_continuation_tail(
            CLUSTER, CLUSTER * 2, None, None, counters, spans,
        )
        second = operation._read_continuation_tail(
            CLUSTER * 2, CLUSTER * 2, CLUSTER, first, counters, spans,
        )

        self.assertEqual(first, source.data[CLUSTER:CLUSTER * 3])
        self.assertEqual(second, source.data[CLUSTER * 2:CLUSTER * 4])
        self.assertEqual(counters["requested"], CLUSTER * 3)
        self.assertEqual(counters["operations"], 2)
        self.assertEqual(spans, [(CLUSTER, CLUSTER * 3), (CLUSTER * 3, CLUSTER * 4)])

    def test_contiguous_original_remains_an_exact_carving_control(self):
        original = jpeg_fixture(seed=122, quality=85)
        self.assertEqual(_carve_contiguous_jpeg(original), original)

    def test_two_distinct_no_restart_originals_reconstruct_exactly(self):
        oracle_hashes = []
        cases = (
            (jpeg_fixture(seed=181, quality=78), 181, 78, "4:4:4 128x128"),
            (_jpeg_fixture(width=192, height=128, seed=902, quality=91, subsampling=2),
             902, 91, "4:2:0 192x128"),
        )
        for original, seed, quality, sampling in cases:
            with self.subTest(seed=seed, quality=quality, sampling=sampling):
                self.assertEqual(decode_jpeg(original)[0], "JPEG")
                self.assertGreater(len(original), CLUSTER * 3)
                fragmented, _oracle_continuation = _split_forward(original)
                partial_blocks = []
                decode_block = jpeg_entropy_module._BaselineJPEGValidator._decode_block

                def observe_partial_block(validator, dc_table, ac_table):
                    bits_before = validator.entropy.bits_read
                    try:
                        return decode_block(validator, dc_table, ac_table)
                    except jpeg_entropy_module._ValidationStop:
                        if validator.entropy.bits_read > bits_before:
                            partial_blocks.append(validator.entropy.position)
                        raise

                with patch.object(
                    jpeg_entropy_module._BaselineJPEGValidator,
                    "_decode_block",
                    observe_partial_block,
                ):
                    cut_prefix = jpeg_entropy_module.validate_baseline_jpeg(
                        original[:CLUSTER * 2],
                    )
                self.assertEqual(cut_prefix.status, "incomplete")
                self.assertTrue(partial_blocks, "fixture cut must interrupt entropy decoding inside a block")
                source = MemorySource(fragmented)
                # Broad physical eligible range includes many false aligned starts.
                result = _search(source, 0, ((0, len(fragmented)),))
                self.assertEqual(result.status, "single_hypothesis_in_scope")
                self.assertEqual(len(result.hypotheses), 1)
                self.assertEqual(result.source_identity, "synthetic-volume")
                self.assertEqual((result.volume_start, result.volume_end), (0, len(fragmented)))
                self.assertIn(CLUSTER * 2, result.cut_positions)
                candidate = result.hypotheses[0].data
                # Oracle comparison occurs only after the algorithm has stopped.
                self.assertEqual(hashlib.sha256(candidate).digest(), hashlib.sha256(original).digest())
                oracle_hashes.append(hashlib.sha256(original).digest())
                self.assertEqual(result.hypotheses[0].fragments[0].logical_offset, 0)
                self.assertGreater(result.cut_positions_considered, 1)
                self.assertGreater(result.continuation_offsets_considered, 1)
                self.assertEqual(result.pending_candidate_pairs, 0)
                self.assertEqual(result.hypotheses[0].historical_integrity, "unknown")
                contiguous = _carve_contiguous_jpeg(fragmented)
                self.assertNotEqual(hashlib.sha256(contiguous).digest(), hashlib.sha256(original).digest())
                previous = JpegEvidenceDiscovery(
                    MemorySource(fragmented), signature_offset=0,
                    candidate_ranges=((0, len(fragmented)),),
                ).run()
                previous_hashes = [hashlib.sha256(item[2]).digest()
                                   for item in previous.hypotheses]
                self.assertEqual(previous.stop_reason, "ambiguous")
                self.assertNotIn(hashlib.sha256(original).digest(), previous_hashes)
                if seed == 181:
                    from test_jpeg_restart_marker_fragment_experiment import _run_experiment

                    restart_only = _run_experiment(
                        MemorySource(fragmented), 0, ((0, len(fragmented)),),
                    )
                    self.assertEqual(restart_only.classification, "rejected")
                    self.assertEqual(restart_only.search.hypotheses, ())
        self.assertNotEqual(oracle_hashes[0], oracle_hashes[1])

    def test_restart_enabled_and_reverse_physical_order_reconstruct(self):
        original = _jpeg_fixture(width=160, height=128, seed=441, quality=87,
                                  subsampling=2, restart_blocks=4)
        self.assertEqual(decode_jpeg(original)[0], "JPEG")
        fragmented, signature, continuation = _split_reverse(original)
        source = MemorySource(fragmented)
        result = _search(source, signature, ((0, len(fragmented)),))
        self.assertEqual(result.status, "single_hypothesis_in_scope")
        hypothesis = result.hypotheses[0]
        self.assertEqual(hashlib.sha256(hypothesis.data).digest(), hashlib.sha256(original).digest())
        self.assertLess(hypothesis.fragments[1].physical_offset, hypothesis.fragments[0].physical_offset)
        self.assertEqual(hypothesis.fragments[1].physical_offset, continuation)
        self.assertEqual(result.pending_candidate_pairs, 0)

    def test_grayscale_baseline_without_restart_reconstructs(self):
        original = _grayscale_jpeg_fixture(width=160, height=128, seed=337, quality=88)
        self.assertEqual(decode_jpeg(original)[2], "L")
        fragmented, _ = _split_forward(original)
        result = _search(MemorySource(fragmented), 0, ((0, len(fragmented)),))
        self.assertEqual(result.status, "single_hypothesis_in_scope")
        self.assertEqual(hashlib.sha256(result.hypotheses[0].data).digest(),
                         hashlib.sha256(original).digest())

    def test_two_valid_continuations_remain_ambiguous(self):
        original = jpeg_fixture(seed=721, quality=84)
        cut = CLUSTER * 2
        source_bytes = bytearray(original[:cut])
        first = CLUSTER * 3
        source_bytes.extend(b"\xa5" * (first - len(source_bytes)))
        source_bytes.extend(original[cut:])
        source_bytes.extend(b"\x5a" * ((CLUSTER - (len(source_bytes) % CLUSTER)) % CLUSTER))
        second = len(source_bytes)
        source_bytes.extend(original[cut:])
        source = MemorySource(bytes(source_bytes))
        result = _search(source, 0, ((0, len(source_bytes)),))
        self.assertEqual(result.status, "ambiguous")
        self.assertEqual(len(result.hypotheses), 2)
        self.assertGreater(result.pending_candidate_pairs, 0)
        offsets = {item.fragments[1].physical_offset for item in result.hypotheses}
        self.assertEqual(offsets, {first, second})
        self.assertTrue(all(item.validation.status == "valid" for item in result.hypotheses))

    def test_interleaved_photographs_preserve_a_valid_foreign_candidate(self):
        from test_jpeg_fragment_reconstruction_experiment import similar_jpeg_fixtures

        original, foreign = similar_jpeg_fixtures(quality=88)
        cut = CLUSTER
        self.assertEqual(original[:cut], foreign[:cut])
        data = bytearray(original[:cut])
        first = CLUSTER * 2
        data.extend(b"\xa5" * (first - len(data)))
        data.extend(original[cut:])
        data.extend(b"\x5a" * ((CLUSTER - (len(data) % CLUSTER)) % CLUSTER))
        second = len(data)
        data.extend(foreign[cut:])
        source = MemorySource(bytes(data))
        # Give this fixture enough test-only budget to reach both competing streams.
        limits = JPEGReconstructionLimits(
            max_candidate_work_units=1024,
            max_source_bytes=READ_LIMIT,
            max_read_operations=4096,
            max_candidate_bytes=CANDIDATE_LIMIT,
            max_seconds=60.0,
            max_retained_bytes=MEMORY_LIMIT,
        )
        result = _search(source, 0, ((0, len(data)),), limits=limits)
        self.assertEqual(result.status, "ambiguous")
        hypothesis_hashes = {hashlib.sha256(item.data).digest() for item in result.hypotheses}
        self.assertIn(hashlib.sha256(original).digest(), hypothesis_hashes)
        self.assertIn(hashlib.sha256(foreign).digest(), hypothesis_hashes)
        self.assertGreater(result.pending_candidate_pairs, 0)

    def test_resumable_search_matches_full_replay_and_reduces_repeated_work(self):
        from test_jpeg_fragment_reconstruction_experiment import similar_jpeg_fixtures

        original, foreign = similar_jpeg_fixtures(quality=88)
        cut = CLUSTER
        data = bytearray(original[:cut])
        first = CLUSTER * 2
        data.extend(b"\xa5" * (first - len(data)))
        data.extend(original[cut:])
        data.extend(b"\x5a" * ((CLUSTER - (len(data) % CLUSTER)) % CLUSTER))
        data.extend(foreign[cut:])
        source_bytes = bytes(data)
        # Avoid a work-limit stop so both implementations compare the same search scope.
        comparison_limits = JPEGReconstructionLimits(
            max_candidate_work_units=1024,
            max_source_bytes=READ_LIMIT,
            max_read_operations=4096,
            max_candidate_bytes=CANDIDATE_LIMIT,
            max_seconds=60.0,
            max_retained_bytes=MEMORY_LIMIT,
        )

        replay = _search(
            MemorySource(source_bytes), 0, ((0, len(source_bytes)),),
            use_resumable_checkpoints=False,
            limits=comparison_limits,
        )
        resumed = _search(
            MemorySource(source_bytes), 0, ((0, len(source_bytes)),),
            use_resumable_checkpoints=True,
            limits=comparison_limits,
        )
        self.assertEqual((resumed.status, resumed.stop_reason),
                         (replay.status, replay.stop_reason))
        self.assertEqual(
            [(item.data, item.validation.status, item.validation.reason) for item in resumed.hypotheses],
            [(item.data, item.validation.status, item.validation.reason) for item in replay.hypotheses],
        )
        self.assertEqual(resumed.candidate_pairs_attempted, replay.candidate_pairs_attempted)
        self.assertEqual(resumed.candidate_pairs_completed, replay.candidate_pairs_completed)
        self.assertEqual(resumed.pending_candidate_pairs, replay.pending_candidate_pairs)
        self.assertEqual(resumed.candidate_eoi_alternatives, replay.candidate_eoi_alternatives)
        self.assertEqual(resumed.full_validation_calls, replay.full_validation_calls)
        self.assertEqual(resumed.resumed_validations, replay.full_replay_validations)
        self.assertLess(resumed.entropy_bits_processed, replay.entropy_bits_processed)
        self.assertLess(resumed.entropy_prefix_bytes_processed,
                        replay.entropy_prefix_bytes_processed)
        self.assertLess(resumed.requested_bytes, replay.requested_bytes)
        self.assertLess(resumed.source_read_operations, replay.source_read_operations)
        self.assertGreater(resumed.checkpoint_state_bytes_estimate, 0)
        self.assertEqual(replay.checkpoint_state_bytes_estimate, 0)

    def test_cluster_boundary_inside_scan_with_nonzero_signature_offset(self):
        original = jpeg_fixture(seed=992, quality=86)
        signature = 37
        physical_cut = CLUSTER * 2
        logical_cut = physical_cut - signature
        continuation = CLUSTER * 3
        data = bytearray(b"\x77" * signature)
        data.extend(original[:logical_cut])
        data.extend(b"\xa5" * (continuation - len(data)))
        data.extend(original[logical_cut:])
        source = MemorySource(bytes(data))
        result = _search(source, signature, ((0, len(data)),))
        self.assertEqual(result.status, "single_hypothesis_in_scope")
        hypothesis = result.hypotheses[0]
        self.assertEqual(hypothesis.fragments[0].physical_offset +
                         hypothesis.fragments[0].physical_length, physical_cut)
        self.assertEqual(hypothesis.fragments[1].physical_offset, continuation)
        self.assertEqual(hashlib.sha256(hypothesis.data).digest(), hashlib.sha256(original).digest())

    def test_wrong_restart_placement_is_rejected(self):
        original = jpeg_fixture(seed=114, quality=88, restart_blocks=4)
        cut = CLUSTER * 2
        tail = bytearray(original[cut:])
        marker = tail.find(b"\xff\xd0")
        self.assertGreater(marker, 0)
        tail[marker:marker] = b"\x00"
        data = bytearray(original[:cut])
        data.extend(b"\xa5" * (CLUSTER * 3 - len(data)))
        data.extend(tail)
        source = MemorySource(bytes(data))
        result = _search(source, 0, ((0, len(data)),))
        self.assertNotIn(hashlib.sha256(original).digest(),
                         {hashlib.sha256(item.data).digest() for item in result.hypotheses})
        self.assertGreater(result.rejected_candidates, 0)

    def test_foreign_and_overwritten_tails_are_never_confirmed_as_original(self):
        original = jpeg_fixture(seed=822, quality=90)
        cut = CLUSTER * 2
        foreign = jpeg_fixture(seed=823, quality=90)[cut:]
        overwritten = bytearray(original[cut:])
        overwritten[len(overwritten) // 2] ^= 0x40
        for tail in (foreign, bytes(overwritten), b"missing continuation"):
            with self.subTest(tail_length=len(tail)):
                fragmented = bytearray(original[:cut])
                fragmented.extend(b"\xa5" * (CLUSTER * 3 - len(fragmented)))
                fragmented.extend(tail)
                source = MemorySource(bytes(fragmented))
                result = _search(source, 0, ((0, len(fragmented)),))
                observed = [hashlib.sha256(item.data).digest() for item in result.hypotheses]
                self.assertNotIn(hashlib.sha256(original).digest(), observed)
                if observed:
                    self.assertTrue(all(item.historical_integrity == "unknown" for item in result.hypotheses))

    def test_progressive_is_reported_as_unsupported_by_entropy_validator(self):
        progressive = Image.effect_noise((96, 96), 70).convert("RGB")
        output = BytesIO()
        progressive.save(output, format="JPEG", progressive=True, quality=85)
        source = MemorySource(output.getvalue())
        result = _search(source, 0, ((0, source.size),))
        self.assertEqual(result.status, "no_hypothesis")
        self.assertGreater(result.unsupported_candidates, 0)

    def test_large_baseline_candidate_stops_at_the_declared_candidate_size(self):
        original = _jpeg_fixture(width=1600, height=1200, seed=392,
                                 quality=95, subsampling=2)
        self.assertGreater(len(original), CANDIDATE_LIMIT)
        self.assertEqual(decode_jpeg(original)[0], "JPEG")
        fragmented, _ = _split_forward(original)
        source = MemorySource(fragmented)
        result = _search(source, 0, ((0, len(fragmented)),))
        self.assertEqual(result.status, "resource_limited")
        self.assertEqual(result.stop_reason, "candidate_byte_limit")
        self.assertEqual(result.hypotheses, ())
        self.assertLessEqual(result.requested_bytes, READ_LIMIT)
        self.assertLessEqual(result.peak_transient_bytes_estimate, MEMORY_LIMIT)

    def test_bounded_larger_search_can_surface_exact_hypothesis_but_not_uniqueness(self):
        original = _jpeg_fixture(
            width=2000, height=1500, seed=202702, quality=82, subsampling=2,
        )
        self.assertGreater(len(original), CANDIDATE_LIMIT)
        self.assertEqual(decode_jpeg(original)[0], "JPEG")

        # These fixture-only positions build the source; neither is passed to the search.
        fixture_cut = CLUSTER
        eligible_continuation_start = 4 * 1024 * 1024
        fixture_continuation = eligible_continuation_start + CLUSTER
        physical = bytearray(original[:fixture_cut])
        physical.extend(b"\xa5" * (fixture_continuation - len(physical)))
        physical.extend(original[fixture_cut:])
        source_bytes = bytes(physical)
        eligible_ranges = (
            (0, 16 * CLUSTER),
            (eligible_continuation_start, len(source_bytes)),
        )

        default_result = _search(
            MemorySource(source_bytes), 0, eligible_ranges,
        )
        self.assertEqual((default_result.status, default_result.stop_reason),
                         ("resource_limited", "candidate_byte_limit"))
        self.assertFalse(default_result.hypotheses)

        larger_limits = JPEGReconstructionLimits(
            max_candidate_work_units=1024,
            max_source_bytes=10 * 1024 * 1024,
            max_read_operations=128,
            max_candidate_bytes=4 * 1024 * 1024,
            max_seconds=30.0,
            max_retained_bytes=64 * 1024 * 1024,
        )
        larger_result = _search(
            MemorySource(source_bytes), 0, eligible_ranges,
            limits=larger_limits,
            entropy_limits=JPEGEntropyLimits(
                max_input_bytes=4 * 1024 * 1024,
                max_dimension=8192,
                max_mcus=500_000,
                max_entropy_bits=96_000_000,
                max_seconds=30.0,
            ),
        )

        original_sha256 = hashlib.sha256(original).digest()
        observed_hashes = [hashlib.sha256(item.data).digest()
                           for item in larger_result.hypotheses]
        self.assertIn(original_sha256, observed_hashes)
        self.assertEqual(larger_result.status, "resource_limited")
        self.assertIn(larger_result.stop_reason,
                      {
                          "source_read_byte_limit", "time_limit",
                          "entropy_validation_time_limit",
                      })
        self.assertLess(larger_result.requested_bytes, 8_888_748)
        self.assertGreater(larger_result.candidate_pairs_attempted, 21)
        self.assertGreater(larger_result.resumed_validations, 8)
        self.assertLessEqual(larger_result.requested_bytes, larger_limits.max_source_bytes)
        self.assertLessEqual(larger_result.source_read_operations,
                             larger_limits.max_read_operations)
        self.assertLessEqual(larger_result.peak_transient_bytes_estimate,
                             larger_limits.max_retained_bytes)
        self.assertGreater(larger_result.entropy_state_bytes_estimate, 0)
        self.assertEqual(larger_result.hypotheses[0].historical_integrity, "unknown")

        contiguous = _carve_contiguous_jpeg(source_bytes)
        self.assertFalse(
            contiguous is not None
            and hashlib.sha256(contiguous).digest() == original_sha256,
        )

    def test_resource_stop_and_cancellation_are_not_reported_as_unique(self):
        original = jpeg_fixture(seed=105, quality=80)
        fragmented, _ = _split_forward(original)
        source = MemorySource(fragmented)
        bounded = _search(source, 0, ((0, len(fragmented)),), limits=JPEGReconstructionLimits(
            max_candidate_work_units=1, max_source_bytes=READ_LIMIT, max_read_operations=4096,
            max_candidate_bytes=CANDIDATE_LIMIT, max_seconds=TIME_LIMIT,
            max_retained_bytes=MEMORY_LIMIT,
        ))
        self.assertEqual(bounded.status, "resource_limited")
        self.assertEqual(bounded.stop_reason, "candidate_work_limit")
        self.assertEqual(bounded.candidate_pairs_attempted, 0)
        self.assertEqual(bounded.checkpoint_builds, 1)
        self.assertGreater(bounded.pending_candidate_pairs, 0)
        cancelled = _search(source, 0, ((0, len(fragmented)),), cancelled=lambda: True)
        self.assertEqual(cancelled.status, "cancelled")

    def test_independent_read_operation_byte_candidate_time_and_memory_limits(self):
        original = jpeg_fixture(seed=113, quality=81)
        fragmented, _ = _split_forward(original)
        cases = (
            (JPEGReconstructionLimits(256, 1, 4096, CANDIDATE_LIMIT, TIME_LIMIT, MEMORY_LIMIT),
             "source_read_byte_limit"),
            (JPEGReconstructionLimits(256, READ_LIMIT, 1, CANDIDATE_LIMIT, TIME_LIMIT, MEMORY_LIMIT),
             "source_read_operation_limit"),
            (JPEGReconstructionLimits(256, READ_LIMIT, 4096, 16_000, TIME_LIMIT, MEMORY_LIMIT),
             "candidate_byte_limit"),
            (JPEGReconstructionLimits(256, READ_LIMIT, 4096, CANDIDATE_LIMIT, TIME_LIMIT, 1),
             "retained_memory_limit"),
        )
        for limits, expected_stop in cases:
            with self.subTest(expected_stop=expected_stop):
                source = MemorySource(fragmented)
                result = _search(source, 0, ((0, len(fragmented)),), limits=limits)
                self.assertEqual(result.status, "resource_limited")
                self.assertEqual(result.stop_reason, expected_stop)
                self.assertGreater(result.pending_candidate_pairs, 0)

        class StepClock:
            def __init__(self):
                self.now = 0.0

            def __call__(self):
                self.now += 0.002
                return self.now

        timed = _search(
            MemorySource(fragmented), 0, ((0, len(fragmented)),),
            limits=JPEGReconstructionLimits(256, READ_LIMIT, 4096,
                CANDIDATE_LIMIT, 0.005, MEMORY_LIMIT), monotonic=StepClock(),
        )
        self.assertEqual(timed.status, "resource_limited")
        self.assertEqual(timed.stop_reason, "time_limit")
        self.assertGreater(timed.pending_candidate_pairs, 0)

    def test_cut_discovery_has_a_separate_bound_for_unrealistic_geometry(self):
        source = MemorySource(b"x" * 9000)
        operation = JPEGFragmentReconstructor(
            source, source_identity=source.identity, volume_start=0,
            volume_end=source.size, cluster_size=1,
            limits=JPEGReconstructionLimits(
                max_candidate_work_units=PAIR_LIMIT, max_source_bytes=READ_LIMIT,
                max_read_operations=4096, max_candidate_bytes=9000,
                max_seconds=TIME_LIMIT, max_retained_bytes=MEMORY_LIMIT,
            ),
        )
        result = operation.reconstruct(signature_offset=0,
                                       eligible_ranges=((0, source.size),))
        self.assertEqual(result.status, "resource_limited")
        self.assertEqual(result.stop_reason, "cut_position_limit")
        self.assertEqual(result.source_read_operations, 0)

    def test_source_identity_change_invalidates_candidates_and_ranges_are_guarded(self):
        original = jpeg_fixture(seed=55, quality=82)
        fragmented, _ = _split_forward(original)

        class ChangingSource(MemorySource):
            def read_at(self, offset, size):
                data = super().read_at(offset, size)
                self.identity = "replacement-source"
                return data

        source = ChangingSource(fragmented)
        result = _search(source, 0, ((0, len(fragmented)),))
        self.assertEqual(result.status, "source_changed")
        self.assertEqual(result.hypotheses, ())
        with self.assertRaises(ValueError):
            _search(MemorySource(fragmented), 0, ((-CLUSTER, len(fragmented)),))

        class FailedReadSource(MemorySource):
            def read_at(self, offset, size):
                raise OSError("synthetic read failure")

        failed = _search(FailedReadSource(fragmented), 0, ((0, len(fragmented)),))
        self.assertEqual(failed.status, "read_error")
        self.assertEqual(failed.stop_reason, "read_error")


if __name__ == "__main__":
    unittest.main()
