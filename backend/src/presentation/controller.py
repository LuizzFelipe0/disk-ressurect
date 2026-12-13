import threading

from modules.catalog.dto import VolumeSelectionRequestDto
from presentation import catalog_commands, inventory_commands, recovery_commands
from modules.catalog.mapper import CatalogMapper
from application.session import RecoverySession
from application.workflows.catalog_scan import CatalogScanWorkflow
from modules.deep_scan.service import DeepScanService
from modules.disk.service import DiskService
from modules.validation.service import ValidationService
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
            "scan_catalog", "expanded_discovery", "partial_export", "extract",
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
            if request.operation in {"scan_catalog", "expanded_discovery", "partial_export", "extract"} \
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
                request.operation in {"scan_catalog", "expanded_discovery", "partial_export", "extract"}
                if request is not None else isinstance(message, dict) and message.get("operation") in {
                    "scan_catalog", "expanded_discovery", "partial_export", "extract",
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
            return inventory_commands.register_raw_image(payload, self.storage_service)
        if operation == "list_source_partitions":
            return inventory_commands.list_source_partitions(
                payload, self.storage_service, self.session, self._inventory_progress(emit),
            )
        if operation == "list_disks":
            return inventory_commands.list_disks(self.disk_service, self.session)
        if operation == "list_partitions":
            return inventory_commands.list_partitions(
                payload, self.disk_service, self.deep_scan_service, self.session,
                self._inventory_progress(emit),
            )
        if operation == "validate_disk":
            return inventory_commands.validate_disk(
                payload, self.validation_service, self._validation_progress(emit),
            )
        if operation == "scan_catalog":
            return self._scan_catalog(payload, emit)
        if operation == "search_catalog":
            return catalog_commands.search_catalog(payload, self.session, self.catalog_service)
        if operation == "list_file_types":
            return list(self.catalog_service.supported_extensions())
        if operation == "catalog_children":
            return catalog_commands.catalog_children(payload, self.session)
        if operation == "preview_file":
            return recovery_commands.preview_file(payload, self.session, self.recovery_service)
        if operation == "extract":
            return recovery_commands.extract(
                payload, self.session, self.recovery_service, self._progress(emit),
                self._operation_cancelled,
            )
        if operation == "expanded_discovery":
            return recovery_commands.expanded_discovery(
                payload, self.session, self.storage_service, self._operation_cancelled,
            )
        if operation == "partial_export":
            return recovery_commands.partial_export(
                payload, self.session, self.storage_service, self.content_reference_store,
                self.recovery_service, self._operation_cancelled,
            )
        raise ValueError(f"Unknown operation: {operation}")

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
        operation_id = str(payload.get("operationId", ""))
        outcome = self.catalog_scan_workflow.run(
            volume,
            include_orphaned=request.include_orphaned,
            force_fresh_validation=request.force_fresh_validation,
            carving_options=request.carving_options,
            recovery_level=request.recovery_level,
            authorize_unknown_allocation=request.authorize_unknown_allocation,
            progress_callback=progress_callback,
            validation_progress_callback=self._validation_progress(emit),
            phase_callback=self._catalog_phase_progress(emit),
            session_source_id=expected_source_id,
            cancellation_requested=(
                (lambda: self._operation_cancelled(operation_id)) if operation_id else None
            ),
            source_identity_validator=source_identity_is_current,
        )
        ids_by_identity = self.session.set_catalog(outcome.snapshot, request.volume_id)
        return CatalogMapper.catalog(
            outcome.snapshot, ids_by_identity, outcome.validation_summary,
        ).to_dict()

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
            "unknown_allocation_search": "Searching a bounded window with unknown allocation; data may belong to current files…",
            "content_carving_unobserved": "Searching ranges with unobserved allocation bitmap for file candidates…",
            "content_carving_reused": "Searching possibly reused data ranges for file candidates…",
            "png_fragment_reconstruction": "Reconstructing PNG IDAT candidates within the configured search scope…",
            "png_payload_reconstruction": "Reconstructing PNG payload candidates within the configured search scope…",
            "jpeg_reconstruction": "Evaluating bounded JPEG reconstruction and referenced EXIF thumbnails…",
            "jpeg_exif_thumbnails": "Checking referenced EXIF thumbnail components…",
            "catalog_finalizing": "Finalizing the catalog and recovery evidence…",
        }

        def report(phase, completed, total):
            emit(ProgressEventDto(
                "catalog",
                completed,
                total,
                phase_messages.get(phase, "Building the recovery catalog…"),
            ).to_dict())
        return report
