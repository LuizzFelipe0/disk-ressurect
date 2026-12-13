"""Publish PNG hypotheses and carry the signature window across catalog pages."""

import hashlib
from dataclasses import replace

from infrastructure.carving.content_carver import CarvedContent
from modules.catalog.entities import PngSignatureOutcome


RESOURCE_STOPS = frozenset({
    "combination_limit", "cumulative_combination_limit", "read_limit", "cumulative_read_limit",
    "time_limit", "cumulative_time_limit", "memory_limit", "cumulative_memory_limit",
})


def reconstruct_png_window(
    disk, candidate_catalog, carving, ranges, *, ranges_truncated,
    volume_start, volume_end, cluster_size, progress, retained_png_fragment_candidates,
    allocation_status="free",
):
    signature_offsets = carving.png_signature_offsets
    from infrastructure.carving.png_idat_fragment_reconstructor import (
        PNGIDATFragmentReconstructor,
    )
    reconstruction_index = progress.reconstruction_next_index
    reconstruction_batch = tuple(signature_offsets[
        reconstruction_index:
        reconstruction_index + PNGIDATFragmentReconstructor.MAX_SIGNATURES
    ])
    signatures = tuple(
        offset for offset in reconstruction_batch
        if not any(item.offset == offset and item.extension == ".png" for item in carving.files)
    )
    reconstructor = PNGIDATFragmentReconstructor(
        disk, volume_start=volume_start, volume_end=volume_end,
        cluster_size=cluster_size,
    )
    if signatures:
        reconstruction = reconstructor.reconstruct(
            signatures,
            ranges,
            prior_combinations=progress.reconstruction_combinations,
            prior_bytes_read=progress.reconstruction_bytes_read,
            prior_elapsed_seconds=(
                progress.reconstruction_elapsed_seconds
            ),
            prior_retained_bytes=(
                progress.reconstruction_retained_bytes
            ),
        )
    else:
        from infrastructure.carving.png_idat_fragment_reconstructor import (
            PNGReconstructionResult,
        )
        reconstruction = PNGReconstructionResult((), 0, 0, 0, 0, 0.0, 0, "search_exhausted")
    candidate_catalog.add(
        reconstruction.candidates,
        ("Lost_Files_DeepScan", "PNGFragmentHypotheses"),
        allocation_status=allocation_status,
    )
    if reconstruction.stop_reason == "search_exhausted":
        reconstruction_outcomes = tuple(
            PngSignatureOutcome(
                offset,
                "ambiguous" if sum(
                    (item.evidence or {}).get("signatureOffset") == offset
                    for item in reconstruction.candidates
                ) > 1 else "hypothesis" if any(
                    (item.evidence or {}).get("signatureOffset") == offset
                    for item in reconstruction.candidates
                ) else "completed",
                "search_exhausted",
            )
            for offset in reconstruction_batch
        )
        next_reconstruction_index = reconstruction_index + len(reconstruction_batch)
        reconstruction_stop_reason = "pending"
    else:
        reconstruction_outcomes = tuple(
            PngSignatureOutcome(offset, "resource_limited", reconstruction.stop_reason)
            for offset in reconstruction_batch
        )
        next_reconstruction_index = reconstruction_index
        reconstruction_stop_reason = reconstruction.stop_reason
    progress = replace(
        progress,
        reconstruction_next_index=next_reconstruction_index,
        reconstruction_outcomes=(
            progress.reconstruction_outcomes
            + reconstruction_outcomes
        ),
        reconstruction_bytes_read=(
            progress.reconstruction_bytes_read
            + reconstruction.bytes_read
        ),
        reconstruction_combinations=(
            progress.reconstruction_combinations
            + reconstruction.combinations
        ),
        reconstruction_elapsed_seconds=(
            progress.reconstruction_elapsed_seconds
            + reconstruction.elapsed_seconds
        ),
        reconstruction_retained_bytes=(
            progress.reconstruction_retained_bytes
            + sum(len(item.data) for item in reconstruction.candidates)
        ),
        reconstruction_signatures_considered=(
            progress.reconstruction_signatures_considered
            + (len(reconstruction_batch)
               if reconstruction.stop_reason == "search_exhausted" else 0)
        ),
        reconstruction_stop_reason=(
            reconstruction_stop_reason
            if reconstruction_stop_reason in RESOURCE_STOPS else "pending"
        ),
    )
    reconstruction_summary = {
        "enabled": True,
        "strategy": "aligned_complete_idat_chunks",
        "signaturesSeen": progress.discovered_signatures,
        "signaturesExamined": progress.reconstruction_signatures_considered,
        "signatureDiscoveryComplete": (
            not carving.scan_limit_reached
            and not carving.png_signature_set_truncated
            and not ranges_truncated
            and (carving.checkpoint is None
                 or carving.checkpoint.range_index >= len(ranges))
        ),
        "discoveryBytesRead": progress.discovery_bytes_read,
        "candidatesFound": (
            len(retained_png_fragment_candidates) + len(reconstruction.candidates)
        ),
        "structuralHypotheses": (
            len(retained_png_fragment_candidates) + len(reconstruction.candidates)
        ),
        "signaturesRejected": (
            sum(item.status == "completed"
                for item in progress.reconstruction_outcomes)
        ),
        "combinationsEvaluated": progress.reconstruction_combinations,
        "bytesRead": progress.reconstruction_bytes_read,
        "elapsedSeconds": progress.reconstruction_elapsed_seconds,
        "retainedBytesEstimate": reconstruction.retained_bytes_estimate,
        "retainedMemoryDefinition": (
            "Estimated search frontier, compressed payloads, hypotheses and "
            "metadata plus an 8 MiB transient validation buffer allowance; not RSS"
        ),
        "stopReason": (
            "resource_limited_search"
            if progress.reconstruction_stop_reason != "pending"
            else "search_exhausted"
            if progress.reconstruction_next_index
            >= len(signature_offsets)
            and not carving.png_signature_set_truncated
            and not carving.scan_limit_reached
            and not ranges_truncated
            else "signature_limit"
            if progress.reconstruction_next_index
            < len(signature_offsets)
            else "signature_page_pending"
        ),
        "nextSignatureIndex": progress.reconstruction_next_index,
        "searchScope": (
            "Up to four observed PNG signatures; complete IDAT chunks at cluster-aligned "
            "starts within the trusted free ranges; up to four IDAT chunks plus IEND"
        ),
        "integrity": "unknown_without_independent_original_hash",
        "limits": {
            "combinationsPerPass": PNGIDATFragmentReconstructor.PAIRS_PER_PASS,
            "passes": PNGIDATFragmentReconstructor.MAX_PASSES,
            "combinations": PNGIDATFragmentReconstructor.PAIRS_PER_PASS
            * PNGIDATFragmentReconstructor.MAX_PASSES,
            "bytesReadPerPass": PNGIDATFragmentReconstructor.READS_PER_PASS,
            "bytesRead": PNGIDATFragmentReconstructor.READS_PER_PASS
            * PNGIDATFragmentReconstructor.MAX_PASSES,
            "candidateBytes": PNGIDATFragmentReconstructor.MAX_CANDIDATE_BYTES,
            "secondsPerPass": PNGIDATFragmentReconstructor.SECONDS_PER_PASS,
            "seconds": PNGIDATFragmentReconstructor.SECONDS_PER_PASS
            * PNGIDATFragmentReconstructor.MAX_PASSES,
            "retainedBytes": PNGIDATFragmentReconstructor.RETAINED_BYTES,
        },
    }
    status_counts = {}
    for candidate in (*retained_png_fragment_candidates, *reconstruction.candidates):
        status = (candidate.evidence or {}).get("hypothesisStatus", "unknown")
        status_counts[status] = status_counts.get(status, 0) + 1
    reconstruction_summary["hypothesesByStatus"] = status_counts
    return progress, reconstruction_summary


