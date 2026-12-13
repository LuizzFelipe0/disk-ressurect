"""Bounded JPEG catalog reconstruction and EXIF component publication."""

import hashlib
import sys
import time
import uuid
from dataclasses import dataclass

from infrastructure.carving.content_carver import CarvedContent
from infrastructure.carving.jpeg_fragment_reconstructor import (
    JPEGFragmentReconstructor, JPEGFragmentReference, JPEGReconstructionLimits,
)
from infrastructure.formats.jpeg.exif_thumbnail import (
    ExifThumbnailLimits, extract_exif_jpeg_thumbnail,
)


@dataclass(frozen=True)
class JpegCatalogLimits:
    signatures: int
    work_units: int
    source_bytes: int
    read_operations: int
    candidate_bytes: int
    seconds: float
    retained_bytes: int


class _JPEGSourceAdapter:
    """Expose a bounded disk reader through the JPEG validators' source contract."""

    def __init__(self, disk, source_identity, identity_validator):
        self.disk = disk
        self.size = int(getattr(disk, "size", getattr(disk, "size_bytes", 0)))
        self.source_identity = str(source_identity)
        self.identity_validator = identity_validator

    @property
    def identity(self):
        try:
            return (self.source_identity if self.identity_validator(self.source_identity)
                    else "")
        except Exception:
            return ""

    def read_at(self, offset, size):
        return self.disk.read_at(offset, size)


def _collect_inputs(usage, ranges, carving, catalog_limits):
    """Charge only growth of the distinct ranges and signatures retained across pages."""
    defaults = {
        "jpegSignaturesSeen": 0, "jpegSignaturesExamined": 0,
        "jpegTwoExtentHypotheses": 0, "jpegThreeExtentHypotheses": 0,
        "jpegUnsupportedCandidates": 0,
        "jpegWorkUnits": 0, "jpegSourceBytes": 0,
        "jpegReadOperations": 0, "jpegElapsedSeconds": 0.0,
        "jpegRetainedBytes": 0, "jpegHypotheses": 0,
        "jpegCandidatesAdded": 0, "jpegStopReason": "pending",
        "jpegSignatureDiscoveryTruncated": False,
        "jpegSignatureHistoryComplete": True,
        "jpegInputStateBytes": 0,
        "jpegExifParentsExamined": 0,
    }
    for name, default in defaults.items():
        usage.setdefault(name, default)
    eligible_ranges = usage.setdefault("jpegEligibleRanges", set())
    signature_offsets = usage.setdefault("jpegSignatureOffsets", set())
    if not isinstance(eligible_ranges, set) or not isinstance(signature_offsets, set):
        raise ValueError("JPEG operation state is invalid")
    eligible_range_limit_hit = False
    for start, end in ranges:
        item = (int(start), int(end))
        if item in eligible_ranges:
            continue
        if len(eligible_ranges) >= JPEGFragmentReconstructor.MAX_ELIGIBLE_RANGES:
            eligible_range_limit_hit = True
            break
        eligible_ranges.add(item)
    for offset in carving.jpeg_signature_offsets:
        value = int(offset)
        if value in signature_offsets:
            continue
        if len(signature_offsets) >= catalog_limits.signatures:
            usage["jpegSignatureDiscoveryTruncated"] = True
            break
        signature_offsets.add(value)
    usage["jpegSignaturesSeen"] = len(signature_offsets)
    usage["jpegSignatureDiscoveryTruncated"] = bool(
        usage["jpegSignatureDiscoveryTruncated"] or carving.jpeg_signature_set_truncated
    )
    input_state_bytes = (
        sys.getsizeof(eligible_ranges)
        + sum(sys.getsizeof(item) + sum(sys.getsizeof(value) for value in item)
              for item in eligible_ranges)
        + sys.getsizeof(signature_offsets)
        + sum(sys.getsizeof(value) for value in signature_offsets)
    )
    state_growth = max(0, input_state_bytes - int(usage["jpegInputStateBytes"]))
    usage["jpegInputStateBytes"] = input_state_bytes
    usage["jpegRetainedBytes"] += state_growth
    return tuple(sorted(eligible_ranges)), signature_offsets, eligible_range_limit_hit


