"""Bounded, explicitly invoked reconstruction of two or three JPEG extents.

This component returns structural hypotheses only. It does not establish that
the physical extents belonged to the same historical file and is not wired
into ordinary carving, catalog publication, or extraction.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import time
from typing import Callable, Literal, Protocol

from infrastructure.formats.jpeg.entropy import (
    JPEGEntropyLimits,
    JPEGEntropyValidationResult,
    advance_baseline_jpeg_checkpoint,
    capture_baseline_jpeg_checkpoint,
    validate_baseline_jpeg,
    validate_baseline_jpeg_from_checkpoint,
)
from infrastructure.formats.jpeg.validator import valid_jpeg


JPEGReconstructionStatus = Literal[
    "no_hypothesis", "single_hypothesis_in_scope", "ambiguous",
    "resource_limited", "cancelled", "source_changed", "read_error", "source_error",
]


@dataclass(frozen=True)
class JPEGReconstructionLimits:
    max_candidate_work_units: int = 256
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
    fragments: tuple[JPEGFragmentReference, ...]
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
    candidate_branches_attempted: int
    candidate_branches_completed: int
    full_validation_calls: int
    rejected_candidates: int
    unsupported_candidates: int
    pending_candidate_branches: int | None
    requested_bytes: int
    returned_bytes: int
    unique_physical_bytes: int
    source_read_operations: int
    retained_bytes_estimate: int
    peak_transient_bytes_estimate: int
    elapsed_seconds: float
    cpu_seconds: float
    candidate_work_units: int
    candidate_eoi_alternatives: int
    checkpoint_builds: int
    resumed_validations: int
    full_replay_validations: int
    entropy_bits_processed: int
    entropy_prefix_bytes_processed: int
    checkpoint_state_bytes_estimate: int
    entropy_state_bytes_estimate: int

    @property
    def candidate_pairs_attempted(self) -> int:
        """Compatibility name for the two-extent strategy's branch attempts."""
        return self.candidate_branches_attempted

    @property
    def candidate_pairs_completed(self) -> int:
        return self.candidate_branches_completed

    @property
    def pending_candidate_pairs(self) -> int | None:
        return self.pending_candidate_branches


