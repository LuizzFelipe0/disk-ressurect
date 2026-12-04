"""Bounded search for one cluster-aligned cut inside a PNG IDAT payload.

The opt-in catalog path may publish a completed unique structural hypothesis;
the original file integrity remains unknown.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import hashlib
import json
import time
import zlib

from infrastructure.formats.png.stream import PNGStreamValidator


PNG = b"\x89PNG\r\n\x1a\n"
CLUSTER = 4096


def _unique_read_bytes(read_log):
    intervals = sorted((start, start + size) for start, size in read_log if size)
    merged = []
    for start, end in intervals:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return sum(end - start for start, end in merged)


@dataclass(frozen=True)
class PNGIDATPayloadSearchLimits:
    combinations: int = 256
    bytes_read: int = 32 * 1024 * 1024
    candidate_bytes: int = 2 * 1024 * 1024
    seconds: float = 8.0
    retained_bytes: int = 16 * 1024 * 1024
    read_operations: int = 4096
    decoded_bytes: int = 4 * 1024 * 1024
    max_cut_distance: int = 4 * CLUSTER
    max_signatures: int = 4
    max_cut_offsets: int = 256
    max_continuation_offsets: int = 4096
    max_eligible_ranges: int = 512


@dataclass(frozen=True)
class Hypothesis:
    signature_offset: int
    cut_offset: int
    continuation_offset: int
    source_ranges: tuple[tuple[int, int], tuple[int, int]]
    candidate_size_bytes: int
    source_identity: str
    candidate_sha256: str
    search_id: str
    search_classification: str
    search_complete: bool
    search_stop_reason: str
    data: bytes = b""
    validation: str = "png_structure_hypothesis"
    integrity_state: str = "unknown"

    @property
    def ordered_fragments(self):
        return tuple((index, start, end)
                     for index, (start, end) in enumerate(self.source_ranges))

    @property
    def logical_extents(self):
        cursor = 0
        result = []
        for start, end in self.source_ranges:
            length = end - start
            result.append((cursor, cursor + length, start, end))
            cursor += length
        return tuple(result)

    @property
    def evidence(self):
        return {
            "strategy": "single_idat_payload_split",
            "searchId": self.search_id,
            "sourceIdentity": self.source_identity,
            "sourceRanges": self.source_ranges,
            "orderedFragments": self.ordered_fragments,
            "logicalExtents": self.logical_extents,
            "signatureOffset": self.signature_offset,
            "candidateSizeBytes": self.candidate_size_bytes,
            "candidateSha256": self.candidate_sha256,
            "validation": self.validation,
            "integrityState": self.integrity_state,
            "searchClassification": self.search_classification,
            "searchComplete": self.search_complete,
            "searchStopReason": self.search_stop_reason,
        }


@dataclass(frozen=True)
class SearchResult:
    search_id: str
    source_identity: str
    volume_start: int
    volume_end: int
    cluster_size: int
    signature_offsets: tuple[int, ...]
    eligible_ranges: tuple[tuple[int, int], ...]
    limits: PNGIDATPayloadSearchLimits
    hypotheses: tuple[Hypothesis, ...]
    cuts_considered: int
    continuation_offsets_considered: int
    combinations: int
    candidate_evaluations: int
    constraint_rejections: int
    structural_rejections: int
    pending_combinations: int | None
    bytes_read: int
    unique_bytes_read: int
    read_operations: int
    elapsed_seconds: float
    retained_bytes_estimate: int
    stop_reason: str
    classification: str


class _BudgetStop(Exception):
    def __init__(self, reason):
        self.reason = reason


class _CandidateRejected(Exception):
    """A proposed physical mapping violates this candidate's range constraints."""


