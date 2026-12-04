"""Independent fixtures for bounded baseline JPEG entropy validation.

Expected classes are declared here, separately from the validator: valid
baseline single scans, malformed entropy, truncated inputs, and valid but
unsupported coding modes. Original hashes and splice positions are test-only.
"""

from __future__ import annotations

from io import BytesIO
import hashlib
import random
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).parent))
from test_jpeg_fragment_reconstruction_experiment import (
    decode_jpeg,
    decode_jpeg_with_warnings,
    jpeg_fixture,
    similar_jpeg_fixtures,
    strict_jpeg_scan,
)
from infrastructure.formats.jpeg.entropy import (
    JPEGEntropyLimits,
    _EntropyReader,
    _ValidationStop,
    validate_baseline_jpeg,
)
from infrastructure.formats.jpeg import entropy as jpeg_entropy_module
from infrastructure.formats.jpeg.validator import valid_jpeg


def _segment(marker: int, payload: bytes) -> bytes:
    return b"\xff" + bytes((marker,)) + (len(payload) + 2).to_bytes(2, "big") + payload


def _minimal_gray_jpeg(entropy: bytes = b"\x3f", *, width: int = 1) -> bytes:
    quantization = b"\x00" + bytes([1] * 64)
    frame = b"\x08\x00\x01" + width.to_bytes(2, "big") + b"\x01\x01\x11\x00"
    dc_table = b"\x00\x01" + bytes(15) + b"\x00"
    ac_table = b"\x10\x01" + bytes(15) + b"\x00"
    scan = b"\x01\x01\x00\x00\x3f\x00"
    return (b"\xff\xd8" + _segment(0xDB, quantization)
            + _segment(0xC0, frame) + _segment(0xC4, dc_table + ac_table)
            + _segment(0xDA, scan) + entropy + b"\xff\xd9")


def _gray_with_custom_ac(symbol: int, entropy: bytes) -> bytes:
    quantization = b"\x00" + bytes([1] * 64)
    frame = b"\x08\x00\x01\x00\x01\x01\x01\x11\x00"
    dc_table = b"\x00\x01" + bytes(15) + b"\x00"
    ac_table = b"\x10\x01" + bytes(15) + bytes((symbol,))
    scan = b"\x01\x01\x00\x00\x3f\x00"
    return (b"\xff\xd8" + _segment(0xDB, quantization)
            + _segment(0xC0, frame) + _segment(0xC4, dc_table + ac_table)
            + _segment(0xDA, scan) + entropy + b"\xff\xd9")


def _gray_restart_jpeg(width: int, restart_interval: int, entropy: bytes) -> bytes:
    quantization = b"\x00" + bytes([1] * 64)
    frame = b"\x08\x00\x01" + width.to_bytes(2, "big") + b"\x01\x01\x11\x00"
    dc_table = b"\x00\x01" + bytes(15) + b"\x00"
    ac_table = b"\x10\x01" + bytes(15) + b"\x00"
    dri = restart_interval.to_bytes(2, "big")
    scan = b"\x01\x01\x00\x00\x3f\x00"
    return (b"\xff\xd8" + _segment(0xDB, quantization)
            + _segment(0xC0, frame) + _segment(0xC4, dc_table + ac_table)
            + _segment(0xDD, dri) + _segment(0xDA, scan)
            + entropy + b"\xff\xd9")


def _scan_entropy(data: bytes) -> bytes:
    sos = data.find(b"\xff\xda")
    if sos < 0:
        return b""
    length = int.from_bytes(data[sos + 2:sos + 4], "big")
    start = sos + 2 + length
    end = data.rfind(b"\xff\xd9")
    return data[start:end]


def _stuffed_byte_fixture() -> bytes:
    rng = random.Random(2701)
    pixels = bytes(rng.randrange(256) for _ in range(256 * 192 * 3))
    output = BytesIO()
    Image.frombytes("RGB", (256, 192), pixels).save(
        output, format="JPEG", quality=93, optimize=False, subsampling=0,
    )
    return output.getvalue()


