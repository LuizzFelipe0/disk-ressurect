"""Export bounded NTFS data extents when a complete stream cannot be read."""

from dataclasses import dataclass
import hashlib
import json
import math
import os
import secrets
import time
import zipfile

from infrastructure.filesystems.recovery_output_writer import (
    RecoveryOutputWriter,
    UnsafeRecoveryPath,
)


@dataclass(frozen=True)
class PartialExtentExportLimits:
    max_file_bytes: int = 64 * 1024 * 1024
    max_source_read_bytes: int = 128 * 1024 * 1024
    max_read_operations: int = 2048
    max_extents: int = 256
    max_intervals: int = 512
    max_output_bytes: int = 65 * 1024 * 1024
    max_manifest_bytes: int = 1024 * 1024
    max_metadata_bytes: int = 2 * 1024 * 1024
    max_retained_bytes: int = 4 * 1024 * 1024
    chunk_bytes: int = 64 * 1024
    time_limit_seconds: float = 10.0

    def __post_init__(self):
        integer_limits = (
            self.max_file_bytes, self.max_source_read_bytes,
            self.max_read_operations, self.max_extents, self.max_intervals,
            self.max_output_bytes, self.max_manifest_bytes,
            self.max_metadata_bytes, self.max_retained_bytes, self.chunk_bytes,
        )
        if any(
            not isinstance(value, int) or isinstance(value, bool) or value <= 0
            for value in integer_limits
        ):
            raise ValueError("Partial export limits must be positive")
        if (not math.isfinite(float(self.time_limit_seconds))
                or float(self.time_limit_seconds) <= 0):
            raise ValueError("Partial export time limit must be finite and positive")


@dataclass(frozen=True)
class PartialExtentInterval:
    logical_start: int
    source_offset: int
    length: int
    sha256: str
    archive_path: str
    attribution: str = "uncertain"


@dataclass(frozen=True)
class MissingContentInterval:
    logical_start: int
    source_offset: int
    length: int
    reason: str


@dataclass(frozen=True)
class PartialExtentExportResult:
    status: str
    reason: str
    output_path: str | None
    declared_size_bytes: int
    available_bytes: int
    unavailable_bytes: int
    uncertain_bytes: int
    intervals: tuple[PartialExtentInterval, ...]
    missing_intervals: tuple[MissingContentInterval, ...]
    requested_source_bytes: int
    returned_source_bytes: int
    unique_physical_coverage_bytes: int
    read_operations: int
    retained_metadata_estimate_bytes: int
    retained_buffer_estimate_bytes: int
    output_bytes: int
    elapsed_seconds: float
    stop_reason: str


class _PartialExportStop(Exception):
    def __init__(self, reason, status="resource_limited"):
        super().__init__(reason)
        self.reason = reason
        self.status = status


