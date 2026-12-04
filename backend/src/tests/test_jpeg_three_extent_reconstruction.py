from __future__ import annotations

import hashlib
import unittest

from infrastructure.carving.jpeg_fragment_reconstructor import (
    JPEGFragmentReconstructor,
    JPEGReconstructionLimits,
)
from infrastructure.formats.jpeg_entropy import JPEGEntropyLimits
from test_jpeg_bifragment_reconstruction import (
    CLUSTER,
    MemorySource,
    _jpeg_fixture,
    decode_jpeg,
)


def _three_extent_source(original: bytes, *, reverse: bool = False):
    first_cut = CLUSTER
    second_cut = CLUSTER * 2
    prefix = original[:first_cut]
    middle = original[first_cut:second_cut]
    tail = original[second_cut:]
    if reverse:
        tail_start = CLUSTER * 2
        middle_start = ((tail_start + len(tail) + CLUSTER - 1) // CLUSTER) * CLUSTER
    else:
        middle_start = CLUSTER * 2
        tail_start = CLUSTER * 4
    end = max(first_cut, middle_start + len(middle), tail_start + len(tail))
    source_data = bytearray(b"\xa5" * end)
    source_data[:len(prefix)] = prefix
    source_data[middle_start:middle_start + len(middle)] = middle
    source_data[tail_start:tail_start + len(tail)] = tail
    return bytes(source_data), (middle_start, tail_start), (first_cut, second_cut)


def _run_three(source_data: bytes, *, limits: JPEGReconstructionLimits | None = None,
               cancelled=None):
    source = MemorySource(source_data)
    operation = JPEGFragmentReconstructor(
        source,
        source_identity=source.identity,
        volume_start=0,
        volume_end=source.size,
        cluster_size=CLUSTER,
        limits=limits or JPEGReconstructionLimits(),
        entropy_limits=JPEGEntropyLimits(),
        cancelled=cancelled,
    )
    return operation.reconstruct_three_extents(
        signature_offset=0,
        eligible_ranges=((0, source.size),),
    )


class JPEGThreeExtentReconstructionTests(unittest.TestCase):
    def assert_exact_original(self, original: bytes, source_data: bytes,
                              offsets: tuple[int, int], cuts: tuple[int, int]):
        self.assertEqual(decode_jpeg(original)[0], "JPEG")
        result = _run_three(source_data)
        self.assertEqual((result.status, result.stop_reason),
                         ("single_hypothesis_in_scope", "search_exhausted"))
        self.assertEqual(len(result.hypotheses), 1)
        candidate = result.hypotheses[0]
        self.assertEqual(hashlib.sha256(candidate.data).digest(),
                         hashlib.sha256(original).digest())
        self.assertEqual(candidate.historical_integrity, "unknown")
        self.assertEqual(len(candidate.fragments), 3)
        self.assertEqual([fragment.logical_offset for fragment in candidate.fragments],
                         [0, cuts[0], cuts[1]])
        self.assertEqual([fragment.physical_offset for fragment in candidate.fragments],
                         [0, offsets[0], offsets[1]])
        self.assertEqual(result.pending_candidate_branches, 0)
        self._assert_physical_provenance_is_bounded(candidate.fragments, len(source_data))
        return result

    def _assert_physical_provenance_is_bounded(self, fragments, source_size):
        intervals = sorted((item.physical_offset, item.physical_offset + item.physical_length)
                           for item in fragments)
        self.assertTrue(all(start >= 0 and end <= source_size and start < end
                            for start, end in intervals))
        self.assertTrue(all(left[1] <= right[0]
                            for left, right in zip(intervals, intervals[1:])))

    def test_two_distinct_no_restart_images_reconstruct_across_three_extents(self):
        fixtures = (
            (_jpeg_fixture(width=96, height=96, seed=9001, quality=95, subsampling=2), False),
            (_jpeg_fixture(width=96, height=96, seed=9017, quality=91, subsampling=0), True),
        )
        hashes = set()
        for original, reverse in fixtures:
            with self.subTest(size=len(original), reverse=reverse):
                source, offsets, cuts = _three_extent_source(original, reverse=reverse)
                result = self.assert_exact_original(original, source, offsets, cuts)
                hashes.add(hashlib.sha256(result.hypotheses[0].data).digest())
                if reverse:
                    physical = [item.physical_offset for item in result.hypotheses[0].fragments]
                    self.assertGreater(physical[1], physical[0])
                    self.assertGreater(physical[1], physical[2])
        self.assertEqual(len(hashes), 2)

    def test_restart_enabled_three_extent_image_is_evaluated(self):
        original = _jpeg_fixture(width=96, height=96, seed=771, quality=94,
                                 subsampling=2, restart_blocks=4)
        source, offsets, cuts = _three_extent_source(original, reverse=True)
        self.assert_exact_original(original, source, offsets, cuts)

    def test_short_first_extent_can_reconstruct_without_a_prefix_checkpoint(self):
        original = _jpeg_fixture(width=96, height=96, seed=420, quality=93,
                                 subsampling=2)
        signature_offset = CLUSTER - 96
        second_cut = 96 + CLUSTER
        middle_start = CLUSTER * 2
        tail_start = CLUSTER * 4
        middle = original[96:96 + CLUSTER]
        tail = original[96 + CLUSTER:]
        source_data = bytearray(b"\xa5" * (tail_start + len(tail)))
        source_data[signature_offset:CLUSTER] = original[:96]
        source_data[middle_start:middle_start + len(middle)] = middle
        source_data[tail_start:tail_start + len(tail)] = tail
        source = MemorySource(bytes(source_data))
        operation = JPEGFragmentReconstructor(
            source,
            source_identity=source.identity,
            volume_start=0,
            volume_end=source.size,
            cluster_size=CLUSTER,
        )

        result = operation.reconstruct_three_extents(
            signature_offset=signature_offset,
            eligible_ranges=((signature_offset, CLUSTER),
                             (middle_start, middle_start + CLUSTER),
                             (tail_start, source.size)),
        )

        self.assertEqual((result.status, result.stop_reason),
                         ("single_hypothesis_in_scope", "search_exhausted"))
        self.assertEqual(hashlib.sha256(result.hypotheses[0].data).digest(),
                         hashlib.sha256(original).digest())
        self.assertEqual([item.logical_offset for item in result.hypotheses[0].fragments],
                         [0, 96, second_cut])
        self.assertEqual([item.physical_offset for item in result.hypotheses[0].fragments],
                         [signature_offset, middle_start, tail_start])

    def test_signature_prefix_must_be_inside_an_eligible_range(self):
        original = _jpeg_fixture(width=96, height=96, seed=421, quality=92,
                                 subsampling=2)
        source_data, _, _ = _three_extent_source(original)
        source = MemorySource(source_data)
        operation = JPEGFragmentReconstructor(
            source, source_identity=source.identity, volume_start=0,
            volume_end=source.size, cluster_size=CLUSTER,
        )
        with self.assertRaisesRegex(ValueError, "outside eligible source ranges"):
            operation.reconstruct_three_extents(
                signature_offset=0,
                eligible_ranges=((CLUSTER * 2, source.size),),
            )

    def test_missing_or_overwritten_middle_and_final_extents_are_not_fabricated(self):
        original = _jpeg_fixture(width=96, height=96, seed=433, quality=92, subsampling=2)
        complete, (middle_start, tail_start), _ = _three_extent_source(original)
        first_cut, second_cut = CLUSTER, CLUSTER * 2
        middle_length = second_cut - first_cut
        tail_length = len(original) - second_cut
        cases = []
        missing_middle = bytearray(complete)
        missing_middle[middle_start:middle_start + middle_length] = b"\x00" * middle_length
        cases.append(("missing_middle", bytes(missing_middle)))
        missing_final = bytearray(complete)
        missing_final[tail_start:tail_start + tail_length] = b"\x00" * tail_length
        cases.append(("missing_final", bytes(missing_final)))
        overwritten_middle = bytearray(complete)
        overwritten_middle[middle_start + middle_length // 2] ^= 0x40
        cases.append(("overwritten_middle", bytes(overwritten_middle)))
        for name, source in cases:
            with self.subTest(name=name):
                result = _run_three(source)
                self.assertNotIn(hashlib.sha256(original).digest(),
                                 {hashlib.sha256(item.data).digest()
                                  for item in result.hypotheses})
                self.assertTrue(all(item.historical_integrity == "unknown"
                                    for item in result.hypotheses))

    def test_two_valid_tail_copies_remain_ambiguous(self):
        original = _jpeg_fixture(width=96, height=96, seed=881, quality=95, subsampling=2)
        source, offsets, cuts = _three_extent_source(original)
        tail_start = offsets[1]
        tail = original[cuts[1]:]
        duplicate_start = ((len(source) + CLUSTER - 1) // CLUSTER) * CLUSTER
        duplicated = bytearray(source)
        duplicated.extend(b"\x5a" * (duplicate_start - len(duplicated)))
        duplicated.extend(tail)
        result = _run_three(bytes(duplicated))
        self.assertEqual(result.status, "ambiguous")
        self.assertGreaterEqual(len(result.hypotheses), 2)
        self.assertIsNone(result.pending_candidate_branches)
        self.assertTrue(all(item.validation.status == "valid"
                            and item.historical_integrity == "unknown"
                            for item in result.hypotheses))
        self.assertNotEqual(result.hypotheses[0].fragments[-1].physical_offset,
                            result.hypotheses[1].fragments[-1].physical_offset)
        for item in result.hypotheses:
            self._assert_physical_provenance_is_bounded(item.fragments, len(duplicated))

    def test_competing_nonidentical_structural_hypotheses_remain_ambiguous(self):
        original = _jpeg_fixture(width=96, height=96, seed=341, quality=92, subsampling=2)
        prefix = original[:CLUSTER]
        middle = original[CLUSTER:CLUSTER * 2]
        original_tail = original[CLUSTER * 2:]
        changed = bytearray(original)
        changed[-4] ^= 1
        foreign_tail = bytes(changed[CLUSTER * 2:])
        self.assertNotEqual(original_tail, foreign_tail)
        foreign_start = ((CLUSTER * 4 + len(original_tail) + CLUSTER - 1) // CLUSTER) * CLUSTER
        source_data = bytearray(b"\xa5" * foreign_start)
        source_data[:CLUSTER] = prefix
        source_data[CLUSTER * 2:CLUSTER * 3] = middle
        source_data[CLUSTER * 4:CLUSTER * 4 + len(original_tail)] = original_tail
        source_data[CLUSTER * 4 + len(original_tail):foreign_start] = b"\x5a" * (
            foreign_start - CLUSTER * 4 - len(original_tail)
        )
        source_data.extend(foreign_tail)
        # This control is meaningful only if both complete streams pass the existing strict validator.
        from infrastructure.formats.jpeg_entropy import validate_baseline_jpeg
        self.assertEqual(validate_baseline_jpeg(original).status, "valid")
        self.assertEqual(validate_baseline_jpeg(prefix + middle + foreign_tail).status, "valid")
        result = _run_three(bytes(source_data))
        hashes = {hashlib.sha256(item.data).digest() for item in result.hypotheses}
        self.assertEqual(result.status, "ambiguous")
        self.assertIn(hashlib.sha256(original).digest(), hashes)
        self.assertIn(hashlib.sha256(prefix + middle + foreign_tail).digest(), hashes)
        self.assertIsNone(result.pending_candidate_branches)

    def test_work_limit_cancellation_and_source_change_are_inconclusive(self):
        original = _jpeg_fixture(width=96, height=96, seed=744, quality=93, subsampling=2)
        source, _, _ = _three_extent_source(original)
        limited = _run_three(source, limits=JPEGReconstructionLimits(
            max_candidate_work_units=1,
            max_source_bytes=32 * 1024 * 1024,
            max_read_operations=4096,
            max_candidate_bytes=2 * 1024 * 1024,
            max_seconds=8,
            max_retained_bytes=16 * 1024 * 1024,
        ))
        self.assertEqual((limited.status, limited.stop_reason),
                         ("resource_limited", "candidate_work_limit"))
        self.assertIsNone(limited.pending_candidate_branches)
        cancelled = _run_three(source, cancelled=lambda: True)
        self.assertEqual(cancelled.status, "cancelled")
        self.assertIsNone(cancelled.pending_candidate_branches)

        class ChangingSource(MemorySource):
            def read_at(self, offset, size):
                result = super().read_at(offset, size)
                self.identity = "changed-source"
                return result

        changed = ChangingSource(source)
        operation = JPEGFragmentReconstructor(
            changed, source_identity="synthetic-volume", volume_start=0,
            volume_end=changed.size, cluster_size=CLUSTER,
        )
        result = operation.reconstruct_three_extents(
            signature_offset=0, eligible_ranges=((0, changed.size),),
        )
        self.assertEqual(result.status, "source_changed")
        self.assertEqual(result.hypotheses, ())
        self.assertIsNone(result.pending_candidate_branches)


if __name__ == "__main__":
    unittest.main()
