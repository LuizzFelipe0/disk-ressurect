"""Bounded validation of baseline sequential Huffman JPEG scan data.

This validator is deliberately separate from production carving. It verifies
one complete baseline scan at MCU/block level; it does not decode pixels or
prove that structurally valid bytes came from a particular original image.
"""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Callable, Literal


JPEGValidationStatus = Literal[
    "valid", "invalid", "incomplete", "unsupported", "resource_limited", "cancelled",
]


@dataclass(frozen=True)
class JPEGEntropyLimits:
    max_input_bytes: int = 16 * 1024 * 1024
    max_dimension: int = 16_384
    max_mcus: int = 4_000_000
    max_components: int = 4
    max_segments: int = 4_096
    max_huffman_symbols: int = 2_048
    max_entropy_bits: int = 128_000_000
    max_seconds: float = 2.0
    check_interval_mcus: int = 16


@dataclass(frozen=True)
class JPEGEntropyValidationResult:
    status: JPEGValidationStatus
    reason: str
    bytes_evaluated: int
    validated_bytes: int
    failure_offset: int | None
    validated_mcus: int
    expected_mcus: int | None
    restart_markers: int
    elapsed_seconds: float


@dataclass(frozen=True)
class _HuffmanTable:
    symbols_by_code: dict[tuple[int, int], int]


@dataclass(frozen=True)
class _FrameComponent:
    identifier: int
    horizontal_sampling: int
    vertical_sampling: int
    quantization_table: int


class _ValidationStop(Exception):
    def __init__(self, status: JPEGValidationStatus, reason: str, offset: int):
        super().__init__(reason)
        self.status = status
        self.reason = reason
        self.offset = offset


class _EntropyReader:
    def __init__(self, data: bytes, start: int, max_bits: int):
        self.data = data
        self.position = start
        self.byte_value = 0
        self.bits_remaining = 0
        self.bits_read = 0
        self.max_bits = max_bits

    def read_bit(self) -> int:
        if self.bits_read >= self.max_bits:
            raise _ValidationStop("resource_limited", "entropy_bit_limit", self.position)
        if self.bits_remaining == 0:
            self._load_byte()
        self.bits_remaining -= 1
        self.bits_read += 1
        return (self.byte_value >> self.bits_remaining) & 1

    def read_bits(self, count: int) -> int:
        value = 0
        for _ in range(count):
            value = (value << 1) | self.read_bit()
        return value

    def _load_byte(self) -> None:
        if self.position >= len(self.data):
            raise _ValidationStop("incomplete", "truncated_entropy_data", self.position)
        value = self.data[self.position]
        if value == 0xFF:
            marker_offset = self.position
            if self.position + 1 >= len(self.data):
                raise _ValidationStop("incomplete", "truncated_entropy_marker", marker_offset)
            if self.data[self.position + 1] != 0x00:
                marker = self.data[self.position + 1]
                reason = "restart_marker_inside_mcu" if 0xD0 <= marker <= 0xD7 else "scan_ended_inside_mcu"
                status: JPEGValidationStatus = "invalid" if 0xD0 <= marker <= 0xD7 else "incomplete"
                raise _ValidationStop(status, reason, marker_offset)
            self.position += 2
            value = 0xFF
        else:
            self.position += 1
        self.byte_value = value
        self.bits_remaining = 8

    def align_to_byte(self) -> None:
        if self.bits_remaining:
            padding_mask = (1 << self.bits_remaining) - 1
            if self.byte_value & padding_mask != padding_mask:
                raise _ValidationStop("invalid", "non_one_entropy_padding", self.position - 1)
            self.bits_remaining = 0


