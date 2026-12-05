"""Explicit, read-only evidence for a surviving baseline JPEG entropy prefix.

This helper returns observed source bytes only. It does not decode pixels,
repair a stream, or claim that the bytes belong to an unknown original file.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import time
from typing import Callable, Literal, Protocol

from infrastructure.formats.jpeg.entropy import (
    JPEGEntropyLimits,
    validate_baseline_jpeg,
)


PartialEntropyStatus = Literal[
    "partial_evidence", "complete_input", "rejected", "unsupported",
    "resource_limited", "cancelled", "source_changed", "error",
]


@dataclass(frozen=True, slots=True)
class PartialEntropyLimits:
    max_candidate_bytes: int = 2 * 1024 * 1024
    max_source_bytes: int = 2 * 1024 * 1024
    max_read_operations: int = 1
    max_retained_bytes: int = 4 * 1024 * 1024
    max_seconds: float = 2.0

    def __post_init__(self):
        integer_fields = (
            "max_candidate_bytes", "max_source_bytes", "max_read_operations",
            "max_retained_bytes",
        )
        for field in integer_fields:
            value = getattr(self, field)
            if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
                raise ValueError("Partial entropy limits must be positive integers")
        defaults = (2 * 1024 * 1024, 2 * 1024 * 1024, 1, 4 * 1024 * 1024)
        if any(getattr(self, field) > maximum
               for field, maximum in zip(integer_fields, defaults)):
            raise ValueError("Partial entropy limits cannot exceed the declared defaults")
        if not math.isfinite(float(self.max_seconds)) or not 0 < self.max_seconds <= 2.0:
            raise ValueError("Partial entropy time limit must be in (0, 2 seconds]")


@dataclass(frozen=True, slots=True)
class PartialJPEGEntropyEvidence:
    status: PartialEntropyStatus
    reason: str
    source_identity: str
    source_range: tuple[int, int] | None
    observed_bytes: bytes
    validated_mcus: int
    expected_mcus: int | None
    entropy_failure_offset: int | None
    retained_bytes_estimate: int
    peak_transient_bytes_estimate: int
    requested_source_bytes: int
    unique_source_bytes: int
    read_operations: int
    elapsed_seconds: float
    attribution: Literal["unknown"] = "unknown"
    historical_integrity: Literal["unknown"] = "unknown"
    rendered_image: Literal[False] = False


class PartialJPEGSource(Protocol):
    size: int
    identity: str

    def read_at(self, offset: int, size: int) -> bytes: ...


def inspect_baseline_entropy_prefix(
    source: PartialJPEGSource,
    eligible_range: tuple[int, int],
    *,
    limits: PartialEntropyLimits = PartialEntropyLimits(),
    entropy_limits: JPEGEntropyLimits = JPEGEntropyLimits(),
    monotonic: Callable[[], float] = time.monotonic,
    cancelled: Callable[[], bool] | None = None,
) -> PartialJPEGEntropyEvidence:
    """Preserve one bounded candidate only when its leading MCUs validate.

    The caller supplies an eligible source range, not a fixture cut or a known
    fragment boundary. A partial result retains the exact observed range,
    reports the baseline validator's complete-MCU count, and keeps historical
    attribution unknown. It emits no synthesized or decoded image.
    """
    started = monotonic()
    try:
        identity = str(source.identity)
    except (AttributeError, TypeError, ValueError):
        identity = ""
    if not identity:
        return _empty("error", "source_identity_missing", identity, started, monotonic)
    if (not isinstance(eligible_range, tuple) or len(eligible_range) != 2
            or any(not isinstance(value, int) or isinstance(value, bool)
                   for value in eligible_range)):
        return _empty("rejected", "source_range_out_of_bounds", identity, started, monotonic)
    offset, range_end = eligible_range
    length = range_end - offset
    if offset < 0 or length <= 0 or range_end > source.size:
        return _empty("rejected", "source_range_out_of_bounds", identity, started, monotonic)
    if length > limits.max_candidate_bytes or length > limits.max_source_bytes:
        return _empty("resource_limited", "candidate_byte_limit", identity, started, monotonic)
    if limits.max_read_operations < 1:
        return _empty("resource_limited", "read_operation_limit", identity, started, monotonic)
    if length * 2 > limits.max_retained_bytes:
        return _empty("resource_limited", "retained_memory_limit", identity, started, monotonic)
    if cancelled is not None and cancelled():
        return _empty("cancelled", "cancelled", identity, started, monotonic)
    if monotonic() - started >= limits.max_seconds:
        return _empty("resource_limited", "time_limit", identity, started, monotonic)
    try:
        data = source.read_at(offset, length)
    except OSError:
        return _empty("error", "source_read_error", identity, started, monotonic,
                      requested=length, operations=1)
    if len(data) != length:
        return _empty("error", "short_source_read", identity, started, monotonic,
                      requested=length, returned=len(data), operations=1)
    if str(source.identity) != identity:
        return _empty("source_changed", "source_identity_changed", identity, started,
                      monotonic, requested=length, returned=length, operations=1)
    remaining = limits.max_seconds - (monotonic() - started)
    if remaining <= 0:
        return _empty("resource_limited", "time_limit", identity, started, monotonic,
                      requested=length, returned=length, operations=1)
    bounded_entropy_limits = JPEGEntropyLimits(
        max_input_bytes=min(entropy_limits.max_input_bytes, limits.max_candidate_bytes),
        max_dimension=entropy_limits.max_dimension,
        max_mcus=entropy_limits.max_mcus,
        max_components=entropy_limits.max_components,
        max_segments=entropy_limits.max_segments,
        max_huffman_symbols=entropy_limits.max_huffman_symbols,
        max_entropy_bits=entropy_limits.max_entropy_bits,
        max_seconds=min(entropy_limits.max_seconds, remaining),
        check_interval_mcus=entropy_limits.check_interval_mcus,
    )
    validation = validate_baseline_jpeg(
        data, limits=bounded_entropy_limits, monotonic=monotonic, cancelled=cancelled,
    )
    if cancelled is not None and cancelled():
        return _empty("cancelled", "cancelled", identity, started, monotonic,
                      requested=length, returned=length, operations=1)
    if str(source.identity) != identity:
        return _empty("source_changed", "source_identity_changed", identity, started,
                      monotonic, requested=length, returned=length, operations=1)
    if validation.status in ("incomplete", "invalid") and validation.validated_mcus > 0:
        retained_estimate = length + validation.huffman_prefix_table_bytes_estimate
        transient_estimate = length * 2 + validation.huffman_prefix_table_bytes_estimate
        if transient_estimate > limits.max_retained_bytes:
            return _empty("resource_limited", "retained_memory_limit", identity, started,
                          monotonic, requested=length, returned=length, operations=1,
                          validated_mcus=validation.validated_mcus,
                          expected_mcus=validation.expected_mcus,
                          failure_offset=(offset + validation.failure_offset
                                          if validation.failure_offset is not None else None))
        return PartialJPEGEntropyEvidence(
            "partial_evidence", validation.reason, identity, (offset, offset + length),
            bytes(data), validation.validated_mcus, validation.expected_mcus,
            (offset + validation.failure_offset
             if validation.failure_offset is not None else None),
            retained_estimate, transient_estimate,
            length, length, 1,
            max(0.0, monotonic() - started),
        )
    if validation.status == "valid":
        status, reason = "complete_input", "complete_jpeg_input_not_partial"
    elif validation.status == "unsupported":
        status, reason = "unsupported", validation.reason
    elif validation.status in ("resource_limited", "cancelled"):
        status, reason = validation.status, validation.reason
    else:
        status, reason = "rejected", validation.reason
    return _empty(status, reason, identity, started, monotonic,
                  requested=length, returned=length, operations=1,
                  validated_mcus=validation.validated_mcus,
                  expected_mcus=validation.expected_mcus,
                  failure_offset=(offset + validation.failure_offset
                                  if validation.failure_offset is not None else None))


def _empty(status, reason, identity, started, monotonic, *, requested=0,
           returned=0, operations=0, validated_mcus=0, expected_mcus=None,
           failure_offset=None):
    return PartialJPEGEntropyEvidence(
        status, reason, identity, None, b"", validated_mcus, expected_mcus,
        failure_offset, returned, returned, requested, returned, operations,
        max(0.0, monotonic() - started),
    )
