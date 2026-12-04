from __future__ import annotations

from dataclasses import FrozenInstanceError
import unittest

from infrastructure.formats.jpeg.entropy import (
    advance_baseline_jpeg_checkpoint,
    capture_baseline_jpeg_checkpoint,
    validate_baseline_jpeg,
    validate_baseline_jpeg_from_checkpoint,
)
from test_jpeg_bifragment_reconstruction import (
    CLUSTER,
    _jpeg_fixture,
    jpeg_fixture,
)


SOURCE_ID = "continuation-test-source"


def _scan_start(data: bytes) -> int:
    position = 2
    while position < len(data):
        if data[position] != 0xFF:
            raise AssertionError("invalid JPEG marker alignment in fixture")
        while position < len(data) and data[position] == 0xFF:
            position += 1
        marker = data[position]
        position += 1
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
            continue
        segment_length = int.from_bytes(data[position:position + 2], "big")
        payload_start = position + 2
        position += segment_length
        if marker == 0xDA:
            return position
        if payload_start > position or position > len(data):
            raise AssertionError("malformed JPEG fixture segment")
    raise AssertionError("JPEG fixture has no SOS")


class JPEGEntropyContinuationTests(unittest.TestCase):
    def _assert_resume_matches_replay(self, candidate: bytes, boundary: int) -> None:
        checkpoint, prefix_result = capture_baseline_jpeg_checkpoint(
            candidate[:boundary],
            checkpoint_before_offset=boundary,
            source_identity=SOURCE_ID,
        )
        self.assertIsNotNone(checkpoint, (boundary, prefix_result.status, prefix_result.reason))
        full = validate_baseline_jpeg(candidate)
        resumed = validate_baseline_jpeg_from_checkpoint(
            candidate, checkpoint, source_identity=SOURCE_ID,
        )
        self.assertEqual(resumed.status, full.status, boundary)
        self.assertEqual(resumed.reason, full.reason, boundary)
        self.assertEqual(resumed.failure_offset, full.failure_offset, boundary)
        self.assertEqual(resumed.validated_mcus, full.validated_mcus, boundary)
        self.assertEqual(resumed.expected_mcus, full.expected_mcus, boundary)
        self.assertEqual(resumed.restart_markers, full.restart_markers, boundary)
        self.assertEqual(resumed.bytes_evaluated, full.bytes_evaluated, boundary)
        self.assertEqual(resumed.entropy_bits_read, full.entropy_bits_read, boundary)
        self.assertLessEqual(resumed.entropy_bits_processed, resumed.entropy_bits_read)
        return checkpoint, full, resumed

    def test_resume_matches_full_replay_around_entropy_boundary_classes(self):
        original = jpeg_fixture(seed=181, quality=78)
        scan_start = _scan_start(original)
        eoi = original.rfind(b"\xff\xd9")
        stuffed = original.find(b"\xff\x00", scan_start, eoi)
        self.assertGreaterEqual(stuffed, 0, "fixture must contain a byte-stuffed entropy byte")
        boundaries = {
            scan_start + 1,                 # Partial Huffman symbol or coefficient value.
            scan_start + 7,                 # Inside the first entropy-coded blocks.
            CLUSTER * 2,                    # Physical cut inside a block in Phase 7G.2.
            stuffed + 1,                    # Prefix ends after FF and before its stuffed 00.
            eoi,                            # Entropy padding is present, terminator is absent.
            eoi + 1,                        # Truncated EOI marker.
            len(original),                  # Complete scan and EOI.
        }
        for boundary in sorted(boundaries):
            with self.subTest(boundary=boundary):
                _, full, resumed = self._assert_resume_matches_replay(original, boundary)
                self.assertEqual(full.status, "valid")
                self.assertLessEqual(resumed.entropy_bits_processed, full.entropy_bits_processed)

    def test_restart_marker_boundaries_resume_with_predictor_and_sequence_state(self):
        original = _jpeg_fixture(
            width=160, height=128, seed=441, quality=87,
            subsampling=2, restart_blocks=4,
        )
        scan_start = _scan_start(original)
        eoi = original.rfind(b"\xff\xd9")
        markers = [
            offset for offset in range(scan_start, eoi - 1)
            if original[offset] == 0xFF and 0xD0 <= original[offset + 1] <= 0xD7
        ]
        self.assertGreaterEqual(len(markers), 2)
        boundaries = {markers[0], markers[0] + 1, markers[0] + 2, markers[1] + 1}
        for boundary in sorted(boundaries):
            with self.subTest(boundary=boundary):
                _, full, resumed = self._assert_resume_matches_replay(original, boundary)
                self.assertEqual(full.status, "valid")
                self.assertEqual(resumed.restart_markers, full.restart_markers)

    def test_malformed_and_truncated_candidates_keep_full_replay_decisions(self):
        original = jpeg_fixture(seed=822, quality=90)
        scan_start = _scan_start(original)
        eoi = original.rfind(b"\xff\xd9")
        boundary = min(CLUSTER * 2, eoi)
        truncated = original[:-1]
        self._assert_resume_matches_replay(truncated, min(boundary, len(truncated)))

        corrupted = bytearray(original)
        corrupted[boundary + 37] ^= 0x40
        self._assert_resume_matches_replay(bytes(corrupted), boundary)

        malformed_stuffing = bytearray(original)
        stuffed = original.find(b"\xff\x00", scan_start, eoi)
        if stuffed >= 0:
            malformed_stuffing[stuffed + 1] = 0x01
            self._assert_resume_matches_replay(bytes(malformed_stuffing), stuffed + 1)

    def test_checkpoint_is_immutable_source_scoped_and_branch_safe(self):
        original = jpeg_fixture(seed=721, quality=84)
        boundary = CLUSTER * 2
        checkpoint, _ = capture_baseline_jpeg_checkpoint(
            original[:boundary], checkpoint_before_offset=boundary,
            source_identity=SOURCE_ID,
        )
        self.assertIsNotNone(checkpoint)
        with self.assertRaises(FrozenInstanceError):
            checkpoint.validated_mcus = 0

        sibling = bytearray(original)
        sibling[boundary + 50] ^= 0x40
        resumed_sibling = validate_baseline_jpeg_from_checkpoint(
            bytes(sibling), checkpoint, source_identity=SOURCE_ID,
        )
        resumed_original = validate_baseline_jpeg_from_checkpoint(
            original, checkpoint, source_identity=SOURCE_ID,
        )
        self.assertEqual(resumed_sibling.status, validate_baseline_jpeg(bytes(sibling)).status)
        self.assertEqual(resumed_sibling.reason, validate_baseline_jpeg(bytes(sibling)).reason)
        self.assertEqual(resumed_original.status, "valid")
        self.assertEqual(resumed_original.status, validate_baseline_jpeg(original).status)

        wrong_source = validate_baseline_jpeg_from_checkpoint(
            original, checkpoint, source_identity="different-source",
        )
        self.assertEqual((wrong_source.status, wrong_source.reason),
                         ("invalid", "checkpoint_source_mismatch"))
        changed_prefix = bytearray(original)
        changed_prefix[10] ^= 1
        wrong_prefix = validate_baseline_jpeg_from_checkpoint(
            bytes(changed_prefix), checkpoint, source_identity=SOURCE_ID,
        )
        self.assertEqual((wrong_prefix.status, wrong_prefix.reason),
                         ("invalid", "checkpoint_prefix_mismatch"))

    def test_checkpoint_can_advance_through_a_middle_extent(self):
        original = jpeg_fixture(seed=181, quality=78)
        first_boundary = CLUSTER
        second_boundary = CLUSTER * 2
        checkpoint, _ = capture_baseline_jpeg_checkpoint(
            original[:first_boundary],
            checkpoint_before_offset=first_boundary,
            source_identity=SOURCE_ID,
        )
        self.assertIsNotNone(checkpoint)
        advanced, middle_result = advance_baseline_jpeg_checkpoint(
            original[:second_boundary], checkpoint,
            checkpoint_before_offset=second_boundary,
            source_identity=SOURCE_ID,
        )
        self.assertIsNotNone(advanced)
        self.assertGreaterEqual(advanced.validated_mcus, checkpoint.validated_mcus)
        self.assertIn(middle_result.status, {"incomplete", "invalid"})
        resumed = validate_baseline_jpeg_from_checkpoint(
            original, advanced, source_identity=SOURCE_ID,
        )
        full = validate_baseline_jpeg(original)
        self.assertEqual(resumed.status, full.status)
        self.assertEqual(resumed.reason, full.reason)
        self.assertEqual(resumed.validated_mcus, full.validated_mcus)
        self.assertEqual(resumed.entropy_bits_read, full.entropy_bits_read)


if __name__ == "__main__":
    unittest.main()