def _recover_thumbnails(
    jpeg_source, carving, eligible_ranges, candidate_catalog, usage, catalog_limits,
    cancelled, phase_callback=None, allocation_status="free",
):
    accepted_thumbnails = []
    thumbnail_results = []
    phase_reported = False
    for item in carving.files:
        if item.extension.casefold() not in {".jpg", ".jpeg"}:
            continue
        if usage["jpegExifParentsExamined"] >= catalog_limits.signatures:
            break
        if cancelled is not None and cancelled():
            usage["jpegStopReason"] = "cancelled"
            break
        if not any(low <= item.offset and item.offset + item.size_bytes <= high
                   for low, high in eligible_ranges):
            continue
        if not phase_reported and phase_callback is not None:
            phase_callback("jpeg_exif_thumbnails", 0, 0)
            phase_reported = True
        remaining_bytes = catalog_limits.source_bytes - usage["jpegSourceBytes"]
        remaining_ops = catalog_limits.read_operations - usage["jpegReadOperations"]
        remaining_time = catalog_limits.seconds - usage["jpegElapsedSeconds"]
        remaining_memory = catalog_limits.retained_bytes - usage["jpegRetainedBytes"]
        if min(remaining_bytes, remaining_ops, remaining_memory) <= 0 or remaining_time <= 0:
            usage["jpegStopReason"] = "resource_limit"
            break
        exif_limits = ExifThumbnailLimits(
            max_parent_bytes=min(2 * 1024 * 1024, remaining_bytes),
            max_component_bytes=min(256 * 1024, remaining_memory),
            max_source_bytes=min(2 * 1024 * 1024, remaining_bytes),
            max_read_operations=min(128, remaining_ops),
            max_retained_bytes=min(16 * 1024 * 1024, remaining_memory),
            max_seconds=min(2.0, remaining_time),
        )
        result = extract_exif_jpeg_thumbnail(
            jpeg_source,
            item.offset,
            limits=exif_limits,
            cancelled=cancelled,
        )
        thumbnail_results.append(result)
        usage["jpegExifParentsExamined"] += 1
        usage["jpegSourceBytes"] += result.requested_source_bytes
        usage["jpegReadOperations"] += result.read_operations
        usage["jpegElapsedSeconds"] += result.elapsed_seconds
        usage["jpegRetainedBytes"] = max(
            usage["jpegRetainedBytes"], result.peak_transient_bytes_estimate,
        )
        source_range = result.component_source_range
        if (result.status != "extracted" or source_range is None
                or result.component_size <= 0):
            if result.status in {"cancelled", "resource_limited", "source_changed", "error"}:
                usage["jpegStopReason"] = result.reason
                break
            continue
        start, end = source_range
        if (end - start != result.component_size
                or not any(low <= start and end <= high for low, high in eligible_ranges)):
            thumbnail_results[-1] = result
            continue
        evidence = {
            "strategy": "jpeg_exif_thumbnail",
            "searchId": uuid.uuid4().hex,
            "signatureOffset": item.offset,
            "parentSourceRange": (item.offset, item.offset + item.size_bytes),
            "sourceRanges": ((start, end),),
            "orderedFragments": ({
                "logicalOffset": 0,
                "physicalOffset": start,
                "length": end - start,
            },),
            "eligibleRanges": eligible_ranges,
            "candidateSha256": result.sha256,
            "searchComplete": True,
            "searchClassification": "unique_referenced_component_in_scope",
            "validation": result.component_validation,
            "metadataAssociation": result.metadata_association,
            "parentCompleteness": result.parent_completeness,
            "historicalIntegrity": "unknown",
        }
        accepted_thumbnails.append(CarvedContent(
            start, ".jpg", result.data,
            strategy="jpeg_exif_thumbnail", evidence=evidence,
        ))
        usage["jpegRetainedBytes"] = max(
            usage["jpegRetainedBytes"],
            usage["jpegRetainedBytes"] + len(result.data),
        )
    if accepted_thumbnails:
        added = candidate_catalog.add(
            accepted_thumbnails,
            ("Lost_Files_DeepScan", "JPEGThumbnails"),
            allocation_status=allocation_status,
        )
        usage["jpegCandidatesAdded"] += added
        usage["jpegRetainedBytes"] += sum(len(item.data) for item in accepted_thumbnails)
    return thumbnail_results


