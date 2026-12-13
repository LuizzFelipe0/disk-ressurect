"""Coordinate the disk audit, evidence handoff and catalog build command flow."""

import hashlib
import json
from contextlib import nullcontext
from dataclasses import dataclass, replace

from application.workflows.catalog_continuation import (
    charge_page, continuation_stop, initial_budget, range_collection_byte_cap_stalled,
)
from application.workflows.catalog_page import PageEvidence, page_cursor
from modules.catalog.dto import CarvingOptionsDto, RECOVERY_LEVELS, RecoveryLevel
from modules.catalog.entities import RecoveryCatalogSnapshot


@dataclass(frozen=True)
class CatalogScanOutcome:
    snapshot: RecoveryCatalogSnapshot
    validation_summary: dict[str, object] | None
    validation_scan_snapshot: dict[str, object] | None = None
    cancelled: bool = False


class CatalogScanWorkflow:
    """Coordinate catalog scanning while keeping command handling at the boundary."""

    CHECKPOINT_INTERVAL_BYTES = 256 * 1024 * 1024
    # Streaming windows are bounded by the existing cumulative scan budget;
    # this does not retain a window-sized buffer in memory.
    UNKNOWN_ALLOCATION_PAGE_BYTES = 1024 * 1024 * 1024

    RAW_CHECKPOINT_IDENTITY_VERSION = 3
    MAX_VALIDATION_SNAPSHOT_BYTES = 8 * 1024 * 1024
    # This is a hard ceiling on one user-authorized operation. Physical bytes,
    # candidate reads, format work and session retention remain independently
    # bounded by the existing budgets.
    MAX_CONTINUATION_PASSES = 64

    def __init__(self, disk_service, deep_scan_service, validation_service, catalog_builder,
                 session=None):
        self.disk_service = disk_service
        self.deep_scan_service = deep_scan_service
        self.validation_service = validation_service
        self.catalog_builder = catalog_builder
        self.session = session

    def run(
        self,
        volume,
        *,
        include_orphaned,
        force_fresh_validation,
        carving_options,
        recovery_level: RecoveryLevel | None = None,
        authorize_unknown_allocation=False,
        progress_callback,
        validation_progress_callback,
        phase_callback,
        session_source_id=None,
        cancellation_requested=None,
        source_identity_validator=None,
    ) -> CatalogScanOutcome:
        """Run a bounded number of compatible session pages in one catalog request."""
        include_orphaned, force_fresh_validation, carving_options = self._resolve_recovery_level(
            recovery_level, include_orphaned, force_fresh_validation, carving_options,
        )
        if authorize_unknown_allocation and recovery_level != "advanced":
            raise ValueError("Unknown-allocation search requires the advanced recovery level")
        if (not include_orphaned or self.session is None or not session_source_id):
            return self._run_page(
                volume,
                include_orphaned=include_orphaned,
                force_fresh_validation=force_fresh_validation,
                carving_options=carving_options,
                authorize_unknown_allocation=authorize_unknown_allocation,
                progress_callback=progress_callback,
                validation_progress_callback=validation_progress_callback,
                phase_callback=phase_callback,
                session_source_id=session_source_id,
                cancellation_requested=cancellation_requested,
            )

        continuation_source_id = str(session_source_id)
        if not continuation_source_id:
            return self._run_page(
                volume,
                include_orphaned=include_orphaned,
                force_fresh_validation=force_fresh_validation,
                carving_options=carving_options,
                progress_callback=progress_callback,
                validation_progress_callback=validation_progress_callback,
                phase_callback=phase_callback,
            )

        owner_key = self._raw_checkpoint_owner(volume)
        range_scope_key = self._session_range_scope_key(
            continuation_source_id, volume, carving_options,
            authorize_unknown_allocation=authorize_unknown_allocation,
        )
        latest = None
        passes = 0
        stop_reason = "scope_complete"
        operation_budget_usage = None
        validation_scan_snapshot = None
        with self.session.catalog_scan_operation():
            while passes < self.MAX_CONTINUATION_PASSES:
                if source_identity_validator is not None and not source_identity_validator():
                    raise ValueError("Selected partition belongs to a different storage source; rescan it")

                previous_progress = self.session.load_scan_range_progress(
                    owner_key, range_scope_key,
                )
                if operation_budget_usage is None:
                    operation_budget_usage = initial_budget(previous_progress)
                    validation_scan_snapshot = (previous_progress or {}).get(
                        "validationScanSnapshot",
                    )
                start_index = int((previous_progress or {}).get("nextRangeIndex", 0))
                phase_for_page = self._page_phase_callback(
                    phase_callback,
                    scan_base=int(operation_budget_usage["scanThisOperation"]),
                    scan_budget_bytes=max(
                        0, min(
                            int(volume.partition_size),
                            int(carving_options.scan_budget_gib) * 1024**3,
                        ) - int(operation_budget_usage["scanBaseline"]),
                    ),
                )
                latest = self._run_page(
                    volume,
                    include_orphaned=include_orphaned,
                    force_fresh_validation=(force_fresh_validation and passes == 0),
                    carving_options=carving_options,
                    authorize_unknown_allocation=authorize_unknown_allocation,
                    progress_callback=progress_callback,
                    validation_progress_callback=validation_progress_callback,
                    phase_callback=phase_for_page,
                    session_source_id=continuation_source_id,
                    cancellation_requested=cancellation_requested,
                    source_identity_validator=source_identity_validator,
                    operation_budget_usage=operation_budget_usage,
                    validation_scan_snapshot=validation_scan_snapshot,
                    abort_on_validation_error=True,
                )
                validation_scan_snapshot = latest.validation_scan_snapshot
                passes += 1
                if latest.cancelled:
                    stop_reason = "cancelled"
                    break
                summary = latest.snapshot.content_carving_summary or {}
                charge_page(operation_budget_usage, summary)
                if cancellation_requested is not None and cancellation_requested():
                    stop_reason = "cancelled"
                    break
                current_progress = self.session.load_scan_range_progress(
                    owner_key, range_scope_key,
                )
                stop_reason = continuation_stop(
                    latest.snapshot, previous_progress, current_progress, start_index,
                )
                if stop_reason is not None:
                    break
            else:
                stop_reason = "pass_limit"

        if latest is None:
            raise RuntimeError("Catalog continuation stopped before publishing a page")
        final_summary = dict(latest.snapshot.content_carving_summary or {})
        allocation_search = final_summary.get("allocationIndependentSearch")
        if allocation_search and operation_budget_usage is not None:
            total_examined = (
                int(operation_budget_usage.get("scanBaseline", 0))
                + int(operation_budget_usage.get("scanThisOperation", 0))
            )
            authorized_bytes = int(volume.partition_size)
            scan_budget_bytes = min(
                authorized_bytes,
                int(getattr(carving_options, "scan_budget_gib", 64)) * 1024**3,
            )
            allocation_search.update({
                "totalExaminedBytes": total_examined,
                "authorizedBytes": authorized_bytes,
                "scanBudgetBytes": scan_budget_bytes,
                "remainingAuthorizedBytes": max(0, authorized_bytes - total_examined),
            })
        final_summary["continuation"] = {
            "passes": passes,
            "stopReason": stop_reason,
            "pendingRangeCount": int((
                self.session.load_scan_range_progress(owner_key, range_scope_key) or {}
            ).get("pendingRangeCount", (latest.snapshot.content_carving_summary or {}).get(
                "rangePage", {},
            ).get("pendingRangeCount", 0))),
            "maxPasses": self.MAX_CONTINUATION_PASSES,
        }
        final_snapshot = replace(latest.snapshot, content_carving_summary=final_summary)
        self.session.replace_scan_catalog_snapshot(
            owner_key, latest.snapshot, final_snapshot,
        )
        return CatalogScanOutcome(
            final_snapshot, latest.validation_summary, latest.validation_scan_snapshot,
        )

    @staticmethod
    def _page_phase_callback(callback, *, scan_base, scan_budget_bytes):
        """Report per-page scan work on one operation-wide, real byte denominator."""
        if callback is None:
            return None

        def report(stage, completed, total):
            if stage in {"unknown_allocation_search", "content_carving"} and total > 0:
                callback(
                    stage,
                    min(scan_budget_bytes, scan_base + int(completed)),
                    scan_budget_bytes,
                )
            else:
                callback(stage, completed, total)

        return report

    @staticmethod
    def _resolve_recovery_level(recovery_level, include_orphaned, force_fresh_validation,
                                carving_options):
        """Map a typed UI profile to the existing catalog workflow capabilities."""
        if recovery_level is None:
            return include_orphaned, force_fresh_validation, carving_options
        if recovery_level not in RECOVERY_LEVELS:
            raise ValueError("Unsupported recovery level")
        if recovery_level == "basic":
            return False, False, CarvingOptionsDto()
        if recovery_level == "intermediate":
            return True, True, CarvingOptionsDto()
        return True, True, CarvingOptionsDto(
            enable_png_fragment_reconstruction=True,
            enable_jpeg_fragment_reconstruction=True,
        )

    def _run_page(
        self,
        volume,
        *,
        include_orphaned,
        force_fresh_validation,
        carving_options,
        authorize_unknown_allocation=False,
        progress_callback,
        validation_progress_callback,
        phase_callback,
        session_source_id=None,
        cancellation_requested=None,
        source_identity_validator=None,
        operation_budget_usage=None,
        validation_scan_snapshot=None,
        abort_on_validation_error=False,
    ) -> CatalogScanOutcome:
        """Audit one bounded evidence page, then publish its catalog generation."""
        validation_summary = None
        validation_cancelled = False
        evidence = PageEvidence()
        carving_source_disk = None
        carving_checkpoint = None
        latest_carving_checkpoint = None
        carving_checkpoint_callback = None
        png_recovery_progress = None
        range_scope_key = None
        range_progress = None
        range_progress_invalidated = False
        range_start_index = 0
        bitmap_sha256 = None
        carving_range_progress = {}
        session_source_id = str(
            session_source_id or getattr(volume, "source_id", "") or "",
        )
        session_source = None
        source = None
        if session_source_id and self.session is not None:
            session_source = self._session_source_metadata(volume, session_source_id)
            range_scope_key = self._session_range_scope_key(
                session_source_id, volume, carving_options,
                source_size=int(session_source.size_bytes),
                source_bytes_per_sector=int(session_source.bytes_per_sector),
                authorize_unknown_allocation=authorize_unknown_allocation,
            )
            range_progress = self.session.load_scan_range_progress(
                self._raw_checkpoint_owner(volume), range_scope_key,
            )
            if range_progress is not None:
                range_start_index = int(range_progress.get("nextRangeIndex", 0))

        if include_orphaned:
            try:
                if getattr(volume, "source_id", None):
                    source = self.catalog_builder.source_factory.get_source(volume.source_id)
                report, bitmap_sha256, carving_range_progress = self._audit_page(
                    volume, source, validation_progress_callback, carving_options,
                    range_progress, operation_budget_usage, start_index=range_start_index or None,
                    force_fresh=force_fresh_validation,
                    validation_snapshot=validation_scan_snapshot,
                    cancellation_requested=cancellation_requested,
                )
                if report.get("cancelled"):
                    previous_snapshot = getattr(self.session, "snapshot", None)
                    if previous_snapshot is not None:
                        return CatalogScanOutcome(
                            previous_snapshot, None, validation_scan_snapshot, True,
                        )
                    validation_cancelled = True
                    validation_summary = {
                        "coverageStatus": "cancelled",
                        "assessment": "inconclusive",
                        "bytesRead": 0,
                        "sizeBytes": int(getattr(source, "size_bytes", 0)),
                        "readErrorCount": 0,
                    }
                expected_bitmap_sha256 = (range_progress or {}).get("bitmapSha256")
                bitmap_changed = (
                    range_start_index and expected_bitmap_sha256
                    and bitmap_sha256 != expected_bitmap_sha256
                )
                if not validation_cancelled and bitmap_changed:
                    # The allocation map changed. Discard the stale cursor and
                    # recollect the first window before any carving is performed.
                    range_start_index = 0
                    range_progress = None
                    range_progress_invalidated = True
                    report, bitmap_sha256, carving_range_progress = self._audit_page(
                        volume, source, validation_progress_callback, carving_options,
                        None, operation_budget_usage, start_index=0,
                        force_fresh=force_fresh_validation,
                        validation_snapshot=validation_scan_snapshot,
                        cancellation_requested=cancellation_requested,
                    )
                    validation_cancelled = bool(report.get("cancelled"))
                    if validation_cancelled:
                        previous_snapshot = getattr(self.session, "snapshot", None)
                        if previous_snapshot is not None:
                            return CatalogScanOutcome(
                                previous_snapshot, None, validation_scan_snapshot, True,
                            )
                        validation_summary = {
                            "coverageStatus": "cancelled",
                            "assessment": "inconclusive",
                            "bytesRead": 0,
                            "sizeBytes": int(getattr(source, "size_bytes", 0)),
                            "readErrorCount": 0,
                        }
                if not validation_cancelled:
                    validation_scan_snapshot = report.get("validation_scan_snapshot")
                    validation_summary = self.validation_service.summary(report)
                    evidence = PageEvidence.from_report(report, volume.partition_offset)
            except Exception as exc:
                if abort_on_validation_error:
                    raise
                validation_summary = self._unavailable_validation_summary(exc)

        unknown_page_progress = None
        reconstruction_ranges = None
        allocation_status = "free"
        if (authorize_unknown_allocation and evidence.allocation_bitmap_valid is not True
                and not evidence.ranges):
            volume_start = int(volume.partition_offset)
            volume_end = volume_start + int(volume.partition_size)
            page_index = max(0, int(range_start_index))
            page_start = volume_start + page_index * self.UNKNOWN_ALLOCATION_PAGE_BYTES
            if page_start < volume_end:
                page_end = min(volume_end, page_start + self.UNKNOWN_ALLOCATION_PAGE_BYTES)
                page_count = (
                    int(volume.partition_size) + self.UNKNOWN_ALLOCATION_PAGE_BYTES - 1
                ) // self.UNKNOWN_ALLOCATION_PAGE_BYTES
                pending_pages = max(0, page_count - page_index - 1)
                evidence = replace(evidence, ranges=((page_start, page_end),), truncated=False)
                allocation_status = "unknown"
                reconstruction_ranges = ((volume_start, volume_end),)
                unknown_page_progress = {
                    "rangeWindowStartIndex": page_index,
                    "rangeWindowEndIndex": page_index + 1,
                    "observedRangeCount": page_count,
                    "pendingRangeCount": pending_pages,
                    "nextRangeIndex": page_index + 1 if pending_pages else None,
                    "truncated": False,
                    "byteLimitReached": False,
                    "reconstructionPendingRangeCount": pending_pages,
                    "reconstructionScopeComplete": pending_pages == 0,
                    "collectionScopeComplete": True,
                }
                carving_range_progress = unknown_page_progress

        source_id = str(getattr(volume, "source_id", "") or "")
        session_cataloging = bool(
            include_orphaned and evidence.ranges is not None
            and session_source_id and self.session is not None
        )
        checkpoint_scope = (
            self.session.catalog_scan_operation() if session_cataloging else nullcontext()
        )
        with checkpoint_scope:
            raw_candidate_references = None
            raw_candidate_data = None
            raw_candidate_locations = None
            raw_catalog_snapshot = None
            raw_session_candidate_limit = None
            raw_session_retained_byte_limit = None
            page_carving_options = carving_options
            candidate_restore_budget_bytes = None
            cached_generation_invalidated = False
            persist_legacy_physical_checkpoint = False
            legacy_physical_disk = None
            if session_cataloging:
                latest_range_progress = (
                    range_progress if range_progress_invalidated else
                    self.session.load_scan_range_progress(
                        self._raw_checkpoint_owner(volume), range_scope_key,
                    )
                )
                progress_changed_under_lock = latest_range_progress != range_progress
                if progress_changed_under_lock:
                    # Validation ran before the session scan lock. A concurrent
                    # scan may have advanced the page while this operation waited.
                    range_progress = latest_range_progress
                    range_start_index = int(
                        (range_progress or {}).get("nextRangeIndex", 0),
                    )
                if progress_changed_under_lock and not range_progress_invalidated:
                    report, bitmap_sha256, carving_range_progress = self._audit_page(
                        volume, source, validation_progress_callback, carving_options,
                        range_progress, operation_budget_usage, start_index=range_start_index,
                        validation_snapshot=validation_scan_snapshot,
                        cancellation_requested=cancellation_requested,
                    )
                    if (not source_id and range_start_index and range_progress
                            and bitmap_sha256 != range_progress.get("bitmapSha256")):
                        range_progress = None
                        range_start_index = 0
                        range_progress_invalidated = True
                        report, bitmap_sha256, carving_range_progress = self._audit_page(
                            volume, source, validation_progress_callback, carving_options,
                            None, operation_budget_usage, start_index=0,
                            validation_snapshot=validation_scan_snapshot,
                            cancellation_requested=cancellation_requested,
                        )
                    validation_summary = self.validation_service.summary(report)
                    evidence = PageEvidence.from_report(report, volume.partition_offset)
                page_carving_options = self._remaining_candidate_budget_options(
                    carving_options, range_progress, operation_budget_usage,
                )
                if not source_id:
                    candidate_restore_budget_bytes = self._remaining_candidate_restore_budget(
                        carving_options, range_progress, operation_budget_usage,
                    )
                carving_profile = self.catalog_builder.carving_checkpoint_profile()
                checkpoint_owner = self._raw_checkpoint_owner(volume)
                checkpoint_identity = self._scan_checkpoint_identity(
                    session_source, volume,
                    (((int(volume.partition_offset),
                       int(volume.partition_offset) + int(volume.partition_size)),)
                     if allocation_status == "unknown" else evidence.ranges),
                    evidence.truncated, carving_options, carving_profile,
                    bitmap_sha256=bitmap_sha256,
                )
                raw_catalog_snapshot = self.session.get_scan_catalog(
                    checkpoint_owner, checkpoint_identity,
                )
                if raw_catalog_snapshot is not None:
                    stop_reason = (raw_catalog_snapshot.content_carving_summary or {}).get(
                        "stopReason",
                    )
                    reuse_cached_page = (
                        stop_reason in {"scope_complete", "session_limit", "resource_limit"}
                        or range_collection_byte_cap_stalled(raw_catalog_snapshot)
                    )
                    if (reuse_cached_page
                            and not (allocation_status == "unknown"
                                     and stop_reason == "resource_limit")):
                        raw_catalog_snapshot = self._current_cached_snapshot(
                            raw_catalog_snapshot, source=source or session_source,
                            volume=volume,
                            ranges=(((int(volume.partition_offset),
                                      int(volume.partition_offset) + int(volume.partition_size)),)
                                    if allocation_status == "unknown" else evidence.ranges),
                            carving_options=carving_options,
                            checkpoint_owner=checkpoint_owner, checkpoint_identity=checkpoint_identity,
                        )
                        if raw_catalog_snapshot is not None:
                            return CatalogScanOutcome(
                                raw_catalog_snapshot, validation_summary,
                                validation_scan_snapshot,
                            )
                        cached_generation_invalidated = True
                        stale_range_progress = range_progress
                        range_progress = None
                        range_start_index = 0
                        range_progress_invalidated = True
                        if int((stale_range_progress or {}).get("nextRangeIndex", 0)) > 0:
                            report, bitmap_sha256, carving_range_progress = self._audit_page(
                                volume, source, validation_progress_callback, carving_options,
                                None, operation_budget_usage, start_index=0,
                                validation_snapshot=validation_scan_snapshot,
                                cancellation_requested=cancellation_requested,
                            )
                            validation_summary = self.validation_service.summary(report)
                            evidence = PageEvidence.from_report(report, volume.partition_offset)
                    if raw_catalog_snapshot is not None:
                        png_recovery_progress = raw_catalog_snapshot.png_recovery_progress
                        raw_candidate_references, raw_candidate_data, raw_candidate_locations = (
                            self.catalog_builder.raw_candidate_state(raw_catalog_snapshot)
                        )

                carving_checkpoint = (
                    None if cached_generation_invalidated else
                    self.session.load_scan_checkpoint(checkpoint_owner, checkpoint_identity)
                )
                latest_carving_checkpoint = carving_checkpoint
                persist_legacy_physical_checkpoint = bool(
                    not source_id
                    and raw_catalog_snapshot is None
                    and range_progress is None
                    and range_start_index == 0
                    and not evidence.truncated
                    and not carving_range_progress.get("truncated", False)
                    and int(carving_range_progress.get("pendingRangeCount", 0)) == 0
                )
                if persist_legacy_physical_checkpoint:
                    legacy_physical_disk = self.disk_service.get_disk(volume.disk_number)
                    if carving_checkpoint is None:
                        carving_checkpoint = self.deep_scan_service.load_carving_checkpoint(
                            legacy_physical_disk, volume,
                        )
                        latest_carving_checkpoint = carving_checkpoint
                remaining_candidates, remaining_retained_bytes = (
                    self.session.scan_catalog_capacity(checkpoint_owner)
                )
                configured_candidate_limit = int(getattr(carving_options, "max_files", 16384))
                raw_session_candidate_limit = min(
                    configured_candidate_limit,
                    remaining_candidates,
                )
                configured_retained_bytes = int(getattr(
                    carving_options, "max_retained_mib", 128,
                )) * 1024**2
                raw_session_retained_byte_limit = min(
                    configured_retained_bytes,
                    remaining_retained_bytes,
                )

                def retain_session_checkpoint(checkpoint, force=False):
                    nonlocal latest_carving_checkpoint
                    latest_carving_checkpoint = checkpoint

                carving_checkpoint_callback = retain_session_checkpoint
            elif (include_orphaned and evidence.ranges is not None
                    and not source_id):
                carving_source_disk = self.disk_service.get_disk(volume.disk_number)
                carving_checkpoint = self.deep_scan_service.load_carving_checkpoint(
                    carving_source_disk, volume,
                )
                latest_carving_checkpoint = carving_checkpoint
                last_persisted_bytes = (
                    carving_checkpoint.bytes_scanned if carving_checkpoint is not None else 0
                )

                def persist_physical_checkpoint(checkpoint, force=False):
                    nonlocal latest_carving_checkpoint, last_persisted_bytes
                    latest_carving_checkpoint = checkpoint
                    if checkpoint is None:
                        self.deep_scan_service.save_carving_checkpoint(
                            carving_source_disk, volume, None,
                        )
                        last_persisted_bytes = 0
                    elif (force or checkpoint.bytes_scanned - last_persisted_bytes
                          >= self.CHECKPOINT_INTERVAL_BYTES):
                        self.deep_scan_service.save_carving_checkpoint(
                            carving_source_disk, volume, checkpoint,
                        )
                        last_persisted_bytes = checkpoint.bytes_scanned

                carving_checkpoint_callback = persist_physical_checkpoint

            try:
                if include_orphaned:
                    build_options = {
                        "include_orphaned": True,
                        "precomputed_orphans": evidence.orphans,
                        "precomputed_carving_ranges": evidence.ranges,
                        "carving_ranges_truncated": evidence.truncated,
                        "precomputed_uncertain_carving_ranges": (
                            evidence.uncertain_ranges
                        ),
                        "uncertain_carving_ranges_truncated": (
                            evidence.uncertain_truncated
                        ),
                        "carving_options": page_carving_options,
                        "carving_checkpoint": carving_checkpoint,
                        "carving_checkpoint_callback": carving_checkpoint_callback,
                        "phase_callback": phase_callback,
                        "allocation_status": allocation_status,
                        "reconstruction_ranges": reconstruction_ranges,
                        "range_page_progress": unknown_page_progress or carving_range_progress,
                    }
                    if (getattr(carving_options, "enable_png_fragment_reconstruction", False)
                            or getattr(carving_options, "enable_jpeg_fragment_reconstruction", False)):
                        build_options["cancellation_requested"] = cancellation_requested
                    if session_cataloging:
                        build_options.update({
                            "raw_candidate_references": raw_candidate_references,
                            "raw_session_candidate_limit": raw_session_candidate_limit,
                            "raw_session_retained_byte_limit": (
                                raw_session_retained_byte_limit
                            ),
                            "raw_candidate_data": raw_candidate_data,
                            "raw_candidate_locations": raw_candidate_locations,
                            "defer_content_reference_commit": True,
                            "png_recovery_progress": png_recovery_progress,
                            "previous_raw_catalog_snapshot": raw_catalog_snapshot,
                            "png_scope_identity": checkpoint_identity,
                            "raw_range_progress": range_progress,
                            "range_scope_key": range_scope_key,
                            "range_start_index": range_start_index,
                            "candidate_restore_budget_bytes": candidate_restore_budget_bytes,
                            "jpeg_operation_budget_usage": operation_budget_usage,
                        })
                    snapshot = self.catalog_builder.build(
                        volume,
                        progress_callback,
                        **build_options,
                    )
                else:
                    snapshot = self.catalog_builder.build(
                        volume,
                        progress_callback,
                        phase_callback=phase_callback,
                    )
            except Exception:
                if session_cataloging:
                    self.catalog_builder.content_reference_store.abort_catalog()
                else:
                    self._flush_latest_checkpoint(
                        latest_carving_checkpoint,
                        carving_checkpoint_callback,
                    )
                raise

            if source_identity_validator is not None:
                try:
                    if not source_identity_validator():
                        raise ValueError(
                            "Selected partition belongs to a different storage source; rescan it"
                        )
                except Exception:
                    if session_cataloging:
                        self.catalog_builder.content_reference_store.abort_catalog()
                    raise

            if phase_callback is not None:
                phase_callback("catalog_finalizing", 0, 0)

            if session_cataloging:
                try:
                    committed_range_progress = self._next_raw_range_progress(
                        range_scope_key,
                        range_progress,
                        carving_range_progress,
                        snapshot.content_carving_summary or {},
                        bitmap_sha256,
                        operation_budget_usage=operation_budget_usage,
                        allocation_identity=(
                            "unknown_allocation"
                            if allocation_status == "unknown" else None
                        ),
                        jpeg_budget=operation_budget_usage,
                        validation_scan_snapshot=validation_scan_snapshot,
                    )
                    if persist_legacy_physical_checkpoint:
                        # Preserve the existing single-page physical resume contract.
                        # Multi-page continuation stays session-only because its cursor
                        # is not represented by the legacy physical checkpoint format.
                        self.deep_scan_service.save_carving_checkpoint(
                            legacy_physical_disk, volume, latest_carving_checkpoint,
                        )
                    self.session.commit_scan_generation(
                        checkpoint_owner,
                        checkpoint_identity,
                        snapshot,
                        latest_carving_checkpoint,
                        self.catalog_builder.content_reference_store,
                        range_progress=committed_range_progress,
                    )
                except Exception:
                    self.catalog_builder.content_reference_store.abort_catalog()
                    raise
            else:
                self._flush_latest_checkpoint(
                    latest_carving_checkpoint,
                    carving_checkpoint_callback,
                )
            return CatalogScanOutcome(
                snapshot, validation_summary, validation_scan_snapshot,
                validation_cancelled,
            )

    def _audit_page(
        self, volume, source, progress_callback, carving_options, range_progress,
        operation_budget_usage, *, start_index, force_fresh=False,
        validation_snapshot=None, cancellation_requested=None,
    ):
        options = {
            "retain_orphans_for_offset": int(volume.partition_offset),
            "orphan_scan_volume": volume,
            "content_carving_range_budget_bytes": self._remaining_scan_budget_bytes(
                carving_options, range_progress, operation_budget_usage,
            ),
        }
        # Initial validation may omit the cursor. A restart explicitly requests page zero.
        if start_index is not None:
            options["content_carving_range_start_index"] = start_index
        if cancellation_requested is not None:
            options["cancellation_requested"] = cancellation_requested
        if getattr(volume, "source_id", None):
            if validation_snapshot is not None:
                options["validation_snapshot"] = validation_snapshot
            report = self.validation_service.validate_source(source, progress_callback, **options)
        else:
            if force_fresh:
                options["force_fresh"] = True
            report = self.validation_service.validate_disk(volume.disk_number, progress_callback, **options)
        bitmap, progress = page_cursor(report, volume.partition_offset)
        return report, bitmap, progress

    def _current_cached_snapshot(
        self, snapshot, *, source, volume, ranges, carving_options,
        checkpoint_owner, checkpoint_identity,
    ):
        """Validate both strategies before publishing any revalidation accounting."""
        check_png = (
            getattr(carving_options, "enable_png_fragment_reconstruction", False)
            and snapshot.png_recovery_progress is not None
        )
        check_jpeg = getattr(carving_options, "enable_jpeg_fragment_reconstruction", False)
        if not check_png and not check_jpeg:
            return snapshot
        start = int(volume.partition_offset)
        end = start + int(volume.partition_size)
        png_bytes = jpeg_bytes = 0
        if check_png:
            current, png_bytes = self.catalog_builder.raw_png_recovery_results_are_current(
                source, snapshot, ranges, volume_start=start, volume_end=end,
            )
            if not current:
                return None
        if check_jpeg:
            current, jpeg_bytes = self.catalog_builder.raw_jpeg_recovery_results_are_current(
                source, snapshot, ranges, volume_start=start, volume_end=end,
            )
            if not current:
                return None

        if png_bytes:
            previous = snapshot.png_recovery_progress
            progress = replace(
                previous, reconstruction_bytes_read=previous.reconstruction_bytes_read + png_bytes,
            )
            summary = dict(snapshot.content_carving_summary or {})
            png = dict(summary.get("pngFragmentReconstruction") or {})
            png["bytesRead"] = progress.reconstruction_bytes_read
            summary["pngFragmentReconstruction"] = png
            updated = replace(snapshot, png_recovery_progress=progress, content_carving_summary=summary)
            self.session.update_raw_catalog_snapshot(
                checkpoint_owner, checkpoint_identity, snapshot, updated,
            )
            snapshot = updated
        if jpeg_bytes:
            summary = dict(snapshot.content_carving_summary or {})
            jpeg = dict(summary.get("jpegFragmentReconstruction") or {})
            jpeg["bytesRead"] = int(jpeg.get("bytesRead", 0)) + jpeg_bytes
            jpeg["bytesRevalidated"] = jpeg_bytes
            jpeg["revalidationIncludedInSearchBudget"] = False
            summary["jpegFragmentReconstruction"] = jpeg
            updated = replace(snapshot, content_carving_summary=summary)
            self.session.update_raw_catalog_snapshot(
                checkpoint_owner, checkpoint_identity, snapshot, updated,
            )
            snapshot = updated
        return snapshot

    def _scan_checkpoint_identity(self, source, volume, ranges, ranges_truncated,
                                  carving_options, carving_profile, *, bitmap_sha256=None):
        candidate_read_mib = int(getattr(
            carving_options, "max_candidate_read_mib_per_format", 256,
        ))
        payload = {
            "version": self.RAW_CHECKPOINT_IDENTITY_VERSION,
            "sourceId": source.source_id,
            "sourceSize": int(source.size_bytes),
            "sourceBytesPerSector": int(source.bytes_per_sector),
            "volume": {
                "partitionNumber": int(volume.partition_number),
                "partitionOffset": int(volume.partition_offset),
                "partitionSize": int(volume.partition_size),
                "bytesPerSector": int(volume.bytes_per_sector),
                "clusterSize": int(volume.cluster_size),
                "recordSize": int(volume.record_size),
                "mftOffset": int(volume.mft_offset),
                "mftSize": int(volume.mft_size),
            },
            "allocationEvidenceIdentity": self._raw_range_identity(
                bitmap_sha256, ranges, ranges_truncated,
            ),
            "carverProfile": carving_profile,
            "candidateOptions": {
                "scanBudgetGiB": int(getattr(carving_options, "scan_budget_gib", 1)),
                "maxFiles": int(getattr(carving_options, "max_files", 16384)),
                "maxRetainedBytes": int(getattr(
                    carving_options, "max_retained_mib", 128,
                )) * 1024**2,
                "maxCandidateReadBytesPerFormat": candidate_read_mib * 1024**2,
                "maxCandidateReadBytes": candidate_read_mib * 3 * 1024**2,
                "enablePngFragmentReconstruction": bool(getattr(
                    carving_options, "enable_png_fragment_reconstruction", False,
                )),
                "enableJpegFragmentReconstruction": bool(getattr(
                    carving_options, "enable_jpeg_fragment_reconstruction", False,
                )),
                "sessionMaxCandidates": int(getattr(
                    self.session, "MAX_RAW_SESSION_CANDIDATES", 16384,
                )),
                "sessionMaxRetainedBytes": int(getattr(
                    self.session, "MAX_RAW_SESSION_RETAINED_BYTES", 512 * 1024**2,
                )),
            },
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _raw_checkpoint_identity(self, source, volume, ranges, ranges_truncated,
                                 carving_options, carving_profile, *, bitmap_sha256=None):
        """Compatibility alias for callers that still name the raw session cursor."""
        return self._scan_checkpoint_identity(
            source, volume, ranges, ranges_truncated, carving_options, carving_profile,
            bitmap_sha256=bitmap_sha256,
        )

    @staticmethod
    def _raw_range_identity(bitmap_sha256, ranges, ranges_truncated):
        if bitmap_sha256:
            return {"bitmapSha256": str(bitmap_sha256)}
        return {
            "eligibleRanges": sorted((int(start), int(end)) for start, end in ranges),
            "rangesTruncated": bool(ranges_truncated),
        }

    @staticmethod
    def _remaining_scan_budget_bytes(carving_options, range_progress,
                                    operation_budget_usage=None):
        configured = max(0, int(getattr(carving_options, "scan_budget_gib", 1))) * 1024**3
        consumed = max(0, int((range_progress or {}).get("totalScanBytes", 0)))
        if operation_budget_usage:
            consumed = max(
                consumed,
                int(operation_budget_usage.get("scanBaseline", 0))
                + int(operation_budget_usage.get("scanThisOperation", 0)),
            )
        return max(0, configured - consumed)

    @staticmethod
    def _remaining_candidate_budget_options(carving_options, range_progress,
                                            operation_budget_usage=None):
        if carving_options is None:
            return None
        per_format_mib = int(getattr(
            carving_options, "max_candidate_read_mib_per_format", 256,
        ))
        configured_aggregate = per_format_mib * 3 * 1024**2
        consumed = max(0, int((range_progress or {}).get("totalCandidateBytesRead", 0)))
        if operation_budget_usage:
            consumed = max(
                consumed,
                int(operation_budget_usage.get("candidateBaseline", 0))
                + int(operation_budget_usage.get("candidateThisOperation", 0)),
            )
        remaining_per_format = max(0, configured_aggregate - consumed) // (3 * 1024**2)
        return replace(
            carving_options,
            max_candidate_read_mib_per_format=min(per_format_mib, remaining_per_format),
        )

    @staticmethod
    def _remaining_candidate_restore_budget(carving_options, range_progress,
                                            operation_budget_usage=None):
        configured_per_format = int(getattr(
            carving_options, "max_candidate_read_mib_per_format", 256,
        ))
        configured_aggregate = configured_per_format * 3 * 1024**2
        consumed = max(0, int((range_progress or {}).get(
            "totalCandidateRestoreBytesRead", 0,
        )))
        if operation_budget_usage:
            consumed = max(
                consumed,
                int(operation_budget_usage.get("restoreBaseline", 0))
                + int(operation_budget_usage.get("restoreThisOperation", 0)),
            )
        return max(0, configured_aggregate - consumed)

    def _session_source_metadata(self, volume, source_id):
        """Resolve source identity without changing the volume's access modality."""
        if getattr(volume, "source_id", None):
            source = self.catalog_builder.source_factory.get_source(volume.source_id)
        else:
            disk = self.disk_service.get_disk(volume.disk_number)
            source_factory = getattr(disk, "as_storage_source", None)
            if not callable(source_factory):
                raise ValueError("Physical disk identity is unavailable for session continuation")
            source = source_factory(volume.bytes_per_sector)
        if source.source_id != source_id:
            raise ValueError("Selected partition belongs to a different storage source; rescan it")
        return source

    def _session_range_scope_key(
        self, source_id, volume, carving_options, *, source_size=None,
        source_bytes_per_sector=None, authorize_unknown_allocation=False,
    ):
        """Bind in-session paging to source, volume geometry and recovery options."""
        source = None
        if source_size is None or source_bytes_per_sector is None:
            source = self._session_source_metadata(volume, source_id)
        payload = {
            "version": 1,
            "sourceId": source_id,
            "sourceSize": int(source_size if source_size is not None else source.size_bytes),
            "sourceBytesPerSector": int(
                source_bytes_per_sector if source_bytes_per_sector is not None
                else source.bytes_per_sector
            ),
            "partitionNumber": int(volume.partition_number),
            "partitionOffset": int(volume.partition_offset),
            "partitionSize": int(volume.partition_size),
            "bytesPerSector": int(volume.bytes_per_sector),
            "clusterSize": int(volume.cluster_size),
            "recordSize": int(volume.record_size),
            "scanBudgetGiB": int(getattr(carving_options, "scan_budget_gib", 1)),
            "maxFiles": int(getattr(carving_options, "max_files", 16384)),
            "maxRetainedMiB": int(getattr(carving_options, "max_retained_mib", 128)),
            "maxCandidateReadMiBPerFormat": int(getattr(
                carving_options, "max_candidate_read_mib_per_format", 256,
            )),
            "pngReconstruction": bool(getattr(
                carving_options, "enable_png_fragment_reconstruction", False,
            )),
            "jpegReconstruction": bool(getattr(
                carving_options, "enable_jpeg_fragment_reconstruction", False,
            )),
            "authorizeUnknownAllocation": bool(authorize_unknown_allocation),
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _raw_range_scope_key(self, source, volume, carving_options):
        """Compatibility alias for the historical raw-range scope helper."""
        return self._session_range_scope_key(
            source.source_id, volume, carving_options,
            source_size=int(getattr(source, "size_bytes", getattr(source, "size", 0))),
            source_bytes_per_sector=int(getattr(source, "bytes_per_sector", 512)),
        )

    @staticmethod
    def _next_raw_range_progress(scope_key, previous, page, summary, bitmap_sha256,
                                 *, operation_budget_usage=None, allocation_identity=None,
                                 jpeg_budget=None, validation_scan_snapshot=None):
        if not scope_key or not (bitmap_sha256 or allocation_identity) or not page:
            return None
        previous = previous or {}
        scanned_before = int(previous.get("totalScanBytes", 0))
        scanned_now = max(0, int(summary.get("bytesScanned", 0)))
        candidate_bytes_before = int(previous.get("totalCandidateBytesRead", 0))
        candidate_bytes_now = max(0, int(summary.get("candidateBytesRead", 0)))
        restore_bytes_before = int(previous.get("totalCandidateRestoreBytesRead", 0))
        restore_bytes_now = max(0, int(summary.get("candidateRestoreBytesRead", 0)))
        if operation_budget_usage:
            scanned_before = max(
                scanned_before,
                int(operation_budget_usage.get("scanBaseline", 0))
                + int(operation_budget_usage.get("scanThisOperation", 0)),
            )
            candidate_bytes_before = max(
                candidate_bytes_before,
                int(operation_budget_usage.get("candidateBaseline", 0))
                + int(operation_budget_usage.get("candidateThisOperation", 0)),
            )
            restore_bytes_before = max(
                restore_bytes_before,
                int(operation_budget_usage.get("restoreBaseline", 0))
                + int(operation_budget_usage.get("restoreThisOperation", 0)),
            )
        stop_reason = str(summary.get("stopReason", ""))
        page_scanned_total = max(
            scanned_now,
            int((summary.get("rangePage") or {}).get("cumulativeBytesScanned", 0)),
        )
        page_complete = (
            page_scanned_total >= int(summary.get("rangeBytesRetained", 0))
            and not summary.get("scanLimitReached", False)
            and not summary.get("candidateLimitReached", False)
            and not summary.get("fileCountLimitReached", False)
            and not summary.get("retainedBytesLimitReached", False)
            and stop_reason not in {
                "session_limit", "resource_limit", "budget_exhausted", "cancelled",
            }
        )
        next_index = page.get("nextRangeIndex")
        pending_ranges = int(page.get("pendingRangeCount", 0))
        if allocation_identity and not page_complete:
            pending_ranges += 1
        if (page_complete and pending_ranges > 0 and next_index is not None
                and not page.get("byteLimitReached", False)):
            cursor = int(next_index)
        elif (page_complete and pending_ranges == 0
              and not page.get("truncated", False)
              and not page.get("byteLimitReached", False)):
            return None
        else:
            cursor = int(previous.get(
                "nextRangeIndex", page.get("rangeWindowStartIndex", 0),
            ))
        progress = {
            "scopeKey": scope_key,
            **({"bitmapSha256": str(bitmap_sha256)} if bitmap_sha256 else {
                "allocationIdentity": str(allocation_identity),
            }),
            "nextRangeIndex": cursor,
            "totalScanBytes": scanned_before + scanned_now,
            "totalCandidateBytesRead": candidate_bytes_before + candidate_bytes_now,
            "totalCandidateRestoreBytesRead": restore_bytes_before + restore_bytes_now,
            "pendingRangeCount": pending_ranges,
            "stopReason": stop_reason or "incomplete_page",
        }
        if jpeg_budget is not None:
            progress["jpegBudget"] = CatalogScanWorkflow._persist_jpeg_budget(jpeg_budget)
        elif previous.get("jpegBudget") is not None:
            progress["jpegBudget"] = previous["jpegBudget"]
        if validation_scan_snapshot is not None:
            # Full-audit snapshots are useful only when they prove complete,
            # error-free coverage. Keep this optional continuation state small.
            if not validation_scan_snapshot.get("issues"):
                try:
                    snapshot_size = len(json.dumps(
                        validation_scan_snapshot, separators=(",", ":"),
                    ).encode("utf-8"))
                except (TypeError, ValueError):
                    snapshot_size = CatalogScanWorkflow.MAX_VALIDATION_SNAPSHOT_BYTES + 1
                if snapshot_size <= CatalogScanWorkflow.MAX_VALIDATION_SNAPSHOT_BYTES:
                    progress["validationScanSnapshot"] = validation_scan_snapshot
        return progress

    @staticmethod
    def _persist_jpeg_budget(usage):
        """Serialize bounded JPEG counters and cross-page input history."""
        fields = (
            "jpegSignaturesSeen", "jpegSignaturesExamined", "jpegWorkUnits",
            "jpegSourceBytes", "jpegReadOperations", "jpegElapsedSeconds",
            "jpegRetainedBytes", "jpegHypotheses", "jpegCandidatesAdded",
            "jpegStopReason", "jpegSignatureDiscoveryTruncated",
            "jpegSignatureHistoryComplete", "jpegInputStateBytes",
            "jpegExifParentsExamined", "jpegTwoExtentHypotheses",
            "jpegThreeExtentHypotheses", "jpegUnsupportedCandidates",
        )
        result = {name: usage[name] for name in fields if name in usage}
        result["jpegEligibleRanges"] = sorted(
            [list(map(int, item)) for item in usage.get("jpegEligibleRanges", ())],
        )
        result["jpegSignatureOffsets"] = sorted(
            int(item) for item in usage.get("jpegSignatureOffsets", ())
        )
        return result

    @staticmethod
    def _raw_checkpoint_owner(volume):
        return int(volume.partition_number), int(volume.partition_offset)

    @staticmethod
    def _flush_latest_checkpoint(checkpoint, checkpoint_callback):
        if checkpoint is not None and checkpoint_callback is not None:
            checkpoint_callback(checkpoint, force=True)

    @staticmethod
    def _unavailable_validation_summary(exc):
        return {
            "coverageStatus": "unavailable",
            "assessment": "inconclusive",
            "bytesRead": 0,
            "sizeBytes": 0,
            "readErrorCount": 0,
            "partitionCount": 0,
            "ntfsVolumeCount": 0,
            "deletedMftRecordCount": 0,
            "orphanedFileRecordCount": 0,
            "unsupportedFilesystems": [],
            "validationError": f"{type(exc).__name__}: {exc}",
        }