class _VirtualSplitSource:
    """Present [signature, cut) followed by [continuation, eligible-end)."""

    def __init__(self, owner, signature, cut, continuation, prefix_range,
                 continuation_range, *, logical_limit, started):
        self.owner = owner
        self.signature = signature
        self.cut = cut
        self.continuation = continuation
        self.prefix_range = prefix_range
        self.continuation_range = continuation_range
        self.prefix_length = cut - signature
        self.logical_limit = logical_limit
        self.started = started

    def read_at(self, offset, size):
        owner = self.owner
        if not owner._identity_matches():
            raise _BudgetStop("source_identity_changed")
        if owner.clock() - self.started >= owner.limits.seconds:
            raise _BudgetStop("time_limit")
        if offset < 0 or size < 0 or offset + size > self.logical_limit:
            raise _CandidateRejected("virtual PNG read outside candidate bounds")
        if owner.bytes_read + size > owner.limits.bytes_read:
            raise _BudgetStop("byte_limit")
        if owner.read_operations + 1 > owner.limits.read_operations:
            raise _BudgetStop("read_operation_limit")
        chunks = []
        cursor, remaining = offset, size
        while remaining:
            if owner.read_operations + 1 > owner.limits.read_operations:
                raise _BudgetStop("read_operation_limit")
            if owner.clock() - self.started >= owner.limits.seconds:
                raise _BudgetStop("time_limit")
            if cursor < self.prefix_length:
                amount = min(remaining, self.prefix_length - cursor)
                physical = self.signature + cursor
                low, high = self.prefix_range
                if physical < low or physical + amount > high:
                    raise _CandidateRejected("PNG prefix escaped its eligible source range")
            else:
                tail_offset = cursor - self.prefix_length
                amount = remaining
                physical = self.continuation + tail_offset
                low, high = self.continuation_range
                if physical < low or physical + amount > high:
                    raise _CandidateRejected("PNG continuation escaped its eligible source range")
                # A physically earlier continuation is allowed, but it may not
                # alias bytes from the surviving prefix extent.
                if physical < self.cut and self.signature < physical + amount:
                    raise _CandidateRejected("PNG fragments overlap physically")
            if not owner._identity_matches():
                raise _BudgetStop("source_identity_changed")
            if owner.cancelled():
                raise _BudgetStop("cancelled")
            owner.bytes_read += amount
            owner.read_operations += 1
            owner.read_log.append((physical, amount))
            data = bytes(owner.source.read_at(physical, amount))
            if len(data) != amount:
                raise OSError("short synthetic PNG source read")
            chunks.append(data)
            cursor += amount
            remaining -= amount
        return b"".join(chunks)


