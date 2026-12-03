import threading

from modules.catalog.dto import CatalogNodeRequestDto, CatalogSearchRequestDto, FilePreviewRequestDto, VolumeSelectionRequestDto
from modules.catalog.mapper import CatalogMapper
from application.session import RecoverySession
from application.workflows.catalog_scan import CatalogScanWorkflow
from modules.disk.mapper import DiskDtoMapper
from modules.deep_scan.dto import PartitionScanRequestDto
from modules.deep_scan.service import DeepScanService
from modules.disk.service import DiskService
from modules.validation.dto import DiskValidationRequestDto
from modules.validation.service import ValidationService
from modules.recovery.dto import RecoveryRequestDto, RecoveryResultDto
from presentation.transport import (
    CommandErrorDto,
    CommandRequestDto,
    CommandResultDto,
    ProgressEventDto,
)


class RecoveryCommandHandler:
    """Validate commands, invoke feature services and map stable response DTOs."""

    def __init__(
        self, disk_service: DiskService, deep_scan_service: DeepScanService,
        validation_service: ValidationService, catalog_builder, catalog_service,
        recovery_service, session=None,
        source_resolver=None, storage_service=None,
        content_reference_store=None,
    ):
        self.disk_service = disk_service
        self.deep_scan_service = deep_scan_service
        self.validation_service = validation_service
        self.catalog_builder = catalog_builder
        self.catalog_service = catalog_service
        self.recovery_service = recovery_service
        self.source_resolver = source_resolver
        self.storage_service = storage_service
        self.content_reference_store = content_reference_store
        self.session = session if session is not None else RecoverySession()
        self._cancel_lock = threading.RLock()
        self._active_cancellations = {}
        self.catalog_scan_workflow = CatalogScanWorkflow(
            disk_service,
            deep_scan_service,
            validation_service,
            catalog_builder,
            session=self.session,
        )

    def prepare_cancellation(self, message):
        """Register a cancellation token before a bounded worker starts."""
        if not isinstance(message, dict) or message.get("operation") not in {
            "scan_catalog", "expanded_discovery", "partial_export",
        }:
            return
        payload = message.get("payload")
        operation_id = payload.get("operationId") if isinstance(payload, dict) else None
        if not isinstance(operation_id, str) or not operation_id:
            return
        with self._cancel_lock:
            self._active_cancellations.setdefault(operation_id, threading.Event())

    def handle(self, message, emit):
        request_id = message.get("id") if isinstance(message, dict) else None
        operation_id = None
        request = None
        try:
            request = CommandRequestDto.from_message(message)
            operation_id = request.payload.get("operationId")
            cancellation = None
            if request.operation in {"scan_catalog", "expanded_discovery", "partial_export"} \
                    and isinstance(operation_id, str) and operation_id:
                with self._cancel_lock:
                    cancellation = self._active_cancellations.setdefault(
                        operation_id, threading.Event(),
                    )

            def emit_scoped(event):
                if event.get("type") == "progress" and isinstance(operation_id, str):
                    event = dict(event)
                    event["payload"] = {**event.get("payload", {}), "operationId": operation_id}
                emit(event)

            payload = self.dispatch(request.operation, request.payload, emit_scoped)
            emit(CommandResultDto(request.request_id, payload).to_dict())
        except Exception as exc:
            emit(CommandErrorDto(request_id, str(exc), type(exc).__name__).to_dict())
        finally:
            raw_payload = message.get("payload") if isinstance(message, dict) else None
            raw_operation_id = (
                raw_payload.get("operationId") if isinstance(raw_payload, dict) else None
            )
            cleanup_operation_id = operation_id or raw_operation_id
            cancellable_request = (
                request.operation in {"scan_catalog", "expanded_discovery", "partial_export"}
                if request is not None else isinstance(message, dict) and message.get("operation") in {
                    "scan_catalog", "expanded_discovery", "partial_export",
                }
            )
            if cancellable_request and isinstance(cleanup_operation_id, str) and cleanup_operation_id:
                with self._cancel_lock:
                    self._active_cancellations.pop(cleanup_operation_id, None)

    def dispatch(self, operation, payload, emit):
        if operation == "cancel_operation":
            operation_id = str(payload.get("operationId", ""))
            with self._cancel_lock:
                cancellation = self._active_cancellations.get(operation_id)
            if cancellation is None:
                return {"accepted": False}
            cancellation.set()
            return {"accepted": True}
        if operation == "register_raw_image":
            if self.storage_service is None:
                raise RuntimeError("Raw image sources are unavailable")
            source = self.storage_service.register_raw_image(payload.get("path", ""))
            return {
                "sourceId": source.source_id,
                "sourceType": source.source_type,
                "displayName": source.display_name,
                "sizeBytes": source.size_bytes,
            }
        if operation == "list_source_partitions":
            source_id = str(payload.get("sourceId", ""))
            if self.storage_service is None or not source_id:
                raise ValueError("A registered raw image source is required")
            source = self.storage_service.get_source(source_id)
            reader = self.storage_service.open_reader(source)
            try:
                if bool(payload.get("deepScan", False)):
                    from dataclasses import replace
                    from infrastructure.disk.lost_partition_scanner import LostPartitionScanner
                    volumes = LostPartitionScanner(reader, -1).scan(self._inventory_progress(emit))
                    volumes = [replace(volume, source_id=source.source_id) for volume in volumes]
                else:
                    from infrastructure.filesystems.ntfs.discovery.volume_scanner import NTFSVolumeScanner
                    volumes = NTFSVolumeScanner(
                        reader, -1, source_id=source.source_id,
                    ).scan(self._inventory_progress(emit))
            finally:
                reader.close()
            return [
                {
                    "id": self.session.register_volume(volume, source.source_id),
                    "sourceId": source.source_id,
                    "sourceType": "raw_image",
                    "diskNumber": -1,
                    "partitionNumber": volume.partition_number,
                    "offset": volume.partition_offset,
                    "sizeBytes": volume.partition_size,
                    "estimatedSize": volume.partition_size_is_estimated,
                    "name": volume.display_name,
                }
                for volume in volumes
            ]
        if operation == "list_disks":
            result = []
            for item in self.disk_service.list_disks():
                source_id = self._source_id_for_disk(item.disk)
                dto = DiskDtoMapper.disk(
                    item, lambda volume: self.session.register_volume(volume, source_id),
                )
                result.append(dto.to_dict())
            return result
        if operation == "list_partitions":
            request = PartitionScanRequestDto.from_payload(payload)
            volumes, scanned_at = self.deep_scan_service.scan_partitions(
                request.disk_number,
                request.deep_scan,
                self._inventory_progress(emit),
                resume=request.resume,
            )
            source_id = self._source_id_for_disk(self.disk_service.get_disk(request.disk_number))
            return [
                DiskDtoMapper.partition(
                    volume,
                    self.session.register_volume(volume, source_id),
                    scanned_at,
                ).to_dict()
                for volume in volumes
            ]
        if operation == "validate_disk":
            request = DiskValidationRequestDto.from_payload(payload)
            report = self.validation_service.validate_disk(
                request.disk_number,
                self._validation_progress(emit),
            )
            return self.validation_service.to_dto(report).to_dict()
        if operation == "scan_catalog":
            return self._scan_catalog(payload, emit)
        if operation == "search_catalog":
            request = CatalogSearchRequestDto.from_payload(payload)
            snapshot = self.session.require_snapshot()
            nodes, total_matches = self.catalog_service.search(snapshot, request.query)
            return CatalogMapper.search(
                snapshot, nodes, total_matches, self.session.node_ids_by_identity(),
            ).to_dict()
        if operation == "list_file_types":
            return list(self.catalog_service.supported_extensions())
        if operation == "catalog_children":
            request = CatalogNodeRequestDto.from_payload(payload)
            node = self.session.get_node(request.node_id)
            ids_by_identity = self.session.node_ids_by_identity()
            return [
                CatalogMapper.node(child, ids_by_identity).to_dict()
                for child in node.children
            ]
        if operation == "preview_file":
            request = FilePreviewRequestDto.from_payload(payload)
            snapshot = self.session.require_snapshot()
            return self.recovery_service.preview_file(snapshot, self.session.get_node(request.node_id))
        if operation == "extract":
            request = RecoveryRequestDto.from_payload(payload)
            snapshot = self.session.require_snapshot()
            selected = [self.session.get_node(node_id) for node_id in request.selected_node_ids]
            excluded = [self.session.get_node(node_id) for node_id in request.excluded_node_ids]
            summary = self.recovery_service.extract_selection(
                snapshot=snapshot,
                selected_nodes=selected,
                excluded_nodes=excluded,
                output_directory=request.output_directory,
                extensions=request.extensions,
                min_file_size_kb=request.minimum_size_kb,
                progress_callback=self._progress(emit),
            )
            details = tuple({
                "name": str(getattr(item.node, "name", ""))[:260],
                "path": str(item.path)[:1024],
                "status": str(item.status)[:80],
                "reason": str(item.reason)[:512],
                "bytesWritten": int(item.bytes_written),
            } for item in summary.results[:500])
            status_counts = {}
            for item in summary.results:
                status_counts[item.status] = status_counts.get(item.status, 0) + 1
            return RecoveryResultDto(
                recovered_count=summary.recovered_count,
                candidate_count=len(summary.results),
                selected_count=(
                    len(request.selected_node_ids)
                ),
                results=details,
                results_truncated=len(summary.results) > len(details),
                status_counts=status_counts,
            ).to_dict()
        if operation == "expanded_discovery":
            return self._expanded_discovery(payload, emit)
        if operation == "partial_export":
            return self._partial_export(payload)
        raise ValueError(f"Unknown operation: {operation}")

    def _current_source_validator(self, expected_source_id):
        return lambda _source_id: bool(
            _source_id == expected_source_id
            and self.storage_service is not None
            and self.storage_service.is_source_current(expected_source_id)
        )

    def _expanded_discovery(self, payload, emit):
        unknown = set(payload) - {"volumeId", "authorizeUnknownAllocation", "operationId"}
        if unknown:
            raise ValueError("expandedDiscovery contains unsupported fields")
        volume_id = payload.get("volumeId")
        if not isinstance(volume_id, str) or not volume_id:
            raise ValueError("volumeId must be a non-empty string")
        if payload.get("authorizeUnknownAllocation") is not True:
            raise ValueError("Unknown-allocation scanning requires explicit authorization")
        if self.storage_service is None:
            raise RuntimeError("Verified storage sources are unavailable")
        volume = self.session.get_volume(volume_id)
        source_id = self.session.get_volume_source_id(volume_id)
        snapshot = self.session.require_snapshot()
        if (not source_id or snapshot.source_id != source_id
                or self.session.catalog_volume_id != volume_id
                or snapshot.source is None):
            raise ValueError("Build a catalog for this verified source and partition first")
        source = snapshot.source
        if not self.storage_service.is_source_current(source_id):
            raise ValueError("Selected source identity changed; rescan before advanced discovery")
        start = int(volume.partition_offset)
        end = start + int(volume.partition_size)
        cluster_size = int(volume.cluster_size)
        if (start < 0 or end > int(source.size_bytes) or cluster_size <= 0
                or end <= start or (end - start) % cluster_size):
            raise ValueError("Selected partition geometry is invalid for bounded discovery")
        if not self.session.begin_advanced_discovery():
            raise ValueError("Expanded discovery already used for this catalog; rebuild before another bounded pass")
        from infrastructure.carving.expanded_physical_discovery import (
            ExpandedDiscoveryLimits, ExpandedPhysicalDiscovery,
        )
        reader = self.storage_service.open_reader(source)
        operation_id = str(payload.get("operationId", ""))
        try:
            result = ExpandedPhysicalDiscovery(
                reader, source_identity=source_id, volume_start=start, volume_end=end,
                cluster_size=cluster_size,
                limits=ExpandedDiscoveryLimits(
                    range_bytes_per_tier=8 * 1024 * 1024,
                    scan_bytes_per_tier=8 * 1024 * 1024,
                    scan_bytes_total=8 * 1024 * 1024,
                    source_read_bytes_total=16 * 1024 * 1024,
                    candidate_read_bytes_total=4 * 1024 * 1024,
                    candidate_read_bytes_per_format=2 * 1024 * 1024,
                    retained_candidate_bytes=2 * 1024 * 1024,
                    candidate_count=32,
                    max_file_bytes=2 * 1024 * 1024,
                    time_seconds=2.0,
                ),
            ).discover(
                enabled=True, bitmap_valid=False,
                identity_validator=self._current_source_validator(source_id),
                cancelled=lambda: self._operation_cancelled(operation_id),
            )
        finally:
            reader.close()
        return {
            "status": result.status,
            "stopReason": result.stop_reason,
            "sourceIdentity": result.source_identity,
            "volumeStart": result.volume_start,
            "volumeEnd": result.volume_end,
            "allocationEvidence": result.bitmap_status,
            "tiers": result.tiers,
            "candidates": [{
                "offset": item.offset, "extension": item.extension,
                "sizeBytes": item.size_bytes, "sha256": item.sha256,
                "allocationStatuses": list(item.allocation_statuses),
                "structuralStatus": item.structural_status,
                "historicalAttribution": item.historical_attribution,
            } for item in result.candidates],
            "sourceReadBytes": result.source_read_bytes_returned,
            "requestedSourceBytes": result.source_read_bytes_requested,
            "sourceReadOperations": result.source_read_operations,
            "uniqueSourceBytes": result.unique_source_bytes,
            "scanBytes": result.bytes_scanned,
            "candidateValidationBytes": result.candidate_validation_bytes,
            "peakCandidateBufferBytes": result.peak_candidate_buffer_bytes,
            "pendingRangeBytes": result.pending_range_bytes,
            "elapsedSeconds": result.elapsed_seconds,
        }

    def _partial_export(self, payload):
        unknown = set(payload) - {"nodeId", "outputDirectory", "operationId"}
        if unknown:
            raise ValueError("partialExport contains unsupported fields")
        node_id = payload.get("nodeId")
        destination = payload.get("outputDirectory")
        if not isinstance(node_id, str) or not node_id:
            raise ValueError("nodeId must be a non-empty string")
        if not isinstance(destination, str) or not destination.strip():
            raise ValueError("Choose an output directory before partial export")
        if self.storage_service is None or self.content_reference_store is None:
            raise RuntimeError("Partial NTFS export dependencies are unavailable")
        snapshot = self.session.require_snapshot()
        node = self.session.get_node(node_id)
        if node.is_directory or node.candidate is None:
            raise ValueError("Select one file candidate for partial export")
        if node.candidate.source_id != snapshot.source_id:
            raise ValueError("Selected candidate does not belong to the current source")
        if not self.storage_service.is_source_current(snapshot.source_id):
            raise ValueError("Selected source identity changed; rebuild the catalog")
        from infrastructure.recovery.ntfs_partial_extent_exporter import NTFSPartialExtentExporter
        exporter = NTFSPartialExtentExporter(
            self.storage_service.open_reader,
            self.content_reference_store,
            lambda source, _disk: (
                source.source_id if self.storage_service.is_source_current(source.source_id) else None
            ),
            self.recovery_service.output_guard,
        )
        result = exporter.export(
            node.candidate, destination,
            cancelled=lambda: self._operation_cancelled(str(payload.get("operationId", ""))),
        )
        return {
            "status": result.status, "reason": result.reason,
            "outputPath": result.output_path,
            "declaredSizeBytes": result.declared_size_bytes,
            "availableBytes": result.available_bytes,
            "unavailableBytes": result.unavailable_bytes,
            "uncertainBytes": result.uncertain_bytes,
            "intervals": [{
                "logicalStart": item.logical_start, "sourceOffset": item.source_offset,
                "length": item.length, "sha256": item.sha256,
                "archivePath": item.archive_path, "attribution": item.attribution,
            } for item in result.intervals],
            "missingIntervals": [{
                "logicalStart": item.logical_start, "sourceOffset": item.source_offset,
                "length": item.length, "reason": item.reason,
            } for item in result.missing_intervals],
            "requestedSourceBytes": result.requested_source_bytes,
            "returnedSourceBytes": result.returned_source_bytes,
            "uniquePhysicalCoverageBytes": result.unique_physical_coverage_bytes,
            "readOperations": result.read_operations,
            "retainedBytesEstimate": result.retained_metadata_estimate_bytes
                + result.retained_buffer_estimate_bytes,
            "outputBytes": result.output_bytes,
            "elapsedSeconds": result.elapsed_seconds,
            "stopReason": result.stop_reason,
            "completeOriginal": False,
            "originalIntegrity": "unknown",
        }

    def _scan_catalog(self, payload, emit):
        request = VolumeSelectionRequestDto.from_payload(payload)
        volume = self.session.get_volume(request.volume_id)
        expected_source_id = self.session.get_volume_source_id(request.volume_id)
        if expected_source_id and self.source_resolver is not None:
            current_source = (
                self.storage_service.get_source(expected_source_id)
                if expected_source_id.startswith("raw-image:") and self.storage_service is not None
                else self.source_resolver(volume.disk_number)
            )
            if current_source.source_id != expected_source_id:
                raise ValueError("Selected partition belongs to a different storage source; rescan it")

        def source_identity_is_current():
            if not expected_source_id:
                return True
            if expected_source_id.startswith("raw-image:"):
                if self.storage_service is None:
                    return False
                try:
                    return self.storage_service.get_source(expected_source_id).source_id == expected_source_id
                except (KeyError, ValueError, OSError):
                    return False
            if self.source_resolver is None:
                current_disk = self.disk_service.get_disk(volume.disk_number)
                as_source = getattr(current_disk, "as_storage_source", None)
                return callable(as_source) and as_source(volume.bytes_per_sector).source_id == expected_source_id
            return self.source_resolver(volume.disk_number).source_id == expected_source_id

        progress_callback = self._catalog_progress(emit, include_orphaned=request.include_orphaned)
        outcome = self.catalog_scan_workflow.run(
            volume,
            include_orphaned=request.include_orphaned,
            force_fresh_validation=request.force_fresh_validation,
            carving_options=request.carving_options,
            progress_callback=progress_callback,
            validation_progress_callback=self._validation_progress(emit),
            phase_callback=self._catalog_phase_progress(emit),
            session_source_id=expected_source_id,
            cancellation_requested=lambda: self._operation_cancelled(
                str(payload.get("operationId", "")),
            ),
            source_identity_validator=source_identity_is_current,
        )
        ids_by_identity = self.session.set_catalog(outcome.snapshot, request.volume_id)
        return CatalogMapper.catalog(
            outcome.snapshot, ids_by_identity, outcome.validation_summary,
        ).to_dict()

    @staticmethod
    def _source_id_for_disk(disk):
        as_source = getattr(disk, "as_storage_source", None)
        return as_source().source_id if callable(as_source) else None

    def _operation_cancelled(self, operation_id):
        if not operation_id:
            return False
        with self._cancel_lock:
            cancellation = self._active_cancellations.get(operation_id)
        return cancellation.is_set() if cancellation is not None else False

    @staticmethod
    def _progress(emit):
        def report(event):
            emit(ProgressEventDto(event.stage, event.completed, event.total, event.message).to_dict())
        return report

    @staticmethod
    def _inventory_progress(emit):
        def report(completed, total, message):
            emit(ProgressEventDto("partition-scan", completed, total, message).to_dict())
        return report

    @staticmethod
    def _validation_progress(emit):
        def report(completed, total, message):
            emit(ProgressEventDto("disk-validation", completed, total, message).to_dict())
        return report

    @staticmethod
    def _catalog_progress(emit, include_orphaned=False):
        message = (
            "Reading MFT metadata and searching for orphaned entries…"
            if include_orphaned else "Reading MFT records"
        )

        def report(completed, total):
            emit(ProgressEventDto("catalog", completed, total, message).to_dict())
        return report

    @staticmethod
    def _catalog_phase_progress(emit):
        phase_messages = {
            "linking": "Organizing file and folder records…",
            "hierarchy": "Checking folder links…",
            "paths": "Building file paths…",
            "orphans": "Searching unused volume areas for deleted MFT records…",
            "content_carving": "Searching trusted free space for validated file candidates…",
            "content_carving_unobserved": "Searching ranges with unobserved allocation bitmap for file candidates…",
            "content_carving_reused": "Searching possibly reused data ranges for file candidates…",
        }

        def report(phase, completed, total):
            emit(ProgressEventDto(
                "catalog",
                completed,
                total,
                phase_messages.get(phase, "Building the recovery catalog…"),
            ).to_dict())
        return report
