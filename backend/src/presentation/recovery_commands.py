from modules.catalog.dto import FilePreviewRequestDto
from modules.recovery.dto import RecoveryRequestDto, RecoveryResultDto


def preview_file(payload, session, recovery_service):
    request = FilePreviewRequestDto.from_payload(payload)
    snapshot = session.require_snapshot()
    return recovery_service.preview_file(snapshot, session.get_node(request.node_id))


def extract(payload, session, recovery_service, progress, cancelled=None):
    request = RecoveryRequestDto.from_payload(payload)
    snapshot = session.require_snapshot()
    selected = [session.get_node(node_id) for node_id in request.selected_node_ids]
    excluded = [session.get_node(node_id) for node_id in request.excluded_node_ids]
    summary = recovery_service.extract_selection(
        snapshot=snapshot,
        selected_nodes=selected,
        excluded_nodes=excluded,
        output_directory=request.output_directory,
        extensions=request.extensions,
        min_file_size_kb=request.minimum_size_kb,
        progress_callback=progress,
        cancellation_requested=lambda: cancelled(request.operation_id) if cancelled and request.operation_id else False,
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
        cancelled=bool(getattr(summary, "cancelled", False)),
    ).to_dict()


def _current_source_validator(storage_service, expected_source_id):
    return lambda _source_id: bool(
        _source_id == expected_source_id
        and storage_service is not None
        and storage_service.is_source_current(expected_source_id)
    )


def expanded_discovery(payload, session, storage_service, cancelled):
    unknown = set(payload) - {"volumeId", "authorizeUnknownAllocation", "operationId"}
    if unknown:
        raise ValueError("expandedDiscovery contains unsupported fields")
    volume_id = payload.get("volumeId")
    if not isinstance(volume_id, str) or not volume_id:
        raise ValueError("volumeId must be a non-empty string")
    if payload.get("authorizeUnknownAllocation") is not True:
        raise ValueError("Unknown-allocation scanning requires explicit authorization")
    if storage_service is None:
        raise RuntimeError("Verified storage sources are unavailable")
    volume = session.get_volume(volume_id)
    source_id = session.get_volume_source_id(volume_id)
    snapshot = session.require_snapshot()
    if (not source_id or snapshot.source_id != source_id
            or session.catalog_volume_id != volume_id
            or snapshot.source is None):
        raise ValueError("Build a catalog for this verified source and partition first")
    source = snapshot.source
    if not storage_service.is_source_current(source_id):
        raise ValueError("Selected source identity changed; rescan before advanced discovery")
    start = int(volume.partition_offset)
    end = start + int(volume.partition_size)
    cluster_size = int(volume.cluster_size)
    if (start < 0 or end > int(source.size_bytes) or cluster_size <= 0
            or end <= start or (end - start) % cluster_size):
        raise ValueError("Selected partition geometry is invalid for bounded discovery")
    if not session.begin_advanced_discovery():
        raise ValueError("Expanded discovery already used for this catalog; rebuild before another bounded pass")
    from infrastructure.carving.expanded_physical_discovery import (
        ExpandedDiscoveryLimits, ExpandedPhysicalDiscovery,
    )
    reader = storage_service.open_reader(source)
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
            identity_validator=_current_source_validator(storage_service, source_id),
            cancelled=lambda: cancelled(operation_id),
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
        "scanElapsedSeconds": result.scan_elapsed_seconds,
        "preparationElapsedSeconds": max(
            0.0, result.elapsed_seconds - result.scan_elapsed_seconds,
        ),
    }


def partial_export(payload, session, storage_service, content_reference_store, recovery_service, cancelled):
    unknown = set(payload) - {"nodeId", "outputDirectory", "operationId"}
    if unknown:
        raise ValueError("partialExport contains unsupported fields")
    node_id = payload.get("nodeId")
    destination = payload.get("outputDirectory")
    if not isinstance(node_id, str) or not node_id:
        raise ValueError("nodeId must be a non-empty string")
    if not isinstance(destination, str) or not destination.strip():
        raise ValueError("Choose an output directory before partial export")
    if storage_service is None or content_reference_store is None:
        raise RuntimeError("Partial NTFS export dependencies are unavailable")
    snapshot = session.require_snapshot()
    node = session.get_node(node_id)
    if node.is_directory or node.candidate is None:
        raise ValueError("Select one file candidate for partial export")
    if node.candidate.source_id != snapshot.source_id:
        raise ValueError("Selected candidate does not belong to the current source")
    if not storage_service.is_source_current(snapshot.source_id):
        raise ValueError("Selected source identity changed; rebuild the catalog")
    from infrastructure.recovery.ntfs_partial_extent_exporter import NTFSPartialExtentExporter
    exporter = NTFSPartialExtentExporter(
        storage_service.open_reader,
        content_reference_store,
        lambda source, _disk: (
            source.source_id if storage_service.is_source_current(source.source_id) else None
        ),
        recovery_service.output_guard,
    )
    result = exporter.export(
        node.candidate, destination,
        cancelled=lambda: cancelled(str(payload.get("operationId", ""))),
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
