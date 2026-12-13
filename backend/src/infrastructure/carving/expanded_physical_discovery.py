"""Opt-in internal prototype for scanning uncertain NTFS physical ranges.

Results are evidence only: this module does not publish candidates to the
recovery catalog or claim historical file attribution.
"""

from dataclasses import dataclass
import hashlib
import math
import time
from collections.abc import Callable, Iterable

from infrastructure.carving.content_carver import RawContentCarver
from infrastructure.filesystems.ntfs.allocation.cluster_allocation import (
    FreeClusterRangeCollector,
)


@dataclass(frozen=True)
class ExpandedDiscoveryLimits:
    """Small, explicit ceilings for one internal expanded-discovery run."""

    range_bytes_per_tier: int = 8 * 1024 * 1024
    range_count_per_tier: int = 512
    scan_bytes_per_tier: int = 8 * 1024 * 1024
    scan_bytes_total: int = 24 * 1024 * 1024
    source_read_bytes_total: int = 32 * 1024 * 1024
    source_read_operations: int = 100_000
    candidate_read_bytes_total: int = 16 * 1024 * 1024
    candidate_read_bytes_per_format: int = 8 * 1024 * 1024
    max_file_bytes: int = 2 * 1024 * 1024
    retained_candidate_bytes: int = 8 * 1024 * 1024
    candidate_count: int = 64
    chunk_bytes: int = 64 * 1024
    time_seconds: float = 2.0


@dataclass(frozen=True)
class ExpandedCandidateEvidence:
    """Compact structural evidence; raw candidate bytes are not retained."""

    offset: int
    extension: str
    size_bytes: int
    sha256: str
    allocation_statuses: tuple[str, ...]
    structural_status: str = "format_structure_valid"
    historical_attribution: str = "unverified"


@dataclass(frozen=True)
class ExpandedDiscoveryResult:
    status: str
    stop_reason: str
    source_identity: str
    volume_start: int
    volume_end: int
    bitmap_status: str
    tiers: dict[str, dict[str, int | str | bool]]
    candidates: tuple[ExpandedCandidateEvidence, ...]
    source_read_bytes_requested: int
    source_read_bytes_returned: int
    source_read_operations: int
    unique_source_bytes: int
    bytes_scanned: int
    candidate_validation_bytes: int
    peak_candidate_buffer_bytes: int
    pending_range_bytes: int
    elapsed_seconds: float
    scan_elapsed_seconds: float = 0.0


class _DiscoveryStop(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _BoundedReader:
    """Enforce source identity, cancellation and I/O/time budgets per read."""

    def __init__(self, source, source_identity: str,
                 identity_validator: Callable[[str], bool] | None,
                 cancelled: Callable[[], bool] | None, start_time: float,
                 limits: ExpandedDiscoveryLimits, clock: Callable[[], float]):
        self.source = source
        self.source_identity = source_identity
        self.identity_validator = identity_validator
        self.cancelled = cancelled
        self.start_time = start_time
        self.limits = limits
        self.clock = clock
        self.size = int(source.size)
        self.bytes_per_sector = int(getattr(source, "bytes_per_sector", 512) or 512)
        self.requested_bytes = 0
        self.returned_bytes = 0
        self.read_operations = 0
        self.intervals = []

    def read_at(self, offset: int, size: int) -> bytes:
        self._check()
        offset, size = int(offset), int(size)
        if offset < 0 or size < 0 or offset + size > self.size:
            raise OSError("Expanded discovery read escaped the source boundary")
        if self.read_operations >= self.limits.source_read_operations:
            raise _DiscoveryStop("read_operation_budget")
        if self.requested_bytes + size > self.limits.source_read_bytes_total:
            raise _DiscoveryStop("source_read_budget")
        self.read_operations += 1
        self.requested_bytes += size
        try:
            data = bytes(self.source.read_at(offset, size))
        except Exception as exc:
            raise _DiscoveryStop("read_error") from exc
        self.returned_bytes += len(data)
        if data:
            self._record_interval(offset, offset + len(data))
        self._check(check_time=False)
        if len(data) != size:
            raise _DiscoveryStop("read_error")
        return data

    def _check(self, *, check_time=True):
        if self.cancelled is not None and self.cancelled():
            raise _DiscoveryStop("cancelled")
        if self.identity_validator is not None and not self._identity_matches():
            raise _DiscoveryStop("source_identity_changed")
        if check_time and self.clock() - self.start_time >= self.limits.time_seconds:
            raise _DiscoveryStop("time_budget")

    def _identity_matches(self) -> bool:
        try:
            return bool(self.identity_validator(self.source_identity))
        except Exception as exc:
            raise _DiscoveryStop("source_identity_error") from exc

    def _record_interval(self, start: int, end: int) -> None:
        merged = []
        for left, right in sorted((*self.intervals, (start, end))):
            if merged and left <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], right))
            else:
                merged.append((left, right))
        self.intervals = merged

    @property
    def unique_bytes(self):
        return sum(end - start for start, end in self.intervals)