class PNGIDATPayloadFragmentReconstructor:
    """Internally search for a single cluster-aligned cut inside one PNG IDAT."""

    def __init__(self, source, *, source_identity, volume_start, volume_end,
                 cluster_size, identity_validator, limits=PNGIDATPayloadSearchLimits(),
                 monotonic=time.monotonic, cancelled=lambda: False):
        if (volume_start < 0 or volume_end <= volume_start or cluster_size <= 0):
            raise ValueError("invalid volume geometry")
        if not source_identity or not callable(identity_validator):
            raise ValueError("source identity and validator are required")
        self.source = source
        self.source_identity = str(source_identity)
        self.identity_validator = identity_validator
        self.volume_start = int(volume_start)
        self.volume_end = int(volume_end)
        self.cluster_size = int(cluster_size)
        self.limits = limits
        self.clock = monotonic
        self.cancelled = cancelled
        self.bytes_read = 0
        self.read_operations = 0
        self.read_log = []

    def search(self, signature_offsets, eligible_ranges):
        self.bytes_read = 0
        self.read_operations = 0
        self.read_log = []
        started = self.clock()
        stop_reason = "search_exhausted"
        signatures = ()
        ranges = ()
        try:
            if not self._identity_matches():
                raise _BudgetStop("source_identity_changed")
            ranges = self._ranges(eligible_ranges)
            signature_values = []
            for value in signature_offsets:
                signature_values.append(int(value))
                if len(signature_values) > self.limits.max_signatures:
                    raise _BudgetStop("signature_limit")
            signatures = tuple(sorted(set(signature_values)))
            if any(value < self.volume_start or value >= self.volume_end for value in signatures):
                raise ValueError("PNG signature is outside the volume")
        except _BudgetStop as stop:
            stop_reason = stop.reason
        search_id = hashlib.sha256(json.dumps(
            [self.source_identity, self.volume_start, self.volume_end,
             self.cluster_size, signatures, ranges, asdict(self.limits)],
            separators=(",", ":"),
        ).encode("utf-8")).hexdigest()
        cuts = ()
        continuations = ()
        if stop_reason == "search_exhausted":
            try:
                cuts = self._cuts(signatures, ranges, started)
                continuations = self._continuations(ranges, started)
            except _BudgetStop as stop:
                stop_reason = stop.reason
        # Deduplicate hypotheses by bytes while retaining the first discovered
        # provenance. Search order never consults fixture oracle data.
        hypotheses = {}
        combinations = 0
        candidate_evaluations = 0
        constraint_rejections = 0
        structural_rejections = 0
        retained_peak = 0
        try:
            if stop_reason != "search_exhausted":
                raise _BudgetStop(stop_reason)
            for signature, cut in cuts:
                prefix_range = next(
                    (item for item in ranges
                     if item[0] <= signature and cut <= item[1]), None,
                )
                if prefix_range is None:
                    constraint_rejections += len(continuations)
                    continue
                for continuation in continuations:
                    if self.cancelled():
                        raise _BudgetStop("cancelled")
                    if combinations >= self.limits.combinations:
                        raise _BudgetStop("combination_limit")
                    combinations += 1
                    continuation_range = next(
                        (item for item in ranges if item[0] <= continuation < item[1]),
                        None,
                    )
                    if continuation_range is None:
                        constraint_rejections += 1
                        continue
                    if continuation == cut:
                        # This is an ordinary contiguous stream and belongs to
                        # RawContentCarver, not the fragment hypothesis set.
                        constraint_rejections += 1
                        continue
                    if continuation < cut and signature < continuation_range[1]:
                        # Exclude any candidate interval that could overlap the
                        # known prefix; the virtual reader also checks reads.
                        if continuation >= signature:
                            constraint_rejections += 1
                            continue
                    tail_capacity = continuation_range[1] - continuation
                    logical_limit = min(
                        self.limits.candidate_bytes,
                        cut - signature + tail_capacity,
                    )
                    if logical_limit <= cut - signature:
                        continue
                    reader = _VirtualSplitSource(
                        self, signature, cut, continuation, prefix_range,
                        continuation_range, logical_limit=logical_limit,
                        started=started,
                    )
                    validator = PNGStreamValidator(
                        reader.read_at,
                        max_file_bytes=self.limits.candidate_bytes,
                        max_decoded_png_bytes=self.limits.decoded_bytes,
                    )
                    retained_now = sum(len(item) for item in hypotheses)
                    transient_estimate = min(logical_limit, self.limits.candidate_bytes) * 2
                    if retained_now + transient_estimate > self.limits.retained_bytes:
                        raise _BudgetStop("memory_limit")
                    retained_peak = max(retained_peak, retained_now + transient_estimate)
                    try:
                        candidate_evaluations += 1
                        validation = validator.read_candidate(
                            0, logical_limit, self.limits.candidate_bytes,
                        )
                        data, reason = validation.data, validation.stop_reason
                        if self.clock() - started >= self.limits.seconds:
                            raise _BudgetStop("time_limit")
                    except _BudgetStop:
                        raise
                    except _CandidateRejected:
                        constraint_rejections += 1
                        continue
                    except OSError as exc:
                        raise _BudgetStop("read_error") from exc
                    retained_peak = max(retained_peak, retained_now + transient_estimate)
                    if retained_now + transient_estimate > self.limits.retained_bytes:
                        raise _BudgetStop("memory_limit")
                    if data is None:
                        structural_rejections += 1
                        if reason in {"candidate_budget", "file_size", "decoded_data"}:
                            # This pair was evaluated but its candidate could
                            # not be completed within the declared file bounds.
                            pass
                        continue
                    if not self._identity_matches():
                        raise _BudgetStop("source_identity_changed")
                    consumed_tail = len(data) - (cut - signature)
                    tail_end = continuation + consumed_tail
                    spans = ((signature, cut), (continuation, tail_end))
                    if any(start < self.volume_start or end > self.volume_end or end <= start
                           for start, end in spans):
                        continue
                    if (spans[0][0] < spans[1][1] and spans[1][0] < spans[0][1]):
                        continue
                    hypothesis = Hypothesis(
                        signature_offset=signature,
                        cut_offset=cut, continuation_offset=continuation,
                        source_ranges=spans, candidate_size_bytes=len(data),
                        source_identity=self.source_identity,
                        candidate_sha256=hashlib.sha256(data).hexdigest(),
                        search_id=search_id, search_classification="pending",
                        search_complete=False, search_stop_reason="pending",
                        data=data,
                    )
                    hypotheses.setdefault(bytes(data), hypothesis)
        except _BudgetStop as stop:
            stop_reason = stop.reason
        elapsed = max(0.0, self.clock() - started)
        if stop_reason == "search_exhausted":
            if len(hypotheses) > 1:
                classification = "ambiguous"
            elif hypotheses:
                classification = "unique_structural_hypothesis_in_scope"
            else:
                classification = "rejected"
        elif stop_reason in {
            "read_error", "source_identity_changed", "source_identity_error",
        }:
            classification = "error"
        elif stop_reason == "cancelled":
            classification = "cancelled"
        elif len(hypotheses) > 1:
            classification = "ambiguous_search_incomplete"
        elif hypotheses:
            classification = "inconclusive_search"
        else:
            classification = "resource_limited_search"
        finalized_hypotheses = tuple(replace(
            item,
            search_classification=classification,
            search_complete=stop_reason == "search_exhausted",
            search_stop_reason=stop_reason,
        ) for item in hypotheses.values())
        return SearchResult(
            search_id=search_id,
            source_identity=self.source_identity,
            volume_start=self.volume_start,
            volume_end=self.volume_end,
            cluster_size=self.cluster_size,
            signature_offsets=signatures,
            eligible_ranges=ranges,
            limits=self.limits,
            hypotheses=finalized_hypotheses,
            cuts_considered=len(cuts),
            continuation_offsets_considered=len(continuations),
            combinations=combinations,
            candidate_evaluations=candidate_evaluations,
            constraint_rejections=constraint_rejections,
            structural_rejections=structural_rejections,
            pending_combinations=(None if stop_reason in {
                "eligible_range_limit", "signature_limit", "cut_offset_limit",
                "continuation_offset_limit",
            } else max(0, len(cuts) * len(continuations) - combinations)),
            bytes_read=self.bytes_read,
            unique_bytes_read=_unique_read_bytes(self.read_log),
            read_operations=self.read_operations,
            elapsed_seconds=elapsed,
            retained_bytes_estimate=retained_peak,
            stop_reason=stop_reason,
            classification=classification,
        )

    def _identity_matches(self):
        try:
            return bool(self.identity_validator(self.source_identity))
        except Exception as exc:
            raise _BudgetStop("source_identity_error") from exc

    def _ranges(self, ranges):
        result = []
        raw = []
        for item in ranges:
            if len(item) != 2:
                raise ValueError("eligible ranges must be (start, end) pairs")
            raw.append((int(item[0]), int(item[1])))
            if len(raw) > self.limits.max_eligible_ranges:
                raise _BudgetStop("eligible_range_limit")
        for low, high in sorted(raw):
            if (low < self.volume_start or high > self.volume_end or high <= low
                    or (result and low < result[-1][1])):
                raise ValueError("invalid or overlapping eligible ranges")
            result.append((low, high))
        return tuple(result)

    def _check_search(self, started):
        if self.cancelled():
            raise _BudgetStop("cancelled")
        if self.clock() - started >= self.limits.seconds:
            raise _BudgetStop("time_limit")

    def _cuts(self, signatures, ranges, started):
        result = []
        for signature in signatures:
            self._check_search(started)
            containing = next((item for item in ranges
                               if item[0] <= signature < item[1]), None)
            if containing is None:
                continue
            first = self._align_up(signature + 1, self.volume_start)
            final = min(containing[1], signature + self.limits.max_cut_distance)
            for cut in range(first, final + 1, self.cluster_size):
                self._check_search(started)
                if cut > signature:
                    result.append((signature, cut))
                    if len(result) > self.limits.max_cut_offsets:
                        raise _BudgetStop("cut_offset_limit")
        return tuple(result)

    def _continuations(self, ranges, started):
        result = set()
        for low, high in ranges:
            self._check_search(started)
            for offset in range(self._align_up(low, self.volume_start), high,
                                self.cluster_size):
                self._check_search(started)
                result.add(offset)
                if len(result) > self.limits.max_continuation_offsets:
                    raise _BudgetStop("continuation_offset_limit")
        return tuple(sorted(result))

    def _align_up(self, value, origin):
        return origin + ((value - origin + self.cluster_size - 1) // self.cluster_size) * self.cluster_size