class JPEGEntropyValidationTests(unittest.TestCase):
    def test_bulk_bit_reads_match_the_bitwise_reader_at_boundaries(self):
        cases = (
            (b"\x96\xff\x00\x3c", 32, (3, 5, 7, 5, 1)),
            (b"\xa5", 5, (3, 4)),
            (b"\xff\xd9", 16, (9,)),
            (b"\xff", 16, (1,)),
            (b"\x00", 16, (9,)),
        )
        for data, bit_limit, requests in cases:
            with self.subTest(data=data, bit_limit=bit_limit, requests=requests):
                optimized = _EntropyReader(data, 0, bit_limit)
                reference = _EntropyReader(data, 0, bit_limit)
                for count in requests:
                    try:
                        optimized_value = optimized.read_bits(count)
                        optimized_error = None
                    except _ValidationStop as error:
                        optimized_value = None
                        optimized_error = (error.status, error.reason, error.offset)

                    try:
                        reference_value = 0
                        for _ in range(count):
                            reference_value = (reference_value << 1) | reference.read_bit()
                        reference_error = None
                    except _ValidationStop as error:
                        reference_value = None
                        reference_error = (error.status, error.reason, error.offset)

                    self.assertEqual(optimized_value, reference_value)
                    self.assertEqual(optimized_error, reference_error)
                    self.assertEqual(
                        (optimized.position, optimized.byte_value,
                         optimized.bits_remaining, optimized.bits_read),
                        (reference.position, reference.byte_value,
                         reference.bits_remaining, reference.bits_read),
                    )

    def test_prefix_lookup_matches_bitwise_reference(self):
        originals = (
            jpeg_fixture(seed=601, quality=82),
            jpeg_fixture(seed=602, quality=88, restart_blocks=4),
            jpeg_fixture(seed=603, quality=79)[:-2],
        )
        for data in originals:
            with self.subTest(length=len(data)):
                with patch.object(jpeg_entropy_module, "_USE_HUFFMAN_PREFIX_LOOKUP", True):
                    optimized = validate_baseline_jpeg(data)
                with patch.object(jpeg_entropy_module, "_USE_HUFFMAN_PREFIX_LOOKUP", False):
                    reference = validate_baseline_jpeg(data)
                self.assertEqual(
                    (
                        optimized.status, optimized.reason, optimized.bytes_evaluated,
                        optimized.validated_bytes, optimized.failure_offset,
                        optimized.validated_mcus, optimized.expected_mcus,
                        optimized.restart_markers, optimized.entropy_bits_read,
                        optimized.entropy_bits_processed,
                    ),
                    (
                        reference.status, reference.reason, reference.bytes_evaluated,
                        reference.validated_bytes, reference.failure_offset,
                        reference.validated_mcus, reference.expected_mcus,
                        reference.restart_markers, reference.entropy_bits_read,
                        reference.entropy_bits_processed,
                    ),
                )

    def test_supported_real_jpeg_matrix_remains_valid_and_decodable(self):
        fixtures = (
            ("baseline-no-restart-q61", jpeg_fixture(width=96, height=72, quality=61, seed=2701)),
            ("baseline-no-restart-q94", jpeg_fixture(width=240, height=160, quality=94, seed=2702)),
            ("baseline-restart", jpeg_fixture(width=256, height=192, quality=82, seed=2703,
                                                restart_blocks=4)),
            ("color-444", jpeg_fixture(width=96, height=80, quality=80, seed=2704)),
            ("color-422", self._jpeg_with_subsampling(seed=2711, subsampling=1)),
            ("color-420", self._jpeg_with_subsampling(seed=2705, subsampling=2)),
            ("grayscale", self._grayscale_fixture()),
        )
        for name, data in fixtures:
            with self.subTest(fixture=name):
                result = validate_baseline_jpeg(data)
                self.assertEqual("valid", result.status, result)
                self.assertEqual(("JPEG",), (decode_jpeg(data)[0],))
                self.assertEqual(result.expected_mcus, result.validated_mcus)

    def test_byte_stuffed_entropy_is_decoded_as_data(self):
        data = _stuffed_byte_fixture()
        self.assertIn(b"\xff\x00", _scan_entropy(data))
        result = validate_baseline_jpeg(data)
        self.assertEqual("valid", result.status, result)

    def test_invalid_huffman_code_passes_weaker_marker_checks_but_is_rejected(self):
        candidate = _minimal_gray_jpeg(b"\x7f\xff\x00\xff\x00")
        self.assertTrue(valid_jpeg(candidate))
        self.assertTrue(strict_jpeg_scan(candidate)[0])
        self.assertEqual((), decode_jpeg_with_warnings(candidate)[1])
        result = validate_baseline_jpeg(candidate)
        self.assertEqual("invalid", result.status)
        self.assertEqual("invalid_huffman_code", result.reason)
        self.assertEqual(0, result.validated_mcus)
        self.assertIsNotNone(result.failure_offset)

    def test_invalid_ac_symbol_and_coefficient_run_overflow_are_rejected(self):
        invalid_ac_category = _gray_with_custom_ac(0x0B, b"\x3f")
        self.assertTrue(valid_jpeg(invalid_ac_category))
        self.assertTrue(strict_jpeg_scan(invalid_ac_category)[0])
        self.assertEqual("invalid_ac_table_symbol",
                         validate_baseline_jpeg(invalid_ac_category).reason)

        zrl_table_overflow = _gray_with_custom_ac(0xF0, b"\x07")
        result = validate_baseline_jpeg(zrl_table_overflow)
        self.assertEqual("invalid", result.status)
        self.assertEqual("ac_run_overflow", result.reason)

    def test_premature_scan_termination_and_missing_eoi_are_incomplete(self):
        two_mcus = _minimal_gray_jpeg(b"\x3f", width=9)
        result = validate_baseline_jpeg(two_mcus)
        self.assertEqual("incomplete", result.status)
        self.assertEqual("scan_ended_inside_mcu", result.reason)
        self.assertEqual(1, result.validated_mcus)
        self.assertEqual(2, result.expected_mcus)

        missing_eoi = _minimal_gray_jpeg()[:-2]
        result = validate_baseline_jpeg(missing_eoi)
        self.assertEqual("incomplete", result.status)
        self.assertEqual("missing_scan_terminator", result.reason)

    def test_restart_sequence_and_restart_placement_are_checked(self):
        data = jpeg_fixture(width=256, height=192, quality=84, seed=2706,
                            restart_blocks=4)
        rst_offsets = [i for i in range(len(data) - 1)
                       if data[i] == 0xFF and 0xD0 <= data[i + 1] <= 0xD7]
        self.assertTrue(rst_offsets)
        wrong_sequence = bytearray(data)
        wrong_sequence[rst_offsets[0] + 1] = 0xD1
        self.assertEqual("restart_sequence",
                         validate_baseline_jpeg(bytes(wrong_sequence)).reason)

        wrong_interval = bytearray(data)
        dri = wrong_interval.find(b"\xff\xdd")
        self.assertGreaterEqual(dri, 0)
        wrong_interval[dri + 4:dri + 6] = (1).to_bytes(2, "big")
        result = validate_baseline_jpeg(bytes(wrong_interval))
        self.assertEqual("invalid", result.status)
        self.assertIn(result.reason, ("missing_restart_marker", "entropy_data_after_expected_mcus",
                                      "non_one_entropy_padding"))

    def test_truncated_scan_is_not_misreported_as_valid(self):
        original = jpeg_fixture(width=128, height=128, quality=84, seed=2707)
        truncated = original[:-7] + original[-2:]
        result = validate_baseline_jpeg(truncated)
        self.assertIn(result.status, ("invalid", "incomplete"))
        self.assertNotEqual("valid", result.status)
        self.assertLess(result.validated_mcus, result.expected_mcus or 0)

    def test_progressive_is_unsupported_not_invalid(self):
        progressive = jpeg_fixture(width=128, height=96, progressive=True, seed=2708)
        result = validate_baseline_jpeg(progressive)
        self.assertEqual("unsupported", result.status)
        self.assertEqual("non_baseline_frame", result.reason)
        self.assertEqual("JPEG", decode_jpeg(progressive)[0])

        baseline = jpeg_fixture(width=96, height=80, seed=2713)
        for marker in (0xC3, 0xC9):  # Lossless and arithmetic-coded SOF markers.
            with self.subTest(sof_marker=hex(marker)):
                control = baseline.replace(b"\xff\xc0", bytes((0xFF, marker)), 1)
                result = validate_baseline_jpeg(control)
                self.assertEqual("unsupported", result.status)
                self.assertEqual("non_baseline_frame", result.reason)

        multi_scan = bytearray(jpeg_fixture(width=96, height=80, seed=2712))
        sos = multi_scan.find(b"\xff\xda")
        payload = sos + 4
        multi_scan[payload] = 1
        multi_scan[sos + 2:sos + 4] = (8).to_bytes(2, "big")
        result = validate_baseline_jpeg(bytes(multi_scan))
        self.assertEqual("unsupported", result.status)
        self.assertEqual("multiple_or_partial_scans", result.reason)

    def test_valid_foreign_continuation_remains_a_structural_false_positive(self):
        original, foreign = similar_jpeg_fixtures(restart_blocks=4)
        original_rst = [i for i in range(len(original) - 1)
                        if original[i] == 0xFF and 0xD0 <= original[i + 1] <= 0xD7]
        foreign_rst = [i for i in range(len(foreign) - 1)
                       if foreign[i] == 0xFF and 0xD0 <= foreign[i + 1] <= 0xD7]
        self.assertGreaterEqual(len(original_rst), 2)
        self.assertGreaterEqual(len(foreign_rst), 2)
        first_cut = original_rst[0] + 2
        foreign_cut = foreign_rst[0] + 2
        candidate = original[:first_cut] + foreign[foreign_cut:]
        self.assertTrue(valid_jpeg(candidate))
        self.assertTrue(strict_jpeg_scan(candidate)[0])
        self.assertEqual("valid", validate_baseline_jpeg(candidate).status)
        self.assertEqual("JPEG", decode_jpeg(candidate)[0])
        self.assertNotEqual(hashlib.sha256(original).digest(), hashlib.sha256(candidate).digest())

    def test_resource_limits_and_cancellation_are_distinct(self):
        valid = jpeg_fixture(width=96, height=96, seed=2709)
        input_limited = validate_baseline_jpeg(valid, limits=JPEGEntropyLimits(max_input_bytes=8))
        self.assertEqual(("resource_limited", "input_byte_limit"),
                         (input_limited.status, input_limited.reason))

        mcu_limited = validate_baseline_jpeg(valid, limits=JPEGEntropyLimits(max_mcus=1))
        self.assertEqual(("resource_limited", "mcu_limit"),
                         (mcu_limited.status, mcu_limited.reason))

        huffman_limited = validate_baseline_jpeg(
            valid, limits=JPEGEntropyLimits(max_huffman_symbols=1),
        )
        self.assertEqual(("resource_limited", "huffman_state_limit"),
                         (huffman_limited.status, huffman_limited.reason))

        cancelled = validate_baseline_jpeg(valid, cancelled=lambda: True)
        self.assertEqual("cancelled", cancelled.status)

        class AdvancingClock:
            def __init__(self):
                self.value = 0.0

            def __call__(self):
                self.value += 0.01
                return self.value

        timed = validate_baseline_jpeg(
            valid,
            limits=JPEGEntropyLimits(max_seconds=0.015, check_interval_mcus=1),
            monotonic=AdvancingClock(),
        )
        self.assertEqual(("resource_limited", "time_limit"), (timed.status, timed.reason))

    @staticmethod
    def _jpeg_with_subsampling(*, seed: int, subsampling: int) -> bytes:
        width, height = 128, 96
        rng = random.Random(seed)
        pixels = bytes(rng.randrange(256) for _ in range(width * height * 3))
        output = BytesIO()
        Image.frombytes("RGB", (width, height), pixels).save(
            output, format="JPEG", quality=87, optimize=False, subsampling=subsampling,
        )
        return output.getvalue()

    @staticmethod
    def _grayscale_fixture() -> bytes:
        width, height = 128, 96
        rng = random.Random(2710)
        pixels = bytes(rng.randrange(256) for _ in range(width * height))
        output = BytesIO()
        Image.frombytes("L", (width, height), pixels).save(
            output, format="JPEG", quality=79, optimize=False,
        )
        return output.getvalue()


if __name__ == "__main__":
    unittest.main()
