"""Accounting and stop decisions for bounded catalog continuation."""


def initial_budget(previous_progress):
    previous_jpeg = (previous_progress or {}).get("jpegBudget", {})
    budget = {
        "scanBaseline": int((previous_progress or {}).get("totalScanBytes", 0)),
        "scanThisOperation": 0,
        "candidateBaseline": int((previous_progress or {}).get(
            "totalCandidateBytesRead", 0,
        )),
        "candidateThisOperation": 0,
        "restoreBaseline": int((previous_progress or {}).get(
            "totalCandidateRestoreBytesRead", 0,
        )),
        "restoreThisOperation": 0,
        "jpegSignaturesSeen": 0,
        "jpegSignaturesExamined": 0,
        "jpegWorkUnits": 0,
        "jpegSourceBytes": 0,
        "jpegReadOperations": 0,
        "jpegElapsedSeconds": 0.0,
        "jpegRetainedBytes": 0,
        "jpegHypotheses": 0,
        "jpegCandidatesAdded": 0,
        "jpegStopReason": "pending",
    }
    # JPEG inputs and limits are session-scoped just like the physical cursor.
    # Restore only the bounded fields owned by the JPEG search; never reset them
    # merely because the owner requests a manual continuation.
    for key in (
        "jpegSignaturesSeen", "jpegSignaturesExamined", "jpegWorkUnits",
        "jpegSourceBytes", "jpegReadOperations", "jpegElapsedSeconds",
        "jpegRetainedBytes", "jpegHypotheses", "jpegCandidatesAdded",
        "jpegStopReason", "jpegSignatureDiscoveryTruncated",
        "jpegSignatureHistoryComplete", "jpegInputStateBytes",
        "jpegExifParentsExamined", "jpegTwoExtentHypotheses",
        "jpegThreeExtentHypotheses", "jpegUnsupportedCandidates",
    ):
        if key in previous_jpeg:
            budget[key] = previous_jpeg[key]
    try:
        ranges = {
            (int(item[0]), int(item[1])) for item in previous_jpeg.get("jpegEligibleRanges", ())
            if len(item) == 2 and 0 <= int(item[0]) < int(item[1])
        }
        signatures = {
            int(item) for item in previous_jpeg.get("jpegSignatureOffsets", ())
            if int(item) >= 0
        }
    except (TypeError, ValueError, IndexError):
        ranges, signatures = set(), set()
    budget["jpegEligibleRanges"] = set(sorted(ranges)[:4096])
    budget["jpegSignatureOffsets"] = set(sorted(signatures)[:4])
    return budget


def charge_page(operation_budget_usage, summary):
    operation_budget_usage["scanThisOperation"] += max(
        0, int(summary.get("bytesScanned", 0)),
    )
    operation_budget_usage["candidateThisOperation"] += max(
        0, int(summary.get("candidateBytesRead", 0)),
    )
    operation_budget_usage["restoreThisOperation"] += max(
        0, int(summary.get("candidateRestoreBytesRead", 0)),
    )


def range_collection_byte_cap_stalled(snapshot):
    """Stop replaying a truncated run when the collector has no inner cursor."""
    summary = getattr(snapshot, "content_carving_summary", None) or {}
    page = summary.get("rangePage") or {}
    return (
        summary.get("stopReason") == "range_collection_truncated"
        and bool(page.get("byteLimitReached"))
        and int(page.get("pendingRangeCount", 0)) > 0
    )


def continuation_stop(snapshot, previous_progress, current_progress, start_index):
    """Return None only when another page can advance the cursor."""
    summary = snapshot.content_carving_summary or {}
    if summary.get("stopReason") == "cancelled":
        return "cancelled"
    page = summary.get("rangePage") or {}
    actual_start_index = int(page.get("rangeWindowStartIndex", start_index))
    if (previous_progress and current_progress
            and previous_progress.get("bitmapSha256")
            != current_progress.get("bitmapSha256")):
        # A changed allocation bitmap invalidates the old cursor;
        # compare progress against the page actually rescanned.
        actual_start_index = 0
    next_index = int((current_progress or {}).get("nextRangeIndex", start_index))
    pending = int((current_progress or {}).get(
        "pendingRangeCount", page.get("pendingRangeCount", 0),
    ))
    cap_stalled = range_collection_byte_cap_stalled(snapshot)
    # Per-format reconstruction limits end reconstruction for that format, not
    # the physical scan. Otherwise an exhausted PNG/JPEG budget would discard
    # the remaining contiguous-carving coverage from this authorized operation.
    png_stop = str((summary.get("pngFragmentReconstruction") or {}).get("stopReason", ""))
    if png_stop in {"cancelled", "source_identity_changed", "source_identity_unavailable_or_changed"}:
        return "cancelled" if png_stop == "cancelled" else "source_changed"
    jpeg_stop = str((summary.get("jpegFragmentReconstruction") or {}).get("stopReason", ""))
    if jpeg_stop in {"cancelled", "source_identity_changed", "source_identity_unavailable_or_changed"}:
        return "cancelled" if jpeg_stop == "cancelled" else "source_changed"
    if (summary.get("stopReason") == "advanced_recovery_pending"
            and pending <= 0):
        return "advanced_recovery_pending"
    page_resource_limited = any(bool(summary.get(key)) for key in (
        "scanLimitReached", "candidateLimitReached",
        "fileCountLimitReached", "retainedBytesLimitReached",
    ))
    if page_resource_limited:
        return "resource_limit"
    if pending <= 0 and page.get("collectionScopeComplete", True):
        return "scope_complete"
    if not current_progress:
        return "cursor_unavailable"
    if cap_stalled or next_index <= actual_start_index:
        return "non_progress"
    return None