class NTFSPartialExtentExporter:
    """Write readable NTFS runlist intervals as a separate, provenance-bound bundle.

    This component does not publish candidates to the normal recovery catalog.
    It never fills holes or claims that readable bytes match an unknown original.
    """

    def __init__(
        self,
        reader_factory,
        reference_store,
        source_identity_validator,
        output_safety_guard,
        *,
        output_writer=None,
        limits=None,
        monotonic=time.monotonic,
    ):
        self.reader_factory = reader_factory
        self.reference_store = reference_store
        if not callable(source_identity_validator):
            raise ValueError("A source identity validator is required")
        self.source_identity_validator = source_identity_validator
        self.output_safety_guard = output_safety_guard
        self.output_writer = output_writer or RecoveryOutputWriter()
        self.limits = limits or PartialExtentExportLimits()
        defaults = PartialExtentExportLimits()
        if any(
            getattr(self.limits, field) > getattr(defaults, field)
            for field in (
                "max_file_bytes", "max_source_read_bytes", "max_read_operations",
                "max_extents", "max_intervals", "max_output_bytes",
                "max_manifest_bytes", "max_metadata_bytes", "chunk_bytes",
                "max_retained_bytes", "time_limit_seconds",
            )
        ):
            raise ValueError("Partial export limits may be reduced but not increased")
        self.clock = monotonic

    def export(self, candidate, output_directory, *, cancelled=None):
        started = self.clock()
        metrics = {
            "requested": 0,
            "returned": 0,
            "operations": 0,
            "physical_ranges": [],
            "metadata_estimate": 0,
            "buffer_estimate": 0,
            "output_bytes": 0,
        }
        intervals = []
        missing = []
        temporary_path = None
        created_directories = ()
        published = False
        disk = None

        try:
            source, volume, record, reference = self._resolve(candidate)
            size_bytes = int(record.file_size)
            runs = self._validated_runs(source, volume, record, size_bytes)
            destination, relative_path, created_directories = self._prepare_target(
                source, output_directory,
            )
            disk = self.reader_factory(source)
            self._validate_identity(disk, source)
            output_file, temporary_path, created_directories = self._open_temporary(
                output_directory, relative_path,
            )

            with output_file:
                with zipfile.ZipFile(
                    output_file, mode="w", compression=zipfile.ZIP_STORED,
                    allowZip64=False,
                ) as archive:
                    for logical_start, source_offset, length in runs:
                        cursor = 0
                        while cursor < length:
                            self._check_work(started, cancelled)
                            request_size = min(self.limits.chunk_bytes, length - cursor)
                            current_logical = logical_start + cursor
                            current_source = source_offset + cursor
                            data = self._read(
                                disk, current_source, request_size, started,
                                cancelled, metrics,
                            )
                            if data is None:
                                self._append_missing(
                                    missing, current_logical, current_source,
                                    request_size, "read_error",
                                )
                                cursor += request_size
                                continue
                            if data:
                                if len(intervals) >= self.limits.max_intervals:
                                    raise _PartialExportStop("interval_limit")
                                entry = f"segments/{len(intervals):04d}.bin"
                                with archive.open(entry, "w") as segment:
                                    self.output_writer.write_chunk(segment, data)
                                intervals.append(PartialExtentInterval(
                                    current_logical, current_source, len(data),
                                    hashlib.sha256(data).hexdigest(), entry,
                                ))
                            if len(data) < request_size:
                                self._append_missing(
                                    missing,
                                    current_logical + len(data),
                                    current_source + len(data),
                                    request_size - len(data),
                                    "short_read",
                                )
                            cursor += request_size

                    available_bytes = sum(item.length for item in intervals)
                    unavailable_bytes = sum(item.length for item in missing)
                    if available_bytes + unavailable_bytes != size_bytes:
                        raise ValueError("Partial export intervals do not cover the declared logical size")
                    if not missing:
                        return self._result(
                            "not_partial", "All declared content was readable; use complete extraction",
                            None, size_bytes, intervals, missing, metrics, started,
                            stop_reason="complete_content",
                        )
                    if not intervals:
                        return self._result(
                            "no_available_content", "No source bytes were available to export",
                            None, size_bytes, intervals, missing, metrics, started,
                            stop_reason="no_available_content",
                        )

            self._check_work(started, cancelled)
            self._validate_identity(disk, source)
            for interval in intervals:
                digest = hashlib.sha256()
                cursor = 0
                while cursor < interval.length:
                    self._check_work(started, cancelled)
                    request_size = min(self.limits.chunk_bytes, interval.length - cursor)
                    data = self._read(
                        disk, interval.source_offset + cursor, request_size,
                        started, cancelled, metrics,
                    )
                    if data is None or len(data) != request_size:
                        raise _PartialExportStop("source_content_changed", "error")
                    digest.update(data)
                    cursor += request_size
                if digest.hexdigest() != interval.sha256:
                    raise _PartialExportStop("source_content_changed", "error")
            self._validate_identity(disk, source)

            manifest = self._manifest(
                candidate, source, volume, record, reference, size_bytes,
                intervals, missing, metrics,
            )
            manifest_bytes = json.dumps(
                manifest, sort_keys=True, separators=(",", ":"),
            ).encode("utf-8")
            if len(manifest_bytes) > self.limits.max_manifest_bytes:
                raise _PartialExportStop("manifest_limit")
            metadata_estimate = self._metadata_estimate(
                intervals, missing, manifest_bytes, metrics,
            )
            if metadata_estimate > self.limits.max_metadata_bytes:
                raise _PartialExportStop("metadata_limit")
            buffer_estimate = metadata_estimate + self.limits.chunk_bytes * 2
            if buffer_estimate > self.limits.max_retained_bytes:
                raise _PartialExportStop("retained_memory_limit")
            metrics["metadata_estimate"] = metadata_estimate
            metrics["buffer_estimate"] = buffer_estimate
            with zipfile.ZipFile(
                temporary_path, mode="a", compression=zipfile.ZIP_STORED,
            ) as archive:
                archive.writestr("manifest.json", manifest_bytes)
            metrics["output_bytes"] = os.path.getsize(temporary_path)
            if metrics["output_bytes"] > self.limits.max_output_bytes:
                raise _PartialExportStop("output_limit")

            self._check_work(started, cancelled)
            self._validate_destination(destination, source)
            self._validate_identity(disk, source)
            if os.path.exists(destination):
                raise _PartialExportStop("output_already_exists", "error")
            self.output_writer.publish(temporary_path, destination)
            published = True
            return self._result(
                "partial_exported",
                "Readable intervals exported separately; historical attribution and original integrity remain unknown",
                destination, size_bytes, intervals, missing, metrics, started,
                stop_reason="partial_content_with_unavailable_ranges",
            )
        except _PartialExportStop as exc:
            return self._result(
                exc.status, exc.reason, None,
                int(getattr(getattr(candidate, "content_reference", None), "size_bytes", 0)),
                intervals, missing, metrics, started, stop_reason=exc.reason,
            )
        except UnsafeRecoveryPath as exc:
            return self._result(
                "unsafe_destination", str(exc), None,
                int(getattr(getattr(candidate, "content_reference", None), "size_bytes", 0)),
                intervals, missing, metrics, started, stop_reason="unsafe_destination",
            )
        except OSError as exc:
            return self._result(
                "io_error", str(exc), None,
                int(getattr(getattr(candidate, "content_reference", None), "size_bytes", 0)),
                intervals, missing, metrics, started, stop_reason="io_error",
            )
        except (ValueError, TypeError, OverflowError) as exc:
            return self._result(
                "invalid_data", str(exc), None,
                int(getattr(getattr(candidate, "content_reference", None), "size_bytes", 0)),
                intervals, missing, metrics, started, stop_reason="invalid_data",
            )
        finally:
            if disk is not None:
                close = getattr(disk, "close", None)
                if callable(close):
                    close()
            self.output_writer.discard(temporary_path)
            if not published:
                self.output_writer.cleanup_empty_directories(created_directories)

    def _resolve(self, candidate):
        reference = getattr(candidate, "content_reference", None)
        if reference is None:
            raise ValueError("Candidate has no NTFS content reference")
        if str(candidate.source_id) != reference.source_id:
            raise ValueError("Candidate content belongs to a different source")
        source, volume, file_node = self.reference_store.resolve(reference.reference_id)
        if source.source_id != reference.source_id:
            raise ValueError("Content source identity no longer matches the candidate")
        if str(candidate.volume_id) != self._catalog_volume_id(source.source_id, volume):
            raise ValueError("Candidate volume identity does not match the content reference")
        record = file_node.record
        if int(record.file_size) != int(reference.size_bytes):
            raise ValueError("Content reference size does not match NTFS metadata")
        if (getattr(candidate, "size_bytes", None) is not None
                and int(candidate.size_bytes) != int(reference.size_bytes)):
            raise ValueError("Candidate size does not match its content reference")
        return source, volume, record, reference

    def _validated_runs(self, source, volume, record, size_bytes):
        if size_bytes <= 0 or size_bytes > self.limits.max_file_bytes:
            raise _PartialExportStop("file_size_limit")
        if getattr(record, "data_unsupported_reason", None):
            raise ValueError("Unsupported NTFS $DATA attributes cannot be partially exported")
        if int(getattr(record, "data_attribute_flags", 0)) != 0:
            raise ValueError("Only uncompressed, unencrypted, nonsparse NTFS $DATA is supported")
        if not bool(getattr(record, "data_is_complete", False)):
            raise ValueError("NTFS data mapping is incomplete or unresolved")
        if getattr(record, "is_metadata_consistent", True) is False:
            raise ValueError("NTFS metadata is inconsistent")
        if getattr(record, "resident_data", None) is not None:
            raise ValueError("This partial path accepts nonresident data only")
        if getattr(record, "has_attribute_list", False) and (
            getattr(record, "data_extent_resolution", None) != "resolved"
        ):
            raise ValueError("NTFS $ATTRIBUTE_LIST extents are not resolved")
        if volume.source_id != source.source_id:
            raise ValueError("NTFS volume belongs to a different source")
        volume_start = int(volume.partition_offset)
        volume_size = int(volume.partition_size)
        if (volume_start < 0 or volume_size <= 0
                or volume_start + volume_size > int(source.size_bytes)):
            raise ValueError("NTFS volume bounds exceed the storage source")

        cluster_size = int(volume.cluster_size)
        if cluster_size <= 0:
            raise ValueError("NTFS cluster size is invalid")
        raw_runs = tuple(getattr(record, "data_runs", ()) or ())
        if not raw_runs or len(raw_runs) > self.limits.max_extents:
            raise _PartialExportStop("extent_limit")
        mapped = []
        logical_cursor = 0
        physical_ranges = []
        for raw_lcn, raw_clusters in raw_runs:
            if raw_lcn is None:
                raise ValueError("Sparse NTFS runs are not exported as original content")
            lcn = int(raw_lcn)
            clusters = int(raw_clusters)
            if lcn < 0 or clusters <= 0:
                raise ValueError("NTFS runlist contains an invalid physical extent")
            run_bytes = min(clusters * cluster_size, size_bytes - logical_cursor)
            if run_bytes <= 0:
                break
            relative_start = lcn * cluster_size
            relative_end = relative_start + run_bytes
            if relative_start < 0 or relative_end > volume_size:
                raise ValueError("NTFS data run extends beyond the selected volume")
            disk_start = volume_start + relative_start
            disk_end = disk_start + run_bytes
            if disk_end > source.size_bytes:
                raise ValueError("NTFS data run extends beyond the storage source")
            if any(disk_start < old_end and old_start < disk_end
                   for old_start, old_end in physical_ranges):
                raise ValueError("NTFS data runs overlap physically")
            physical_ranges.append((disk_start, disk_end))
            mapped.append((logical_cursor, disk_start, run_bytes))
            logical_cursor += run_bytes
            if logical_cursor == size_bytes:
                break
        if logical_cursor != size_bytes:
            raise ValueError("NTFS runlist does not map the declared logical size")
        return tuple(mapped)

    def _prepare_target(self, source, output_directory):
        root = os.path.abspath(output_directory)
        relative_path = os.path.join(
            "Partial_Recovery", f"partial-{secrets.token_hex(12)}.partial.zip",
        )
        destination = os.path.abspath(os.path.join(root, relative_path))
        try:
            within_root = os.path.commonpath((root, destination)) == root
        except ValueError:
            within_root = False
        if not within_root:
            raise UnsafeRecoveryPath("Partial output path escapes the recovery directory")
        if os.path.exists(destination):
            raise _PartialExportStop("output_already_exists", "error")
        self._validate_destination(destination, source)
        return destination, relative_path, ()

    def _open_temporary(self, output_directory, relative_path):
        destination, temporary_template, created = self.output_writer.prepare_target(
            output_directory, relative_path,
        )
        if os.path.exists(destination):
            self.output_writer.cleanup_empty_directories(created)
            raise _PartialExportStop("output_already_exists", "error")
        try:
            output, temporary_path = self.output_writer.open_temporary(temporary_template)
        except OSError:
            self.output_writer.cleanup_empty_directories(created)
            raise
        return output, temporary_path, created

    def _validate_destination(self, destination, source):
        try:
            self.output_safety_guard.validate_source(destination, source)
        except (OSError, ValueError) as exc:
            raise UnsafeRecoveryPath("Output location is not safe for this source") from exc

    def _read(self, disk, offset, size, started, cancelled, metrics):
        if metrics["operations"] >= self.limits.max_read_operations:
            raise _PartialExportStop("read_operation_limit")
        if metrics["requested"] + size > self.limits.max_source_read_bytes:
            raise _PartialExportStop("source_read_byte_limit")
        self._check_work(started, cancelled)
        metrics["operations"] += 1
        metrics["requested"] += size
        metrics["physical_ranges"].append((offset, offset + size))
        try:
            data = disk.read_at(offset, size)
        except OSError:
            return None
        if not isinstance(data, (bytes, bytearray, memoryview)):
            raise _PartialExportStop("invalid_source_read", "error")
        data = bytes(data)
        if len(data) > size:
            raise _PartialExportStop("source_returned_excess_bytes", "error")
        metrics["returned"] += len(data)
        return data

    def _check_work(self, started, cancelled):
        if cancelled is not None and bool(cancelled()):
            raise _PartialExportStop("cancelled", "cancelled")
        if self.clock() - started > self.limits.time_limit_seconds:
            raise _PartialExportStop("time_limit")

    def _validate_identity(self, disk, source):
        try:
            if self.source_identity_validator(source, disk) != source.source_id:
                raise _PartialExportStop("source_identity_changed", "error")
        except _PartialExportStop:
            raise
        except Exception as exc:
            raise _PartialExportStop("source_identity_error", "error") from exc
        validate_source = getattr(disk, "validate_source", None)
        if callable(validate_source):
            try:
                if validate_source() != source.source_id:
                    raise _PartialExportStop("source_identity_changed", "error")
            except _PartialExportStop:
                raise
            except Exception as exc:
                raise _PartialExportStop("source_identity_error", "error") from exc

    @staticmethod
    def _append_missing(intervals, start, source_offset, length, reason):
        if length <= 0:
            return
        if (intervals and intervals[-1].reason == reason
                and intervals[-1].logical_start + intervals[-1].length == start
                and intervals[-1].source_offset + intervals[-1].length == source_offset):
            previous = intervals[-1]
            intervals[-1] = MissingContentInterval(
                previous.logical_start, previous.source_offset,
                previous.length + length, reason,
            )
        else:
            intervals.append(MissingContentInterval(start, source_offset, length, reason))

    def _manifest(self, candidate, source, volume, record, reference, size_bytes,
                  intervals, missing, metrics):
        return {
            "schemaVersion": 1,
            "artifactType": "partial_ntfs_extent_bundle",
            "status": "partial",
            "completeOriginal": False,
            "originalIntegrity": "unknown",
            "historicalAttribution": "uncertain",
            "candidateId": str(candidate.candidate_id),
            "contentReferenceId": reference.reference_id,
            "sourceIdentity": source.source_id,
            "candidateVolumeId": str(candidate.volume_id),
            "volume": {
                "identity": self._volume_identity(volume),
                "partitionOffset": int(volume.partition_offset),
                "partitionSize": int(volume.partition_size),
                "clusterBytes": int(volume.cluster_size),
            },
            "mftEvidence": {
                "dataMapping": "complete_ntfs_data_runlist",
                "metadataConsistent": getattr(record, "is_metadata_consistent", None),
                "extentResolution": getattr(record, "data_extent_resolution", "not_checked"),
                "deletionState": str(getattr(candidate, "deletion_state", "unknown")),
                "allocationState": str(getattr(candidate, "allocation_state", "unknown")),
            },
            "declaredLogicalSize": size_bytes,
            "availableIntervals": [
                {
                    "logicalStart": item.logical_start,
                    "sourceOffset": item.source_offset,
                    "length": item.length,
                    "sourceBytesSha256": item.sha256,
                    "archivePath": item.archive_path,
                    "evidence": "NTFS runlist position plus successful source read",
                    "historicalAttribution": item.attribution,
                }
                for item in intervals
            ],
            "missingIntervals": [
                {
                    "logicalStart": item.logical_start,
                    "sourceOffset": item.source_offset,
                    "length": item.length,
                    "reason": item.reason,
                }
                for item in missing
            ],
            "sourceReadAccounting": {
                "requestedBytesIncludingRevalidation": metrics["requested"],
                "returnedBytes": metrics["returned"],
                "readOperations": metrics["operations"],
                "uniquePhysicalCoverageBytes": self._unique_bytes(metrics["physical_ranges"]),
                "contentRevalidatedBeforePublish": True,
            },
        }

    @staticmethod
    def _volume_identity(volume):
        return str(volume.source_id or "") + ":" + ":".join(str(value) for value in (
            int(volume.partition_number), int(volume.partition_offset),
            int(volume.partition_size), int(volume.cluster_size),
        ))

    @staticmethod
    def _catalog_volume_id(source_id, volume):
        identity = [
            str(source_id), "ntfs", int(volume.partition_number),
            int(volume.partition_size), str(volume.partition_name or "").casefold(),
        ]
        encoded = json.dumps(identity, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @staticmethod
    def _metadata_estimate(intervals, missing, manifest_bytes, metrics):
        # This bounded bookkeeping estimate is not process RSS and excludes native allocator overhead.
        return (
            len(manifest_bytes) * 3 + len(intervals) * 256 + len(missing) * 128
            + len(metrics["physical_ranges"]) * 72
        )

    @staticmethod
    def _unique_bytes(ranges):
        if not ranges:
            return 0
        ordered = sorted(ranges)
        total = 0
        start, end = ordered[0]
        for next_start, next_end in ordered[1:]:
            if next_start <= end:
                end = max(end, next_end)
            else:
                total += end - start
                start, end = next_start, next_end
        return total + end - start

    def _result(self, status, reason, output_path, declared_size, intervals,
                missing, metrics, started, *, stop_reason):
        available = sum(item.length for item in intervals)
        unavailable = sum(item.length for item in missing)
        return PartialExtentExportResult(
            status=status,
            reason=reason,
            output_path=output_path,
            declared_size_bytes=int(declared_size),
            available_bytes=available,
            unavailable_bytes=unavailable,
            uncertain_bytes=available,
            intervals=tuple(intervals),
            missing_intervals=tuple(missing),
            requested_source_bytes=metrics["requested"],
            returned_source_bytes=metrics["returned"],
            unique_physical_coverage_bytes=self._unique_bytes(metrics["physical_ranges"]),
            read_operations=metrics["operations"],
            retained_metadata_estimate_bytes=metrics["metadata_estimate"],
            retained_buffer_estimate_bytes=metrics["buffer_estimate"],
            output_bytes=metrics["output_bytes"],
            elapsed_seconds=max(0.0, self.clock() - started),
            stop_reason=stop_reason,
        )