def reconstruct_png_payload_fragments(
    disk, candidate_catalog, signature_offsets, ranges, *,
    volume_start, volume_end, cluster_size, source, volume, source_id,
    source_resolver, ranges_complete, cancelled=None,
    allocation_status="free",
):
    """Run the accepted, single-cut PNG payload search on trusted scan ranges."""
    from dataclasses import asdict
    from infrastructure.carving.png_idat_payload_fragment_reconstructor import (
        PNGIDATPayloadFragmentReconstructor, PNGIDATPayloadSearchLimits,
    )

    summary = {
        "enabled": True,
        "strategy": "single_cluster_aligned_idat_payload_cut",
        "status": "not_run",
        "classification": "inconclusive_search",
        "stopReason": "signature_discovery_incomplete",
        "signaturesSeen": len(signature_offsets),
        "cutsConsidered": 0,
        "continuationOffsetsConsidered": 0,
        "combinationsEvaluated": 0,
        "candidateEvaluations": 0,
        "constraintRejections": 0,
        "structuralRejections": 0,
        "structuralHypotheses": 0,
        "catalogCandidatesAdded": 0,
        "pendingCombinations": None,
        "bytesRead": 0,
        "uniqueBytesRead": 0,
        "readOperations": 0,
        "elapsedSeconds": 0.0,
        "retainedBytesEstimate": 0,
        "retainedMemoryDefinition": (
            "Search frontier, candidate byte strings, hypotheses and metadata; not process RSS"
        ),
        "integrity": "unknown_without_independent_original_hash",
    }
    if cancelled is not None and cancelled():
        summary.update(status="stopped", classification="cancelled", stopReason="cancelled")
        return summary
    if not ranges_complete:
        return summary
    summary["stopReason"] = "no_png_signatures" if not signature_offsets else "search_pending"
    if not signature_offsets:
        summary["status"] = "complete"
        summary["classification"] = "rejected"
        summary["stopReason"] = "no_png_signatures"
        summary["pendingCombinations"] = 0
        return summary

    def identity_is_current(expected_source_id):
        try:
            if expected_source_id != source_id:
                return False
            if source.source_type == "physical_disk" and source_resolver is not None:
                return source_resolver(volume.disk_number).source_id == source_id
            validate_source = getattr(disk, "validate_source", None)
            return callable(validate_source) and validate_source() == source_id
        except Exception:
            return False

    if not identity_is_current(source_id):
        summary["stopReason"] = "source_identity_unavailable_or_changed"
        summary["classification"] = "error"
        summary["status"] = "stopped"
        return summary

    limits = PNGIDATPayloadSearchLimits()
    result = PNGIDATPayloadFragmentReconstructor(
        disk,
        source_identity=source_id,
        volume_start=volume_start,
        volume_end=volume_end,
        cluster_size=cluster_size,
        identity_validator=identity_is_current,
        limits=limits,
        cancelled=cancelled or (lambda: False),
    ).search(signature_offsets, ranges)
    accepted = tuple(
        CarvedContent(
            offset=item.signature_offset,
            extension=".png",
            data=item.data,
            strategy="png_fragment_reconstruction",
            evidence={
                **item.evidence,
                "eligibleRanges": result.eligible_ranges,
            },
        )
        for item in result.hypotheses
        if result.classification == "unique_structural_hypothesis_in_scope"
        and result.stop_reason == "search_exhausted"
    )
    candidates_added = candidate_catalog.add(
        accepted,
        ("Lost_Files_DeepScan", "PNGFragmentHypotheses"),
        allocation_status=allocation_status,
    )
    summary.update({
        "status": "complete" if result.stop_reason == "search_exhausted" else "stopped",
        "classification": result.classification,
        "stopReason": result.stop_reason,
        "signaturesExamined": len(result.signature_offsets),
        "cutsConsidered": result.cuts_considered,
        "continuationOffsetsConsidered": result.continuation_offsets_considered,
        "combinationsEvaluated": result.combinations,
        "candidateEvaluations": result.candidate_evaluations,
        "constraintRejections": result.constraint_rejections,
        "structuralRejections": result.structural_rejections,
        "structuralHypotheses": len(result.hypotheses),
        "catalogCandidatesAdded": candidates_added,
        "pendingCombinations": result.pending_combinations,
        "bytesRead": result.bytes_read,
        "uniqueBytesRead": result.unique_bytes_read,
        "readOperations": result.read_operations,
        "elapsedSeconds": result.elapsed_seconds,
        "retainedBytesEstimate": result.retained_bytes_estimate,
        "searchScope": (
            "One cluster-aligned cut inside one IDAT payload and one continuation, "
            "using observed signatures and the current trusted-free ranges"
        ),
        "limits": asdict(result.limits),
    })
    return summary