class ExpandedPhysicalDiscovery:
    """Bounded, opt-in physical discovery prototype for a verified volume."""

    ALLOCATION_STATUSES = (
        "trusted_free",
        "bitmap_unobserved",
        "possibly_reused",
        "unknown_allocation",
        "currently_allocated",
    )

    def __init__(self, source, *, source_identity: str, volume_start: int,
                 volume_end: int, cluster_size: int,
                 limits: ExpandedDiscoveryLimits | None = None,
                 clock: Callable[[], float] | None = None):
        self.source = source
        self.source_identity = str(source_identity or "")
        self.volume_start = int(volume_start)
        self.volume_end = int(volume_end)
        self.cluster_size = int(cluster_size)
        self.limits = limits or ExpandedDiscoveryLimits()
        self.clock = clock or time.monotonic
        self._validate_configuration()

    def discover(self, *, enabled: bool = False, bitmap_bytes: bytes | None = None,
                 bitmap_valid: bool = False,
                 orphan_ranges: dict[str, Iterable[tuple[int, int]]] | None = None,
                 cancelled: Callable[[], bool] | None = None,
                 identity_validator: Callable[[str], bool] | None = None
                 ) -> ExpandedDiscoveryResult:
        """Discover bounded structural candidates without catalog publication."""
        if not enabled:
            return self._empty_result("disabled", "disabled", "unavailable")

        started = self.clock()
        if identity_validator is None:
            return self._empty_result(
                "stopped", "source_identity_unverified", self._bitmap_status(bitmap_valid),
                pending_bytes=self.volume_end - self.volume_start,
            )
        try:
            identity_matches = bool(identity_validator(self.source_identity))
        except Exception:
            return self._empty_result(
                "stopped", "source_identity_error", self._bitmap_status(bitmap_valid),
                pending_bytes=self.volume_end - self.volume_start,
            )
        if not identity_matches:
            return self._empty_result(
                "stopped", "source_identity_changed", self._bitmap_status(bitmap_valid),
                pending_bytes=self.volume_end - self.volume_start,
            )

        plan, bitmap_status = self._plan_ranges(
            bitmap_bytes, bool(bitmap_valid), orphan_ranges or {},
        )
        scan_started = self.clock()
        reader = _BoundedReader(
            self.source, self.source_identity, identity_validator, cancelled,
            scan_started, self.limits, self.clock,
        )
        tiers = {}
        candidates = {}
        bytes_scanned = 0
        candidate_validation_bytes = 0
        retained_candidate_bytes = 0
        peak_candidate_buffer_bytes = 0
        stop_reason = "scope_complete"

        for allocation_status in self.ALLOCATION_STATUSES:
            item = plan[allocation_status]
            ranges = item["ranges"]
            eligible_bytes = sum(end - start for start, end in ranges)
            tier = {
                "eligibleBytes": eligible_bytes,
                "rangeCount": len(ranges),
                "rangeTruncated": item["truncated"],
                "scannedBytes": 0,
                "candidateValidationBytes": 0,
                "candidateCount": 0,
                "pendingBytes": eligible_bytes + item["pendingBytes"],
                "stopReason": "not_started" if ranges else "no_eligible_ranges",
            }
            tiers[allocation_status] = tier
            if not ranges:
                continue
            if len(candidates) >= self.limits.candidate_count:
                tier["stopReason"] = "candidate_budget"
                stop_reason = "candidate_budget"
                continue
            scan_remaining = self.limits.scan_bytes_total - bytes_scanned
            candidate_remaining = (
                self.limits.candidate_read_bytes_total - candidate_validation_bytes
            )
            retained_remaining = (
                self.limits.retained_candidate_bytes - retained_candidate_bytes
            )
            if scan_remaining <= 0:
                tier["stopReason"] = "scan_budget"
                stop_reason = "scan_budget"
                continue
            if candidate_remaining <= 0 or retained_remaining <= 0:
                tier["stopReason"] = "candidate_budget"
                stop_reason = "candidate_budget"
                continue

            carver = RawContentCarver(
                reader,
                chunk_size=self.limits.chunk_bytes,
                max_scan_bytes=min(self.limits.scan_bytes_per_tier, scan_remaining),
                max_candidate_read_bytes=candidate_remaining,
                max_candidate_read_bytes_per_format=min(
                    self.limits.candidate_read_bytes_per_format, candidate_remaining,
                ),
                max_file_bytes=self.limits.max_file_bytes,
                max_total_file_bytes=retained_remaining,
                max_files=min(
                    self.limits.candidate_count - len(candidates),
                    self.limits.candidate_count,
                ),
            )
            scan_progress = [0]

            def track_scan_progress(completed, _total):
                scan_progress[0] = max(scan_progress[0], int(completed))

            try:
                result = carver.scan(ranges, progress_callback=track_scan_progress)
            except _DiscoveryStop as exc:
                tier["scannedBytes"] = scan_progress[0]
                bytes_scanned += scan_progress[0]
                tier["pendingBytes"] = (
                    item["pendingBytes"]
                    + max(0, eligible_bytes - scan_progress[0])
                )
                tier["stopReason"] = exc.reason
                stop_reason = exc.reason
                if exc.reason == "source_identity_changed":
                    candidates.clear()
                    for status, entry in tiers.items():
                        entry["pendingBytes"] = (
                            entry["eligibleBytes"] + plan[status]["pendingBytes"]
                        )
                break
            except OSError:
                tier["scannedBytes"] = scan_progress[0]
                bytes_scanned += scan_progress[0]
                tier["pendingBytes"] = (
                    item["pendingBytes"]
                    + max(0, eligible_bytes - scan_progress[0])
                )
                tier["stopReason"] = "read_error"
                stop_reason = "read_error"
                break

            tier["scannedBytes"] = result.bytes_scanned
            tier["candidateValidationBytes"] = result.candidate_bytes_read
            tier["candidateCount"] = sum(
                stat.candidates_examined for stat in result.format_stats
            )
            format_budget_reached = any(
                stat.candidate_limit_reached
                or stat.file_size_limit_reached
                or stat.decoded_data_limit_reached
                for stat in result.format_stats
            )
            bytes_scanned += result.bytes_scanned
            candidate_validation_bytes += result.candidate_bytes_read
            retained_candidate_bytes += sum(
                len(candidate.data or b"") for candidate in result.files
            )
            pending_for_tier = max(0, eligible_bytes - result.bytes_scanned)
            peak_candidate_buffer_bytes = max(
                peak_candidate_buffer_bytes,
                sum(len(candidate.data or b"") for candidate in result.files),
            )
            if self.clock() - scan_started >= self.limits.time_seconds:
                tier["stopReason"] = "time_budget"
                tier["pendingBytes"] = item["pendingBytes"] + pending_for_tier
                stop_reason = "time_budget"
            elif result.scan_limit_reached:
                tier["stopReason"] = "scan_budget"
                tier["pendingBytes"] = item["pendingBytes"] + pending_for_tier
                stop_reason = "scan_budget"
            elif format_budget_reached or result.candidate_limit_reached \
                    or result.file_count_limit_reached \
                    or result.retained_bytes_limit_reached:
                tier["stopReason"] = "candidate_budget"
                tier["pendingBytes"] = item["pendingBytes"] + pending_for_tier
                stop_reason = "candidate_budget"
            else:
                tier["stopReason"] = "scope_complete"
                tier["pendingBytes"] = item["pendingBytes"]

            for candidate in result.files:
                digest = candidate.content_digest.hex()
                key = (int(candidate.offset), digest)
                existing = candidates.get(key)
                if existing is None:
                    candidates[key] = {
                        "offset": int(candidate.offset),
                        "extension": candidate.extension,
                        "size_bytes": candidate.size_bytes,
                        "sha256": digest,
                        "allocation_statuses": {allocation_status},
                    }
                else:
                    existing["allocation_statuses"].add(allocation_status)
            if item["pendingBytes"] and stop_reason == "scope_complete":
                tier["stopReason"] = "range_budget"
                stop_reason = "range_budget"
            if stop_reason != "scope_complete":
                break

        if stop_reason == "source_identity_changed":
            candidate_results = ()
        else:
            candidate_results = tuple(
                ExpandedCandidateEvidence(
                    offset=item["offset"],
                    extension=item["extension"],
                    size_bytes=item["size_bytes"],
                    sha256=item["sha256"],
                    allocation_statuses=tuple(sorted(item["allocation_statuses"])),
                )
                for item in sorted(candidates.values(), key=lambda value: value["offset"])
            )
        for allocation_status in self.ALLOCATION_STATUSES:
            if allocation_status not in tiers:
                item = plan[allocation_status]
                eligible_bytes = sum(end - start for start, end in item["ranges"])
                tiers[allocation_status] = {
                    "eligibleBytes": eligible_bytes,
                    "rangeCount": len(item["ranges"]),
                    "rangeTruncated": item["truncated"],
                    "scannedBytes": 0,
                    "candidateValidationBytes": 0,
                    "candidateCount": 0,
                    "pendingBytes": eligible_bytes + item["pendingBytes"],
                    "stopReason": "not_started" if item["ranges"] else "no_eligible_ranges",
                }
        pending_range_bytes = sum(item["pendingBytes"] for item in tiers.values())
        if pending_range_bytes and stop_reason == "scope_complete":
            stop_reason = "range_budget"
        status = "complete" if stop_reason == "scope_complete" else "stopped"
        return ExpandedDiscoveryResult(
            status=status,
            stop_reason=stop_reason,
            source_identity=self.source_identity,
            volume_start=self.volume_start,
            volume_end=self.volume_end,
            bitmap_status=bitmap_status,
            tiers=tiers,
            candidates=candidate_results,
            source_read_bytes_requested=reader.requested_bytes,
            source_read_bytes_returned=reader.returned_bytes,
            source_read_operations=reader.read_operations,
            unique_source_bytes=reader.unique_bytes,
            bytes_scanned=bytes_scanned,
            candidate_validation_bytes=candidate_validation_bytes,
            peak_candidate_buffer_bytes=peak_candidate_buffer_bytes,
            pending_range_bytes=pending_range_bytes,
            elapsed_seconds=max(0.0, self.clock() - started),
            scan_elapsed_seconds=max(0.0, self.clock() - scan_started),
        )

    def _plan_ranges(self, bitmap_bytes: bytes | None, bitmap_valid: bool,
                     orphan_ranges: dict[str, Iterable[tuple[int, int]]]
                     ) -> tuple[dict, str]:
        volume_bytes = self.volume_end - self.volume_start
        cluster_count = volume_bytes // self.cluster_size
        plan = {status: {"ranges": (), "truncated": False, "pendingBytes": 0}
                for status in self.ALLOCATION_STATUSES}
        bitmap_status = self._bitmap_status(bitmap_valid)

        if bitmap_valid:
            expected = (cluster_count + 7) // 8
            if bitmap_bytes is None or len(bitmap_bytes) != expected:
                raise ValueError("A valid bitmap must include its exact in-volume byte length")
            collector = FreeClusterRangeCollector(
                self.volume_start,
                self.cluster_size,
                cluster_count,
                max_bytes=self.limits.range_bytes_per_tier,
                max_ranges=self.limits.range_count_per_tier,
                capture_allocated_ranges=True,
                allocated_max_bytes=self.limits.range_bytes_per_tier,
                allocated_max_ranges=self.limits.range_count_per_tier,
            )
            collector.consume(bitmap_bytes, 0)
            collected = collector.finish()
            full_bytes, final_bits = divmod(cluster_count, 8)
            free_clusters = sum((~value & 0xFF).bit_count()
                                for value in bitmap_bytes[:full_bytes])
            if final_bits:
                final_mask = (1 << final_bits) - 1
                free_clusters += (~bitmap_bytes[full_bytes] & final_mask).bit_count()
            plan["trusted_free"] = {
                "ranges": collected["ranges"],
                "truncated": collected["truncated"],
                "pendingBytes": max(
                    0, free_clusters * self.cluster_size - collected["retainedBytes"],
                ),
            }
            plan["currently_allocated"] = {
                "ranges": collected["allocatedRanges"],
                "truncated": collected["allocatedTruncated"],
                "pendingBytes": collected["allocatedPendingBytes"],
            }
        else:
            plan["unknown_allocation"] = self._bounded_ranges((
                (self.volume_start, self.volume_end),
            ), self.limits.range_bytes_per_tier,
                self.limits.range_count_per_tier)

        orphan_keys = {
            "bitmapUnobserved": "bitmap_unobserved",
            "possiblyReused": "possibly_reused",
        }
        for key, allocation_status in orphan_keys.items():
            ranges = orphan_ranges.get(key, ()) if isinstance(orphan_ranges, dict) else ()
            plan[allocation_status] = self._bounded_ranges(
                tuple(ranges), self.limits.range_bytes_per_tier,
                self.limits.range_count_per_tier,
            )
        return plan, bitmap_status

    def _bounded_ranges(self, ranges: Iterable[tuple[int, int]], byte_budget: int,
                        range_budget: int) -> dict:
        clipped = []
        for raw_start, raw_end in ranges:
            start, end = int(raw_start), int(raw_end)
            if (start < self.volume_start or end > self.volume_end or end <= start
                    or (start - self.volume_start) % self.cluster_size
                    or (end - self.volume_start) % self.cluster_size):
                raise ValueError("Expanded discovery range is invalid or outside its volume")
            clipped.append((start, end))
        merged = []
        for start, end in sorted(clipped):
            if merged and start <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        result = []
        retained = 0
        truncated = False
        for start, end in merged:
            if retained >= byte_budget or len(result) >= range_budget:
                truncated = True
                break
            available = byte_budget - retained
            length = min(end - start, available)
            length -= length % self.cluster_size
            if length <= 0:
                truncated = True
                break
            result.append((start, start + length))
            retained += length
            if length < end - start:
                truncated = True
                break
        eligible = sum(end - start for start, end in merged)
        return {
            "ranges": tuple(result),
            "truncated": truncated,
            "pendingBytes": max(0, eligible - retained),
        }

    def _validate_configuration(self) -> None:
        if (not self.source_identity or self.volume_start < 0
                or self.volume_end <= self.volume_start
                or self.volume_end > int(self.source.size)
                or self.cluster_size <= 0
                or (self.volume_end - self.volume_start) % self.cluster_size):
            raise ValueError("Expanded discovery requires a verified, in-source volume boundary")
        ceilings = {
            "range_bytes_per_tier": 32 * 1024 * 1024,
            "range_count_per_tier": 4096,
            "scan_bytes_per_tier": 32 * 1024 * 1024,
            "scan_bytes_total": 64 * 1024 * 1024,
            "source_read_bytes_total": 96 * 1024 * 1024,
            "source_read_operations": 100_000,
            "candidate_read_bytes_total": 48 * 1024 * 1024,
            "candidate_read_bytes_per_format": 16 * 1024 * 1024,
            "max_file_bytes": 16 * 1024 * 1024,
            "retained_candidate_bytes": 32 * 1024 * 1024,
            "candidate_count": 64,
            "chunk_bytes": 1024 * 1024,
            "time_seconds": 10.0,
        }
        for name, ceiling in ceilings.items():
            value = getattr(self.limits, name)
            if name == "time_seconds" and not math.isfinite(value):
                raise ValueError(f"Expanded discovery limit {name} must be finite")
            if value <= 0 or value > ceiling:
                raise ValueError(f"Expanded discovery limit {name} is outside its safe ceiling")

    @staticmethod
    def _bitmap_status(bitmap_valid: bool) -> str:
        return "complete_valid" if bitmap_valid else "unavailable_or_invalid"

    def _empty_result(self, status: str, stop_reason: str, bitmap_status: str,
                      *, pending_bytes: int = 0) -> ExpandedDiscoveryResult:
        return ExpandedDiscoveryResult(
            status=status,
            stop_reason=stop_reason,
            source_identity=self.source_identity,
            volume_start=self.volume_start,
            volume_end=self.volume_end,
            bitmap_status=bitmap_status,
            tiers={},
            candidates=(),
            source_read_bytes_requested=0,
            source_read_bytes_returned=0,
            source_read_operations=0,
            unique_source_bytes=0,
            bytes_scanned=0,
            candidate_validation_bytes=0,
            peak_candidate_buffer_bytes=0,
            pending_range_bytes=pending_bytes,
            elapsed_seconds=0.0,
            scan_elapsed_seconds=0.0,
        )