class JPEGFragmentReconstructor:
    """Search bounded baseline JPEG extent layouts in explicit ranges.

    ``source`` must provide ``size``, stable string ``identity`` and
    ``read_at(offset, size)``. Offsets and eligible ranges use source-volume
    coordinates. The two-extent and three-extent entry points preserve one
    prefix and at most two continuation extents. A temporary complete-MCU
    checkpoint can be reused by sibling candidates; the last incomplete block
    is replayed from the preceding checkpoint. Full replay remains selectable
    as the correctness and measurement reference for the two-extent strategy.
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
        if (limits.max_candidate_work_units <= 0 or limits.max_source_bytes <= 0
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
        use_resumable_checkpoints: bool = True,
    ) -> JPEGReconstructionResult:
        started = self.clock()
        cpu_started = time.process_time()
        counters = {
            "cuts": 0, "continuations": 0, "pairs": 0, "completed_pairs": 0,
            "validations": 0, "work_units": 0, "eois": 0,
            "checkpoint_builds": 0, "resumed_validations": 0,
            "full_replay_validations": 0, "entropy_bits": 0,
            "prefix_bytes": 0, "checkpoint_state": 0, "entropy_state": 0,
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
                return self._result(started, cpu_started, stop_reason, hypotheses,
                                    counters, 0, read_spans, (), ())
            ranges = self._validate_ranges(eligible_ranges)
            if not self.volume_start <= signature_offset < self.volume_end:
                raise ValueError("JPEG signature is outside the volume")

            cut_range = self._eligible_cut_positions(signature_offset, ranges)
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
                prefix: bytes | None = None
                checkpoint = None
                if use_resumable_checkpoints:
                    if counters["work_units"] >= self.limits.max_candidate_work_units:
                        stop_reason = "candidate_work_limit"
                        raise _SearchStop
                    counters["work_units"] += 1
                    counters["checkpoint_builds"] += 1
                    prefix = self._read(
                        signature_offset, prefix_length, counters, read_spans,
                    )
                    if len(prefix) != prefix_length:
                        stop_reason = "read_error"
                        raise _SearchStop
                    remaining = self.limits.max_seconds - (self.clock() - started)
                    if remaining <= 0:
                        stop_reason = "time_limit"
                        raise _SearchStop
                    checkpoint, prefix_validation = capture_baseline_jpeg_checkpoint(
                        prefix,
                        checkpoint_before_offset=len(prefix),
                        source_identity=self.source_identity,
                        limits=replace(
                            self.entropy_limits,
                            max_input_bytes=min(
                                self.entropy_limits.max_input_bytes,
                                self.limits.max_candidate_bytes,
                            ),
                            max_seconds=min(self.entropy_limits.max_seconds, remaining),
                        ),
                        monotonic=self.clock,
                        cancelled=self.cancelled,
                    )
                    counters["entropy_bits"] += prefix_validation.entropy_bits_processed
                    counters["prefix_bytes"] += min(
                        prefix_validation.bytes_evaluated, len(prefix),
                    )
                    if checkpoint is not None:
                        counters["checkpoint_state"] = max(
                            counters["checkpoint_state"], checkpoint.estimated_state_bytes,
                        )
                    prefix_buffers = (
                        counters["retained"] + len(prefix)
                        + (checkpoint.estimated_state_bytes if checkpoint else 0)
                    )
                    if not self._record_entropy_state(
                        counters, prefix_validation, prefix_buffers,
                    ):
                        stop_reason = "retained_memory_limit"
                        raise _SearchStop
                    if prefix_validation.status == "cancelled":
                        stop_reason = "cancelled"
                        raise _SearchStop
                    if prefix_validation.status == "resource_limited":
                        stop_reason = (
                            prefix_validation.reason
                            if prefix_validation.reason == "time_limit"
                            else "checkpoint_" + prefix_validation.reason
                        )
                        raise _SearchStop
                    if self._identity() != self.source_identity:
                        stop_reason = "source_identity_changed"
                        raise _SearchStop
                for range_start, range_end in ranges:
                    first_start = self._align_up(range_start)
                    previous_tail_start: int | None = None
                    previous_tail: bytes | None = None
                    for continuation in range(first_start, range_end, self.cluster_size):
                        if counters["work_units"] >= self.limits.max_candidate_work_units:
                            stop_reason = "candidate_work_limit"
                            raise _SearchStop
                        counters["work_units"] += 1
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

                        pair_prefix = prefix
                        if pair_prefix is None:
                            pair_prefix = self._read(
                                signature_offset, prefix_length, counters, read_spans,
                            )
                            if len(pair_prefix) != prefix_length:
                                stop_reason = "read_error"
                                raise _SearchStop
                        checkpoint_bytes = (
                            checkpoint.estimated_state_bytes if checkpoint is not None else 0
                        )
                        previous_tail_bytes = len(previous_tail) if previous_tail else 0
                        requested_before_tail = counters["requested"]
                        tail = self._read_continuation_tail(
                            continuation, tail_capacity,
                            previous_tail_start, previous_tail,
                            counters, read_spans,
                        )
                        if previous_tail_bytes:
                            transition_peak = (
                                counters["retained"] + len(pair_prefix)
                                + checkpoint_bytes + previous_tail_bytes + len(tail)
                                + counters["requested"] - requested_before_tail
                            )
                            counters["peak_transient"] = max(
                                counters["peak_transient"], transition_peak,
                            )
                            if transition_peak > self.limits.max_retained_bytes:
                                stop_reason = "retained_memory_limit"
                                raise _SearchStop
                        if len(tail) != tail_capacity:
                            stop_reason = "read_error"
                            raise _SearchStop
                        previous_tail_start = continuation
                        previous_tail = tail
                        transient = len(pair_prefix) + len(tail)
                        counters["peak_transient"] = max(
                            counters["peak_transient"],
                            counters["retained"] + len(pair_prefix)
                            + checkpoint_bytes + len(tail),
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
                            counters["eois"] += 1
                            if counters["work_units"] >= self.limits.max_candidate_work_units:
                                stop_reason = "candidate_work_limit"
                                raise _SearchStop
                            counters["work_units"] += 1
                            candidate_length = prefix_length + eoi + 2
                            if candidate_length > self.limits.max_candidate_bytes:
                                continue
                            if self._should_stop(started):
                                stop_reason = self._stop_reason()
                                raise _SearchStop
                            candidate = pair_prefix + tail[:eoi + 2]
                            transient_with_candidate = (
                                counters["retained"] + len(pair_prefix)
                                + checkpoint_bytes + len(tail) + 2 * len(candidate)
                            )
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
                            candidate_limits = replace(
                                self.entropy_limits,
                                max_input_bytes=min(
                                    self.entropy_limits.max_input_bytes,
                                    self.limits.max_candidate_bytes,
                                ),
                                max_seconds=per_validation,
                            )
                            if use_resumable_checkpoints and checkpoint is not None:
                                validation = validate_baseline_jpeg_from_checkpoint(
                                    candidate, checkpoint,
                                    source_identity=self.source_identity,
                                    limits=candidate_limits,
                                    monotonic=self.clock,
                                    cancelled=self.cancelled,
                                )
                                counters["resumed_validations"] += 1
                                prefix_start = checkpoint.entropy_position
                            else:
                                validation = validate_baseline_jpeg(
                                    candidate, limits=candidate_limits,
                                    monotonic=self.clock, cancelled=self.cancelled,
                                )
                                counters["full_replay_validations"] += 1
                                prefix_start = 0
                            counters["validations"] += 1
                            if not self._record_entropy_state(
                                counters, validation, transient_with_candidate,
                            ):
                                stop_reason = "retained_memory_limit"
                                raise _SearchStop
                            counters["entropy_bits"] += validation.entropy_bits_processed
                            prefix_end = min(validation.bytes_evaluated, prefix_length)
                            counters["prefix_bytes"] += max(0, prefix_end - prefix_start)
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
                                    if retained + transient + checkpoint_bytes > self.limits.max_retained_bytes:
                                        stop_reason = "retained_memory_limit"
                                        raise _SearchStop
                                    first = JPEGFragmentReference(
                                        signature_offset, prefix_length, 0,
                                    )
                                    second = JPEGFragmentReference(
                                        continuation, eoi + 2, prefix_length,
                                    )
                                    added = self._append_normalized_hypothesis(
                                        hypotheses,
                                        JPEGReconstructionHypothesis(
                                            candidate, (first, second), validation,
                                        ),
                                    )
                                    if added:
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
                stop_reason = "candidate_work_limit"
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
        return self._result(started, cpu_started, stop_reason, hypotheses, counters,
                            max(0, total_pairs - counters["pairs"]), read_spans,
                            cuts,
                            tuple(sorted(continuation_offsets_seen)))

    def reconstruct_three_extents(
        self,
        *,
        signature_offset: int,
        eligible_ranges: tuple[tuple[int, int], ...],
    ) -> JPEGReconstructionResult:
        """Search one prefix plus two cluster-sized continuation extents.

        One work unit is charged for each prefix checkpoint build, each
        middle-extent state advance, each terminal continuation branch read,
        and each EOI candidate validation. Remaining branch count is reported
        as unknown when an early stop occurs because a complete Cartesian
        space is not enumerated in advance.
        """
        started = self.clock()
        cpu_started = time.process_time()
        counters = {
            "cuts": 0, "continuations": 0, "pairs": 0, "completed_pairs": 0,
            "validations": 0, "work_units": 0, "eois": 0,
            "checkpoint_builds": 0, "resumed_validations": 0,
            "full_replay_validations": 0, "entropy_bits": 0,
            "prefix_bytes": 0, "checkpoint_state": 0, "entropy_state": 0,
            "rejected": 0, "unsupported": 0,
            "requested": 0, "returned": 0, "operations": 0,
            "retained": 0, "peak_transient": 0,
        }
        hypotheses: list[JPEGReconstructionHypothesis] = []
        read_spans: list[tuple[int, int]] = []
        continuation_offsets_seen: set[int] = set()
        stop_reason = "search_exhausted"
        cuts: tuple[int, ...] = ()

        try:
            if self._identity() != self.source_identity:
                stop_reason = "source_identity_mismatch"
                return self._result(started, cpu_started, stop_reason, hypotheses,
                                    counters, 0, read_spans, (), ())
            ranges = self._validate_ranges(eligible_ranges)
            if not self.volume_start <= signature_offset < self.volume_end:
                raise ValueError("JPEG signature is outside the volume")
            cuts_range = self._eligible_cut_positions(signature_offset, ranges)
            if len(cuts_range) > self.MAX_CUT_POSITIONS:
                stop_reason = "cut_position_limit"
                raise _SearchStop
            cuts = tuple(cuts_range)
            counters["cuts"] = len(cuts)
            starts = tuple(
                offset
                for range_start, range_end in ranges
                for offset in range(
                    self._align_up(range_start), range_end, self.cluster_size,
                )
            )

            for cut in cuts:
                prefix_length = cut - signature_offset
                if prefix_length <= 0 or prefix_length + self.cluster_size + 2 > self.limits.max_candidate_bytes:
                    continue
                if counters["work_units"] >= self.limits.max_candidate_work_units:
                    stop_reason = "candidate_work_limit"
                    raise _SearchStop
                counters["work_units"] += 1
                counters["checkpoint_builds"] += 1
                prefix = self._read(signature_offset, prefix_length, counters, read_spans)
                if len(prefix) != prefix_length:
                    stop_reason = "read_error"
                    raise _SearchStop
                remaining = self.limits.max_seconds - (self.clock() - started)
                if remaining <= 0:
                    stop_reason = "time_limit"
                    raise _SearchStop
                first_checkpoint, first_result = capture_baseline_jpeg_checkpoint(
                    prefix,
                    checkpoint_before_offset=len(prefix),
                    source_identity=self.source_identity,
                    limits=replace(
                        self.entropy_limits,
                        max_input_bytes=min(
                            self.entropy_limits.max_input_bytes,
                            self.limits.max_candidate_bytes,
                        ),
                        max_seconds=min(self.entropy_limits.max_seconds, remaining),
                    ),
                    monotonic=self.clock,
                    cancelled=self.cancelled,
                )
                counters["entropy_bits"] += first_result.entropy_bits_processed
                counters["prefix_bytes"] += min(first_result.bytes_evaluated, len(prefix))
                if first_checkpoint is not None:
                    counters["checkpoint_state"] = max(
                        counters["checkpoint_state"], first_checkpoint.estimated_state_bytes,
                    )
                prefix_buffers = (
                    counters["retained"] + len(prefix)
                    + (first_checkpoint.estimated_state_bytes if first_checkpoint else 0)
                )
                if not self._record_entropy_state(counters, first_result, prefix_buffers):
                    stop_reason = "retained_memory_limit"
                    raise _SearchStop
                if first_result.status == "cancelled":
                    stop_reason = "cancelled"
                    raise _SearchStop
                if first_result.status == "resource_limited":
                    stop_reason = first_result.reason
                    raise _SearchStop
                if self._identity() != self.source_identity:
                    stop_reason = "source_identity_changed"
                    raise _SearchStop

                for middle_start in starts:
                    if self._should_stop(started):
                        stop_reason = self._stop_reason()
                        raise _SearchStop
                    if middle_start < cut and middle_start + self.cluster_size > signature_offset:
                        continue
                    containing_middle_range = next(
                        (end for start, end in ranges if start <= middle_start < end), None,
                    )
                    if containing_middle_range is None:
                        continue
                    max_middle_length = min(
                        containing_middle_range - middle_start,
                        self.volume_end - middle_start,
                        self.limits.max_candidate_bytes - prefix_length - 2,
                    )
                    for middle_length in range(
                        self.cluster_size,
                        max_middle_length + 1,
                        self.cluster_size,
                    ):
                        middle_end = middle_start + middle_length
                        if self._ranges_overlap(
                            signature_offset, cut, middle_start, middle_end,
                        ):
                            continue
                        if counters["work_units"] >= self.limits.max_candidate_work_units:
                            stop_reason = "candidate_work_limit"
                            raise _SearchStop
                        counters["work_units"] += 1
                        counters["checkpoint_builds"] += 1
                        if middle_start not in continuation_offsets_seen:
                            continuation_offsets_seen.add(middle_start)
                            counters["continuations"] += 1
                        middle_bytes = self._read(
                            middle_start, middle_length, counters, read_spans,
                        )
                        if len(middle_bytes) != middle_length:
                            stop_reason = "read_error"
                            raise _SearchStop
                        logical_prefix = prefix + middle_bytes
                        remaining = self.limits.max_seconds - (self.clock() - started)
                        if remaining <= 0:
                            stop_reason = "time_limit"
                            raise _SearchStop
                        checkpoint_limits = replace(
                            self.entropy_limits,
                            max_input_bytes=min(
                                self.entropy_limits.max_input_bytes,
                                self.limits.max_candidate_bytes,
                            ),
                            max_seconds=min(self.entropy_limits.max_seconds, remaining),
                        )
                        if first_checkpoint is not None:
                            advanced_checkpoint, middle_result = advance_baseline_jpeg_checkpoint(
                                logical_prefix,
                                first_checkpoint,
                                checkpoint_before_offset=len(logical_prefix),
                                source_identity=self.source_identity,
                                limits=checkpoint_limits,
                                monotonic=self.clock,
                                cancelled=self.cancelled,
                            )
                        else:
                            # A short prefix can end before the first complete MCU.
                            # Reparse the now-longer logical prefix once so a safe
                            # checkpoint can be established, or fall back to full
                            # candidate replay if it is still incomplete.
                            advanced_checkpoint, middle_result = capture_baseline_jpeg_checkpoint(
                                logical_prefix,
                                checkpoint_before_offset=len(logical_prefix),
                                source_identity=self.source_identity,
                                limits=checkpoint_limits,
                                monotonic=self.clock,
                                cancelled=self.cancelled,
                            )
                        counters["entropy_bits"] += middle_result.entropy_bits_processed
                        middle_prefix_end = min(
                            middle_result.bytes_evaluated, len(logical_prefix),
                        )
                        counters["prefix_bytes"] += max(
                            0, middle_prefix_end - (first_checkpoint.entropy_position
                                                     if first_checkpoint else 0),
                        )
                        if advanced_checkpoint is not None:
                            counters["checkpoint_state"] = max(
                                counters["checkpoint_state"],
                                advanced_checkpoint.estimated_state_bytes,
                            )
                        middle_buffers = (
                            counters["retained"] + len(prefix) + len(middle_bytes)
                            + len(logical_prefix)
                            + (first_checkpoint.estimated_state_bytes
                               if first_checkpoint else 0)
                            + (advanced_checkpoint.estimated_state_bytes
                               if advanced_checkpoint else 0)
                        )
                        if not self._record_entropy_state(
                            counters, middle_result, middle_buffers,
                        ):
                            stop_reason = "retained_memory_limit"
                            raise _SearchStop
                        if middle_result.status == "cancelled":
                            stop_reason = "cancelled"
                            raise _SearchStop
                        if middle_result.status == "resource_limited":
                            stop_reason = middle_result.reason
                            raise _SearchStop
                        if self._identity() != self.source_identity:
                            stop_reason = "source_identity_changed"
                            raise _SearchStop
                        if middle_result.status in {"invalid", "unsupported"}:
                            if middle_result.status == "unsupported":
                                counters["unsupported"] += 1
                            else:
                                counters["rejected"] += 1
                            continue

                        checkpoint = advanced_checkpoint or first_checkpoint
                        for tail_start in starts:
                            if self._should_stop(started):
                                stop_reason = self._stop_reason()
                                raise _SearchStop
                            if tail_start in continuation_offsets_seen:
                                pass
                            else:
                                continuation_offsets_seen.add(tail_start)
                                counters["continuations"] += 1
                            if self._ranges_overlap(
                                signature_offset, cut, tail_start,
                                tail_start + self.cluster_size,
                            ) or self._ranges_overlap(
                                middle_start, middle_end, tail_start,
                                tail_start + self.cluster_size,
                            ):
                                continue
                            if counters["work_units"] >= self.limits.max_candidate_work_units:
                                stop_reason = "candidate_work_limit"
                                raise _SearchStop
                            counters["work_units"] += 1
                            counters["pairs"] += 1
                            range_end = next(
                                (end for start, end in ranges if start <= tail_start < end), None,
                            )
                            if range_end is None:
                                counters["completed_pairs"] += 1
                                continue
                            tail_limit = min(
                                range_end - tail_start,
                                self.volume_end - tail_start,
                                self.limits.max_candidate_bytes - len(logical_prefix),
                            )
                            if tail_start < signature_offset:
                                tail_limit = min(tail_limit, signature_offset - tail_start)
                            elif tail_start < cut:
                                counters["completed_pairs"] += 1
                                continue
                            if tail_start < middle_start:
                                tail_limit = min(tail_limit, middle_start - tail_start)
                            elif tail_start < middle_end:
                                counters["completed_pairs"] += 1
                                continue
                            if tail_limit <= 0:
                                counters["completed_pairs"] += 1
                                continue
                            tail = self._read(tail_start, tail_limit, counters, read_spans)
                            if len(tail) != tail_limit:
                                stop_reason = "read_error"
                                raise _SearchStop
                            fixed_buffers = (
                                counters["retained"] + len(prefix) + len(middle_bytes)
                                + len(logical_prefix) + len(tail)
                                + (first_checkpoint.estimated_state_bytes
                                   if first_checkpoint else 0)
                                + (checkpoint.estimated_state_bytes if checkpoint else 0)
                            )
                            counters["peak_transient"] = max(
                                counters["peak_transient"], fixed_buffers,
                            )
                            if fixed_buffers > self.limits.max_retained_bytes:
                                stop_reason = "retained_memory_limit"
                                raise _SearchStop
                            search_from = 0
                            while True:
                                eoi = tail.find(b"\xff\xd9", search_from)
                                if eoi < 0:
                                    break
                                search_from = eoi + 2
                                counters["eois"] += 1
                                if counters["work_units"] >= self.limits.max_candidate_work_units:
                                    stop_reason = "candidate_work_limit"
                                    raise _SearchStop
                                counters["work_units"] += 1
                                candidate_length = len(logical_prefix) + eoi + 2
                                if candidate_length > self.limits.max_candidate_bytes:
                                    continue
                                candidate = logical_prefix + tail[:eoi + 2]
                                candidate_peak = fixed_buffers + 2 * len(candidate)
                                counters["peak_transient"] = max(
                                    counters["peak_transient"], candidate_peak,
                                )
                                if candidate_peak > self.limits.max_retained_bytes:
                                    stop_reason = "retained_memory_limit"
                                    raise _SearchStop
                                remaining = self.limits.max_seconds - (self.clock() - started)
                                if remaining <= 0:
                                    stop_reason = "time_limit"
                                    raise _SearchStop
                                candidate_limits = replace(
                                    self.entropy_limits,
                                    max_input_bytes=min(
                                        self.entropy_limits.max_input_bytes,
                                        self.limits.max_candidate_bytes,
                                    ),
                                    max_seconds=min(self.entropy_limits.max_seconds, remaining),
                                )
                                if checkpoint is not None:
                                    validation = validate_baseline_jpeg_from_checkpoint(
                                        candidate, checkpoint,
                                        source_identity=self.source_identity,
                                        limits=candidate_limits,
                                        monotonic=self.clock,
                                        cancelled=self.cancelled,
                                    )
                                    counters["resumed_validations"] += 1
                                else:
                                    validation = validate_baseline_jpeg(
                                        candidate, limits=candidate_limits,
                                        monotonic=self.clock, cancelled=self.cancelled,
                                    )
                                    counters["full_replay_validations"] += 1
                                counters["validations"] += 1
                                if not self._record_entropy_state(
                                    counters, validation, candidate_peak,
                                ):
                                    stop_reason = "retained_memory_limit"
                                    raise _SearchStop
                                counters["entropy_bits"] += validation.entropy_bits_processed
                                prefix_start = checkpoint.entropy_position if checkpoint else 0
                                counters["prefix_bytes"] += max(
                                    0, min(validation.bytes_evaluated, len(logical_prefix))
                                    - prefix_start,
                                )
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
                                        if retained > self.limits.max_retained_bytes:
                                            stop_reason = "retained_memory_limit"
                                            raise _SearchStop
                                        added = self._append_normalized_hypothesis(
                                            hypotheses,
                                            JPEGReconstructionHypothesis(
                                                candidate,
                                                (
                                                JPEGFragmentReference(signature_offset, prefix_length, 0),
                                                JPEGFragmentReference(middle_start, middle_length, prefix_length),
                                                JPEGFragmentReference(tail_start, eoi + 2,
                                                                      len(logical_prefix)),
                                                ),
                                                validation,
                                            ),
                                        )
                                        if added:
                                            counters["retained"] = retained
                                        if len(hypotheses) > 1:
                                            stop_reason = "ambiguous"
                                            raise _SearchStop
                            counters["completed_pairs"] += 1

            if self._identity() != self.source_identity:
                stop_reason = "source_identity_changed"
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
        pending = 0 if stop_reason == "search_exhausted" else None
        return self._result(
            started, cpu_started, stop_reason, hypotheses, counters, pending,
            read_spans, cuts, tuple(sorted(continuation_offsets_seen)),
        )

    @staticmethod
    def _ranges_overlap(first_start: int, first_end: int, second_start: int, second_end: int) -> bool:
        return first_start < second_end and second_start < first_end

    def _result(self, started, cpu_started, reason, hypotheses, counters, pending, read_spans,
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
            max(0.0, time.process_time() - cpu_started),
            counters["work_units"], counters["eois"],
            counters["checkpoint_builds"], counters["resumed_validations"],
            counters["full_replay_validations"], counters["entropy_bits"],
            counters["prefix_bytes"], counters["checkpoint_state"],
            counters["entropy_state"],
        )

    def _identity(self) -> str:
        return str(self.source.identity)

    @staticmethod
    def _append_normalized_hypothesis(hypotheses, hypothesis) -> bool:
        """Deduplicate extent splits that describe the same contiguous ranges."""
        merged = []
        for fragment in hypothesis.fragments:
            if (merged
                    and merged[-1].physical_offset + merged[-1].physical_length
                    == fragment.physical_offset
                    and merged[-1].logical_offset + merged[-1].physical_length
                    == fragment.logical_offset):
                previous = merged[-1]
                merged[-1] = JPEGFragmentReference(
                    previous.physical_offset,
                    previous.physical_length + fragment.physical_length,
                    previous.logical_offset,
                )
            else:
                merged.append(fragment)
        # A contiguous candidate is already handled by the ordinary carver;
        # it does not establish a fragment-recovery gain.
        if len(merged) < 2:
            return False
        normalized = JPEGReconstructionHypothesis(
            hypothesis.data, tuple(merged), hypothesis.validation,
            hypothesis.historical_integrity,
        )
        identity = tuple(
            (item.logical_offset, item.physical_offset, item.physical_length)
            for item in normalized.fragments
        )
        if any(
            existing.data == normalized.data
            and tuple((item.logical_offset, item.physical_offset, item.physical_length)
                      for item in existing.fragments) == identity
            for existing in hypotheses
        ):
            return False
        hypotheses.append(normalized)
        return True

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

    def _eligible_cut_positions(self, signature_offset, ranges):
        prefix_range_end = next(
            (end for start, end in ranges if start <= signature_offset < end), None,
        )
        if prefix_range_end is None:
            raise ValueError("JPEG signature is outside eligible source ranges")
        return tuple(
            cut for cut in self._cut_positions(signature_offset)
            if cut <= prefix_range_end
        )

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

    def _read_continuation_tail(
        self,
        offset: int,
        size: int,
        previous_start: int | None,
        previous_data: bytes | None,
        counters: dict[str, int],
        read_spans: list[tuple[int, int]],
    ) -> bytes:
        """Reuse the overlapping suffix of the previous aligned source window."""
        if self._identity() != self.source_identity:
            raise _SearchStop("source_identity_changed")
        if previous_start is None or previous_data is None:
            return self._read(offset, size, counters, read_spans)
        advance = offset - previous_start
        if advance < 0 or advance > len(previous_data):
            return self._read(offset, size, counters, read_spans)

        overlap = min(size, len(previous_data) - advance)
        missing = size - overlap
        if not missing:
            return bytes(memoryview(previous_data)[advance:advance + overlap])

        extension = self._read(
            previous_start + len(previous_data), missing, counters, read_spans,
        )
        return b"".join((
            memoryview(previous_data)[advance:advance + overlap], extension,
        ))

    def _record_entropy_state(self, counters, validation, live_buffer_bytes) -> bool:
        state_bytes = validation.huffman_prefix_table_bytes_estimate
        counters["entropy_state"] = max(counters["entropy_state"], state_bytes)
        peak_bytes = live_buffer_bytes + state_bytes
        counters["peak_transient"] = max(counters["peak_transient"], peak_bytes)
        return peak_bytes <= self.limits.max_retained_bytes

    def _should_stop(self, started):
        return (self.cancelled is not None and self.cancelled()) or self.clock() - started >= self.limits.max_seconds

    def _stop_reason(self):
        return "cancelled" if self.cancelled is not None and self.cancelled() else "time_limit"

class _SearchStop(Exception):
    def __init__(self, reason: str | None = None):
        self.reason = reason