def finish_png_window(
    carving, progress, summary, *, raw_scan_complete, session_scoped, checkpoint_callback,
):
    """Advance only a finished signature window and preserve cumulative search costs."""
    offsets = carving.png_signature_offsets
    page_complete = (
        progress is None
        or progress.reconstruction_next_index >= len(offsets)
        or progress.reconstruction_stop_reason != "pending"
    )
    limited = progress is not None and progress.reconstruction_stop_reason in RESOURCE_STOPS
    truncated = carving.png_signature_set_truncated
    if session_scoped and page_complete and not limited and offsets and carving.checkpoint is not None:
        checkpoint = None
        if not raw_scan_complete:
            checkpoint = replace(
                carving.checkpoint, png_signature_offsets=(), png_signature_set_truncated=False,
            )
            progress = replace(
                progress,
                signature_window_identity=hashlib.sha256(b"[]").hexdigest(),
                window_signature_count=0,
                completed_windows=progress.completed_windows + 1,
                reconstruction_next_index=0,
                reconstruction_outcomes=(),
                reconstruction_stop_reason="pending",
            )
        truncated = False
        if checkpoint_callback is not None:
            checkpoint_callback(checkpoint)
        summary["resumeAvailable"] = checkpoint is not None

    if limited:
        summary["stopReason"] = "resource_limit"
    elif session_scoped and progress is not None and (
        progress.reconstruction_next_index < progress.window_signature_count or not raw_scan_complete
    ):
        summary["stopReason"] = "advanced_recovery_pending"
    if "pngFragmentReconstruction" in summary:
        summary["pngFragmentReconstruction"]["signatureDiscoveryComplete"] = raw_scan_complete
        summary["pngFragmentReconstruction"]["signatureSetTruncated"] = truncated
    return progress
