"""Bounded, explicitly invoked reconstruction of two baseline JPEG extents.

This component returns structural hypotheses only. It does not establish that
the physical extents belonged to the same historical file and is not wired
into ordinary carving, catalog publication, or extraction.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import time
from typing import Callable, Literal, Protocol

from infrastructure.formats.jpeg_entropy import (
    JPEGEntropyLimits,
    JPEGEntropyValidationResult,
    validate_baseline_jpeg,
)
from infrastructure.formats.primary import valid_jpeg


JPEGReconstructionStatus = Literal[
    "no_hypothesis", "single_hypothesis_in_scope", "ambiguous",
    "resource_limited", "cancelled", "source_changed", "read_error", "source_error",
]


@dataclass(frozen=True)
class JPEGReconstructionLimits:
    max_candidate_pairs: int = 256
    max_source_bytes: int = 32 * 1024 * 1024
    max_read_operations: int = 4096
    max_candidate_bytes: int = 2 * 1024 * 1024
    max_seconds: float = 8.0
    max_retained_bytes: int = 16 * 1024 * 1024


class JPEGByteSource(Protocol):
    size: int
    identity: str

    def read_at(self, offset: int, size: int) -> bytes: ...


@dataclass(frozen=True)
class JPEGFragmentReference:
    physical_offset: int
    physical_length: int
    logical_offset: int


@dataclass(frozen=True)
class JPEGReconstructionHypothesis:
    data: bytes
    fragments: tuple[JPEGFragmentReference, JPEGFragmentReference]
    validation: JPEGEntropyValidationResult
    historical_integrity: Literal["unknown"] = "unknown"


@dataclass(frozen=True)
class JPEGReconstructionResult:
    status: JPEGReconstructionStatus
    stop_reason: str
    source_identity: str
    volume_start: int
    volume_end: int
    cluster_size: int
    hypotheses: tuple[JPEGReconstructionHypothesis, ...]
    cut_positions_considered: int
    cut_positions: tuple[int, ...]
    continuation_offsets_considered: int
    continuation_offsets: tuple[int, ...]
    candidate_pairs_attempted: int
    candidate_pairs_completed: int
    full_validation_calls: int
    rejected_candidates: int
    unsupported_candidates: int
    pending_candidate_pairs: int
    requested_bytes: int
    returned_bytes: int
    unique_physical_bytes: int
    source_read_operations: int
    retained_bytes_estimate: int
    peak_transient_bytes_estimate: int
    elapsed_seconds: float


class JPEGBifragmentReconstructor:
    """Search cluster-boundary cuts and continuations in explicit ranges.

    ``source`` must provide ``size``, stable string ``identity`` and
    ``read_at(offset, size)``. Offsets and eligible ranges use source-volume
    coordinates. Only one prefix extent and one continuation extent are
    supported. Every completed candidate is validated by replaying the
    existing Phase 7G.1 validator from SOI; decoder state is not checkpointed.
    """

    MAX_CUT_POSITIONS = 4096
    MAX_ELIGIBLE_RANGES = 4096

    def __init__(
        self,
        source: JPEGByteSource,
        *,
        source_identity: str,
        volume_start: int,
        volume_end: int,
        cluster_size: int,
        limits: JPEGReconstructionLimits = JPEGReconstructionLimits(),
        entropy_limits: JPEGEntropyLimits = JPEGEntropyLimits(),
        monotonic: Callable[[], float] = time.monotonic,
        cancelled: Callable[[], bool] | None = None,
    ):
        if not source_identity:
            raise ValueError("source identity is required")
        if volume_start < 0 or volume_end <= volume_start or cluster_size <= 0:
            raise ValueError("invalid volume geometry")
        if volume_end > source.size:
            raise ValueError("volume exceeds source bounds")
        if (limits.max_candidate_pairs <= 0 or limits.max_source_bytes <= 0
                or limits.max_read_operations <= 0 or limits.max_candidate_bytes <= 0
                or limits.max_seconds <= 0 or limits.max_retained_bytes <= 0):
            raise ValueError("resource limits must be positive")
        self.source = source
        self.source_identity = source_identity
        self.volume_start = volume_start
        self.volume_end = volume_end
        self.cluster_size = cluster_size
        self.limits = limits
        self.entropy_limits = entropy_limits
        self.clock = monotonic
        self.cancelled = cancelled

    def reconstruct(
        self,
        *,
        signature_offset: int,
        eligible_ranges: tuple[tuple[int, int], ...],
    ) -> JPEGReconstructionResult:
        started = self.clock()
        counters = {
            "cuts": 0, "continuations": 0, "pairs": 0, "completed_pairs": 0,
            "validations": 0,
            "rejected": 0, "unsupported": 0,
            "requested": 0, "returned": 0, "operations": 0,
            "retained": 0, "peak_transient": 0,
        }
        hypotheses: list[JPEGReconstructionHypothesis] = []
        read_spans: list[tuple[int, int]] = []
        continuation_offsets_seen: set[int] = set()
        stop_reason = "search_exhausted"
        total_pairs = 0
        cuts: tuple[int, ...] = ()

        try:
            if self._identity() != self.source_identity:
                stop_reason = "source_identity_mismatch"
                return self._result(started, stop_reason, hypotheses, counters, 0, read_spans, (), ())
            ranges = self._validate_ranges(eligible_ranges)
            if not self.volume_start <= signature_offset < self.volume_end:
                raise ValueError("JPEG signature is outside the volume")

            cut_range = self._cut_positions(signature_offset)
            if len(cut_range) > self.MAX_CUT_POSITIONS:
                stop_reason = "cut_position_limit"
                raise _SearchStop
            cuts = tuple(cut_range)
            counters["cuts"] = len(cuts)
            total_starts = sum(self._aligned_start_count(start, end) for start, end in ranges)
            total_pairs = len(cuts) * total_starts
            for cut in cuts:
                prefix_length = cut - signature_offset
                if prefix_length <= 0 or prefix_length >= self.limits.max_candidate_bytes:
                    continue
                for range_start, range_end in ranges:
                    first_start = self._align_up(range_start)
                    for continuation in range(first_start, range_end, self.cluster_size):
                        if counters["pairs"] >= self.limits.max_candidate_pairs:
                            stop_reason = "candidate_pair_limit"
                            raise _SearchStop
                        counters["pairs"] += 1
                        if continuation not in continuation_offsets_seen:
                            continuation_offsets_seen.add(continuation)
                            counters["continuations"] += 1
                        if self._should_stop(started):
                            stop_reason = self._stop_reason()
                            raise _SearchStop
                        candidate_tail_limit = self.limits.max_candidate_bytes - prefix_length
                        physical_tail_limit = min(
                            range_end - continuation,
                            self.volume_end - continuation,
                        )
                        if continuation < cut:
                            if continuation < signature_offset:
                                physical_tail_limit = min(
                                    physical_tail_limit, signature_offset - continuation,
                                )
                            else:
                                counters["completed_pairs"] += 1
                                continue
                        tail_capacity = min(candidate_tail_limit, physical_tail_limit)
                        tail_truncated_by_candidate = candidate_tail_limit < physical_tail_limit
                        if tail_capacity <= 0:
                            counters["completed_pairs"] += 1
                            continue
                        tail_end = continuation + tail_capacity

                        prefix = self._read(signature_offset, prefix_length, counters, read_spans)
                        if len(prefix) != prefix_length:
                            stop_reason = "read_error"
                            raise _SearchStop
                        tail = self._read(continuation, tail_capacity, counters, read_spans)
                        if len(tail) != tail_capacity:
                            stop_reason = "read_error"
                            raise _SearchStop
                        transient = len(prefix) + len(tail)
                        counters["peak_transient"] = max(
                            counters["peak_transient"],
                            counters["retained"] + transient,
                        )
                        if counters["peak_transient"] > self.limits.max_retained_bytes:
                            stop_reason = "retained_memory_limit"
                            raise _SearchStop

                        search_from = 0
                        while True:
                            eoi = tail.find(b"\xff\xd9", search_from)
                            if eoi < 0:
                                break
                            search_from = eoi + 2
                            candidate_length = prefix_length + eoi + 2
                            if candidate_length > self.limits.max_candidate_bytes:
                                continue
                            if counters["validations"] >= self.limits.max_candidate_pairs:
                                stop_reason = "candidate_validation_limit"
                                raise _SearchStop
                            if self._should_stop(started):
                                stop_reason = self._stop_reason()
                                raise _SearchStop
                            candidate = prefix + tail[:eoi + 2]
                            transient_with_candidate = counters["retained"] + transient + 2 * len(candidate)
                            counters["peak_transient"] = max(
                                counters["peak_transient"], transient_with_candidate,
                            )
                            if counters["peak_transient"] > self.limits.max_retained_bytes:
                                stop_reason = "retained_memory_limit"
                                raise _SearchStop
                            remaining = self.limits.max_seconds - (self.clock() - started)
                            if remaining <= 0:
                                stop_reason = "time_limit"
                                raise _SearchStop
                            per_validation = min(self.entropy_limits.max_seconds, remaining)
                            validation = validate_baseline_jpeg(
                                candidate,
                                limits=replace(
                                    self.entropy_limits,
                                    max_input_bytes=min(
                                        self.entropy_limits.max_input_bytes,
                                        self.limits.max_candidate_bytes,
                                    ),
                                    max_seconds=per_validation,
                                ),
                                monotonic=self.clock,
                                cancelled=self.cancelled,
                            )
                            counters["validations"] += 1
                            if self._identity() != self.source_identity:
                                stop_reason = "source_identity_changed"
                                raise _SearchStop
                            if validation.status in {"invalid", "incomplete"}:
                                counters["rejected"] += 1
                            elif validation.status == "unsupported":
                                counters["unsupported"] += 1
                            if validation.status == "cancelled":
                                stop_reason = "cancelled"
                                raise _SearchStop
                            if validation.status == "resource_limited":
                                stop_reason = "entropy_validation_" + validation.reason
                                raise _SearchStop
                            if validation.status == "valid":
                                if not valid_jpeg(candidate):
                                    counters["rejected"] += 1
                                else:
                                    retained = counters["retained"] + len(candidate)
                                    if retained + transient > self.limits.max_retained_bytes:
                                        stop_reason = "retained_memory_limit"
                                        raise _SearchStop
                                    first = JPEGFragmentReference(
                                        signature_offset, prefix_length, 0,
                                    )
                                    second = JPEGFragmentReference(
                                        continuation, eoi + 2, prefix_length,
                                    )
                                    hypotheses.append(JPEGReconstructionHypothesis(
                                        candidate, (first, second), validation,
                                    ))
                                    counters["retained"] = retained
                                    if len(hypotheses) > 1:
                                        stop_reason = "ambiguous"
                                        raise _SearchStop
                            candidate = b""
                        if tail_truncated_by_candidate:
                            stop_reason = "candidate_byte_limit"
                            raise _SearchStop
                        counters["completed_pairs"] += 1

            if self._identity() != self.source_identity:
                stop_reason = "source_identity_changed"
            elif counters["pairs"] < total_pairs:
                stop_reason = "candidate_pair_limit"
        except _SearchStop as stop:
            if stop.reason:
                stop_reason = stop.reason
        except (OSError, IOError, RuntimeError) as exc:
            stop_reason = "read_error" if "read" in str(exc).lower() else "source_error"
        except ValueError:
            raise

        if stop_reason == "search_exhausted" and self.clock() - started >= self.limits.max_seconds:
            stop_reason = "time_limit"
        if self._identity() != self.source_identity:
            stop_reason = "source_identity_changed"
        if stop_reason == "source_identity_changed":
            hypotheses.clear()
            counters["retained"] = 0
        return self._result(started, stop_reason, hypotheses, counters,
                            max(0, total_pairs - counters["pairs"]), read_spans,
                            cuts,
                            tuple(sorted(continuation_offsets_seen)))

    def _result(self, started, reason, hypotheses, counters, pending, read_spans,
                cut_positions, continuation_offsets):
        status: JPEGReconstructionStatus
        if reason == "search_exhausted":
            status = "single_hypothesis_in_scope" if hypotheses else "no_hypothesis"
        elif reason == "ambiguous":
            status = "ambiguous"
        elif reason == "cancelled":
            status = "cancelled"
        elif reason in {"source_identity_mismatch", "source_identity_changed"}:
            status = "source_changed"
        elif reason == "read_error":
            status = "read_error"
        elif reason == "source_error":
            status = "source_error"
        else:
            status = "resource_limited"
        merged: list[list[int]] = []
        for start, end in sorted(read_spans):
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        unique = sum(end - start for start, end in merged)
        return JPEGReconstructionResult(
            status, reason, self.source_identity, self.volume_start, self.volume_end,
            self.cluster_size, tuple(hypotheses), counters["cuts"], tuple(cut_positions),
            counters["continuations"], tuple(continuation_offsets),
            counters["pairs"], counters["completed_pairs"],
            counters["validations"],
            counters["rejected"], counters["unsupported"], pending,
            counters["requested"], counters["returned"], unique,
            counters["operations"], counters["retained"],
            counters["peak_transient"], max(0.0, self.clock() - started),
        )

    def _identity(self) -> str:
        return str(self.source.identity)

    def _validate_ranges(
        self,
        eligible_ranges: tuple[tuple[int, int], ...],
    ) -> tuple[tuple[int, int], ...]:
        if len(eligible_ranges) > self.MAX_ELIGIBLE_RANGES:
            raise ValueError("too many eligible ranges")
        ranges = sorted((int(start), int(end)) for start, end in eligible_ranges)
        merged: list[list[int]] = []
        for start, end in ranges:
            if start < self.volume_start or end > self.volume_end or end <= start:
                raise ValueError("eligible range is outside the source volume")
            if merged and start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])
        return tuple((start, end) for start, end in merged)

    def _cut_positions(self, signature_offset):
        first = self._align_up(signature_offset + 1)
        end = min(self.volume_end, signature_offset + self.limits.max_candidate_bytes - 1)
        return range(first, end + 1, self.cluster_size)

    def _align_up(self, offset):
        delta = offset - self.volume_start
        return self.volume_start + ((delta + self.cluster_size - 1) // self.cluster_size) * self.cluster_size

    def _aligned_start_count(self, start, end):
        first = self._align_up(start)
        return 0 if first >= end else ((end - 1 - first) // self.cluster_size) + 1

    def _read(self, offset, size, counters, read_spans):
        if self._identity() != self.source_identity:
            raise _SearchStop("source_identity_changed")
        if counters["operations"] >= self.limits.max_read_operations:
            raise _SearchStop("source_read_operation_limit")
        if counters["requested"] + size > self.limits.max_source_bytes:
            raise _SearchStop("source_read_byte_limit")
        counters["operations"] += 1
        counters["requested"] += size
        data = self.source.read_at(offset, size)
        if self._identity() != self.source_identity:
            raise _SearchStop("source_identity_changed")
        if not isinstance(data, bytes):
            raise OSError("source read returned a non-bytes value")
        counters["returned"] += len(data)
        if data:
            read_spans.append((offset, offset + len(data)))
        return data

    def _should_stop(self, started):
        return (self.cancelled is not None and self.cancelled()) or self.clock() - started >= self.limits.max_seconds

    def _stop_reason(self):
        return "cancelled" if self.cancelled is not None and self.cancelled() else "time_limit"

class _SearchStop(Exception):
    def __init__(self, reason: str | None = None):
        self.reason = reason