class _BaselineJPEGValidator:
    def __init__(
        self,
        data: bytes,
        limits: JPEGEntropyLimits,
        monotonic: Callable[[], float],
        cancelled: Callable[[], bool] | None,
    ):
        self.data = data
        self.limits = limits
        self.monotonic = monotonic
        self.cancelled = cancelled
        self.started = monotonic()
        self.position = 0
        self.validated_mcus = 0
        self.expected_mcus: int | None = None
        self.restart_markers = 0
        self.frame_components: dict[int, _FrameComponent] = {}
        self.quantization_tables: set[int] = set()
        self.huffman_tables: dict[tuple[int, int], _HuffmanTable] = {}
        self.restart_interval = 0
        self.frame_size: tuple[int, int] | None = None
        self.entropy: _EntropyReader | None = None

    def run(self) -> JPEGEntropyValidationResult:
        try:
            self._check_limits()
            if len(self.data) < 2:
                self._stop("incomplete", "truncated_soi", 0)
            if self.data[:2] != b"\xff\xd8":
                self._stop("invalid", "missing_soi", 0)
            self.position = 2
            segments = 0
            while self.position < len(self.data):
                self._check_limits()
                segments += 1
                if segments > self.limits.max_segments:
                    self._stop("resource_limited", "segment_limit", self.position)
                marker_offset, marker = self._read_marker()
                if marker == 0xD9:
                    self._stop("invalid", "eoi_before_scan", marker_offset)
                if marker in (0xD8, 0x00) or 0xD0 <= marker <= 0xD7:
                    self._stop("invalid", "unexpected_standalone_marker", marker_offset)
                if marker == 0x01:
                    continue
                if 0xC1 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                    self._stop("unsupported", "non_baseline_frame", marker_offset)
                payload, payload_start = self._read_segment()
                if marker == 0xDB:
                    self._parse_quantization_tables(payload, payload_start)
                elif marker == 0xC4:
                    self._parse_huffman_tables(payload, payload_start)
                elif marker == 0xC0:
                    self._parse_frame(payload, payload_start)
                elif marker == 0xDD:
                    if len(payload) != 2:
                        self._stop("invalid", "invalid_restart_interval", payload_start)
                    self.restart_interval = int.from_bytes(payload, "big")
                elif marker == 0xDA:
                    return self._validate_scan(payload, payload_start)
            self._stop("incomplete", "missing_scan", self.position)
        except _ValidationStop as stop:
            return self._result(stop.status, stop.reason, stop.offset)
        return self._result("invalid", "internal_validation_state", self.position)

    def _validate_scan(self, payload: bytes, payload_start: int) -> JPEGEntropyValidationResult:
        if self.frame_size is None or not self.frame_components:
            self._stop("invalid", "scan_before_frame", payload_start)
        if len(payload) < 4:
            self._stop("invalid", "invalid_scan_header", payload_start)
        component_count = payload[0]
        expected_length = 1 + component_count * 2 + 3
        if component_count == 0 or len(payload) != expected_length:
            self._stop("invalid", "invalid_scan_header", payload_start)
        if component_count != len(self.frame_components):
            self._stop("unsupported", "multiple_or_partial_scans", payload_start)
        scan_components: list[tuple[_FrameComponent, int, int]] = []
        seen: set[int] = set()
        cursor = 1
        for _ in range(component_count):
            component_id = payload[cursor]
            selectors = payload[cursor + 1]
            cursor += 2
            component = self.frame_components.get(component_id)
            if component is None or component_id in seen:
                self._stop("invalid", "invalid_scan_component", payload_start + cursor - 2)
            seen.add(component_id)
            dc_table, ac_table = selectors >> 4, selectors & 0x0F
            if (0, dc_table) not in self.huffman_tables or (1, ac_table) not in self.huffman_tables:
                self._stop("invalid", "missing_huffman_table", payload_start + cursor - 1)
            if component.quantization_table not in self.quantization_tables:
                self._stop("invalid", "missing_quantization_table", payload_start + cursor - 1)
            scan_components.append((component, dc_table, ac_table))

        spectral_start, spectral_end, approximation = payload[cursor:cursor + 3]
        if (spectral_start, spectral_end, approximation) != (0, 63, 0):
            self._stop("unsupported", "non_sequential_scan", payload_start + cursor)
        if seen != set(self.frame_components):
            self._stop("unsupported", "multiple_or_partial_scans", payload_start)

        width, height = self.frame_size
        max_h = max(item.horizontal_sampling for item in self.frame_components.values())
        max_v = max(item.vertical_sampling for item in self.frame_components.values())
        mcu_columns = (width + 8 * max_h - 1) // (8 * max_h)
        mcu_rows = (height + 8 * max_v - 1) // (8 * max_v)
        self.expected_mcus = mcu_columns * mcu_rows
        if self.expected_mcus > self.limits.max_mcus:
            self._stop("resource_limited", "mcu_limit", payload_start)

        self.position += 0  # SOS segment was already consumed by _read_segment.
        self.entropy = _EntropyReader(self.data, self.position, self.limits.max_entropy_bits)
        predictors = {component_id: 0 for component_id in self.frame_components}
        expected_restart = 0
        for mcu_index in range(self.expected_mcus):
            if mcu_index % max(1, self.limits.check_interval_mcus) == 0:
                self._check_limits()
            for component, dc_table, ac_table in scan_components:
                block_count = component.horizontal_sampling * component.vertical_sampling
                for _ in range(block_count):
                    difference = self._decode_block(dc_table, ac_table)
                    predictors[component.identifier] += difference
            self.validated_mcus += 1
            next_mcu = mcu_index + 1
            if (self.restart_interval and next_mcu % self.restart_interval == 0
                    and next_mcu < self.expected_mcus):
                self.entropy.align_to_byte()
                marker_offset, marker = self._read_entropy_marker()
                if not 0xD0 <= marker <= 0xD7:
                    self._stop("invalid", "missing_restart_marker", marker_offset)
                if marker != 0xD0 + expected_restart:
                    self._stop("invalid", "restart_sequence", marker_offset)
                self.restart_markers += 1
                expected_restart = (expected_restart + 1) % 8
                predictors = {component_id: 0 for component_id in predictors}

        self._check_limits()
        self.entropy.align_to_byte()
        marker_offset, marker = self._read_entropy_marker()
        if marker == 0xD9:
            if self.entropy.position != len(self.data):
                self._stop("invalid", "trailing_data_after_eoi", self.entropy.position)
            return self._result("valid", "baseline_sequential_scan_complete", None)
        if 0xD0 <= marker <= 0xD7:
            self._stop("invalid", "unexpected_restart_marker", marker_offset)
        if marker == 0xDA:
            self._stop("unsupported", "multiple_or_partial_scans", marker_offset)
        self._stop("unsupported", "marker_after_complete_scan", marker_offset)

    def _decode_block(self, dc_table_id: int, ac_table_id: int) -> int:
        assert self.entropy is not None
        category = self._decode_symbol(self.huffman_tables[(0, dc_table_id)])
        if category > 11:
            self._stop("invalid", "invalid_dc_category", self.entropy.position)
        difference = self._receive_extend(category)
        coefficient_index = 1
        table = self.huffman_tables[(1, ac_table_id)]
        while coefficient_index < 64:
            symbol = self._decode_symbol(table)
            run, size = symbol >> 4, symbol & 0x0F
            if size == 0:
                if run == 0:
                    break
                if run != 15:
                    self._stop("invalid", "invalid_ac_run_size", self.entropy.position)
                coefficient_index += 16
                if coefficient_index > 64:
                    self._stop("invalid", "ac_run_overflow", self.entropy.position)
                continue
            if size > 10:
                self._stop("invalid", "invalid_ac_category", self.entropy.position)
            coefficient_index += run
            if coefficient_index >= 64:
                self._stop("invalid", "ac_run_overflow", self.entropy.position)
            self._receive_extend(size)
            coefficient_index += 1
        return difference

    def _decode_symbol(self, table: _HuffmanTable) -> int:
        assert self.entropy is not None
        code = 0
        for code_length in range(1, 17):
            code = (code << 1) | self.entropy.read_bit()
            symbol = table.symbols_by_code.get((code_length, code))
            if symbol is not None:
                return symbol
        self._stop("invalid", "invalid_huffman_code", self.entropy.position)

    def _receive_extend(self, size: int) -> int:
        assert self.entropy is not None
        if size == 0:
            return 0
        value = self.entropy.read_bits(size)
        threshold = 1 << (size - 1)
        return value if value >= threshold else value - ((1 << size) - 1)

    def _parse_frame(self, payload: bytes, payload_start: int) -> None:
        if self.frame_size is not None:
            self._stop("invalid", "multiple_frames", payload_start)
        if len(payload) < 6:
            self._stop("invalid", "invalid_frame_header", payload_start)
        precision = payload[0]
        height = int.from_bytes(payload[1:3], "big")
        width = int.from_bytes(payload[3:5], "big")
        count = payload[5]
        if len(payload) != 6 + count * 3 or count == 0:
            self._stop("invalid", "invalid_frame_header", payload_start)
        if precision != 8:
            self._stop("unsupported", "non_eight_bit_precision", payload_start)
        if count > self.limits.max_components:
            self._stop("resource_limited", "component_limit", payload_start)
        if width == 0:
            self._stop("invalid", "invalid_dimensions", payload_start)
        if height == 0:
            self._stop("unsupported", "deferred_line_count", payload_start)
        if width > self.limits.max_dimension or height > self.limits.max_dimension:
            self._stop("resource_limited", "dimension_limit", payload_start)
        components: dict[int, _FrameComponent] = {}
        max_h = max_v = 0
        total_blocks = 0
        cursor = 6
        for _ in range(count):
            identifier, sampling, quantization = payload[cursor:cursor + 3]
            cursor += 3
            horizontal, vertical = sampling >> 4, sampling & 0x0F
            if identifier in components or not 1 <= horizontal <= 4 or not 1 <= vertical <= 4:
                self._stop("invalid", "invalid_component_sampling", payload_start + cursor - 3)
            if quantization > 3:
                self._stop("invalid", "invalid_quantization_selector", payload_start + cursor - 1)
            components[identifier] = _FrameComponent(identifier, horizontal, vertical, quantization)
            max_h = max(max_h, horizontal)
            max_v = max(max_v, vertical)
            total_blocks += horizontal * vertical
        if total_blocks > 10:
            self._stop("invalid", "too_many_blocks_per_mcu", payload_start)
        if any(max_h % item.horizontal_sampling or max_v % item.vertical_sampling
               for item in components.values()):
            self._stop("invalid", "incompatible_sampling_factors", payload_start)
        self.frame_components = components
        self.frame_size = (width, height)

    def _parse_quantization_tables(self, payload: bytes, payload_start: int) -> None:
        cursor = 0
        if not payload:
            self._stop("invalid", "empty_quantization_tables", payload_start)
        while cursor < len(payload):
            info = payload[cursor]
            cursor += 1
            precision, table_id = info >> 4, info & 0x0F
            if precision != 0:
                self._stop("unsupported", "sixteen_bit_quantization_table", payload_start + cursor - 1)
            if table_id > 3 or cursor + 64 > len(payload):
                self._stop("invalid", "invalid_quantization_table", payload_start + cursor - 1)
            if any(value == 0 for value in payload[cursor:cursor + 64]):
                self._stop("invalid", "zero_quantization_value", payload_start + cursor)
            self.quantization_tables.add(table_id)
            cursor += 64

    def _parse_huffman_tables(self, payload: bytes, payload_start: int) -> None:
        cursor = 0
        if not payload:
            self._stop("invalid", "empty_huffman_tables", payload_start)
        while cursor < len(payload):
            info = payload[cursor]
            cursor += 1
            table_class, table_id = info >> 4, info & 0x0F
            if table_class not in (0, 1) or table_id > 3 or cursor + 16 > len(payload):
                self._stop("invalid", "invalid_huffman_table_header", payload_start + cursor - 1)
            counts = payload[cursor:cursor + 16]
            cursor += 16
            symbol_count = sum(counts)
            if symbol_count == 0 or symbol_count > 256 or cursor + symbol_count > len(payload):
                self._stop("invalid", "invalid_huffman_table_size", payload_start + cursor - 16)
            symbols = payload[cursor:cursor + symbol_count]
            cursor += symbol_count
            code = 0
            symbol_index = 0
            by_code: dict[tuple[int, int], int] = {}
            for code_length, count in enumerate(counts, start=1):
                if code + count > (1 << code_length):
                    self._stop("invalid", "oversubscribed_huffman_table", payload_start + cursor - symbol_count)
                for _ in range(count):
                    symbol = symbols[symbol_index]
                    symbol_index += 1
                    if table_class == 0 and symbol > 11:
                        self._stop("invalid", "invalid_dc_category", payload_start + cursor - symbol_count + symbol_index - 1)
                    if table_class == 1:
                        size = symbol & 0x0F
                        run = symbol >> 4
                        if size > 10 or (size == 0 and run not in (0, 15)):
                            self._stop("invalid", "invalid_ac_table_symbol", payload_start + cursor - symbol_count + symbol_index - 1)
                    by_code[(code_length, code)] = symbol
                    code += 1
                code <<= 1
            previous_table = self.huffman_tables.get((table_class, table_id))
            retained_symbols = sum(len(table.symbols_by_code)
                                   for table in self.huffman_tables.values())
            if previous_table is not None:
                retained_symbols -= len(previous_table.symbols_by_code)
            retained_symbols += symbol_count
            if retained_symbols > self.limits.max_huffman_symbols:
                self._stop("resource_limited", "huffman_state_limit", payload_start + cursor)
            self.huffman_tables[(table_class, table_id)] = _HuffmanTable(by_code)

    def _read_marker(self) -> tuple[int, int]:
        start = self.position
        if self.position >= len(self.data):
            self._stop("incomplete", "truncated_marker", self.position)
        if self.data[self.position] != 0xFF:
            self._stop("invalid", "marker_framing", self.position)
        while self.position < len(self.data) and self.data[self.position] == 0xFF:
            self.position += 1
        if self.position >= len(self.data):
            self._stop("incomplete", "truncated_marker", start)
        marker = self.data[self.position]
        self.position += 1
        if marker == 0x00:
            self._stop("invalid", "stuffed_byte_outside_scan", start)
        return start, marker

    def _read_segment(self) -> tuple[bytes, int]:
        length_offset = self.position
        if self.position + 2 > len(self.data):
            self._stop("incomplete", "truncated_segment_length", length_offset)
        segment_length = int.from_bytes(self.data[self.position:self.position + 2], "big")
        if segment_length < 2:
            self._stop("invalid", "invalid_segment_length", length_offset)
        segment_end = self.position + segment_length
        if segment_end > len(self.data):
            self._stop("incomplete", "truncated_segment", length_offset)
        payload_start = self.position + 2
        payload = self.data[payload_start:segment_end]
        self.position = segment_end
        return payload, payload_start

    def _read_entropy_marker(self) -> tuple[int, int]:
        assert self.entropy is not None
        position = self.entropy.position
        if position >= len(self.data):
            self._stop("incomplete", "missing_scan_terminator", position)
        if self.data[position] != 0xFF:
            self._stop("invalid", "entropy_data_after_expected_mcus", position)
        while position < len(self.data) and self.data[position] == 0xFF:
            position += 1
        if position >= len(self.data):
            self._stop("incomplete", "truncated_scan_terminator", self.entropy.position)
        marker = self.data[position]
        if marker == 0x00:
            self._stop("invalid", "stuffed_byte_after_scan", self.entropy.position)
        self.entropy.position = position + 1
        return position - 1, marker

    def _check_limits(self) -> None:
        if self.cancelled is not None and self.cancelled():
            self._stop("cancelled", "cancelled", self.position)
        if self.monotonic() - self.started >= self.limits.max_seconds:
            self._stop("resource_limited", "time_limit", self.position)

    def _stop(self, status: JPEGValidationStatus, reason: str, offset: int) -> None:
        raise _ValidationStop(status, reason, offset)

    def _result(self, status: JPEGValidationStatus, reason: str, failure_offset: int | None) -> JPEGEntropyValidationResult:
        bytes_evaluated = self.position
        if self.entropy is not None:
            bytes_evaluated = max(bytes_evaluated, self.entropy.position)
        validated_bytes = bytes_evaluated if failure_offset is None else min(failure_offset, bytes_evaluated)
        return JPEGEntropyValidationResult(
            status=status,
            reason=reason,
            bytes_evaluated=bytes_evaluated,
            validated_bytes=validated_bytes,
            failure_offset=failure_offset,
            validated_mcus=self.validated_mcus,
            expected_mcus=self.expected_mcus,
            restart_markers=self.restart_markers,
            elapsed_seconds=max(0.0, self.monotonic() - self.started),
        )


def validate_baseline_jpeg(
    data: bytes,
    *,
    limits: JPEGEntropyLimits = JPEGEntropyLimits(),
    monotonic: Callable[[], float] = time.monotonic,
    cancelled: Callable[[], bool] | None = None,
) -> JPEGEntropyValidationResult:
    """Validate one baseline sequential Huffman-coded JPEG scan.

    Progressive, arithmetic-coded, non-8-bit and multi-scan JPEGs return
    ``unsupported``. Truncated input returns ``incomplete``; neither status is
    equivalent to proving that a candidate is corrupt.
    """
    if len(data) > limits.max_input_bytes:
        return JPEGEntropyValidationResult(
            "resource_limited", "input_byte_limit", 0, 0, None, 0, None, 0, 0.0,
        )
    return _BaselineJPEGValidator(data, limits, monotonic, cancelled).run()