def _recover_fragments(
    jpeg_source, signature_offsets, eligible_ranges, candidate_catalog, usage, catalog_limits,
    cancelled, *, volume_start, volume_end, cluster_size, source_id,
    allocation_status="free",
):
    search_offsets = tuple(sorted(signature_offsets))
    fragment_candidates = []
    search_outcomes = []
    search_stopped = str(usage["jpegStopReason"]) != "pending"
    for signature_index, signature_offset in enumerate(search_offsets):
        if search_stopped:
            break
        if cancelled is not None and cancelled():
            usage["jpegStopReason"] = "cancelled"
            search_stopped = True
            break
        usage["jpegSignaturesExamined"] += 1
        task_hypotheses = []
        task_results = []
        for strategy_index, strategy_name in enumerate(("two_extent", "three_extent")):
            tasks_left = max(
                1,
                (len(search_offsets) - signature_index) * (2 - strategy_index),
            )
            remaining_work = catalog_limits.work_units - usage["jpegWorkUnits"]
            remaining_bytes = catalog_limits.source_bytes - usage["jpegSourceBytes"]
            remaining_ops = catalog_limits.read_operations - usage["jpegReadOperations"]
            remaining_time = catalog_limits.seconds - usage["jpegElapsedSeconds"]
            remaining_memory = catalog_limits.retained_bytes - usage["jpegRetainedBytes"]
            if (min(remaining_work, remaining_bytes, remaining_ops, remaining_memory) <= 0
                    or remaining_time <= 0):
                usage["jpegStopReason"] = "resource_limit"
                search_stopped = True
                break
            limits = JPEGReconstructionLimits(
                max_candidate_work_units=max(1, remaining_work // tasks_left),
                max_source_bytes=max(1, remaining_bytes // tasks_left),
                max_read_operations=max(1, remaining_ops // tasks_left),
                max_candidate_bytes=catalog_limits.candidate_bytes,
                max_seconds=max(0.001, remaining_time / tasks_left),
                max_retained_bytes=max(1, remaining_memory // tasks_left),
            )
            reconstructor = JPEGFragmentReconstructor(
                jpeg_source,
                source_identity=source_id,
                volume_start=volume_start,
                volume_end=volume_end,
                cluster_size=cluster_size,
                limits=limits,
                cancelled=cancelled,
            )
            if strategy_name == "two_extent":
                result = reconstructor.reconstruct(
                    signature_offset=signature_offset,
                    eligible_ranges=eligible_ranges,
                )
            else:
                result = reconstructor.reconstruct_three_extents(
                    signature_offset=signature_offset,
                    eligible_ranges=eligible_ranges,
                )
            task_results.append(result)
            if strategy_name == "two_extent":
                usage["jpegTwoExtentHypotheses"] += len(result.hypotheses)
            else:
                usage["jpegThreeExtentHypotheses"] += len(result.hypotheses)
            usage["jpegUnsupportedCandidates"] += result.unsupported_candidates
            usage["jpegWorkUnits"] += result.candidate_work_units
            usage["jpegSourceBytes"] += result.requested_bytes
            usage["jpegReadOperations"] += result.source_read_operations
            usage["jpegElapsedSeconds"] += result.elapsed_seconds
            usage["jpegRetainedBytes"] = max(
                usage["jpegRetainedBytes"],
                usage["jpegRetainedBytes"] + result.peak_transient_bytes_estimate,
                result.retained_bytes_estimate,
            )
            task_hypotheses.extend(result.hypotheses)
            if result.stop_reason == "ambiguous":
                usage["jpegStopReason"] = "ambiguous"
                search_stopped = True
                break
            elif result.stop_reason != "search_exhausted":
                usage["jpegStopReason"] = result.stop_reason
                search_stopped = True
                break
        distinct = {}
        for hypothesis in task_hypotheses:
            normalized_fragments = []
            for item in hypothesis.fragments:
                if (normalized_fragments
                        and normalized_fragments[-1].physical_offset
                        + normalized_fragments[-1].physical_length == item.physical_offset
                        and normalized_fragments[-1].logical_offset
                        + normalized_fragments[-1].physical_length == item.logical_offset):
                    previous = normalized_fragments[-1]
                    normalized_fragments[-1] = JPEGFragmentReference(
                        previous.physical_offset,
                        previous.physical_length + item.physical_length,
                        previous.logical_offset,
                    )
                else:
                    normalized_fragments.append(item)
            normalized_fragments = tuple(normalized_fragments)
            ordered_ranges = tuple(
                (item.physical_offset, item.physical_offset + item.physical_length)
                for item in normalized_fragments
            )
            key = (hashlib.sha256(hypothesis.data).hexdigest(), ordered_ranges)
            distinct[key] = (hypothesis, normalized_fragments)
        usage["jpegHypotheses"] += len(distinct)
        search_outcomes.append({
            "signatureOffset": signature_offset,
            "classification": (
                "ambiguous" if len(distinct) > 1 else
                "ambiguous" if any(item.stop_reason == "ambiguous" for item in task_results) else
                "unique_structural_hypothesis_in_scope" if len(distinct) == 1
                and not search_stopped else
                "no_hypothesis" if not distinct and not search_stopped
                else "inconclusive_search"
            ),
            "twoExtentStopReason": (
                task_results[0].stop_reason if task_results else "not_run"
            ),
            "threeExtentStopReason": (
                task_results[1].stop_reason if len(task_results) > 1 else "not_run"
            ),
            "hypotheses": len(distinct),
        })
        if len(distinct) > 1:
            usage["jpegStopReason"] = "ambiguous"
            search_stopped = True
            continue
        if len(distinct) == 1 and not search_stopped:
            hypothesis, normalized_fragments = next(iter(distinct.values()))
            if (usage["jpegRetainedBytes"] + len(hypothesis.data)
                    > catalog_limits.retained_bytes):
                usage["jpegStopReason"] = "retained_memory_limit"
                search_stopped = True
                continue
            ordered_ranges = tuple(
                (item.physical_offset, item.physical_offset + item.physical_length)
                for item in normalized_fragments
            )
            evidence = {
                "strategy": "jpeg_fragment_reconstruction",
                "searchId": uuid.uuid4().hex,
                "signatureOffset": signature_offset,
                "sourceRanges": ordered_ranges,
                "orderedFragments": tuple({
                    "logicalOffset": item.logical_offset,
                    "physicalOffset": item.physical_offset,
                    "length": item.physical_length,
                } for item in normalized_fragments),
                "eligibleRanges": eligible_ranges,
                "candidateSha256": hashlib.sha256(hypothesis.data).hexdigest(),
                "searchComplete": True,
                "searchClassification": "unique_structural_hypothesis_in_scope",
                "validation": "baseline_entropy_valid",
                "extentCount": len(normalized_fragments),
                "historicalIntegrity": "unknown",
            }
            fragment_candidates.append(CarvedContent(
                signature_offset, ".jpg", hypothesis.data,
                strategy="jpeg_fragment_reconstruction", evidence=evidence,
            ))
            usage["jpegRetainedBytes"] += len(hypothesis.data)
    if usage["jpegStopReason"] in {"pending", "search_exhausted"}:
        usage["jpegStopReason"] = "search_exhausted"
    if not search_stopped and len(search_outcomes) == len(search_offsets):
        usage["jpegStopReason"] = "search_exhausted"
    if usage["jpegStopReason"] == "search_exhausted" and fragment_candidates:
        added = candidate_catalog.add(
            fragment_candidates,
            ("Lost_Files_DeepScan", "JPEGFragmentHypotheses"),
            allocation_status=allocation_status,
        )
        usage["jpegCandidatesAdded"] += added
    return search_outcomes, fragment_candidates


def _scope(carving, ranges, ranges_truncated, page):
    pending = int(page.get(
        "reconstructionPendingRangeCount", page.get("pendingRangeCount", 0),
    ))
    if (carving.scan_limit_reached or carving.candidate_limit_reached
            or carving.file_count_limit_reached or carving.retained_bytes_limit_reached
            or ranges_truncated):
        return False, False
    complete = (
        not carving.jpeg_signature_set_truncated
        and not page.get("truncated", False)
        and pending == 0
        and bool(page.get(
            "reconstructionScopeComplete", page.get("collectionScopeComplete", True),
        ))
        and (carving.checkpoint is None or carving.checkpoint.range_index >= len(ranges))
    )
    return pending > 0, complete


def reconstruct_jpeg_candidates(
    disk, candidate_catalog, carving, ranges, *, catalog_limits: JpegCatalogLimits,
    source_resolver, ranges_truncated,
    volume_start, volume_end, cluster_size, source, volume, source_id,
    operation_budget, cancelled, range_page_progress, phase_callback=None,
    allocation_status="free",
):
    """Run one aggregate-bounded advanced JPEG operation on trusted free ranges."""
    scope_pending, scope_complete = _scope(carving, ranges, ranges_truncated, range_page_progress or {})
    usage = operation_budget if isinstance(operation_budget, dict) else {}
    eligible_ranges, signature_offsets, eligible_range_limit_hit = _collect_inputs(
        usage, ranges, carving, catalog_limits,
    )
    summary = {
        "enabled": True,
        "status": "not_run",
        "classification": "inconclusive_search",
        "stopReason": "range_scope_incomplete",
        "scopeComplete": bool(scope_complete),
        "signatureDiscoveryComplete": bool(
            scope_complete and not usage["jpegSignatureDiscoveryTruncated"]
        ),
        "eligibleSignatures": len(signature_offsets),
        "signaturesExamined": int(usage["jpegSignaturesExamined"]),
        "unexaminedSignatures": max(
            0, len(signature_offsets) - int(usage["jpegSignaturesExamined"]),
        ),
        "twoExtentHypotheses": 0,
        "threeExtentHypotheses": 0,
        "unsupportedCandidates": int(usage["jpegUnsupportedCandidates"]),
        "structuralHypotheses": int(usage["jpegHypotheses"]),
        "catalogCandidatesAdded": int(usage["jpegCandidatesAdded"]),
        "bytesRead": int(usage["jpegSourceBytes"]),
        "readOperations": int(usage["jpegReadOperations"]),
        "candidateWorkUnits": int(usage["jpegWorkUnits"]),
        "elapsedSeconds": float(usage["jpegElapsedSeconds"]),
        "retainedBytesEstimate": int(usage["jpegRetainedBytes"]),
        "retainedMemoryDefinition": (
            "Eligible range/signature sets, reconstructor retained state and accepted "
            "candidate buffers during catalog construction; excludes process RSS and "
            "ordinary carver buffers"
        ),
        "limits": {
            "maxSignatures": catalog_limits.signatures,
            "candidateWorkUnits": catalog_limits.work_units,
            "sourceReadBytes": catalog_limits.source_bytes,
            "sourceReadOperations": catalog_limits.read_operations,
            "candidateBytes": catalog_limits.candidate_bytes,
            "seconds": catalog_limits.seconds,
            "retainedBytes": catalog_limits.retained_bytes,
        },
        "integrity": "unknown",
        "historicalAttribution": "unknown",
    }

    if eligible_range_limit_hit:
        summary.update(status="stopped", stopReason="eligible_range_limit")
        usage["jpegStopReason"] = "eligible_range_limit"
        return summary
    if cancelled is not None and cancelled():
        usage["jpegStopReason"] = "cancelled"
        summary.update(status="stopped", classification="cancelled", stopReason="cancelled")
        return summary
    if (len(eligible_ranges) > JPEGFragmentReconstructor.MAX_ELIGIBLE_RANGES
            or any(start < volume_start or end > volume_end or end <= start
                   for start, end in eligible_ranges)):
        summary.update(status="stopped", stopReason="eligible_range_limit")
        usage["jpegStopReason"] = "eligible_range_limit"
        return summary
    if not usage["jpegSignatureHistoryComplete"]:
        summary.update(
            status="stopped",
            classification="inconclusive_search",
            stopReason="signature_history_incomplete",
            scopeComplete=False,
            signatureDiscoveryComplete=False,
        )
        usage["jpegStopReason"] = "signature_history_incomplete"
        return summary
    if not scope_complete:
        if scope_pending:
            summary.update(status="pending", stopReason="range_page_pending")
        else:
            summary.update(status="stopped", stopReason=(
                "signature_limit" if usage["jpegSignatureDiscoveryTruncated"]
                else "range_scope_incomplete"
            ))
            usage["jpegStopReason"] = summary["stopReason"]
        return summary
    if usage["jpegSignatureDiscoveryTruncated"]:
        summary.update(status="stopped", stopReason="signature_limit")
        usage["jpegStopReason"] = "signature_limit"
        return summary
    if len(signature_offsets) > catalog_limits.signatures:
        summary.update(status="stopped", stopReason="signature_limit")
        summary["unexaminedSignatures"] = len(signature_offsets)
        usage["jpegStopReason"] = "signature_limit"
        return summary

    def identity_is_current(expected_identity):
        if expected_identity != source_id:
            return False
        try:
            if source.source_type == "physical_disk" and source_resolver is not None:
                if source_resolver(volume.disk_number).source_id != source_id:
                    return False
            validate_source = getattr(disk, "validate_source", None)
            if callable(validate_source):
                return validate_source() == source_id
            return source.source_type == "physical_disk" and source_resolver is not None
        except Exception:
            return False

    jpeg_source = _JPEGSourceAdapter(disk, source_id, identity_is_current)
    if not identity_is_current(source_id):
        summary.update(status="stopped", stopReason="source_identity_changed")
        usage["jpegStopReason"] = "source_identity_changed"
        return summary

    started = time.monotonic()
    thumbnail_results = _recover_thumbnails(
        jpeg_source, carving, eligible_ranges, candidate_catalog, usage,
        catalog_limits, cancelled, phase_callback, allocation_status,
    )
    search_outcomes, fragment_candidates = _recover_fragments(
        jpeg_source, signature_offsets, eligible_ranges, candidate_catalog, usage, catalog_limits,
        cancelled, volume_start=volume_start, volume_end=volume_end,
        cluster_size=cluster_size, source_id=source_id,
        allocation_status=allocation_status,
    )
    elapsed_this_call = max(0.0, time.monotonic() - started)
    # The operation budget counts actual algorithm-reported times; this
    # wall-clock observation catches adapter and coordination overhead too.
    usage["jpegElapsedSeconds"] = max(
        usage["jpegElapsedSeconds"], elapsed_this_call,
    )
    if usage["jpegStopReason"] == "search_exhausted":
        classification = (
            "ambiguous" if any(item["classification"] == "ambiguous" for item in search_outcomes)
            else "unique_structural_hypothesis_in_scope" if fragment_candidates
            else "no_hypothesis"
        )
        status = "complete"
    elif usage["jpegStopReason"] == "ambiguous":
        classification, status = "ambiguous", "complete"
    elif usage["jpegStopReason"] in {"cancelled", "source_identity_changed"}:
        classification, status = usage["jpegStopReason"], "stopped"
    elif usage["jpegStopReason"] == "pending":
        classification, status = "no_hypothesis", "complete"
    else:
        classification, status = "inconclusive_search", "stopped"
    summary.update({
        "status": status,
        "classification": classification,
        "stopReason": usage["jpegStopReason"],
        "signaturesExamined": int(usage["jpegSignaturesExamined"]),
        "exifParentsExamined": int(usage["jpegExifParentsExamined"]),
        "unexaminedSignatures": max(
            0, len(signature_offsets) - int(usage["jpegSignaturesExamined"]),
        ),
        "structuralHypotheses": int(usage["jpegHypotheses"]),
        "twoExtentHypotheses": int(usage["jpegTwoExtentHypotheses"]),
        "threeExtentHypotheses": int(usage["jpegThreeExtentHypotheses"]),
        "unsupportedCandidates": int(usage["jpegUnsupportedCandidates"]),
        "catalogCandidatesAdded": int(usage["jpegCandidatesAdded"]),
        "bytesRead": int(usage["jpegSourceBytes"]),
        "readOperations": int(usage["jpegReadOperations"]),
        "candidateWorkUnits": int(usage["jpegWorkUnits"]),
        "elapsedSeconds": float(usage["jpegElapsedSeconds"]),
        "retainedBytesEstimate": int(usage["jpegRetainedBytes"]),
        "thumbnailOutcomes": [{
            "parentOffset": item.jpeg_offset,
            "status": item.status,
            "reason": item.reason,
            "componentRange": item.component_source_range,
            "componentSize": item.component_size,
            "validation": item.component_validation,
            "metadataAssociation": item.metadata_association,
            "historicalIntegrity": "unknown",
        } for item in thumbnail_results],
        "searchOutcomes": search_outcomes,
    })
    return summary
