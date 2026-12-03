"""Bounded, test-only discovery of a split inside one PNG IDAT payload.

This experiment deliberately does not publish candidates to production. The
fixture oracle (original bytes, SHA-256, actual cut and continuation location)
is kept outside the search object and is consulted only after each search.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import os
import random
import struct
import sys
import time
import unittest
import zlib

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
sys.path.insert(0, os.path.dirname(__file__))

from infrastructure.carving.content_carver import RawContentCarver
from infrastructure.carving.png_idat_fragment_reconstructor import PNGIDATFragmentReconstructor
from test_png_idat_fragment_reconstructor import MemoryDisk, _unique_read_bytes
from test_png_progressive_reconstruction_experiment import _parts_png


PNG = b"\x89PNG\r\n\x1a\n"
CLUSTER = 4096


@dataclass(frozen=True)
class Limits:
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
    data: bytes
    signature_offset: int
    cut_offset: int
    continuation_offset: int
    source_ranges: tuple[tuple[int, int], tuple[int, int]]
    validation: str = "existing_raw_content_carver_png_validator"


@dataclass(frozen=True)
class SearchResult:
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
        if owner.source.identity != owner.source_identity:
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
            if owner.source.identity != owner.source_identity:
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


class PNGIDATPayloadFragmentExperiment:
    """Enumerate bounded cluster cuts and tails, then reuse the PNG validator."""

    def __init__(self, source, *, source_identity, volume_start, volume_end,
                 cluster_size, limits=Limits(), monotonic=time.monotonic,
                 cancelled=lambda: False):
        if (volume_start < 0 or volume_end <= volume_start or cluster_size <= 0):
            raise ValueError("invalid synthetic volume geometry")
        self.source = source
        self.source_identity = source_identity
        self.volume_start = volume_start
        self.volume_end = volume_end
        self.cluster_size = cluster_size
        self.limits = limits
        self.clock = monotonic
        self.cancelled = cancelled
        self.bytes_read = 0
        self.read_operations = 0
        self.read_log = []

    def search(self, signature_offsets, eligible_ranges):
        started = self.clock()
        stop_reason = "search_exhausted"
        try:
            ranges = self._ranges(eligible_ranges)
        except _BudgetStop as stop:
            ranges = ()
            stop_reason = stop.reason
        signature_values = []
        try:
            for value in signature_offsets:
                signature_values.append(int(value))
                if len(signature_values) > self.limits.max_signatures:
                    raise _BudgetStop("signature_limit")
        except _BudgetStop as stop:
            stop_reason = stop.reason
        signatures = tuple(sorted(set(signature_values)))
        if any(value < self.volume_start or value >= self.volume_end for value in signatures):
            raise ValueError("signature outside synthetic volume")
        cuts = ()
        continuations = ()
        if stop_reason == "search_exhausted":
            try:
                cuts = self._cuts(signatures, ranges)
                continuations = self._continuations(ranges)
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
                    carver = RawContentCarver(
                        reader,
                        max_file_bytes=self.limits.candidate_bytes,
                        max_decoded_png_bytes=self.limits.decoded_bytes,
                    )
                    retained_now = sum(len(item.data) for item in hypotheses.values())
                    transient_estimate = min(logical_limit, self.limits.candidate_bytes) * 2
                    if retained_now + transient_estimate > self.limits.retained_bytes:
                        raise _BudgetStop("memory_limit")
                    retained_peak = max(retained_peak, retained_now + transient_estimate)
                    try:
                        candidate_evaluations += 1
                        data, _, reason = carver._read_png(
                            0, logical_limit, self.limits.candidate_bytes,
                        )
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
                    if self.source.identity != self.source_identity:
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
                        bytes(data), signature, cut, continuation, spans,
                    )
                    hypotheses.setdefault(hypothesis.data, hypothesis)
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
        elif stop_reason in {"read_error", "source_identity_changed"}:
            classification = "error"
        elif len(hypotheses) > 1:
            classification = "ambiguous_search_incomplete"
        elif hypotheses:
            classification = "inconclusive_search"
        else:
            classification = "resource_limited_search"
        return SearchResult(
            tuple(hypotheses.values()), len(cuts), len(continuations),
            combinations, candidate_evaluations, constraint_rejections,
            structural_rejections,
            (None if stop_reason in {
                "eligible_range_limit", "signature_limit", "cut_offset_limit",
                "continuation_offset_limit",
            } else max(0, len(cuts) * len(continuations) - combinations)),
            self.bytes_read, _unique_read_bytes(self.read_log),
            self.read_operations, elapsed, retained_peak, stop_reason,
            classification,
        )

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

    def _cuts(self, signatures, ranges):
        result = []
        for signature in signatures:
            containing = next((item for item in ranges
                               if item[0] <= signature < item[1]), None)
            if containing is None:
                continue
            first = self._align_up(signature + 1, self.volume_start)
            final = min(containing[1], signature + self.limits.max_cut_distance)
            for cut in range(first, final + 1, self.cluster_size):
                if cut > signature:
                    result.append((signature, cut))
                    if len(result) > self.limits.max_cut_offsets:
                        raise _BudgetStop("cut_offset_limit")
        return tuple(result)

    def _continuations(self, ranges):
        result = set()
        for low, high in ranges:
            for offset in range(self._align_up(low, self.volume_start), high,
                                self.cluster_size):
                result.add(offset)
                if len(result) > self.limits.max_continuation_offsets:
                    raise _BudgetStop("continuation_offset_limit")
        return tuple(sorted(result))

    def _align_up(self, value, origin):
        return origin + ((value - origin + self.cluster_size - 1) // self.cluster_size) * self.cluster_size


@dataclass(frozen=True)
class _FixtureOracle:
    source: MemoryDisk
    original: bytes
    expected_sha256: str
    signature_offsets: tuple[int, ...]
    eligible_ranges: tuple[tuple[int, int], ...]
    actual_cut: int
    actual_continuation: int


def _chunk(kind, payload):
    return (struct.pack(">I", len(payload)) + kind + payload
            + struct.pack(">I", zlib.crc32(kind + payload) & 0xFFFFFFFF))


def _idat_png(seed=2301, *, level=0, different_suffix=False):
    rng = random.Random(seed)
    rows = []
    for row in range(32):
        pixels = bytes(rng.randrange(256) for _ in range(32 * 4))
        rows.append(b"\x00" + pixels)
    raw = bytearray(b"".join(rows))
    if different_suffix:
        # Preserve enough raw bytes that the level-0 zlib stream has a common
        # prefix across the fixture cut; vary only later scanline bytes.
        for index in range(len(raw) - 64, len(raw)):
            raw[index] ^= 0x5A
    ihdr = _chunk(b"IHDR", struct.pack(">IIBBBBB", 32, 32, 8, 6, 0, 0, 0))
    compressed = zlib.compress(bytes(raw), level)
    return PNG + ihdr + _chunk(b"IDAT", compressed) + _chunk(b"IEND", b"")


def _fragmented_fixture(*, tail_cluster=12, signature_cluster=0,
                        include_decoys=False, include_interleaved=False,
                        ambiguity=False, damage=None):
    original = _idat_png()
    cut = 4096
    signature = signature_cluster * CLUSTER
    continuation = tail_cluster * CLUSTER
    clusters = 64
    data = bytearray(b"\xA5" * (clusters * CLUSTER))
    data[signature:signature + cut] = original[:cut]
    foreign_gap = b"FOREIGN-FILE-CONTENT-BETWEEN-PNG-EXTENTS"
    data[6 * CLUSTER:6 * CLUSTER + len(foreign_gap)] = foreign_gap
    tail = original[cut:]
    if damage == "overwrite":
        tail = tail[:-5] + bytes((tail[-5] ^ 1,)) + tail[-4:]
    elif damage == "crc":
        corrupted = bytearray(tail)
        # The split tail includes the original IDAT CRC; corrupt its first byte.
        crc_index = (33 + 8 + int.from_bytes(original[33:37], "big") + 4) - cut
        corrupted[crc_index] ^= 1
        tail = bytes(corrupted)
    if damage != "missing":
        data[continuation:continuation + len(tail)] = tail
    eligible = [(signature, signature + 8 * CLUSTER),
                (continuation, continuation + CLUSTER)]
    if include_decoys:
        decoy = _idat_png(seed=993, level=0)
        data[16 * CLUSTER:16 * CLUSTER + len(decoy) - cut] = decoy[cut:]
        eligible.append((16 * CLUSTER, 17 * CLUSTER))
    signatures = [signature]
    if include_interleaved:
        contiguous = _idat_png(seed=781, level=6)
        other_offset = (52 if signature_cluster == 40 else 40) * CLUSTER
        data[other_offset:other_offset + len(contiguous)] = contiguous
        signatures.append(other_offset)
        eligible.append((other_offset, other_offset + 4 * CLUSTER))
    if ambiguity:
        alternative = _idat_png(seed=2301, level=0, different_suffix=True)
        alt_continuation = 24 * CLUSTER
        data[alt_continuation:alt_continuation + len(alternative) - cut] = alternative[cut:]
        eligible.append((alt_continuation, alt_continuation + CLUSTER))
    eligible = tuple(sorted(set(eligible)))
    source = MemoryDisk(data)
    source.identity = "synthetic-source-v1"
    return _FixtureOracle(
        source, original, hashlib.sha256(original).hexdigest(),
        tuple(signatures), eligible, signature + cut, continuation,
    )


class PNGIDATPayloadFragmentExperimentTests(unittest.TestCase):
    def _run(self, fixture, *, limits=Limits(), clock=time.monotonic,
             signature_offsets=None, eligible_ranges=None, cancelled=lambda: False):
        return PNGIDATPayloadFragmentExperiment(
            fixture.source, source_identity="synthetic-source-v1",
            volume_start=0, volume_end=fixture.source.size,
            cluster_size=CLUSTER, limits=limits, monotonic=clock,
            cancelled=cancelled,
        ).search(
            fixture.signature_offsets if signature_offsets is None else signature_offsets,
            fixture.eligible_ranges if eligible_ranges is None else eligible_ranges,
        )

    def _oracle_matches(self, fixture, result):
        # Test-only evaluation, performed after the algorithm has returned.
        return [hashlib.sha256(item.data).hexdigest() == fixture.expected_sha256
                for item in result.hypotheses]

    def test_baselines_miss_split_idat_while_bounded_experiment_recovers_exact_original(self):
        fixture = _fragmented_fixture(tail_cluster=12)
        idat_start = 33
        idat_payload_start = idat_start + 8
        idat_end = idat_start + 12 + int.from_bytes(
            fixture.original[idat_start:idat_start + 4], "big",
        )
        self.assertGreater(fixture.actual_cut, idat_payload_start)
        self.assertLess(fixture.actual_cut, idat_end)
        contiguous = RawContentCarver(fixture.source).scan(fixture.eligible_ranges)
        contiguous_reads = fixture.source.read_bytes
        fixture.source.read_log.clear()
        fixture.source.read_bytes = 0
        previous = PNGIDATFragmentReconstructor(
            fixture.source, volume_start=0, volume_end=fixture.source.size,
            cluster_size=CLUSTER,
        ).reconstruct(fixture.signature_offsets, fixture.eligible_ranges)
        previous_reads = previous.bytes_read
        fixture.source.read_log.clear()
        fixture.source.read_bytes = 0
        result = self._run(fixture)

        self.assertFalse(any(item.extension == ".png" for item in contiguous.files))
        self.assertFalse(previous.candidates)
        self.assertEqual("search_exhausted", previous.stop_reason)
        self.assertEqual("search_exhausted", result.stop_reason)
        self.assertEqual("unique_structural_hypothesis_in_scope", result.classification)
        self.assertEqual([True], self._oracle_matches(fixture, result))
        self.assertEqual(1, len(result.hypotheses))
        # The discovered tuple is later checked against the evaluator's private
        # expected positions to report what was inferred.
        self.assertEqual(fixture.actual_cut, result.hypotheses[0].cut_offset)
        self.assertEqual(fixture.actual_continuation, result.hypotheses[0].continuation_offset)
        self.assertGreater(result.bytes_read, 0)
        self.assertGreater(contiguous_reads, 0)
        self.assertGreaterEqual(previous_reads, 0)
        self.assertLessEqual(result.combinations, 256)
        self.assertLessEqual(result.bytes_read, 32 * 1024 * 1024)
        self.assertLessEqual(result.retained_bytes_estimate, 16 * 1024 * 1024)

    def test_second_fragment_distance_is_discovered_without_oracle_offsets(self):
        fixture = _fragmented_fixture(tail_cluster=24)
        result = self._run(fixture)
        self.assertEqual("search_exhausted", result.stop_reason)
        self.assertEqual([True], self._oracle_matches(fixture, result))
        self.assertEqual(fixture.actual_continuation,
                         result.hypotheses[0].continuation_offset)

    def test_contiguous_and_existing_complete_idat_controls_remain_separate(self):
        original, _, _ = _parts_png(8, 4, 2, level=3, seed=18)
        source = MemoryDisk(original)
        self.assertTrue(any(item.extension == ".png"
                            for item in RawContentCarver(source).scan(((0, len(original)),)).files))

        from test_png_idat_fragment_reconstructor import _fixture as complete_fixture
        complete_original, complete_data = complete_fixture(foreign=True, seed=73)
        complete_source = MemoryDisk(complete_data)
        old = PNGIDATFragmentReconstructor(
            complete_source, volume_start=0, volume_end=complete_source.size,
            cluster_size=CLUSTER,
        ).reconstruct((0,), ((0, complete_source.size),))
        self.assertTrue(any(item.data == complete_original for item in old.candidates))

    def test_second_fragment_can_precede_first_extent_and_interleaved_png_is_not_a_hint(self):
        fixture = _fragmented_fixture(tail_cluster=8, signature_cluster=40,
                                      include_interleaved=True)
        contiguous = RawContentCarver(fixture.source).scan(fixture.eligible_ranges)
        result = self._run(fixture)
        matches = self._oracle_matches(fixture, result)
        self.assertTrue(any(matches))
        self.assertTrue(any(item.offset == 52 * CLUSTER and item.extension == ".png"
                            for item in contiguous.files))
        self.assertEqual("unique_structural_hypothesis_in_scope", result.classification)
        self.assertEqual(1, len(result.hypotheses))
        self.assertEqual(1, sum(matches))
        match = result.hypotheses[matches.index(True)]
        self.assertLess(match.continuation_offset, match.signature_offset)
        self.assertEqual("search_exhausted", result.stop_reason)

    def test_foreign_plausible_tail_missing_overwritten_and_bad_crc_are_not_originals(self):
        cases = [
            (_fragmented_fixture(tail_cluster=12, include_decoys=True), True),
            (_fragmented_fixture(tail_cluster=12, damage="missing"), False),
            (_fragmented_fixture(tail_cluster=12, damage="overwrite"), False),
            (_fragmented_fixture(tail_cluster=12, damage="crc"), False),
        ]
        for fixture, expected_match in cases:
            with self.subTest(ranges=fixture.eligible_ranges):
                result = self._run(fixture)
                matches = self._oracle_matches(fixture, result)
                self.assertEqual(expected_match, any(matches))
                if expected_match:
                    self.assertEqual(1, sum(matches))
                    self.assertEqual(1, len(result.hypotheses),
                                     "plausible foreign continuation was accepted")
                if result.stop_reason == "search_exhausted":
                    if not expected_match:
                        self.assertNotEqual("unique_structural_hypothesis_in_scope",
                                            result.classification)

    def test_two_structurally_valid_continuations_remain_ambiguous(self):
        fixture = _fragmented_fixture(tail_cluster=12, ambiguity=True)
        result = self._run(fixture)
        matches = self._oracle_matches(fixture, result)
        self.assertGreaterEqual(len(result.hypotheses), 2)
        self.assertEqual("ambiguous", result.classification)
        self.assertEqual("search_exhausted", result.stop_reason)
        self.assertEqual(1, sum(matches))

    def test_budget_exhaustion_never_reports_a_unique_hypothesis(self):
        fixture = _fragmented_fixture(tail_cluster=12)
        limits = Limits(combinations=1)
        result = self._run(fixture, limits=limits)
        self.assertEqual("combination_limit", result.stop_reason)
        self.assertNotEqual("unique_structural_hypothesis_in_scope", result.classification)
        self.assertLessEqual(result.combinations, 1)

    def test_independent_resource_limits_have_distinct_stop_reasons(self):
        cases = (
            (Limits(bytes_read=8), "byte_limit"),
            (Limits(read_operations=1), "read_operation_limit"),
            (Limits(seconds=0.5), "time_limit"),
            (Limits(retained_bytes=1), "memory_limit"),
            (Limits(max_continuation_offsets=2), "continuation_offset_limit"),
            (Limits(max_cut_offsets=1), "cut_offset_limit"),
            (Limits(max_signatures=1), "signature_limit"),
            (Limits(max_eligible_ranges=1), "eligible_range_limit"),
        )
        for limits, expected_reason in cases:
            fixture = _fragmented_fixture(tail_cluster=12)
            with self.subTest(reason=expected_reason):
                signatures = fixture.signature_offsets
                ranges = fixture.eligible_ranges
                if expected_reason == "signature_limit":
                    signatures = (0, CLUSTER)
                elif expected_reason == "eligible_range_limit":
                    ranges = ((0, 8 * CLUSTER), (12 * CLUSTER, 13 * CLUSTER))
                clock = time.monotonic
                if expected_reason == "time_limit":
                    class AdvancingClock:
                        def __init__(self):
                            self.value = 0.0

                        def __call__(self):
                            self.value += 0.25
                            return self.value

                    clock = AdvancingClock()
                result = self._run(
                    fixture, limits=limits, signature_offsets=signatures,
                    eligible_ranges=ranges, clock=clock,
                )
                self.assertEqual(expected_reason, result.stop_reason)
                self.assertNotEqual("unique_structural_hypothesis_in_scope",
                                    result.classification)

    def test_candidate_ranges_and_source_identity_are_enforced(self):
        fixture = _fragmented_fixture(tail_cluster=12)
        source = fixture.source
        source.identity = "changed-source"
        result = self._run(fixture)
        self.assertEqual("source_identity_changed", result.stop_reason)
        self.assertNotEqual("unique_structural_hypothesis_in_scope", result.classification)
        with self.assertRaises(ValueError):
            PNGIDATPayloadFragmentExperiment(
                MemoryDisk(b"0" * (8 * CLUSTER)),
                source_identity="synthetic-source-v1", volume_start=0,
                volume_end=8 * CLUSTER, cluster_size=CLUSTER,
            ).search((0,), ((0, 5 * CLUSTER), (4 * CLUSTER, 8 * CLUSTER)))

    def test_cancellation_is_reported_without_claiming_search_completion(self):
        fixture = _fragmented_fixture(tail_cluster=12)
        result = self._run(fixture, cancelled=lambda: True)
        self.assertEqual("cancelled", result.stop_reason)
        self.assertNotEqual("unique_structural_hypothesis_in_scope", result.classification)

    def test_source_read_error_is_distinct_from_resource_limit(self):
        fixture = _fragmented_fixture(tail_cluster=12)
        original_read = fixture.source.read_at

        def fail_prefix(offset, size):
            if (offset, size) == (0, 8):
                raise OSError("synthetic read failure")
            return original_read(offset, size)

        fixture.source.read_at = fail_prefix
        result = self._run(fixture)
        self.assertEqual("read_error", result.stop_reason)
        self.assertEqual("error", result.classification)
        self.assertEqual(8, result.bytes_read)
        self.assertEqual(1, result.read_operations)


if __name__ == "__main__":
    unittest.main()
